# SPDX-License-Identifier: Apache-2.0
"""Turns `issue.*` queue events into Slack actions."""

from triagebot.config import Config, configured_repo
from triagebot.events import Envelope
from triagebot.presenter import BOT, Presenter
from triagebot.render import markdown_reply
from triagebot.store import Item, Store, issue_key

_TITLES = {
    "issue_contributor_context": "Contributor context",
    "issue_triage_report": "Triage report",
    "issue_triage_failed": "Triage failed",
}


class IssueEvents:
    def __init__(self, cfg: Config, store: Store, presenter: Presenter):
        self._cfg = cfg
        self._store = store
        self._presenter = presenter

    def _audit(self, action: str, env: Envelope) -> None:
        self._presenter.audit_event(action, env.id)

    def handle(self, env: Envelope) -> None:
        kind = env.WhichOneof("payload")
        ref: Envelope.IssueRef = getattr(env, kind).issue
        # Act only on configured repos, keyed by the config's spelling, so a
        # differently cased event never makes a second card.
        repo = configured_repo(self._cfg, ref.repo)
        if repo is None:
            self._audit("ignored_unknown_repo", env)
            return
        key = issue_key(repo, ref.number)
        if kind == "issue_triage_requested":
            self._triage_requested(env, repo, key)
        elif kind in _TITLES:
            self._triage_text(env, kind, key)
        else:
            self._state_changed(env, key)

    def _triage_requested(self, env: Envelope, repo: str, key: str) -> None:
        p = env.issue_triage_requested
        data = {
            "repo": repo,
            "number": p.issue.number,
            "title": p.title,
            "author": p.author,
            "labels": list(p.labels),
            "body_excerpt": p.body_excerpt,
            "url": p.url,
            "state": "open",
            "actor": None,
            "triage_id": p.triage_id,
        }
        item = self._store.get_item(key)
        if item is not None:
            # The request carries labels only; open or closed stays as stored.
            data["state"] = item.data.get("state") or "open"
            data["actor"] = item.data.get("actor")
        if item is None:
            item = Item(
                key=key,
                kind="issue",
                channel=self._cfg.channel_id,
                ts="",
                owned=True,
                phase="working",
                controller=BOT,
                minimized=False,
                data=data,
            )
            self._presenter.post(item)
            self._store.clear_pending(key)
            self._audit("posted_card", env)
            return

        if item.data.get("triage_id") == p.triage_id:
            # Redelivery after a partial failure: finish the first post's
            # reaction if nothing has moved on, and never post again.
            if item.phase == "working" and item.controller == BOT:
                self._presenter.resume_control(item)
            self._store.clear_pending(key)
            return

        # Keep the old triage_id stored until the reset is complete, so a
        # redelivery after a partial failure runs the whole reset again.
        data["triage_id"] = item.data.get("triage_id")
        item.data = data
        item.minimized = False
        self._presenter.set_phase(item, "working")
        self._presenter.resume_control(item)
        self._presenter.refresh(item)
        item.data["triage_id"] = p.triage_id
        self._store.put_item(item)
        self._store.clear_pending(key)
        self._audit("reset_card", env)

    def _triage_text(self, env: Envelope, kind: str, key: str) -> None:
        p: Envelope.TriageText = getattr(env, kind)
        item = self._store.get_item(key)
        if item is None:
            self._audit("ignored_unknown_item", env)
            return
        if item.data.get("triage_id") != p.triage_id:
            self._audit("ignored_stale_triage", env)
            return

        self._presenter.reply_once(
            item, env.id, markdown_reply(_TITLES[kind], p.markdown)
        )

        if kind == "issue_contributor_context":
            return
        if kind == "issue_triage_failed":
            self._presenter.set_phase(item, "error")
        elif item.phase == "working":
            self._presenter.set_phase(item, "waiting")
        # The card states the phase. Not conditional on the change above, so
        # a redelivery after a rate limit still updates it.
        self._presenter.refresh(item)

    def _state_changed(self, env: Envelope, key: str) -> None:
        p = env.issue_state_changed
        item = self._store.get_item(key)
        if item is None:
            self._audit("ignored_unknown_item", env)
            return

        self._presenter.issue_state(
            item, p.state or "open", list(p.labels), p.actor or None
        )
        self._audit("updated_card", env)
