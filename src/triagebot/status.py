# SPDX-License-Identifier: Apache-2.0
"""Pure rules for an item's color bar, status line and phase."""

from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Literal

IssuePhase = Literal["working", "waiting", "done", "error"]
RunPhase = Literal["working", "rerunning", "first_pass", "done", "failed", "error"]
Bar = Literal["red", "green", "grey", "amber"]

BAR_HEX: Mapping[Bar, str] = MappingProxyType(
    {"red": "#D1242F", "green": "#1F883D", "grey": "#59636E", "amber": "#BF8700"}
)
TERMINAL: frozenset[str] = frozenset({"done", "failed", "first_pass"})

LABEL_ACCEPTED = "state:accepted"
LABEL_TRIAGE_NEEDED = "state:triage-needed"
LABEL_VALIDATED = "state:validated"
LABEL_READY_FOR_HUMAN = "ready-for:human"

_ISSUE_PHASE_LINES: Mapping[str, str] = {
    "working": "triage running",
    "waiting": "waiting for a maintainer's decision",
    "error": "triage failed",
    "done": "done",
}


def issue_bar(state: str, labels: Sequence[str]) -> Bar:
    # Accepted outranks closed: it is the weightier decision, and closing is
    # trivially reversed.
    if LABEL_ACCEPTED in labels:
        return "green"
    if state == "closed":
        return "grey"
    if LABEL_VALIDATED in labels:
        return "amber"
    return "red"


def issue_status_line(
    phase: IssuePhase, state: str, labels: Sequence[str], actor: str | None
) -> str:
    bar = issue_bar(state, labels)
    if bar == "green":
        return f"accepted by @{actor}" if actor else "accepted"
    if bar == "grey":
        return "closed"
    if bar == "amber":
        by = f" by @{actor}" if actor else ""
        return f"validated{by}; decision pending"
    return _ISSUE_PHASE_LINES[phase]


def issue_phase_after_state_change(
    phase: IssuePhase, state: str, labels: Sequence[str]
) -> IssuePhase:
    # Accepted, closed and validated all end the item in Slack.
    return "done" if issue_bar(state, labels) != "red" else phase


def reaction_status(name: str, reactions: Mapping[str, tuple[str, ...]]) -> str | None:
    for status, names in reactions.items():
        if name in names:
            return status
    return None


def run_bar(outcome: Literal["failed", "rerunning", "passed"]) -> Bar:
    return {"failed": "red", "rerunning": "amber", "passed": "green"}[outcome]
