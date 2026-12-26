# SPDX-License-Identifier: Apache-2.0
import dataclasses
import json
import logging
from datetime import UTC, datetime, timedelta

import pytest

from tests.fakes import FakeSlack, make_cfg
from triagebot.config import Config
from triagebot.github import (
    AuthExpired,
    DeviceCode,
    GitHubError,
    NotFound,
    SlowDown,
    TokenSet,
)
from triagebot.presenter import Presenter, RetryLater
from triagebot.requests import Requests
from triagebot.slack_port import RateLimited
from triagebot.store import Item, Link, Store
from triagebot.tokens import TokenKeyMismatch

CH = "C0000000000"
USER = "U0000000000"
OTHER_USER = "U0000000002"
BOT_MENTION = "<@U0000000001>"
WAITING = "waiting-for-someone-to-do-something"
START = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
TRIAGE_NEEDED = "state:triage-needed"
DEVICE_SECRET = "device-secret-value"
NEW_TOKEN = "new-access-token"
HELP = (
    "Commands: `@TriageBot triage <issue>` (a number, `repo#number` or an issue "
    "URL), `@TriageBot accepted` or `@TriageBot validated` in a card's thread, "
    "`@TriageBot link` to connect "
    "your GitHub account, `@TriageBot unlink` to disconnect it, `@TriageBot help`."
)


def _cfg() -> Config:
    return make_cfg(channel_id=CH, org="ai-openshell", repos=("openshell", "triagebot"))


def _token_set(access: str = NEW_TOKEN) -> TokenSet:
    return TokenSet(
        access_token=access,
        expires_at=START + timedelta(hours=8),
        refresh_token="refresh-secret-value",
    )


class FakeGitHub:
    """Records calls; behavior set through plain attributes."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.logins = {"tok-maint": "maint", "tok-other": "other", NEW_TOKEN: "maint"}
        self.maint = {
            "openshell": frozenset({"maint"}),
            "triagebot": frozenset({"maint"}),
        }
        self.triagers = {
            ("tok-maint", "openshell"),
            ("tok-maint", "triagebot"),
            ("tok-other", "openshell"),
            (NEW_TOKEN, "triagebot"),
        }
        self.prs: set[tuple[str, int]] = set()
        self.fail: dict[str, Exception] = {}
        self.device = DeviceCode(
            device_code=DEVICE_SECRET,
            user_code="ABCD-1234",
            verification_uri="https://github.com/login/device",
            interval=5,
            expires_in=15,
        )
        self.polls: list[TokenSet | Exception | None] = [None, _token_set()]

    def _enter(self, name: str, *args: object) -> None:
        self.calls.append((name, *args))
        exc = self.fail.pop(name, None)
        if exc is not None:
            raise exc

    def whoami(self, token: str) -> str:
        self._enter("whoami", token)
        return self.logins[token]

    def maintainers(self, repo: str) -> frozenset[str]:
        self._enter("maintainers", repo)
        return self.maint[repo]

    def can_triage(self, token: str, repo: str) -> bool:
        self._enter("can_triage", token, repo)
        return (token, repo) in self.triagers

    def is_pull_request(self, token: str, repo: str, number: int) -> bool:
        self._enter("is_pull_request", token, repo, number)
        return (repo, number) in self.prs

    def remove_label(self, token: str, repo: str, number: int, label: str) -> None:
        self._enter("remove_label", token, repo, number, label)

    def add_labels(self, token: str, repo: str, number: int, labels) -> None:
        self._enter("add_labels", token, repo, number, list(labels))

    def start_device_flow(self) -> DeviceCode:
        self._enter("start_device_flow")
        return self.device

    def poll_device_flow(self, device_code: str) -> TokenSet | None:
        self._enter("poll_device_flow", device_code)
        result = self.polls.pop(0) if self.polls else None
        if isinstance(result, Exception):
            raise result
        return result

    def label_calls(self) -> list[tuple]:
        return [c for c in self.calls if c[0] in ("remove_label", "add_labels")]


class FakeTokens:
    def __init__(self) -> None:
        self.tokens: dict[str, str] = {}
        self.saved: list[tuple] = []
        self.fail: Exception | None = None

    def access_token(self, slack_user: str) -> str | None:
        if self.fail is not None:
            raise self.fail
        return self.tokens.get(slack_user)

    def save(self, slack_user: str, login: str, ts: TokenSet) -> None:
        self.saved.append((slack_user, login, ts))

    def forget(self, slack_user: str) -> bool:
        return self.tokens.pop(slack_user, None) is not None


class Rig:
    def __init__(self, tmp_path):
        self.cfg = _cfg()
        self.store = Store(str(tmp_path / "db.sqlite"), "T0000000000", "C0000000000")
        self.slack = FakeSlack()
        self.presenter = Presenter(self.cfg, self.store, self.slack)
        self.gh = FakeGitHub()
        self.tokens = FakeTokens()
        self.tokens.tokens[USER] = "tok-maint"
        self.clock = START
        self.sleeps: list[float] = []
        self.spawned: list = []
        self.run_spawned = True
        self._ts = 0
        self.requests = Requests(
            self.cfg,
            self.store,
            self.slack,
            self.presenter,
            self.gh,
            self.tokens,
            lambda: self.clock,
            sleep=self.sleeps.append,
            spawn=self._spawn,
        )

    def _spawn(self, fn) -> None:
        self.spawned.append(fn)
        if self.run_spawned:
            fn()

    def card(
        self,
        number: int = 42,
        phase: str = "waiting",
        *,
        labels: tuple[str, ...] = (TRIAGE_NEEDED,),
        state: str = "open",
    ) -> Item:
        item = Item(
            key=f"issue:openshell#{number}",
            kind="issue",
            channel=CH,
            ts="",
            owned=True,
            phase="working",
            controller="bot",
            minimized=False,
            data={
                "repo": "openshell",
                "number": number,
                "title": "Example title",
                "author": "octocat",
                "labels": list(labels),
                "body_excerpt": "Example body",
                "url": f"https://github.com/ai-openshell/openshell/issues/{number}",
                "state": state,
                "actor": None,
                "triage_id": "t1",
            },
        )
        self.presenter.post(item)
        if phase != "working":
            self.presenter.set_phase(item, phase)
        self.slack.calls.clear()
        return item

    def mention(
        self,
        text: str,
        *,
        thread_ts: str | None = None,
        user: str = USER,
        channel: str = CH,
    ) -> str:
        self._ts += 1
        ts = f"2000.{self._ts:06d}"
        self.slack.seed_message(
            channel, {"ts": ts, "text": text, "thread_ts": thread_ts, "user": user}
        )
        event = {
            "type": "app_mention",
            "user": user,
            "text": f"{BOT_MENTION} {text}",
            "channel": channel,
            "ts": ts,
            "event_ts": ts,
        }
        if thread_ts is not None:
            event["thread_ts"] = thread_ts
        self.requests.on_mention(event)
        return ts

    def calls(self, method: str) -> list[tuple]:
        return [c for c in self.slack.calls if c[0] == method]

    def reactions_on(self, ts: str) -> list[str]:
        """The bot's reactions left on the message, in the order added."""
        left: list[str] = []
        for c in self.slack.calls:
            if c[0] == "add_reaction" and c[2] == ts:
                left.append(c[3])
            elif c[0] == "remove_reaction" and c[2] == ts and c[3] in left:
                left.remove(c[3])
        return left

    def replies_in(self, thread_ts: str) -> list[str]:
        return [c[3] for c in self.calls("reply") if c[2] == thread_ts]

    def ephemerals(self) -> list[tuple]:
        return self.calls("ephemeral")


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def _audits(caplog) -> list[dict]:
    return [
        json.loads(r.getMessage())
        for r in caplog.records
        if r.name == "triagebot.audit"
    ]


