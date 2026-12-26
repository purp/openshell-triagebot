# SPDX-License-Identifier: Apache-2.0
"""Carry out @mention requests: authorize the person, change labels as them, answer."""

import contextlib
import logging
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta

from triagebot.audit import audit
from triagebot.commands import ERR_PR, Command, IssueRef, parse
from triagebot.config import Config, configured_repo
from triagebot.github import (
    AuthExpired,
    DeviceCode,
    GitHubClient,
    GitHubError,
    NotFound,
    SlowDown,
)
from triagebot.presenter import Presenter, RetryLater
from triagebot.slack_port import MessageGone, SlackError, SlackPort
from triagebot.status import (
    LABEL_ACCEPTED,
    LABEL_READY_FOR_HUMAN,
    LABEL_TRIAGE_NEEDED,
    LABEL_VALIDATED,
    issue_bar,
)
from triagebot.store import Item, PendingTriage, Store, issue_key
from triagebot.tokens import TokenKeyMismatch, Tokens

_log = logging.getLogger(__name__)

PENDING_TIMEOUT = timedelta(minutes=10)
_TIMEOUT_MINUTES = int(PENDING_TIMEOUT.total_seconds() // 60)
THUMBS_UP = "thumbsup"
THUMBS_DOWN = "thumbsdown"

HELP = (
    "Commands: `@TriageBot triage <issue>` (a number, `repo#number` or an issue "
    "URL), `@TriageBot accepted` or `@TriageBot validated` in a card's thread, "
    "`@TriageBot link` to connect "
    "your GitHub account, `@TriageBot unlink` to disconnect it, `@TriageBot help`."
)
UNKNOWN = "I don't know that command. Try `@TriageBot help`."
NOT_LINKED = "Please `@TriageBot link` first."
EXPIRED = "Your GitHub authorization expired. Please `@TriageBot link` again."
TRY_AGAIN = "GitHub isn't answering right now. Try again in a few minutes."
INVALID_ISSUE = "That doesn't look like a valid issue."
ALREADY_DECIDED = "Already decided. Reply `@TriageBot triage` here to re-triage."
CODE_EXPIRED = "The code expired. `@TriageBot link` to try again."
LINK_IN_PROGRESS = "A link is already in progress."
LINK_NO_ACCESS = "You need triage access on a configured repository to link."
LINK_FAILED = "Linking failed. `@TriageBot link` to try again."
NOT_FOUND = "I can't find that issue."
UNLINKED = "Unlinked your GitHub account. `@TriageBot link` to connect it again."
NOTHING_TO_UNLINK = "No GitHub account is linked."
LABELS_REFUSED = (
    "GitHub refused the label change on `{repo}`. "
    "Check that the TriageBot GitHub App is installed on it."
)
_REFUSED_STATUSES = (403, 404)


def _daemon(fn: Callable[[], None]) -> None:
    threading.Thread(target=fn, name="triagebot-link", daemon=True).start()


def _key(ref: IssueRef) -> str:
    return issue_key(ref.repo, ref.number)


@dataclass
class _Request:
    user: str
    channel: str
    ts: str  # the request message
    reply_ts: str  # the request's thread
    correlation_id: str
    thread_item: Item | None


class _LinkFailed(Exception):
    """GitHub rejected a token it had just issued through the device flow."""


class _Refused(Exception):
    def __init__(self, text: str, action: str | None, status: int | None = None):
        super().__init__(action or "refused")
        self.text = text
        self.action = action
        self.status = status


class Requests:
    def __init__(
        self,
        cfg: Config,
        store: Store,
        slack: SlackPort,
        presenter: Presenter,
        gh: GitHubClient,
        tokens: Tokens,
        now: Callable[[], datetime],
        *,
        sleep: Callable[[float], None] = time.sleep,
        spawn: Callable[[Callable[[], None]], None] = _daemon,
    ):
        self._cfg = cfg
        self._store = store
        self._slack = slack
        self._presenter = presenter
        self._gh = gh
        self._tokens = tokens
        self._now = now
        self._sleep = sleep
        self._spawn = spawn
        self._linking_lock = threading.Lock()
        self._linking: set[str] = set()

    # --- entry points ---------------------------------------------------

    def on_mention(self, event: dict) -> None:
        channel = event.get("channel")
        if channel != self._cfg.channel_id:
            _log.debug("ignored mention outside the configured channel")
            return
        if not event.get("user") or not event.get("ts"):
            _log.debug("ignored mention without a user or ts")
            return
        thread_ts = event.get("thread_ts")
        req = _Request(
            user=event["user"],
            channel=channel,
            ts=event["ts"],
            reply_ts=thread_ts or event["ts"],
            correlation_id=event.get("event_ts") or event["ts"],
            thread_item=None,
        )
        try:
            if thread_ts:
                req.thread_item = self._store.get_item_by_ts(channel, thread_ts)
            cmd = parse(
                event.get("text") or "",
                self._cfg,
                req.thread_item,
                in_thread=thread_ts is not None,
            )
            self._audit(f"request_{cmd.kind}", req)
            self._run(cmd, req)
        except (RetryLater, SlackError):
            # Deliberately not retried: the labels may already have changed,
            # and redelivering the request would flip them a second time.
            self._audit("slack_error", req)
        except Exception as exc:  # runs inside the Bolt handler: never raise
            _log.error("request failed: %s", type(exc).__name__)

    def check_timeouts(self) -> None:
        try:
            due = self._store.due_pending(self._now())
        except Exception as exc:  # runs in the scheduler: never raise
            _log.error("timeout check failed: %s", type(exc).__name__)
            return
        for p in due:
            try:
                self._time_out(p)
            except Exception as exc:
                _log.error("timeout check failed: %s", type(exc).__name__)

    def _time_out(self, p: PendingTriage) -> None:
        ref = p.key.removeprefix("issue:")
        if configured_repo(self._cfg, ref.rpartition("#")[0]) is None:
            self._store.clear_pending(p.key)  # the repo has left the config
            return
        try:
            self._slack.reply(
                p.channel,
                p.thread_ts,
                f"No triage started for {ref} after {_TIMEOUT_MINUTES} minutes.",
            )
        except MessageGone:
            pass  # the thread is gone; nothing left to tell
        except SlackError:
            audit("slack_error", user=None, channel=p.channel, correlation_id=p.key)
            return
        self._store.clear_pending(p.key)

    # --- dispatch -------------------------------------------------------

    def _run(self, cmd: Command, req: _Request) -> None:
        if cmd.kind == "help":
            self._ephemeral(req, HELP)
            return
        if cmd.kind == "unknown" or cmd.error is not None:
            self._refuse(req, cmd.error or UNKNOWN)
            return
        if cmd.kind == "link":
            self._link(req)
            return
        if cmd.kind == "unlink":
            self._unlink(req)
            return
        assert cmd.ref is not None
        try:
            if cmd.kind == "accept":
                self._accept(req, cmd.ref)
            elif cmd.kind == "validate":
                self._validate(req, cmd.ref)
            else:
                self._triage(req, cmd.ref)
        except _Refused as r:
            if r.action is not None:
                self._audit(r.action, req, r.status)
            self._refuse(req, r.text)
        except AuthExpired:
            self._audit("auth_expired", req)
            self._store.delete_link(req.user)
            self._refuse(req, EXPIRED)
        except NotFound:
            self._audit("issue_not_found", req)
            self._refuse(req, NOT_FOUND)
        except TokenKeyMismatch:
            self._audit("github_error", req)
            self._refuse(req, TRY_AGAIN)
        except GitHubError as e:
            self._audit("github_error", req, e.status)
            self._refuse(req, TRY_AGAIN)
        except ValueError:
            self._refuse(req, INVALID_ISSUE)

    def _authorize(self, req: _Request, repo: str) -> tuple[str, str]:
        """Return (token, login), or raise _Refused. Asks GitHub every time."""
        # A card stored under an earlier config can name a repo since removed.
        if configured_repo(self._cfg, repo) != repo:
            raise _Refused(
                f"`{repo}` isn't a configured repository.", "refused_unknown_repo"
            )
        token = self._tokens.access_token(req.user)
        if token is None:
            raise _Refused(NOT_LINKED, "refused_not_linked")
        login = self._gh.whoami(token)
        if login not in self._gh.maintainers(repo):
            raise _Refused(
                f"Only maintainers listed in {repo}'s MAINTAINERS.md can do this.",
                "refused_not_maintainer",
            )
        if not self._gh.can_triage(token, repo):
            raise _Refused(
                f"Your GitHub account can't change labels on {repo}.",
                "refused_no_permission",
            )
        return token, login

    # --- accept ---------------------------------------------------------

    def _accept(self, req: _Request, ref: IssueRef) -> None:
        token, login = self._authorize(req, ref.repo)
        self._react(req, THUMBS_UP)
        # Add first, so a failure in between never leaves neither label.
        self._add_labels(token, ref, [LABEL_ACCEPTED])
        for label in (LABEL_TRIAGE_NEEDED, LABEL_VALIDATED, LABEL_READY_FOR_HUMAN):
            self._remove_label(token, ref, label)
        self._audit_labels(req, ref)
        self._reply(req, f"Accepted by <@{req.user}> (@{login})")
        self._decided(
            ref,
            login,
            add=[LABEL_ACCEPTED],
            remove=[LABEL_TRIAGE_NEEDED, LABEL_VALIDATED, LABEL_READY_FOR_HUMAN],
        )

    # --- validate -------------------------------------------------------

    def _validate(self, req: _Request, ref: IssueRef) -> None:
        """Record that the issue is sound and its acceptance is still open."""
        token, login = self._authorize(req, ref.repo)
        self._react(req, THUMBS_UP)
        # Add first, so a failure in between never leaves no state label.
        self._add_labels(token, ref, [LABEL_VALIDATED, LABEL_READY_FOR_HUMAN])
        self._remove_label(token, ref, LABEL_TRIAGE_NEEDED)
        self._audit_labels(req, ref)
        self._reply(req, f"Validated by <@{req.user}> (@{login})")
        self._decided(
            ref,
            login,
            add=[LABEL_VALIDATED, LABEL_READY_FOR_HUMAN],
            remove=[LABEL_TRIAGE_NEEDED],
        )

    def _decided(
        self, ref: IssueRef, login: str, *, add: list[str], remove: list[str]
    ) -> None:
        """Show on the card the label changes GitHub has just confirmed."""
        key = _key(ref)
        self._resume(key)
        item = self._store.get_item(key)
        if item is None:
            return
        labels = [x for x in item.data.get("labels") or [] if x not in remove]
        labels += [x for x in add if x not in labels]
        self._presenter.issue_state(
            item, item.data.get("state") or "open", labels, login
        )

    # --- triage ---------------------------------------------------------

    def _triage(self, req: _Request, ref: IssueRef) -> None:
        token, _ = self._authorize(req, ref.repo)
        key = _key(ref)
        card = self._store.get_item(key)
        if card is None:
            if self._gh.is_pull_request(token, ref.repo, ref.number):
                raise _Refused(ERR_PR, "refused_pull_request")
            self._react(req, THUMBS_UP)
            self._flip(token, ref, req)
            self._reply(req, f"Triage requested for {ref.repo}#{ref.number}.")
            return
        self._react(req, THUMBS_UP)
        self._presenter.reply(
            card, f"Triage requested by <@{req.user}>.", broadcast=True
        )
        self._presenter.restore(card)
        in_thread = req.thread_item is not None and req.thread_item.key == key
        # Decided means accepted or closed on GitHub, whatever the reactions say.
        decided = (
            issue_bar(card.data.get("state") or "open", card.data.get("labels") or [])
            != "red"
        )
        if decided and not in_thread:
            # Any request about an item hands control back to the bot.
            self._resume(key)
            self._presenter.reply(card, ALREADY_DECIDED)
            return
        self._flip(token, ref, req)
        self._resume(key)

    def _flip(self, token: str, ref: IssueRef, req: _Request) -> None:
        self._remove_label(token, ref, LABEL_TRIAGE_NEEDED)
        self._add_labels(token, ref, [LABEL_TRIAGE_NEEDED])
        self._audit_labels(req, ref)
        self._store.add_pending(
            PendingTriage(
                key=_key(ref),
                channel=req.channel,
                thread_ts=req.reply_ts,
                due=self._now() + PENDING_TIMEOUT,
            )
        )

    def _add_labels(self, token: str, ref: IssueRef, labels: list[str]) -> None:
        with self._label_change(ref):
            self._gh.add_labels(token, ref.repo, ref.number, labels)

    def _remove_label(self, token: str, ref: IssueRef, label: str) -> None:
        with self._label_change(ref):
            self._gh.remove_label(token, ref.repo, ref.number, label)

    @contextlib.contextmanager
    def _label_change(self, ref: IssueRef) -> Iterator[None]:
        # GitHub answers 403 or 404 to a write the token may not make, most
        # often because the GitHub App is not installed on the repository.
        try:
            yield
        except GitHubError as e:
            if e.status not in _REFUSED_STATUSES:
                raise
            raise _Refused(
                LABELS_REFUSED.format(repo=ref.repo), "labels_refused", e.status
            ) from None

    def _resume(self, key: str) -> None:
        # Re-read: an event may have changed the item while GitHub was called.
        item = self._store.get_item(key)
        if item is not None:
            self._presenter.resume_control(item)

    # --- link -----------------------------------------------------------

    def _link(self, req: _Request) -> None:
        with self._linking_lock:
            busy = req.user in self._linking
            if not busy:
                self._linking.add(req.user)
        if busy:
            self._ephemeral(req, LINK_IN_PROGRESS)
            return
        spawned = False
        try:
            self._react(req, THUMBS_UP)
            try:
                code = self._gh.start_device_flow()
            except GitHubError:
                self._audit("github_error", req)
                self._refuse_privately(req, TRY_AGAIN)
                return
            self._ephemeral(
                req, f"Enter code `{code.user_code}` at {code.verification_uri}"
            )
            self._spawn(lambda: self._poll(req, code))
            spawned = True
        finally:
            if not spawned:
                self._done_linking(req.user)

    def _unlink(self, req: _Request) -> None:
        if self._tokens.forget(req.user):
            self._audit("unlinked", req)
            self._ephemeral(req, UNLINKED)
        else:
            self._ephemeral(req, NOTHING_TO_UNLINK)
        self._check(req)

    def _poll(self, req: _Request, code: DeviceCode) -> None:
        try:
            self._finish_link(req, code)
        except AuthExpired:
            self._audit("link_expired", req)
            self._quiet(lambda: self._refuse_privately(req, CODE_EXPIRED))
        except _LinkFailed:
            self._audit("link_failed", req)
            self._quiet(lambda: self._refuse_privately(req, LINK_FAILED))
        except (GitHubError, TokenKeyMismatch):
            self._audit("github_error", req)
            self._quiet(lambda: self._refuse_privately(req, TRY_AGAIN))
        except (RetryLater, SlackError):
            self._audit("slack_error", req)
        except Exception as exc:  # a daemon thread: log, never raise
            _log.error("link failed: %s", type(exc).__name__)
        finally:
            self._done_linking(req.user)

    def _finish_link(self, req: _Request, code: DeviceCode) -> None:
        token_set = None
        interval = code.interval
        waited = 0
        while token_set is None and waited < code.expires_in:
            self._sleep(interval)
            waited += interval
            try:
                token_set = self._gh.poll_device_flow(code.device_code)
            except SlowDown as exc:
                asked = exc.interval if exc.interval is not None else interval + 5
                interval = max(interval, asked)
        if token_set is None:
            raise AuthExpired()
        try:
            login = self._gh.whoami(token_set.access_token)
        except AuthExpired:
            raise _LinkFailed() from None
        if not any(
            self._can_triage(token_set.access_token, r) for r in self._cfg.repos
        ):
            self._audit("link_refused", req)
            self._refuse_privately(req, LINK_NO_ACCESS)
            return
        self._tokens.save(req.user, login, token_set)
        self._audit("linked", req)
        self._ephemeral(
            req, f"Linked <@{req.user}> to <https://github.com/{login}|@{login}>."
        )
        self._check(req)

    def _can_triage(self, token: str, repo: str) -> bool:
        try:
            return self._gh.can_triage(token, repo)
        except GitHubError as e:
            if e.status == 404:  # the repo is invisible to this person
                return False
            raise

    def _done_linking(self, user: str) -> None:
        with self._linking_lock:
            self._linking.discard(user)

    def _quiet(self, fn: Callable[[], None]) -> None:
        try:
            fn()
        except SlackError:
            _log.error("could not tell the user about a link failure")

    # --- Slack helpers --------------------------------------------------

    def _audit(self, action: str, req: _Request, status: int | None = None) -> None:
        audit(
            action,
            user=req.user,
            channel=req.channel,
            correlation_id=req.correlation_id,
            status=status,
        )

    def _reply(self, req: _Request, text: str) -> None:
        self._slack.reply(req.channel, req.reply_ts, text)

    def _ephemeral(self, req: _Request, text: str) -> None:
        self._slack.ephemeral(req.channel, req.user, text, thread_ts=req.reply_ts)

    def _react(self, req: _Request, name: str) -> None:
        self._slack.add_reaction(req.channel, req.ts, name)

    def _check(self, req: _Request) -> None:
        """Mark a request that has nothing left to happen."""
        self._react(req, self._cfg.reactions["done"][0])
        self._slack.remove_reaction(req.channel, req.ts, THUMBS_UP)

    def _thumbs_down(self, req: _Request) -> None:
        # One verdict per request: the thumbs-up from starting on it goes.
        self._react(req, THUMBS_DOWN)
        self._slack.remove_reaction(req.channel, req.ts, THUMBS_UP)

    def _refuse(self, req: _Request, text: str) -> None:
        self._thumbs_down(req)
        self._reply(req, text)

    def _refuse_privately(self, req: _Request, text: str) -> None:
        self._thumbs_down(req)
        self._ephemeral(req, text)

    def _audit_labels(self, req: _Request, ref: IssueRef) -> None:
        audit(
            "labels_changed",
            user=req.user,
            channel=req.channel,
            correlation_id=f"{ref.repo}#{ref.number}",
        )
