# SPDX-License-Identifier: Apache-2.0
"""Keeps an item's Slack message in step with its stored state."""

from collections.abc import Callable
from typing import Any, cast

from triagebot.audit import audit
from triagebot.config import Config, configured_repo
from triagebot.render import Message, issue_card, run_notice
from triagebot.slack_port import MessageGone, RateLimited, SlackError, SlackPort
from triagebot.status import (
    TERMINAL,
    IssuePhase,
    issue_bar,
    issue_phase_after_state_change,
    issue_status_line,
    run_bar,
)
from triagebot.store import Item, Store

BOT = "bot"
# Item.data flag: the bot holds off reactions until resume_control
# (post(react=False)).
HELD = "reactions_held"
# Item.data key: event IDs whose thread reply was posted, so a redelivered
# event does not reply twice.
_REPLIED = "replied_events"
# Item.data key: Slack calls the stored state still owes the message, made by
# settle(): {"unreact": [emoji], "react": True, "refresh": True, "reply": [text]}.
OWED = "owed"


class RetryLater(Exception):
    """Slack rate-limited a call; redeliver the event after `retry_after` seconds."""

    def __init__(self, retry_after: int):
        super().__init__(f"retry after {retry_after}s")
        self.retry_after = retry_after


def eligible(cfg: Config, item: Item) -> bool:
    """False for an item whose repo or workflow has left the config."""
    if configured_repo(cfg, item.data.get("repo") or "") is None:
        return False
    return item.kind != "run" or item.data.get("workflow") in cfg.workflows