def _actions(caplog) -> list[str]:
    return [a["action"] for a in _audits(caplog)]


# --- accept -------------------------------------------------------------


def test_accept_flips_labels_with_user_token_and_thumbs_up(rig, caplog):
    caplog.set_level(logging.INFO, logger="triagebot.audit")
    card = rig.card()
    rig.presenter.take_control(rig.store.get_item(card.key), OTHER_USER)
    rig.slack.calls.clear()

    ts = rig.mention("accepted", thread_ts=card.ts)

    # Add first, so a failure in between never leaves neither label.
    assert rig.gh.label_calls() == [
        ("add_labels", "tok-maint", "openshell", 42, ["state:accepted"]),
        ("remove_label", "tok-maint", "openshell", 42, TRIAGE_NEEDED),
        ("remove_label", "tok-maint", "openshell", 42, "state:validated"),
        ("remove_label", "tok-maint", "openshell", 42, "ready-for:human"),
    ]
    assert rig.reactions_on(ts) == ["thumbsup"]
    assert rig.replies_in(card.ts) == [f"Accepted by <@{USER}> (@maint)"]
    item = rig.store.get_item(card.key)
    assert item.controller == "bot"
    assert ("add_reaction", CH, card.ts, WAITING) in rig.slack.calls
    assert _audits(caplog)[0] == {
        "action": "request_accept",
        "user": USER,
        "bot_id": "",
        "channel": CH,
        "correlation_id": ts,
    }


def test_accept_failing_removal_leaves_accepted_label_added(rig):
    card = rig.card()
    rig.gh.fail["remove_label"] = GitHubError(500)

    ts = rig.mention("accepted", thread_ts=card.ts)

    assert rig.gh.label_calls() == [
        ("add_labels", "tok-maint", "openshell", 42, ["state:accepted"]),
        ("remove_label", "tok-maint", "openshell", 42, TRIAGE_NEEDED),
    ]
    assert "thumbsdown" in rig.reactions_on(ts)


