# SPDX-License-Identifier: Apache-2.0
import pytest

from tests.fakes import make_cfg
from triagebot.commands import Command, IssueRef, parse
from triagebot.config import Config
from triagebot.store import Item

CH = "C0000000000"


def _cfg() -> Config:
    return make_cfg(channel_id=CH, org="ai-openshell", repos=("openshell", "triagebot"))


def _card(repo: str = "openshell", number: int = 42) -> Item:
    return Item(
        key=f"issue:{repo}#{number}",
        kind="issue",
        channel=CH,
        ts="1000.000001",
        owned=True,
        phase="waiting",
        controller="bot",
        minimized=False,
        data={"repo": repo, "number": number},
    )


def _run() -> Item:
    return Item(
        key="run:123",
        kind="run",
        channel=CH,
        ts="1000.000002",
        owned=True,
        phase="failed",
        controller="bot",
        minimized=False,
        data={"bar": "failed"},
    )


CARD = _card()
OPENSHELL_1234 = IssueRef("openshell", 1234)


@pytest.mark.parametrize(
    ("text", "thread", "expected"),
    [
        ("<@U0000000000> triage 1234", None, Command("triage", OPENSHELL_1234)),
        ("  TRIAGE #1234 ", None, Command("triage", OPENSHELL_1234)),
        ("triage openshell#5", None, Command("triage", IssueRef("openshell", 5))),
        ("triage triagebot#5", None, Command("triage", IssueRef("triagebot", 5))),
        (
            "triage https://github.com/ai-openshell/openshell/issues/9/",
            None,
            Command("triage", IssueRef("openshell", 9)),
        ),
        (
            "triage <https://github.com/ai-openshell/openshell/issues/9>",
            None,
            Command("triage", IssueRef("openshell", 9)),
        ),
        (
            "triage https://github.com/ai-openshell/openshell/pull/9",
            None,
            Command("triage", error="PRs aren't supported"),
        ),
        ("accept", CARD, Command("accept", IssueRef("openshell", 42))),
        (
            "<@U0000000000>   Accepted",
            CARD,
            Command("accept", IssueRef("openshell", 42)),
        ),
        (
            "accepted",
            None,
            Command(
                "accept", error="Reply `@TriageBot accepted` in the issue's thread."
            ),
        ),
        ("validated", CARD, Command("validate", IssueRef("openshell", 42))),
        ("Validate", CARD, Command("validate", IssueRef("openshell", 42))),
        (
            "validated",
            None,
            Command(
                "validate", error="Reply `@TriageBot validated` in the issue's thread."
            ),
        ),
        ("triage", CARD, Command("triage", IssueRef("openshell", 42))),
        (
            "triage 7",
            CARD,
            Command(
                "triage",
                error="In this thread, send `@TriageBot triage` with no issue.",
            ),
        ),
        (
            "triage",
            None,
            Command("triage", error="Say which issue: `@TriageBot triage 1234`"),
        ),
        ("triage 1234 please", None, Command("triage", OPENSHELL_1234)),
        ("link", None, Command("link")),
        ("unlink", None, Command("unlink")),
        ("<@U0000000000> HELP", None, Command("help")),
        ("<@U0000000000>", None, Command("help")),
        ("", None, Command("help")),
        ("dance", None, Command("unknown")),
    ],
)
def test_parse_variants(text, thread, expected):
    assert parse(text, _cfg(), thread) == expected


@pytest.mark.parametrize(
    "text",
    [
        "triage nope#1",
        "triage https://github.com/ai-openshell/nope/issues/1",
    ],
)
def test_parse_unconfigured_repo_names_it(text):
    cmd = parse(text, _cfg(), None)
    assert cmd.kind == "triage"
    assert cmd.ref is None
    assert "nope" in cmd.error


@pytest.mark.parametrize(
    "text",
    [
        "triage 0",
        "triage #-3",
        "triage openshell#0",
        "triage abc",
        "triage 12x",
        "triage https://github.com/other-org/openshell/issues/1",
        "triage https://github.com/ai-openshell/openshell/issues/0",
        "triage https://example.com/ai-openshell/openshell/issues/1",
    ],
)
def test_parse_invalid_refs_are_errors(text):
    cmd = parse(text, _cfg(), None)
    assert cmd.kind == "triage"
    assert cmd.ref is None
    assert cmd.error


def test_parse_wrong_org_names_it():
    cmd = parse("triage https://github.com/other-org/openshell/issues/1", _cfg(), None)
    assert "other-org" in cmd.error


@pytest.mark.parametrize(
    "arg",
    [
        "https://github.com/<!channel>/openshell/issues/1",
        "https://github.com/ai-openshell/<!channel>/issues/1",
        "https://github.com/<@U0000000000>/openshell/issues/1",
        "https://github.com/ai-openshell/<@U0000000000>/issues/1",
        "<!channel>#1",
        "<@U0000000000>#1",
        "<!channel>",
    ],
)
def test_parse_error_never_echoes_slack_markup(arg):
    cmd = parse(f"triage {arg}", _cfg(), None)
    assert cmd.ref is None
    assert cmd.error
    assert "<" not in cmd.error
    assert "channel" not in cmd.error
    assert "U0000000000".casefold() not in cmd.error


def test_parse_run_thread_is_not_a_card():
    run = _run()
    assert parse("accepted", _cfg(), run) == Command(
        "accept", error="Reply `@TriageBot accepted` in the issue's thread."
    )
    assert parse("triage", _cfg(), run) == Command("triage", error=IN_CHANNEL)


IN_CHANNEL = "Send `@TriageBot triage <issue>` in the channel, not in a thread."


@pytest.mark.parametrize("text", ["triage", "triage 1234"])
def test_parse_triage_in_an_unrelated_thread_points_to_the_channel(text):
    assert parse(text, _cfg(), None, in_thread=True) == Command(
        "triage", error=IN_CHANNEL
    )
