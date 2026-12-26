# SPDX-License-Identifier: Apache-2.0
"""Parse what a person typed after mentioning TriageBot."""

import re
from dataclasses import dataclass
from typing import Literal

from triagebot.config import Config, configured_repo
from triagebot.store import Item

_MENTION = re.compile(r"^\s*<@[^>]*>")
_NUMBER = re.compile(r"#?(\d+)")
_REPO_NUMBER = re.compile(r"([a-z0-9._-]+)#(\d+)")
# Org and repo groups admit only name characters: they are echoed in replies.
_URL = re.compile(
    r"https://github\.com/([a-z0-9._-]+)/([a-z0-9._-]+)/(issues|pull)/(\d+)/?"
)

ERR_WHICH_ISSUE = "Say which issue: `@TriageBot triage 1234`"
ERR_TRIAGE_BARE = "In this thread, send `@TriageBot triage` with no issue."
ERR_TRIAGE_CHANNEL = "Send `@TriageBot triage <issue>` in the channel, not in a thread."
ERR_ACCEPT_THREAD = "Reply `@TriageBot accepted` in the issue's thread."
ERR_VALIDATE_THREAD = "Reply `@TriageBot validated` in the issue's thread."
ERR_PR = "PRs aren't supported"
ERR_NUMBER = "Issue numbers are positive whole numbers."

_KINDS = {
    "accept": "accept",
    "accepted": "accept",
    "validate": "validate",
    "validated": "validate",
    "triage": "triage",
    "link": "link",
    "unlink": "unlink",
    "help": "help",
}


@dataclass(frozen=True)
class IssueRef:
    repo: str
    number: int


@dataclass(frozen=True)
class Command:
    kind: Literal["accept", "validate", "triage", "link", "unlink", "help", "unknown"]
    ref: IssueRef | None = None
    error: str | None = None  # set when the text names something invalid


def _card_ref(thread_item: Item | None) -> IssueRef | None:
    if thread_item is None or thread_item.kind != "issue":
        return None
    return IssueRef(thread_item.data["repo"], int(thread_item.data["number"]))


def _number(digits: str) -> int | None:
    n = int(digits)
    return n if n > 0 else None


def _ref(arg: str, cfg: Config) -> IssueRef | str:
    """An IssueRef, or the error text."""
    # Slack wraps links as <url> or <url|label>.
    if arg.startswith("<") and arg.endswith(">"):
        arg = arg[1:-1].split("|", 1)[0]
    if m := _NUMBER.fullmatch(arg):
        n = _number(m[1])
        return IssueRef(cfg.repos[0], n) if n else ERR_NUMBER
    if m := _REPO_NUMBER.fullmatch(arg):
        repo, n = configured_repo(cfg, m[1]), _number(m[2])
        if repo is None:
            return f"`{m[1]}` isn't a configured repository."
        return IssueRef(repo, n) if n else ERR_NUMBER
    if m := _URL.fullmatch(arg):
        org, name, kind, digits = m.groups()
        if org != cfg.org.casefold():
            return f"`{org}` isn't this bot's GitHub organization."
        repo = configured_repo(cfg, name)
        if repo is None:
            return f"`{name}` isn't a configured repository."
        if kind == "pull":
            return ERR_PR
        n = _number(digits)
        return IssueRef(repo, n) if n else ERR_NUMBER
    return "That isn't an issue: use a number, `repo#number` or an issue URL."


def parse(
    text: str, cfg: Config, thread_item: Item | None, *, in_thread: bool = False
) -> Command:
    """`thread_item` is the item whose thread the text was sent in, if any;
    `in_thread` says it was sent in a thread at all."""
    words = _MENTION.sub("", text, count=1).casefold().split()
    if not words:
        return Command("help")
    kind = _KINDS.get(words[0])
    if kind is None:
        return Command("unknown")
    if kind in ("link", "unlink", "help"):
        return Command(kind)
    card = _card_ref(thread_item)
    if kind in ("accept", "validate"):
        if card:
            return Command(kind, card)
        error = ERR_ACCEPT_THREAD if kind == "accept" else ERR_VALIDATE_THREAD
        return Command(kind, error=error)
    if in_thread or thread_item is not None:
        # A card's thread already says which issue; no other thread may ask.
        if card is None:
            return Command("triage", error=ERR_TRIAGE_CHANNEL)
        if len(words) > 1:
            return Command("triage", error=ERR_TRIAGE_BARE)
        return Command("triage", card)
    if len(words) < 2:
        return Command("triage", error=ERR_WHICH_ISSUE)
    ref = _ref(words[1], cfg)
    if isinstance(ref, str):
        return Command("triage", error=ref)
    return Command("triage", ref)