def test_accept_already_accepted_still_flips_and_replies(rig):
    card = rig.card()
    item = rig.store.get_item(card.key)
    item.data["labels"] = ["state:accepted"]
    rig.store.put_item(item)

    rig.mention("accept", thread_ts=card.ts)

    assert len(rig.gh.label_calls()) == 4
    assert rig.replies_in(card.ts) == [f"Accepted by <@{USER}> (@maint)"]


def test_accept_refuses_unlinked_with_thumbs_down(rig, caplog):
    caplog.set_level(logging.INFO, logger="triagebot.audit")
    card = rig.card()
    rig.tokens.tokens.clear()

    ts = rig.mention("accepted", thread_ts=card.ts)

    assert rig.reactions_on(ts) == ["thumbsdown"]
    assert rig.replies_in(card.ts) == ["Please `@TriageBot link` first."]
    assert rig.gh.label_calls() == []
    assert "refused_not_linked" in _actions(caplog)


def test_accept_refuses_non_maintainer(rig, caplog):
    caplog.set_level(logging.INFO, logger="triagebot.audit")
    card = rig.card()
    rig.tokens.tokens[USER] = "tok-other"
    rig.gh.triagers.discard(("tok-other", "openshell"))

    ts = rig.mention("accepted", thread_ts=card.ts)

    assert rig.reactions_on(ts) == ["thumbsdown"]
    assert rig.replies_in(card.ts) == [
        "Only maintainers listed in openshell's MAINTAINERS.md can do this."
    ]
    assert rig.gh.label_calls() == []
    assert "refused_not_maintainer" in _actions(caplog)


def test_non_maintainer_with_write_access_is_refused(rig):
    card = rig.card()
    rig.tokens.tokens[USER] = "tok-other"
    assert ("tok-other", "openshell") in rig.gh.triagers

    ts = rig.mention("accepted", thread_ts=card.ts)

    assert rig.reactions_on(ts) == ["thumbsdown"]
    assert rig.gh.label_calls() == []


@pytest.mark.parametrize(
    ("setup", "action", "text"),
    [
        (
            lambda rig: rig.tokens.tokens.clear(),
            "refused_not_linked",
            "Please `@TriageBot link` first.",
        ),
        (
            lambda rig: rig.gh.maint.update(openshell=frozenset({"someone"})),
            "refused_not_maintainer",
            "Only maintainers listed in openshell's MAINTAINERS.md can do this.",
        ),
        (
            lambda rig: rig.gh.triagers.clear(),
            "refused_no_permission",
            "Your GitHub account can't change labels on openshell.",
        ),
    ],
)
@pytest.mark.parametrize("command", ["accepted", "triage"])
def test_refusals_make_no_label_calls(rig, caplog, setup, action, text, command):
    caplog.set_level(logging.INFO, logger="triagebot.audit")
    card = rig.card()
    setup(rig)

    ts = rig.mention(command, thread_ts=card.ts)

    assert rig.gh.label_calls() == []
    assert not any(c[0] == "is_pull_request" for c in rig.gh.calls)
    assert rig.reactions_on(ts) == ["thumbsdown"]
    assert rig.replies_in(card.ts) == [text]
    assert action in _actions(caplog)
    assert rig.store.due_pending(START + timedelta(days=1)) == []


def test_login_is_asked_for_on_every_request(rig):
    card = rig.card()
    rig.mention("accepted", thread_ts=card.ts)
    rig.mention("accepted", thread_ts=card.ts)

    assert [c for c in rig.gh.calls if c[0] == "whoami"] == [
        ("whoami", "tok-maint"),
        ("whoami", "tok-maint"),
    ]


def test_expired_token_asks_to_relink(rig):
    card = rig.card()
    rig.store.put_link(Link(USER, "maint", b"encrypted"))
    rig.gh.fail["whoami"] = AuthExpired()

    ts = rig.mention("accepted", thread_ts=card.ts)

    assert rig.reactions_on(ts) == ["thumbsdown"]
    assert rig.replies_in(card.ts) == [
        "Your GitHub authorization expired. Please `@TriageBot link` again."
    ]
    assert rig.gh.label_calls() == []
    assert rig.store.get_link(USER) is None


def test_maintainer_of_one_repo_is_refused_on_another(rig):
    rig.gh.maint["triagebot"] = frozenset({"someone"})

    ts = rig.mention("triage triagebot#3")

    assert rig.reactions_on(ts) == ["thumbsdown"]
    assert rig.replies_in(ts) == [
        "Only maintainers listed in triagebot's MAINTAINERS.md can do this."
    ]
    assert rig.gh.label_calls() == []


