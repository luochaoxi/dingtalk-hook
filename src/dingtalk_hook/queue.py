"""Durable inbox/outbox file queue.

Design (from chatbot-muse-bridge, hardened):
- One JSON file per message, atomic rename for state transitions.
- inbox/:  pending -> processing -> done | failed
- outbox/: pending -> sending -> sent | failed (retry with backoff)
- Dedup by platform msg_id (seen index persisted).
- Late resend: outbox items stuck in `sending` past lease, or `failed`
  with retryable error, are re-queued; a segment that arrives after the
  main reply was sent is still delivered (never dropped silently).
- Multi-segment replies keep `seq` order per conversation+turn.
"""
from __future__ import annotations

import fcntl
import json
import os
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional

STATES = ("pending", "processing", "sending", "done", "sent", "failed",
          "awaiting_approval")  # non-owner held until owner approves


@dataclass
class Attachment:
    kind: str  # image | file | voice | video
    name: str = ""
    path: str = ""          # local path after download / before upload
    download_code: str = "" # DingTalk downloadCode (inbound)
    media_id: str = ""      # DingTalk media_id (outbound, after upload)
    size: int = 0
    mime: str = ""


@dataclass
class Message:
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    platform_msg_id: str = ""
    conversation_id: str = ""
    conversation_type: str = "private"  # private | group
    sender_id: str = ""
    sender_name: str = ""
    text: str = ""
    attachments: list[dict[str, Any]] = field(default_factory=list)
    at_user_ids: list[str] = field(default_factory=list)
    quoted: Optional[dict[str, Any]] = None  # {msg_id, text, sender_name, attachments}
    session_webhook: str = ""
    session_webhook_expired_at: int = 0
    robot_code: str = ""
    turn_id: str = ""
    seq: int = 0
    state: str = "pending"
    attempts: int = 0
    last_error: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    next_retry_at: float = 0.0
    raw: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, indent=1)

    @classmethod
    def from_json(cls, s: str) -> "Message":
        d = json.loads(s)
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in d.items() if k in known})


