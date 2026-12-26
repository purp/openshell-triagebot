# SPDX-License-Identifier: Apache-2.0
import json
import logging
from datetime import UTC, datetime, timedelta

import pytest

from tests.fakes import FakeSlack, make_cfg
from triagebot.config import Config
from triagebot.events import Envelope
from triagebot.issue_events import IssueEvents
from triagebot.presenter import Presenter, RetryLater
from triagebot.slack_port import RateLimited
from triagebot.status import BAR_HEX
from triagebot.store import PendingTriage, Store

CH = "C0000000000"
USER = "U0000000000"
KEY = "issue:example#7"
WAITING = "waiting-for-someone-to-do-something"


def _cfg() -> Config:
    return make_cfg(channel_id=CH, org="example-org", repos=("example",))


class Rig:
    def __init__(self, tmp_path):
        self.cfg = _cfg()
        self.store = Store(str(tmp_path / "db.sqlite"), "T0000000000", "C0000000000")
        self.slack = FakeSlack()
        self.presenter = Presenter(self.cfg, self.store, self.slack)
        self.events = IssueEvents(self.cfg, self.store, self.presenter)

    def item(self):
        return self.store.get_item(KEY)

    def card(self):
        item = self.item()
        return self.slack.messages[(item.channel, item.ts)]

    def bot_reactions(self) -> set[str]:
        return {n for n, users in self.card()["reactions"].items() if "BOT" in users}

    def color(self) -> str:
        return self.card()["attachments"][0]["color"]

    def calls(self, method: str) -> list[tuple]:
        return [c for c in self.slack.calls if c[0] == method]


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def _ref(number: int = 7, repo: str = "example") -> Envelope.IssueRef:
    return Envelope.IssueRef(repo=repo, number=number)


def requested(
    eid: str = "e1", triage_id: str = "t1", number: int = 7, repo: str = "example"
) -> Envelope:
    return Envelope(
        schema_version=1,
        id=eid,
        issue_triage_requested=Envelope.TriageRequested(
            issue=_ref(number, repo),
            triage_id=triage_id,
            title="Example title",
            author="octocat",
            labels=["state:triage-needed"],
            body_excerpt="Example body",
            url=f"https://github.com/example-org/example/issues/{number}",
        ),
    )


def text_event(
    kind: str,
    eid: str,
    triage_id: str = "t1",
    markdown: str = "Hi",
    repo: str = "example",
) -> Envelope:
    payload = Envelope.TriageText(
        issue=_ref(repo=repo), triage_id=triage_id, markdown=markdown
    )
    return Envelope(schema_version=1, id=eid, **{kind: payload})


def state_changed(
    eid: str,
    labels: list[str],
    state: str = "open",
    actor: str = "maintainer",
    number: int = 7,
    repo: str = "example",
) -> Envelope:
    return Envelope(
        schema_version=1,
        id=eid,
        issue_state_changed=Envelope.StateChanged(
            issue=_ref(number, repo), labels=labels, state=state, actor=actor
        ),
    )


def _audits(caplog) -> list[dict]:
    return [
        json.loads(r.getMessage())
        for r in caplog.records
        if r.name == "triagebot.audit"
    ]


def test_triage_requested_posts_red_card_with_eyes(rig):
    rig.store.add_pending(
        PendingTriage(KEY, CH, "999.000001", datetime.now(UTC) + timedelta(minutes=10))
    )
    rig.events.handle(requested())

    item = rig.item()
    assert item.kind == "issue"
    assert item.owned
    assert item.phase == "working"
    assert item.controller == "bot"
    assert not item.minimized
    assert item.data["triage_id"] == "t1"
    assert item.data["state"] == "open"
    assert rig.color() == BAR_HEX["red"]
    assert rig.bot_reactions() == {"eyes"}
    assert len(rig.calls("post")) == 1
    assert rig.store.due_pending(datetime.now(UTC) + timedelta(days=1)) == []


def test_replayed_triage_requested_posts_one_card(rig):
    rig.slack.fail_next("add_reaction", RateLimited(5))
    with pytest.raises(RetryLater):
        rig.events.handle(requested())
    rig.events.handle(requested())

    assert len(rig.calls("post")) == 1
    assert rig.bot_reactions() == {"eyes"}


def test_report_moves_to_waiting_reaction(rig):
    rig.events.handle(requested())
    rig.events.handle(text_event("issue_contributor_context", "e2"))
    assert rig.item().phase == "working"
    rig.events.handle(text_event("issue_triage_report", "e3"))

    item = rig.item()
    assert item.phase == "waiting"
    assert rig.bot_reactions() == {WAITING}
    replies = rig.calls("reply")
    assert [r[2] for r in replies] == [item.ts, item.ts]
    assert replies[0][3].startswith("*Contributor context*")
    assert replies[1][3].startswith("*Triage report*")
    assert all(r[4] is False for r in replies)