def test_unlinked_user_cannot_accept_in_another_users_thread(rig):
    card = rig.card()
    rig.mention("triage", thread_ts=card.ts)  # USER, linked, started it
    rig.gh.calls.clear()

    ts = rig.mention("accepted", thread_ts=card.ts, user=OTHER_USER)

    assert rig.reactions_on(ts) == ["thumbsdown"]
    assert rig.replies_in(card.ts)[-1] == "Please `@TriageBot link` first."
    assert rig.gh.label_calls() == []


def test_label_change_is_audited(rig, caplog):
    caplog.set_level(logging.INFO, logger="triagebot.audit")
    card = rig.card()

    rig.mention("accepted", thread_ts=card.ts)

    assert {
        "action": "labels_changed",
        "user": USER,
        "bot_id": "",
        "channel": CH,
        "correlation_id": "openshell#42",
    } in _audits(caplog)


def test_missing_issue_is_not_an_outage(rig):
    rig.gh.fail["is_pull_request"] = NotFound()

    ts = rig.mention("triage 999")

    assert rig.reactions_on(ts) == ["thumbsdown"]
    assert rig.replies_in(ts) == ["I can't find that issue."]
    assert rig.gh.label_calls() == []


def test_malformed_card_data_does_not_raise(rig, caplog):
    card = rig.card()
    item = rig.store.get_item(card.key)
    item.data = {}
    rig.store.put_item(item)

    rig.mention("accepted", thread_ts=card.ts)

    assert "request failed: KeyError" in caplog.text


def test_check_timeouts_never_raises(rig, caplog, monkeypatch):
    def boom(now):
        raise RuntimeError("db gone")

    monkeypatch.setattr(rig.store, "due_pending", boom)

    rig.requests.check_timeouts()

    assert "timeout check failed: RuntimeError" in caplog.text
    assert "db gone" not in caplog.text


@pytest.mark.parametrize(
    "fail",
    [
        lambda rig: rig.gh.fail.update(add_labels=GitHubError(500)),
        lambda rig: rig.gh.fail.update(maintainers=GitHubError(0)),
        lambda rig: setattr(rig.tokens, "fail", TokenKeyMismatch()),
    ],
)
def test_github_error_replies_try_again(rig, caplog, fail):
    caplog.set_level(logging.INFO, logger="triagebot.audit")
    card = rig.card()
    fail(rig)

    ts = rig.mention("accepted", thread_ts=card.ts)

    assert "thumbsdown" in rig.reactions_on(ts)
    assert rig.replies_in(card.ts) == [
        "GitHub isn't answering right now. Try again in a few minutes."
    ]
    assert "github_error" in _actions(caplog)


@pytest.mark.parametrize("status", [403, 404])
def test_refused_label_change_names_the_repo(rig, caplog, status):
    caplog.set_level(logging.INFO, logger="triagebot.audit")
    card = rig.card()
    rig.gh.fail["add_labels"] = GitHubError(status)

    ts = rig.mention("accepted", thread_ts=card.ts)

    assert rig.reactions_on(ts) == ["thumbsdown"]
    assert rig.replies_in(card.ts) == [
        "GitHub refused the label change on `openshell`. "
        "Check that the TriageBot GitHub App is installed on it."
    ]
    refused = [a for a in _audits(caplog) if a["action"] == "labels_refused"]
    assert [a["status"] for a in refused] == [status]


def test_github_error_audit_carries_the_status(rig, caplog):
    caplog.set_level(logging.INFO, logger="triagebot.audit")
    card = rig.card()
    rig.gh.fail["add_labels"] = GitHubError(500)

    rig.mention("accepted", thread_ts=card.ts)

    errors = [a for a in _audits(caplog) if a["action"] == "github_error"]
    assert [a["status"] for a in errors] == [500]


def test_invalid_issue_from_client_validation(rig):
    card = rig.card()
    rig.gh.fail["remove_label"] = ValueError("invalid issue number")

    ts = rig.mention("accepted", thread_ts=card.ts)

    assert rig.reactions_on(ts) == ["thumbsdown"]
    assert rig.replies_in(card.ts) == ["That doesn't look like a valid issue."]


def test_slack_error_is_audited_not_raised(rig, caplog):
    caplog.set_level(logging.INFO, logger="triagebot.audit")
    card = rig.card()
    rig.slack.fail_next("reply", RateLimited(5))

    rig.mention("accepted", thread_ts=card.ts)

    assert "slack_error" in _actions(caplog)


# --- triage -------------------------------------------------------------


