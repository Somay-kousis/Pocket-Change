"""Tell somebody that a person is needed.

A question to a person is open for fifteen minutes, and nobody watches a console on the
chance that one comes. With POCKETCHANGE_NOTIFY_URL set, each one is sent there as
{"text": "..."}. Slack, Google Chat and Mattermost take that as it is, and Discord with
/slack at the end of its address.

Only our own words go out, with an amount. What an agent wrote is on the card, under the
agent's name. In a chat "approve this, it is fine" would look as if we had said it.

This is a courtesy and nothing waits for it. A message that does not arrive leaves a
question unanswered, and an unanswered question pays nobody.
"""

from __future__ import annotations

import logging
import os
import queue
import threading
import time
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx

from .approvals import BECAUSE
from .audit import AuditEntry, Decision

log = logging.getLogger("pocketchange")

LINES = 10                       # in one message. The rest are counted
WAIT = (2.0, 10.0)               # before the second and the third try
_LOCAL = frozenset({"localhost", "127.0.0.1", "::1"})


def rupees(paise: int) -> str:
    return f"₹{paise // 100:,}" + (f".{paise % 100:02d}" if paise % 100 else "")


def words(entry: AuditEntry) -> str | None:
    """What to say about this entry, or None for the many that need nobody."""
    if entry.tool == "run":
        return None                              # each payment in it has spoken for itself
    amount = rupees(entry.amount_paise)
    if entry.decision is Decision.ESCALATED:
        if entry.tool == "standing":
            return f"A standing order of up to {amount} each period is waiting for an answer."
        why = BECAUSE.get(str(entry.detail.get("held_because")), "it needs a person")
        return f"A payment of {amount} is waiting for an answer: {why}."
    if entry.decision is Decision.UNSETTLED:
        return (f"The payment API did not say what became of {amount}. The budget stays held "
                "and the order is being looked for.")
    if entry.decision is Decision.ALLOWED and entry.tool == "revoke":
        return "A mandate, or a part of one, was stopped."
    if entry.decision is Decision.ALLOWED and entry.tool == "freeze":
        return f"{entry.reason.capitalize()}."           # one of two sentences of ours
    return None


class Notifier:
    """Sends from a thread of its own, so a chat that is slow slows nobody down."""

    def __init__(self, url: str, *, link: str = "", post: Callable[..., Any] = httpx.post,
                 wait: tuple[float, ...] = WAIT, open_now: Callable[[], int] | None = None) -> None:
        # httpx writes the whole address of every request at INFO, and this one is a secret.
        logging.getLogger("httpx").setLevel(logging.WARNING)
        self._open_now = open_now
        self._url, self._link, self._post, self._wait = url, link, post, wait
        self._waiting: queue.Queue[str] = queue.Queue(maxsize=200)
        threading.Thread(target=self._work, daemon=True, name="notify").start()

    def __call__(self, entry: AuditEntry) -> None:
        said = words(entry)
        if said:
            try:
                self._waiting.put_nowait(said)
            except queue.Full:
                pass                             # two hundred unsent ones say enough

    def flush(self) -> None:
        """Until everything so far was sent, or given up."""
        self._waiting.join()

    def _work(self) -> None:
        while True:
            lines = [self._waiting.get()]
            while not self._waiting.empty():
                lines.append(self._waiting.get_nowait())
            try:
                self._send(lines)
            except Exception as exc:  # noqa: BLE001 - this thread has to outlive anything
                log.warning("nobody was told: %s", type(exc).__name__)
            for _ in lines:
                self._waiting.task_done()

    def _send(self, lines: list[str]) -> None:
        text = "\n".join(lines[:LINES])
        if len(lines) > LINES:
            text += f"\nAnd {len(lines) - LINES} more."
        if self._open_now:
            # Counted when it is sent, so no number of other lines can push a question out.
            try:
                text += f"\nWaiting for an answer now: {self._open_now()}."
            except Exception:  # noqa: BLE001 - the store is down, and the rest is still true
                text += "\nHow many wait for an answer could not be read."
        if self._link:
            text += f"\n{self._link}"
        trouble = ""
        for pause in (0.0, *self._wait):
            time.sleep(pause)
            try:
                # No redirects: the address is a secret, and so is who gets this.
                answer = self._post(self._url, json={"text": text}, timeout=5.0,
                                    follow_redirects=False)
                if answer.status_code < 300:
                    return
                trouble = str(answer.status_code)
            except httpx.HTTPError as exc:
                trouble = type(exc).__name__     # its text has the address in it
        log.warning("nobody was told that %d things need a person: %s", len(lines), trouble)


def from_env(open_now: Callable[[], int] | None = None) -> Notifier | None:
    url = os.environ.get("POCKETCHANGE_NOTIFY_URL", "").strip()
    if not url:
        return None
    parts = urlsplit(url)
    if not parts.hostname or not (
            parts.scheme == "https" or parts.scheme == "http" and parts.hostname in _LOCAL):
        raise ValueError("POCKETCHANGE_NOTIFY_URL has to be an https address")
    return Notifier(url, link=os.environ.get("POCKETCHANGE_URL", "").strip(), open_now=open_now)
