# SPDX-License-Identifier: Apache-2.0
"""Seam test: the real handlers wired together, against fake Slack and GitHub."""

from datetime import UTC, datetime

from google.protobuf import json_format

from tests.fakes import FakeSlack
from tests.test_requests import FakeGitHub, FakeTokens, _cfg
from triagebot.events import Envelope
from triagebot.intake import Intake, SlackEvents
from triagebot.issue_events import IssueEvents
from triagebot.presenter import Presenter
from triagebot.reactions import Reactions
from triagebot.requests import Requests
from triagebot.run_events import RunEvents
from triagebot.status import BAR_HEX
from triagebot.store import Store

CH = "C0000000000"
MAINTAINER = "U0000000000"
PERSON = "U0000000002"
BOT_USER = "U0000000099"
KEY = "issue:openshell#42"
NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)


def _bytes(env: Envelope) -> bytes:
    env.schema_version = 1
    env.sent_at = "2026-12-21T12:00:00Z"
    env.ordering_key = KEY
    return json_format.MessageToJson(env).encode()


def _ref() -> Envelope.IssueRef:
    return Envelope.IssueRef(repo="openshell", number=42)


class Flow:
    def __init__(self, tmp_path):
        cfg = _cfg()
        self.store = Store(str(tmp_path / "db.sqlite"), cfg.team_id, "C0000000000")
        self.slack = FakeSlack()
        self.gh = FakeGitHub()
        tokens = FakeTokens()
        tokens.tokens[MAINTAINER] = "tok-maint"
        presenter = Presenter(cfg, self.store, self.slack)
        self.intake = Intake(
            self.store,
            IssueEvents(cfg, self.store, presenter),
            RunEvents(cfg, self.store, self.slack, presenter, lambda: NOW),
        )
        requests = Requests(
            cfg, self.store, self.slack, presenter, self.gh, tokens, lambda: NOW
        )
        reactions = Reactions(cfg, self.store, presenter, BOT_USER)
        self.slack_events = SlackEvents(self.store, requests, reactions)
        self._n = 0

    def _ts(self) -> str:
        self._n += 1
        return f"2000.{self._n:06d}"

    def queue(self, env: Envelope) -> None:
        assert self.intake.handle_bytes(_bytes(env), ordering_key=KEY) == "ack"

    def react(self, name: str, user: str) -> None:
        card = self.card_ts()
        self.slack.react_as(CH, card, name, user)
        ts = self._ts()
        self.slack_events.on_reaction_added(
            {
                "type": "reaction_added",
                "user": user,
                "reaction": name,
                "item": {"type": "message", "channel": CH, "ts": card},
                "event_ts": ts,
            },
            {"event_id": f"Ev{ts}"},
        )

    def mention(self, text: str, user: str) -> str:
        card = self.card_ts()
        ts = self._ts()
        self.slack.seed_message(
            CH, {"ts": ts, "text": text, "thread_ts": card, "user": user}
        )
        self.slack_events.on_mention(
            {
                "type": "app_mention",
                "user": user,
                "text": f"<@{BOT_USER}> {text}",
                "channel": CH,
                "ts": ts,
                "thread_ts": card,
                "event_ts": ts,
            },
            {"event_id": f"Ev{ts}"},
        )
        return ts

    # observations

    def card_ts(self) -> str:
        item = self.store.get_item(KEY)
        assert item is not None
        return item.ts

    def bot_reactions(self) -> set[str]:
        msg = self.slack.messages[(CH, self.card_ts())]
        return {n for n, users in msg["reactions"].items() if "BOT" in users}

    def bar(self) -> str:
        return self.slack.messages[(CH, self.card_ts())]["attachments"][0]["color"]

    def controller(self) -> str:
        return self.store.get_item(KEY).controller

    def minimized(self) -> bool:
        return self.store.get_item(KEY).minimized

    def thread_replies(self) -> list[str]:
        card = self.card_ts()
        return [c[3] for c in self.slack.calls if c[0] == "reply" and c[2] == card]


def test_card_take_control_accept_and_state_change(tmp_path):
    flow = Flow(tmp_path)

    # F1: the factory asks for triage; the card is posted.
    flow.queue(
        Envelope(
            id="e1",
            issue_triage_requested=Envelope.TriageRequested(
                issue=_ref(),
                triage_id="t1",
                title="Example title",
                author="octocat",
                labels=["state:triage-needed"],
                body_excerpt="Example body",
                url="https://github.com/ai-openshell/openshell/issues/42",
            ),
        )
    )
    assert flow.bot_reactions() == {"eyes"}
    assert flow.bar() == BAR_HEX["red"]
    assert flow.controller() == "bot"
    assert flow.minimized() is False
    assert flow.thread_replies() == []

    # A person's 👀 takes control: the bot's reaction goes, the bar stays.
    flow.react("eyes", PERSON)
    assert flow.bot_reactions() == set()
    assert flow.bar() == BAR_HEX["red"]
    assert flow.controller() == PERSON
    assert flow.minimized() is False
    assert flow.thread_replies() == [f"Handing control to <@{PERSON}>"]

    # A maintainer accepts in the thread: labels change as them, and the
    # request hands control back to the bot.
    request = flow.mention("accepted", MAINTAINER)
    assert flow.gh.label_calls() == [
        ("add_labels", "tok-maint", "openshell", 42, ["state:accepted"]),
        ("remove_label", "tok-maint", "openshell", 42, "state:triage-needed"),
        ("remove_label", "tok-maint", "openshell", 42, "state:validated"),
        ("remove_label", "tok-maint", "openshell", 42, "ready-for:human"),
    ]
    assert ("add_reaction", CH, request, "thumbsup") in flow.slack.calls
    # GitHub confirmed the change, so the card shows it at once.
    assert flow.bot_reactions() == {"white_check_mark"}
    assert flow.bar() == BAR_HEX["green"]
    assert flow.controller() == "bot"
    assert flow.minimized() is True
    assert flow.thread_replies() == [
        f"Handing control to <@{PERSON}>",
        f"Accepted by <@{MAINTAINER}> (@maint)",
    ]

    # The factory reports the label change: green, done, minimized.
    flow.queue(
        Envelope(
            id="e2",
            issue_state_changed=Envelope.StateChanged(
                issue=_ref(), labels=["state:accepted"], state="open", actor="maint"
            ),
        )
    )
    assert flow.bot_reactions() == {"white_check_mark"}
    assert flow.bar() == BAR_HEX["green"]
    assert flow.controller() == "bot"
    assert flow.minimized() is True
    assert len(flow.thread_replies()) == 2
    assert "accepted by @maint" in flow.slack.messages[(CH, flow.card_ts())]["text"]