def test_triage_new_issue_flips_label_and_times_out_after_10_min(rig):
    ts = rig.mention("triage 1234")

    assert ("is_pull_request", "tok-maint", "openshell", 1234) in rig.gh.calls
    assert rig.gh.label_calls() == [
        ("remove_label", "tok-maint", "openshell", 1234, TRIAGE_NEEDED),
        ("add_labels", "tok-maint", "openshell", 1234, [TRIAGE_NEEDED]),
    ]
    assert rig.reactions_on(ts) == ["thumbsup"]
    assert rig.replies_in(ts) == ["Triage requested for openshell#1234."]

    rig.slack.calls.clear()
    rig.clock = START + timedelta(minutes=9, seconds=59)
    rig.requests.check_timeouts()
    assert rig.calls("reply") == []

    rig.clock = START + timedelta(minutes=10)
    rig.requests.check_timeouts()
    assert rig.replies_in(ts) == [
        "No triage started for openshell#1234 after 10 minutes."
    ]
    assert rig.store.due_pending(START + timedelta(days=1)) == []


def test_check_timeouts_clears_after_reply(rig, caplog):
    caplog.set_level(logging.INFO, logger="triagebot.audit")
    ts = rig.mention("triage triagebot#3")
    rig.clock = START + timedelta(minutes=11)

    rig.slack.fail_next("reply", RateLimited(5))
    rig.requests.check_timeouts()
    assert "slack_error" in _actions(caplog)
    assert len(rig.store.due_pending(rig.clock)) == 1

    rig.slack.calls.clear()
    rig.requests.check_timeouts()
    assert rig.replies_in(ts) == ["No triage started for triagebot#3 after 10 minutes."]
    assert rig.store.due_pending(rig.clock) == []


def test_triage_pull_request_is_refused(rig):
    rig.gh.prs.add(("openshell", 55))

    ts = rig.mention("triage 55")

    assert rig.reactions_on(ts) == ["thumbsdown"]
    assert rig.replies_in(ts) == ["PRs aren't supported"]
    assert rig.gh.label_calls() == []


def test_triage_pull_request_url_is_refused_without_github(rig):
    ts = rig.mention("triage https://github.com/ai-openshell/openshell/pull/9")

    assert rig.reactions_on(ts) == ["thumbsdown"]
    assert rig.replies_in(ts) == ["PRs aren't supported"]
    assert rig.gh.calls == []


@pytest.mark.parametrize(
    ("labels", "state"),
    [(("state:accepted",), "open"), ((TRIAGE_NEEDED,), "closed")],
    ids=["accepted", "closed"],
)
def test_triage_decided_card_from_channel_broadcasts_and_asks(rig, labels, state):
    card = rig.card(phase="done", labels=labels, state=state)
    assert rig.store.get_item(card.key).minimized
    rig.presenter.take_control(rig.store.get_item(card.key), OTHER_USER)
    rig.slack.calls.clear()

    ts = rig.mention("triage 42")

    assert rig.gh.label_calls() == []
    assert rig.reactions_on(ts) == ["thumbsup"]
    replies = [(c[2], c[3], c[4]) for c in rig.calls("reply")]
    assert replies == [
        (card.ts, f"Triage requested by <@{USER}>.", True),
        (
            card.ts,
            "Already decided. Reply `@TriageBot triage` here to re-triage.",
            False,
        ),
    ]
    item = rig.store.get_item(card.key)
    assert not item.minimized
    assert item.controller == "bot"
    assert rig.store.due_pending(START + timedelta(days=1)) == []


def test_triage_open_card_a_person_checked_retriages_immediately(rig):
    # A person's check says "done triaging", not "accepted": still undecided.
    card = rig.card(phase="done")
    rig.presenter.take_control(rig.store.get_item(card.key), OTHER_USER)
    rig.slack.calls.clear()

    ts = rig.mention("triage 42")

    assert len(rig.gh.label_calls()) == 2
    assert rig.reactions_on(ts) == ["thumbsup"]
    assert [(c[2], c[3], c[4]) for c in rig.calls("reply")] == [
        (card.ts, f"Triage requested by <@{USER}>.", True)
    ]
    item = rig.store.get_item(card.key)
    assert not item.minimized
    assert item.controller == "bot"
    assert len(rig.store.due_pending(START + timedelta(minutes=10))) == 1


def test_triage_decided_card_from_its_thread_retriages(rig):
    card = rig.card(phase="done", labels=("state:accepted",))
    rig.presenter.take_control(rig.store.get_item(card.key), OTHER_USER)
    rig.slack.calls.clear()

    ts = rig.mention("triage", thread_ts=card.ts)

    assert rig.gh.label_calls() == [
        ("remove_label", "tok-maint", "openshell", 42, TRIAGE_NEEDED),
        ("add_labels", "tok-maint", "openshell", 42, [TRIAGE_NEEDED]),
    ]
    assert rig.reactions_on(ts) == ["thumbsup"]
    assert rig.replies_in(card.ts) == [f"Triage requested by <@{USER}>."]
    item = rig.store.get_item(card.key)
    assert not item.minimized
    assert item.controller == "bot"
    pending = rig.store.due_pending(START + timedelta(minutes=10))
    assert [(p.key, p.thread_ts) for p in pending] == [(card.key, card.ts)]