def _call[T](fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    try:
        return fn(*args, **kwargs)
    except RateLimited as exc:
        raise RetryLater(exc.retry_after) from None


class Presenter:
    def __init__(self, cfg: Config, store: Store, slack: SlackPort):
        self._cfg = cfg
        self._store = store
        self._slack = slack

    def _emoji(self, phase: str) -> str:
        return self._cfg.reactions[phase][0]

    def render(self, item: Item) -> Message:
        d = item.data
        if item.kind == "issue":
            state = d.get("state") or "open"
            labels = d.get("labels") or []
            line = issue_status_line(
                cast(IssuePhase, item.phase), state, labels, d.get("actor")
            )
            return issue_card(d, issue_bar(state, labels), line, item.minimized)
        return run_notice(d, run_bar(d["bar"]), d.get("mentions") or [], item.minimized)

    def _reacting(self, item: Item) -> bool:
        """True when the bot sets status reactions on this item."""
        return item.controller == BOT and not item.data.get(HELD)

    def post(self, item: Item, *, react: bool = True) -> None:
        """Post the item's message, store its ts, and add the bot's status reaction.

        With react=False no reaction is added, now or on a repost, until
        resume_control runs.
        """
        if not react:
            item.data[HELD] = True
        item.ts = _call(self._slack.post, item.channel, self.render(item))
        if self._reacting(item):
            # Owed with the new ts, so a rate limit on the reaction is not
            # forgotten once a retry finds the message in place.
            item.data.setdefault(OWED, {})["react"] = True
        self._store.put_item(item)
        if self._reacting(item):
            _call(
                self._slack.add_reaction, item.channel, item.ts, self._emoji(item.phase)
            )
            self._paid(item, "react")
            self._store.put_item(item)

    def _paid(self, item: Item, step: str) -> None:
        owed = item.data.get(OWED, {})
        owed.pop(step, None)
        if not any(owed.values()):
            item.data.pop(OWED, None)

    def _settle_reaction(self, item: Item) -> None:
        """Add the reaction a reposted message still lacks. Requests and
        events wait for nothing else that is owed."""
        if not item.data.get(OWED, {}).get("react"):
            return
        if self._reacting(item):
            self._react(item, add=self._emoji(item.phase), remove=None)
        self._paid(item, "react")
        self._store.put_item(item)

    def settle(self, item: Item) -> None:
        """Make the Slack calls the item is owed. Replay-safe; each call that
        lands is stored as done."""
        owed = item.data.get(OWED)
        if not owed:
            return
        try:
            for name in list(owed.get("unreact", ())):
                # The bot may have taken control back and want it again.
                if not (self._reacting(item) and name == self._emoji(item.phase)):
                    self._react(item, add=None, remove=name)
                owed["unreact"].remove(name)
            if owed.get("react"):
                if self._reacting(item):
                    self._react(item, add=self._emoji(item.phase), remove=None)
                owed.pop("react", None)
            if owed.get("refresh"):
                self._update(item)
                owed.pop("refresh", None)
            for text in list(owed.get("reply", ())):
                self._reply(item, text)
                owed["reply"].remove(text)
        finally:
            if not any(owed.values()):
                item.data.pop(OWED, None)
            self._store.put_item(item)

    def settle_owed(self) -> None:
        """Settle every stored item; the ticker's retry for Slack events,
        which Slack does not redeliver."""
        for item in self._store.items_with_data(OWED):
            if not eligible(self._cfg, item):
                item.data.pop(OWED, None)
                self._store.put_item(item)
                continue
            try:
                self.settle(item)
            except RetryLater:
                return  # still rate-limited; the next tick tries again
            except SlackError:
                # Not a rate limit, so another try would fail the same way.
                item.data.pop(OWED, None)
                self._store.put_item(item)
                audit(
                    "settle_failed",
                    user=None,
                    channel=item.channel,
                    correlation_id=item.key,
                )

    def audit_event(self, action: str, event_id: str) -> None:
        """Audit a queue event's outcome in the bot's channel."""
        audit(action, user=None, channel=self._cfg.channel_id, correlation_id=event_id)

    def reply_once(self, item: Item, event_id: str, text: str) -> None:
        """Reply in the item's thread unless this event already did."""
        replied = item.data.get(_REPLIED) or []
        if event_id in replied:
            return
        self.reply(item, text)
        item.data[_REPLIED] = [*replied, event_id]
        self._store.put_item(item)
        self.audit_event("replied", event_id)

    def reply(self, item: Item, text: str, *, broadcast: bool = False) -> str | None:
        """Reply in the item's thread. Returns None if an unowned thread is gone."""
        self._settle_reaction(item)
        return self._reply(item, text, broadcast=broadcast)

    def _reply(self, item: Item, text: str, *, broadcast: bool = False) -> str | None:
        try:
            ts = _call(
                self._slack.reply, item.channel, item.ts, text, broadcast=broadcast
            )
        except MessageGone:
            if not item.owned:
                self._gone(item)
                return None
            self.post(item)
            ts = _call(
                self._slack.reply, item.channel, item.ts, text, broadcast=broadcast
            )
        return ts

    def _gone(self, item: Item) -> None:
        audit("message_gone", user=None, channel=item.channel, correlation_id=item.key)

    def _react(self, item: Item, *, add: str | None, remove: str | None) -> None:
        try:
            if remove is not None:
                _call(self._slack.remove_reaction, item.channel, item.ts, remove)
            if add is not None:
                _call(self._slack.add_reaction, item.channel, item.ts, add)
        except MessageGone:
            if item.owned:
                self.post(item)
            else:
                self._gone(item)

    def set_phase(self, item: Item, phase: str) -> None:
        self._settle_reaction(item)
        old = item.phase
        item.phase = phase
        if phase != old and self._reacting(item):
            self._react(item, add=self._emoji(phase), remove=self._emoji(old))
        if phase in TERMINAL and item.owned and not item.minimized:
            item.minimized = True
            self.refresh(item)
        self._store.put_item(item)

    def issue_state(
        self, item: Item, state: str, labels: list[str], actor: str | None
    ) -> None:
        """Show an issue's confirmed GitHub state on its card."""
        item.data["labels"] = labels
        item.data["state"] = state
        item.data["actor"] = actor
        phase = issue_phase_after_state_change(
            cast(IssuePhase, item.phase), state, labels
        )
        was_minimized = item.minimized
        self.set_phase(item, phase)
        if item.minimized == was_minimized:
            self.refresh(item)
        self._store.put_item(item)

    def refresh(self, item: Item) -> None:
        self._settle_reaction(item)
        self._update(item)
        self._store.put_item(item)

    def _update(self, item: Item) -> None:
        if not item.owned:
            return
        try:
            _call(self._slack.update, item.channel, item.ts, self.render(item))
        except MessageGone:
            self.post(item)

    def restore(self, item: Item) -> None:
        """Un-minimize the item's message."""
        if not item.minimized:
            return
        item.minimized = False
        self.refresh(item)

    def hand_over(self, item: Item, user: str) -> None:
        """Store that a person took control. No Slack call: settle() removes
        the bot's reaction and says so in the thread."""
        if item.controller == user:
            return
        owed = item.data.setdefault(OWED, {})
        if self._reacting(item):
            owed.setdefault("unreact", []).append(self._emoji(item.phase))
        owed.setdefault("reply", []).append(f"Handing control to <@{user}>")
        item.controller = user
        self._store.put_item(item)

    def end(self, item: Item, phase: str) -> None:
        """Store a person's terminal phase. No Slack call: settle() minimizes
        the message."""
        item.phase = phase
        if item.owned and not item.minimized:
            item.minimized = True
            item.data.setdefault(OWED, {})["refresh"] = True
        self._store.put_item(item)

    def take_control(self, item: Item, user: str) -> None:
        self.hand_over(item, user)
        self.settle(item)

    def resume_control(self, item: Item) -> None:
        """Hand control back to the bot and (re-)add the current phase's reaction."""
        self._settle_reaction(item)
        # The handoff note is stale once the bot has control again.
        item.data.get(OWED, {}).pop("reply", None)
        self._paid(item, "reply")
        item.controller = BOT
        item.data.pop(HELD, None)
        self._react(item, add=self._emoji(item.phase), remove=None)
        self._store.put_item(item)
