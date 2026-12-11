"""
Small persistent state: which emails Alfred has already handled, plus items
waiting for the next digest.

Plain JSON, written atomically (temp file + rename) so a crash or power cut
can't leave a half-written file. If the file is ever unreadable it is moved
aside as <name>.corrupt and Alfred starts fresh. For the email monitor that
is safe: a fresh start re-baselines the inbox instead of re-announcing
everything.

Privacy note: pending digest entries contain sender, subject and a summary of
real emails. Keep this file out of git (see .gitignore) and out of cloud-synced
folders if you can.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any

log = logging.getLogger("alfred.state")

MAX_SEEN_PER_MAILBOX = 2000
MAX_REPLIED = 2000
SEND_LOG_KEEP_S = 2 * 24 * 3600


class StateStore:
    def __init__(self, path: str | None = None) -> None:
        """path=None keeps everything in memory (tests, dry runs)."""
        self._path = path
        self._d: dict[str, Any] = self._empty()
        if path and os.path.exists(path):
            self._load()

    @staticmethod
    def _empty() -> dict[str, Any]:
        return {"mailboxes": {}, "pending": [], "junk_ignored": 0, "last_digest_date": None,
                "sent_log": [], "replied": {}, "page_log": []}

    def _load(self) -> None:
        assert self._path
        try:
            with open(self._path, encoding="utf-8") as f:
                data = json.load(f)
            if not (
                isinstance(data, dict)
                and isinstance(data.get("mailboxes", {}), dict)
                and isinstance(data.get("pending", []), list)
                and isinstance(data.get("sent_log", []), list)
                and isinstance(data.get("replied", {}), dict)
                and isinstance(data.get("page_log", []), list)
            ):
                raise ValueError("unexpected structure")
        except (OSError, ValueError) as exc:
            log.warning("state file %s unreadable (%s); starting fresh", self._path, exc)
            try:
                os.replace(self._path, self._path + ".corrupt")
            except OSError:
                pass
            return
        for key in self._d:
            if key in data:
                self._d[key] = data[key]

    def save(self) -> None:
        if not self._path:
            return
        tmp = self._path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._d, f, indent=2)
        os.replace(tmp, self._path)

    # -- seen emails ------------------------------------------------------
    def mailbox(self, mailbox_id: str) -> dict[str, Any] | None:
        return self._d["mailboxes"].get(mailbox_id)

    def reset_mailbox(self, mailbox_id: str, uidvalidity: str | None) -> None:
        self._d["mailboxes"][mailbox_id] = {"uidvalidity": uidvalidity, "seen": []}

    def is_seen(self, mailbox_id: str, uid: str) -> bool:
        box = self.mailbox(mailbox_id)
        return bool(box) and uid in box["seen"]

    def mark_seen(self, mailbox_id: str, uid: str) -> None:
        box = self.mailbox(mailbox_id)
        if box is None:
            raise KeyError(f"unknown mailbox {mailbox_id!r}; call reset_mailbox first")
        if uid not in box["seen"]:
            box["seen"].append(uid)
            overflow = len(box["seen"]) - MAX_SEEN_PER_MAILBOX
            if overflow > 0:
                del box["seen"][:overflow]

    # -- digest -----------------------------------------------------------
    def add_pending(self, entry: dict[str, Any]) -> None:
        self._d["pending"].append(entry)

    @property
    def pending(self) -> list[dict[str, Any]]:
        return list(self._d["pending"])

    def add_junk(self) -> None:
        self._d["junk_ignored"] += 1

    @property
    def junk_ignored(self) -> int:
        return self._d["junk_ignored"]

    @property
    def last_digest_date(self) -> str | None:
        return self._d["last_digest_date"]

    def digest_sent(self, date_iso: str) -> None:
        """Call only after the digest was actually delivered."""
        self._d["pending"] = []
        self._d["junk_ignored"] = 0
        self._d["last_digest_date"] = date_iso

    # -- sending: rate limits and "already replied" ------------------------
    def record_send(self, ts: float) -> None:
        log_ = [t for t in self._d["sent_log"] if ts - t < SEND_LOG_KEEP_S]
        log_.append(ts)
        self._d["sent_log"] = log_

    def sends_since(self, ts: float) -> int:
        return sum(1 for t in self._d["sent_log"] if t >= ts)

    def record_reply(self, key: str, ts: float) -> None:
        replied = self._d["replied"]
        replied.pop(key, None)
        replied[key] = ts
        while len(replied) > MAX_REPLIED:
            del replied[next(iter(replied))]

    def replied_at(self, key: str) -> float | None:
        return self._d["replied"].get(key)

    # -- phone alarms ("pages"): rate limits ----------------------------------
    def record_page(self, ts: float) -> None:
        kept = [t for t in self._d["page_log"] if ts - t < SEND_LOG_KEEP_S]
        kept.append(ts)
        self._d["page_log"] = kept

    def pages_since(self, ts: float) -> int:
        return sum(1 for t in self._d["page_log"] if t >= ts)

    def last_page(self) -> float | None:
        return max(self._d["page_log"], default=None)