def test_triage_undecided_card_retriages_immediately(rig):
    card = rig.card(phase="waiting")

    ts = rig.mention("triage openshell#42")

    assert len(rig.gh.label_calls()) == 2
    assert rig.reactions_on(ts) == ["thumbsup"]
    assert [(c[2], c[3], c[4]) for c in rig.calls("reply")] == [
        (card.ts, f"Triage requested by <@{USER}>.", True)
    ]
    assert len(rig.store.due_pending(START + timedelta(minutes=10))) == 1


# --- link ---------------------------------------------------------------


def test_link_success_saves_and_replies(rig, caplog):
    caplog.set_level(logging.DEBUG)

    ts = rig.mention("link")

    assert rig.calls("add_reaction")[0][3] == "thumbsup"  # while the code is out
    assert rig.reactions_on(ts) == ["white_check_mark"]
    assert [e[3] for e in rig.ephemerals()] == [
        "Enter code `ABCD-1234` at https://github.com/login/device",
        f"Linked <@{USER}> to <https://github.com/maint|@maint>.",
    ]
    assert {e[1:3] + e[4:] for e in rig.ephemerals()} == {(CH, USER, ts)}
    assert rig.sleeps == [5, 5]
    assert rig.tokens.saved == [(USER, "maint", _token_set())]
    assert rig.replies_in(ts) == []
    everything = repr(rig.slack.calls) + caplog.text
    for secret in (DEVICE_SECRET, NEW_TOKEN, "refresh-secret-value"):
        assert secret not in everything
    assert "ABCD-1234" not in repr(rig.calls("reply")) + caplog.text


def test_link_refuses_without_triage_access(rig):
    rig.gh.triagers.clear()

    ts = rig.mention("link")

    assert rig.tokens.saved == []
    assert rig.reactions_on(ts) == ["thumbsdown"]
    assert rig.replies_in(ts) == []
    assert rig.ephemerals()[-1] == (
        "ephemeral",
        CH,
        USER,
        "You need triage access on a configured repository to link.",
        ts,
    )


@pytest.mark.parametrize(
    ("slow", "expected_sleeps"),
    [(SlowDown(10), [5, 10, 10]), (SlowDown(None), [5, 10, 10])],
    ids=["given", "default"],
)
def test_link_slow_down_lengthens_interval(rig, slow, expected_sleeps):
    rig.gh.device = DeviceCode(DEVICE_SECRET, "ABCD-1234", "https://x", 5, 60)
    rig.gh.polls = [slow, None, _token_set()]

    ts = rig.mention("link")

    assert rig.sleeps == expected_sleeps
    assert rig.tokens.saved == [(USER, "maint", _token_set())]
    assert rig.replies_in(ts) == []
    assert rig.ephemerals()[-1][3].startswith(f"Linked <@{USER}> to ")


def test_link_slow_down_never_shortens_interval(rig):
    rig.gh.device = DeviceCode(DEVICE_SECRET, "ABCD-1234", "https://x", 5, 60)
    rig.gh.polls = [SlowDown(2), _token_set()]

    rig.mention("link")

    assert rig.sleeps == [5, 5]


def test_link_slow_down_still_expires(rig):
    rig.gh.polls = [SlowDown(None)] * 10

    rig.mention("link")

    assert sum(rig.sleeps) >= 15
    assert rig.ephemerals()[-1][3] == (
        "The code expired. `@TriageBot link` to try again."
    )


@pytest.mark.parametrize(
    "polls",
    [[None, None, None, None], [None, AuthExpired()]],
    ids=["timeout", "denied"],
)
def test_link_expired_code_tells_user(rig, polls):
    rig.gh.polls = polls

    ts = rig.mention("link")

    assert rig.tokens.saved == []
    assert rig.reactions_on(ts) == ["thumbsdown"]
    assert rig.ephemerals()[-1] == (
        "ephemeral",
        CH,
        USER,
        "The code expired. `@TriageBot link` to try again.",
        ts,
    )
    assert sum(rig.sleeps) <= 15


def test_link_rejected_new_token_says_linking_failed(rig):
    rig.gh.fail["whoami"] = AuthExpired()

    ts = rig.mention("link")

    assert rig.tokens.saved == []
    assert rig.reactions_on(ts) == ["thumbsdown"]
    assert rig.ephemerals()[-1][3] == (
        "Linking failed. `@TriageBot link` to try again."
    )


def test_link_github_error_tells_user(rig):
    rig.gh.fail["start_device_flow"] = GitHubError(503)

    ts = rig.mention("link")

    assert rig.reactions_on(ts) == ["thumbsdown"]
    assert rig.ephemerals() == [
        (
            "ephemeral",
            CH,
            USER,
            "GitHub isn't answering right now. Try again in a few minutes.",
            ts,
        )
    ]