def test_replayed_report_replies_once(rig):
    rig.events.handle(requested())
    rig.slack.fail_next("add_reaction", RateLimited(5))
    with pytest.raises(RetryLater):
        rig.events.handle(text_event("issue_triage_report", "e3"))
    rig.events.handle(text_event("issue_triage_report", "e3"))

    assert len(rig.calls("reply")) == 1
    assert rig.item().phase == "waiting"
    assert rig.bot_reactions() == {WAITING}


def test_triage_failed_sets_warning(rig):
    rig.events.handle(requested())
    rig.events.handle(text_event("issue_triage_failed", "e2"))

    assert rig.item().phase == "error"
    assert rig.bot_reactions() == {"warning"}
    assert rig.calls("reply")[0][3].startswith("*Triage failed*")


def test_stale_triage_text_is_ignored(rig, caplog):
    caplog.set_level(logging.INFO, logger="triagebot.audit")
    rig.events.handle(requested())
    rig.slack.calls.clear()
    rig.events.handle(text_event("issue_triage_report", "e2", triage_id="t0"))

    assert rig.slack.calls == []
    assert rig.item().phase == "working"
    assert _audits(caplog)[-1]["action"] == "ignored_stale_triage"
    assert _audits(caplog)[-1]["correlation_id"] == "e2"


def test_accepted_state_sets_green_check_and_minimizes(rig):
    rig.events.handle(requested())
    rig.events.handle(state_changed("e2", ["state:accepted"]))

    item = rig.item()
    assert item.phase == "done"
    assert item.minimized
    assert item.data["actor"] == "maintainer"
    assert rig.color() == BAR_HEX["green"]
    assert rig.bot_reactions() == {"white_check_mark"}
    assert "accepted by @maintainer" in rig.card()["text"]


def test_validated_state_sets_amber_check_and_minimizes(rig):
    rig.events.handle(requested())
    rig.events.handle(state_changed("e2", ["state:validated", "ready-for:human"]))

    item = rig.item()
    assert item.phase == "done"
    assert item.minimized
    assert rig.color() == BAR_HEX["amber"]
    assert rig.bot_reactions() == {"white_check_mark"}
    assert "validated by @maintainer; decision pending" in rig.card()["text"]


def test_accepted_and_closed_stays_green(rig):
    rig.events.handle(requested())
    rig.events.handle(state_changed("e2", ["state:accepted"], state="closed"))

    assert rig.color() == BAR_HEX["green"]


def test_closed_state_sets_grey_check(rig):
    rig.events.handle(requested())
    rig.events.handle(state_changed("e2", ["state:triage-needed"], state="closed"))

    item = rig.item()
    assert item.phase == "done"
    assert item.minimized
    assert rig.color() == BAR_HEX["grey"]
    assert rig.bot_reactions() == {"white_check_mark"}


def test_reopened_state_keeps_card_minimized(rig):
    rig.events.handle(requested())
    rig.events.handle(state_changed("e2", [], state="closed"))
    rig.events.handle(state_changed("e3", ["state:triage-needed"], state="open"))

    item = rig.item()
    assert item.phase == "done"
    assert item.minimized
    assert rig.color() == BAR_HEX["red"]


def test_second_triage_requested_resets_same_card(rig):
    rig.events.handle(requested())
    first_ts = rig.item().ts
    rig.events.handle(text_event("issue_triage_report", "e2"))
    rig.events.handle(state_changed("e3", [], state="closed"))
    rig.presenter.take_control(rig.item(), USER)
    assert rig.item().controller == USER
    assert rig.bot_reactions() == set()

    rig.events.handle(requested(eid="e4", triage_id="t2"))

    item = rig.item()
    assert item.ts == first_ts
    assert item.phase == "working"
    assert not item.minimized
    assert item.controller == "bot"
    assert item.data["triage_id"] == "t2"
    # The request changes labels only: the issue is still closed on GitHub.
    assert item.data["state"] == "closed"
    assert item.data["actor"] == "maintainer"
    assert rig.bot_reactions() == {"eyes"}
    assert rig.color() == BAR_HEX["grey"]
    assert len(rig.calls("post")) == 1


def test_state_change_for_unknown_issue_is_ignored(rig, caplog):
    caplog.set_level(logging.INFO, logger="triagebot.audit")
    rig.events.handle(state_changed("e1", ["state:accepted"], number=99))

    assert rig.slack.calls == []
    assert rig.store.get_item("issue:example#99") is None
    assert _audits(caplog) == [
        {
            "action": "ignored_unknown_item",
            "user": None,
            "bot_id": "",
            "channel": CH,
            "correlation_id": "e1",
        }
    ]