class FileQueue:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        for sub in ("inbox", "outbox", "attachments", "state"):
            (self.root / sub).mkdir(parents=True, exist_ok=True)
        self._lock_depth = 0
        self._lock_fh = None
        self._seen_path = self.root / "state" / "seen.json"
        self._seen: dict[str, float] = {}
        if self._seen_path.exists():
            try:
                self._seen = json.loads(self._seen_path.read_text())
            except Exception:
                self._seen = {}

    # ---- dedup -------------------------------------------------------
    def seen(self, platform_msg_id: str) -> bool:
        return bool(platform_msg_id) and platform_msg_id in self._seen

    def mark_seen(self, platform_msg_id: str) -> None:
        if not platform_msg_id:
            return
        self._seen[platform_msg_id] = time.time()
        # prune >7d
        cutoff = time.time() - 7 * 86400
        self._seen = {k: v for k, v in self._seen.items() if v > cutoff}
        tmp = self._seen_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._seen))
        os.replace(tmp, self._seen_path)

    # ---- enqueue / claim ---------------------------------------------
    def _write(self, box: str, msg: Message) -> Path:
        msg.updated_at = time.time()
        p = self.root / box / f"{msg.created_at:020.6f}-{msg.seq:04d}-{msg.id}.json"
        tmp = p.with_suffix(".tmp")
        tmp.write_text(msg.to_json())
        os.replace(tmp, p)
        return p

    def enqueue_inbox(self, msg: Message) -> bool:
        """Return False if duplicate (already seen)."""
        if self.seen(msg.platform_msg_id):
            return False
        self.mark_seen(msg.platform_msg_id)
        self._write("inbox", msg)
        return True

    def enqueue_outbox(self, msg: Message) -> Path:
        """Idempotent enqueue: same turn+seq+target+content already
        queued/sent returns the existing file instead of a duplicate
        (two workers racing one message after lease expiry, or a
        retried reply exec, sent the same reply twice, 2026-12-12)."""
        with self._claim_lock():
            if msg.turn_id:
                sig = self._outbox_sig(msg)
                for p, m in self._list("outbox"):
                    if m.state in ("pending", "sending", "sent") and \
                            self._outbox_sig(m) == sig:
                        return p
            return self._write("outbox", msg)

    @staticmethod
    def _outbox_sig(m: Message) -> tuple:
        atts = tuple(sorted(
            (a.get("kind", ""), a.get("path", ""), a.get("name", ""),
             a.get("media_id", "")) for a in (m.attachments or [])))
        return (m.turn_id, m.seq, m.conversation_id, m.conversation_type,
                m.sender_id, m.text, atts)

    def supersede_duplicates(self, src: Message,
                             window_s: float = 900) -> int:
        """Mark identical resends done once the original is answered.

        User re-sent '发一个测试图片给我看看' in the group while the
        first was still processing; answering both = duplicate replies.
        Same conversation+sender+normalized text, arrived within the
        window and not yet answered, is a resend, not a new question.
        """
        text = " ".join((src.text or "").split())
        if not text:
            return 0
        n = 0
        with self._claim_lock():
            for p, m in self._list("inbox"):
                if m.id == src.id or m.state not in ("pending", "processing"):
                    continue
                if (m.conversation_id == src.conversation_id
                        and m.sender_id == src.sender_id
                        and " ".join((m.text or "").split()) == text
                        and abs(m.created_at - src.created_at) <= window_s):
                    m.state = "done"
                    m.last_error = "superseded: identical resend answered"
                    self._rewrite(p, m)
                    n += 1
        return n

    def _list(self, box: str) -> list[tuple[Path, Message]]:
        out = []
        for p in sorted((self.root / box).glob("*.json")):
            try:
                out.append((p, Message.from_json(p.read_text())))
            except Exception:
                continue
        return out

    @contextmanager
    def _claim_lock(self):
        """Serialize claims across processes (hook wakes many workers;
        unlocked claim let two workers take the same message)."""
        # Reentrant per instance: cmd_reply holds the lock across
        # check+enqueue+finish while enqueue_outbox re-acquires it.
        if self._lock_depth:
            self._lock_depth += 1
            try:
                yield
            finally:
                self._lock_depth -= 1
            return
        lock_path = self.root / "state" / "claim.lock"
        with open(lock_path, "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            self._lock_depth = 1
            try:
                yield
            finally:
                self._lock_depth = 0
                fcntl.flock(fh, fcntl.LOCK_UN)

    def claim_inbox(self, lease_s: float = 1800) -> Optional[tuple[Path, Message]]:
        with self._claim_lock():
            return self._claim_inbox_locked(lease_s)

    def _claim_inbox_locked(self, lease_s: float = 600) -> Optional[tuple[Path, Message]]:
        now = time.time()
        for p, m in self._list("inbox"):
            if m.state == "pending" or (
                m.state == "processing" and now - m.updated_at > lease_s
            ):
                m.state = "processing"
                m.attempts += 1
                self._rewrite(p, m)
                return p, m
        return None

    def claim_inbox_batch(self, limit: int = 20,
                          lease_s: float = 1800) -> list[tuple[Path, Message]]:
        """Claim all pending inbox at once (one worker, one exec).

        Serial one-by-one claim made each message wait for a full worker
        round-trip; batch claim + batch reply keeps replies in tens of
        seconds even when several messages arrive together.
        """
        out: list[tuple[Path, Message]] = []
        with self._claim_lock():
            now = time.time()
            for p, m in self._list("inbox"):
                if len(out) >= limit:
                    break
                if m.state == "pending" or (
                    m.state == "processing" and now - m.updated_at > lease_s
                ):
                    m.state = "processing"
                    m.attempts += 1
                    self._rewrite(p, m)
                    out.append((p, m))
        return out

    def prune(self, days: float = 7) -> int:
        """Drop finished files older than `days` so _list stays fast."""
        cutoff = time.time() - days * 86400
        n = 0
        for box in ("inbox", "outbox"):
            for p, m in self._list(box):
                if m.state in ("done", "sent") and m.updated_at < cutoff:
                    p.unlink(missing_ok=True)
                    n += 1
        return n

    def claim_outbox(self, lease_s: float = 300) -> Optional[tuple[Path, Message]]:
        with self._claim_lock():
            return self._claim_outbox_locked(lease_s)

    def _claim_outbox_locked(self, lease_s: float = 300) -> Optional[tuple[Path, Message]]:
        """Claim next due outbox item, respecting seq order per turn."""
        now = time.time()
        items = self._list("outbox")
        # block later seq if earlier seq of same turn is still unsent
        blocked_turns: set[str] = set()
        for p, m in items:
            if m.state in ("sent", "done"):
                continue
            if m.turn_id and m.turn_id in blocked_turns:
                continue
            due = m.next_retry_at <= now
            stuck = m.state == "sending" and now - m.updated_at > lease_s
            if (m.state == "pending" and due) or stuck or (
                m.state == "failed" and due and m.attempts < 8
            ):
                m.state = "sending"
                m.attempts += 1
                self._rewrite(p, m)
                return p, m
            if m.turn_id:
                blocked_turns.add(m.turn_id)
        return None

    def _rewrite(self, p: Path, m: Message) -> None:
        m.updated_at = time.time()
        tmp = p.with_suffix(".tmp")
        tmp.write_text(m.to_json())
        os.replace(tmp, p)

    def finish(self, p: Path, m: Message, ok: bool, error: str = "",
               retryable: bool = True) -> None:
        if ok:
            m.state = "sent" if "outbox" in p.parts else "done"
            m.last_error = ""
        else:
            m.state = "failed"
            m.last_error = error[:500]
            if retryable and m.attempts < 8:
                backoff = min(600, 5 * (2 ** max(0, m.attempts - 1)))
                m.next_retry_at = time.time() + backoff
            else:
                m.next_retry_at = float("inf")
        self._rewrite(p, m)

    def stats(self) -> dict[str, dict[str, int]]:
        out: dict[str, dict[str, int]] = {}
        for box in ("inbox", "outbox"):
            counts: dict[str, int] = {}
            for _, m in self._list(box):
                counts[m.state] = counts.get(m.state, 0) + 1
            out[box] = counts
        return out