def test_second_link_while_polling_is_refused(rig):
    rig.run_spawned = False
    rig.mention("link")
    ts = rig.mention("link")

    assert rig.ephemerals()[-1] == (
        "ephemeral",
        CH,
        USER,
        "A link is already in progress.",
        ts,
    )
    assert len(rig.spawned) == 1
    rig.spawned[0]()
    rig.mention("link")
    assert len(rig.spawned) == 2


# --- validate -----------------------------------------------------------


@pytest.mark.parametrize("word", ["validated", "validate"])
def test_validate_labels_the_issue_as_the_maintainer(rig, caplog, word):
    caplog.set_level(logging.INFO, logger="triagebot.audit")
    card = rig.card()

    ts = rig.mention(word, thread_ts=card.ts)

    # Add first, so a failure in between never leaves no state label.
    assert rig.gh.label_calls() == [
        (
            "add_labels",
            "tok-maint",
            "openshell",
            42,
            ["state:validated", "ready-for:human"],
        ),
        ("remove_label", "tok-maint", "openshell", 42, TRIAGE_NEEDED),
    ]
    assert rig.reactions_on(ts) == ["thumbsup"]
    assert rig.replies_in(card.ts) == [f"Validated by <@{USER}> (@maint)"]
    assert _actions(caplog) == ["request_validate", "labels_changed"]


def test_validate_outside_a_card_thread_is_refused(rig):
    ts = rig.mention("validated")

    assert rig.reactions_on(ts) == ["thumbsdown"]
    assert rig.replies_in(ts) == ["Reply `@TriageBot validated` in the issue's thread."]
    assert rig.gh.calls == []


def test_validate_refuses_unlinked(rig):
    card = rig.card()
    rig.tokens.tokens.clear()

    rig.mention("validated", thread_ts=card.ts)

    assert rig.gh.label_calls() == []
    assert rig.replies_in(card.ts) == ["Please `@TriageBot link` first."]


def test_triage_of_a_validated_card_asks_for_confirmation(rig):
    card = rig.card()
    item = rig.store.get_item(card.key)
    item.data["labels"] = ["state:validated", "ready-for:human"]
    rig.store.put_item(item)

    rig.mention("triage 42")

    assert rig.gh.label_calls() == []
    assert rig.replies_in(card.ts)[-1] == (
        "Already decided. Reply `@TriageBot triage` here to re-triage."
    )


# --- the card after a decision ------------------------------------------


def test_accept_updates_the_card_at_once(rig):
    card = rig.card()

    rig.mention("accepted", thread_ts=card.ts)

    item = rig.store.get_item(card.key)
    assert item.data["labels"] == ["state:accepted"]
    assert item.data["actor"] == "maint"
    assert (item.phase, item.minimized) == ("done", True)


def test_validate_updates_the_card_at_once(rig):
    card = rig.card()

    rig.mention("validated", thread_ts=card.ts)

    item = rig.store.get_item(card.key)
    assert item.data["labels"] == ["state:validated", "ready-for:human"]
    assert item.data["actor"] == "maint"
    assert (item.phase, item.minimized) == ("done", True)


@pytest.mark.parametrize("command", ["accepted", "validated"])
def test_a_failed_label_change_leaves_the_card_alone(rig, command):
    card = rig.card()
    before = rig.store.get_item(card.key)
    rig.gh.fail["add_labels"] = GitHubError(500)

    rig.mention(command, thread_ts=card.ts)

    after = rig.store.get_item(card.key)
    assert after.data["labels"] == before.data["labels"]
    assert (after.phase, after.minimized) == (before.phase, before.minimized)


# --- triage and threads -------------------------------------------------


def test_triage_naming_an_issue_in_a_card_thread_is_refused(rig):
    card = rig.card()

    ts = rig.mention("triage 7", thread_ts=card.ts)

    assert rig.reactions_on(ts) == ["thumbsdown"]
    assert rig.replies_in(card.ts) == [
        "In this thread, send `@TriageBot triage` with no issue."
    ]
    assert rig.gh.calls == []


def test_triage_in_an_unrelated_thread_points_to_the_channel(rig):
    ts = rig.mention("triage 1234", thread_ts="1000.999999")

    assert rig.reactions_on(ts) == ["thumbsdown"]
    assert rig.replies_in("1000.999999") == [
        "Send `@TriageBot triage <issue>` in the channel, not in a thread."
    ]
    assert rig.gh.calls == []


# --- unlink -------------------------------------------------------------


def test_unlink_forgets_the_link_privately(rig, caplog):
    caplog.set_level(logging.INFO, logger="triagebot.audit")
    card = rig.card()

    ts = rig.mention("unlink")

    assert USER not in rig.tokens.tokens
    assert rig.reactions_on(ts) == ["white_check_mark"]
    assert rig.replies_in(ts) == []
    assert rig.ephemerals() == [
        (
            "ephemeral",
            CH,
            USER,
            "Unlinked your GitHub account. `@TriageBot link` to connect it again.",
            ts,
        )
    ]
    assert _actions(caplog) == ["request_unlink", "unlinked"]

    rig.mention("accepted", thread_ts=card.ts)
    assert rig.replies_in(card.ts) == ["Please `@TriageBot link` first."]