@pytest.mark.parametrize(
    "event",
    [
        requested(repo="other"),
        text_event("issue_triage_report", "e1", repo="other"),
        state_changed("e1", ["state:accepted"], repo="other"),
    ],
    ids=["triage_requested", "triage_report", "state_changed"],
)
def test_event_for_unconfigured_repo_is_ignored(rig, caplog, event):
    caplog.set_level(logging.INFO, logger="triagebot.audit")
    rig.events.handle(event)

    assert rig.slack.calls == []
    assert rig.store.get_item("issue:other#7") is None
    assert _audits(caplog) == [
        {
            "action": "ignored_unknown_repo",
            "user": None,
            "bot_id": "",
            "channel": CH,
            "correlation_id": "e1",
        }
    ]


def test_repo_casing_maps_to_one_card_with_config_spelling(rig):
    rig.store.add_pending(
        PendingTriage(KEY, CH, "999.000001", datetime.now(UTC) + timedelta(minutes=10))
    )
    rig.events.handle(requested(repo="Example"))
    rig.events.handle(text_event("issue_triage_report", "e2", repo="EXAMPLE"))
    rig.events.handle(state_changed("e3", ["state:accepted"], repo="eXample"))

    item = rig.item()
    assert item.data["repo"] == "example"
    assert item.phase == "done"
    assert len(rig.calls("post")) == 1
    assert len(rig.calls("reply")) == 1
    assert rig.store.due_pending(datetime.now(UTC) + timedelta(days=1)) == []


def test_human_controller_blocks_reactions_but_bar_updates(rig):
    rig.events.handle(requested())
    rig.presenter.take_control(rig.item(), USER)
    rig.slack.calls.clear()

    rig.events.handle(state_changed("e2", ["state:accepted"]))

    assert rig.calls("add_reaction") == []
    assert rig.calls("remove_reaction") == []
    assert rig.calls("update")
    assert rig.color() == BAR_HEX["green"]
    assert rig.item().phase == "done"
    assert rig.item().controller == USER
    assert rig.item().minimized


def test_replayed_reset_after_partial_failure(rig):
    rig.events.handle(requested())
    rig.events.handle(text_event("issue_triage_report", "e2"))
    rig.events.handle(state_changed("e3", [], state="closed"))
    rig.presenter.take_control(rig.item(), USER)
    first_ts = rig.item().ts

    rig.slack.fail_next("update", RateLimited(5))
    with pytest.raises(RetryLater):
        rig.events.handle(requested(eid="e4", triage_id="t2"))
    assert rig.item().data["triage_id"] == "t1"
    rig.events.handle(requested(eid="e4", triage_id="t2"))

    item = rig.item()
    assert item.ts == first_ts
    assert len(rig.calls("post")) == 1
    assert rig.bot_reactions() == {"eyes"}
    assert item.controller == "bot"
    assert not item.minimized
    assert item.phase == "working"
    assert item.data["triage_id"] == "t2"
    assert rig.color() == BAR_HEX["grey"]


def test_deleted_card_is_reposted(rig):
    rig.events.handle(requested())
    old_ts = rig.item().ts
    rig.slack.delete_message(CH, old_ts)

    rig.events.handle(state_changed("e2", ["state:triage-needed", "area:build"]))

    item = rig.item()
    assert item.ts != old_ts
    assert len(rig.calls("post")) == 2
    assert rig.color() == BAR_HEX["red"]
    assert rig.bot_reactions() == {"eyes"}


def test_rate_limit_raises_retry_later(rig):
    rig.slack.fail_next("post", RateLimited(7))
    with pytest.raises(RetryLater) as exc:
        rig.events.handle(requested())

    assert exc.value.retry_after == 7
    assert rig.item() is None


def _card_text(rig: Rig) -> str:
    return json.dumps(rig.card(), default=list)


def test_report_and_failure_update_the_card_status_text(rig):
    rig.events.handle(requested())
    assert "triage running" in _card_text(rig)

    rig.events.handle(text_event("issue_triage_report", "e2"))
    assert "waiting for a maintainer's decision" in _card_text(rig)
    assert "triage running" not in _card_text(rig)

    rig.events.handle(text_event("issue_triage_failed", "e3"))
    assert "triage failed" in _card_text(rig)
    assert "waiting for a maintainer's decision" not in _card_text(rig)


def test_report_card_update_is_retried_after_a_rate_limit(rig):
    rig.events.handle(requested())
    rig.slack.fail_next("update", RateLimited(5))
    with pytest.raises(RetryLater):
        rig.events.handle(text_event("issue_triage_report", "e2"))
    assert rig.item().phase == "waiting"
    assert "triage running" in _card_text(rig)

    rig.events.handle(text_event("issue_triage_report", "e2"))

    assert "waiting for a maintainer's decision" in _card_text(rig)
    assert len(rig.calls("reply")) == 1