def test_unlink_without_a_link_says_so(rig, caplog):
    caplog.set_level(logging.INFO, logger="triagebot.audit")
    rig.tokens.tokens.clear()

    ts = rig.mention("unlink")

    assert rig.ephemerals() == [
        ("ephemeral", CH, USER, "No GitHub account is linked.", ts)
    ]
    assert rig.reactions_on(ts) == ["white_check_mark"]
    assert _actions(caplog) == ["request_unlink"]


# --- help, unknown, channel ---------------------------------------------


def test_help_replies_with_commands(rig, caplog):
    caplog.set_level(logging.INFO, logger="triagebot.audit")
    ts = rig.mention("help")

    assert rig.replies_in(ts) == []
    assert rig.ephemerals() == [("ephemeral", CH, USER, HELP, ts)]
    assert _actions(caplog) == ["request_help"]


def test_unknown_command_gets_thumbs_down(rig, caplog):
    caplog.set_level(logging.INFO, logger="triagebot.audit")
    ts = rig.mention("dance")

    assert rig.reactions_on(ts) == ["thumbsdown"]
    assert rig.replies_in(ts) == ["I don't know that command. Try `@TriageBot help`."]
    assert _actions(caplog) == ["request_unknown"]


def test_parse_error_gets_thumbs_down_and_reason(rig):
    ts = rig.mention("accepted")

    assert rig.reactions_on(ts) == ["thumbsdown"]
    assert rig.replies_in(ts) == ["Reply `@TriageBot accepted` in the issue's thread."]
    assert rig.gh.calls == []


def test_mention_in_unconfigured_channel_ignored(rig, caplog):
    caplog.set_level(logging.INFO, logger="triagebot.audit")
    rig.mention("triage 1234", channel="C0000000009")

    assert rig.slack.calls == []
    assert rig.gh.calls == []
    assert _audits(caplog) == []


@pytest.mark.parametrize("text", ["accepted", "triage"])
def test_card_for_a_repo_removed_from_the_config_changes_no_labels(rig, text):
    card = rig.card()
    narrowed = dataclasses.replace(rig.cfg, repos=("triagebot",))
    requests = Requests(
        narrowed,
        rig.store,
        rig.slack,
        Presenter(narrowed, rig.store, rig.slack),
        rig.gh,
        rig.tokens,
        lambda: rig.clock,
    )
    ts = "2000.000001"
    requests.on_mention(
        {
            "user": USER,
            "text": f"{BOT_MENTION} {text}",
            "channel": CH,
            "ts": ts,
            "thread_ts": card.ts,
        }
    )

    assert rig.gh.calls == []
    assert rig.reactions_on(ts) == ["thumbsdown"]


def test_timeout_for_a_repo_that_left_the_config_is_cleared_silently(rig):
    rig.mention("triage 1234")
    rig.slack.calls.clear()
    narrowed = dataclasses.replace(rig.cfg, repos=("triagebot",))
    requests = Requests(
        narrowed,
        rig.store,
        rig.slack,
        rig.presenter,
        rig.gh,
        rig.tokens,
        lambda: rig.clock,
    )
    rig.clock = START + timedelta(minutes=11)

    requests.check_timeouts()

    assert rig.slack.calls == []
    assert rig.store.due_pending(rig.clock) == []


def test_handoff_cleanup_still_owed_does_not_block_the_next_triage_request(rig):
    card = rig.card()
    # A person takes control; removing the bot's reaction is rate-limited.
    rig.slack.fail_next("remove_reaction", RateLimited(5))
    with pytest.raises(RetryLater):
        rig.presenter.take_control(card, OTHER_USER)
    assert rig.store.get_item(card.key).data["owed"]["unreact"] == [WAITING]
    rig.slack.calls.clear()

    # The cleanup would be rate-limited again, but the request never tries it.
    rig.slack.fail_next("remove_reaction", RateLimited(5))
    ts = rig.mention("triage", thread_ts=card.ts)

    assert rig.calls("remove_reaction") == []
    assert [c[0] for c in rig.gh.label_calls()] == ["remove_label", "add_labels"]
    assert rig.reactions_on(ts) == ["thumbsup"]
    assert len(rig.calls("reply")) == 1
    stored = rig.store.get_item(card.key)
    assert stored.controller == "bot"
    # The bot wants that reaction again, so the ticker drops the removal and
    # the stale handoff note without touching Slack.
    rig.slack._failures.clear()
    rig.slack.calls.clear()
    rig.presenter.settle_owed()
    assert rig.slack.calls == []
    assert "owed" not in rig.store.get_item(card.key).data
