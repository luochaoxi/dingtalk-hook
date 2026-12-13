"""msg_id -> original message cache for quote resolution.

Real-device finding (2026-12-12): a DingTalk quote callback carries only
the quoted message's id (repliedMsg.msgId, plus top-level originalMsgId /
originalProcessQueryKey), no original text. Same fix as MuseConnect:
cache every inbound and outbound original by id, look it up when a quote
arrives, fall back to '[原消息内容未提供]' on a miss.

Outbound ids come from the send API response (processQueryKey / msgId /
openMsgId, searched recursively); the quote callback's
originalProcessQueryKey is expected to match the proactive-send
processQueryKey, and repliedMsg.msgId the platform msg id, so all ids
seen for one message map to the same entry.
"""
from __future__ import annotations

import fcntl
import json
import os
import time
from pathlib import Path
from typing import Any, Optional

MAX_ENTRIES = 2000
MAX_AGE_S = 30 * 86400
ID_KEYS = ("processQueryKey", "msgId", "openMsgId", "messageId",
           "originalMsgId", "originalProcessQueryKey")


def extract_send_ids(obj: Any, out: Optional[list[str]] = None,
                     depth: int = 0) -> list[str]:
    """Collect message ids from a send-API response, any nesting."""
    out = [] if out is None else out
    if depth > 6:
        return out
    if isinstance(obj, dict):
        for k in ID_KEYS:
            v = obj.get(k)
            if isinstance(v, str) and v and v not in out:
                out.append(v)
        for v in obj.values():
            extract_send_ids(v, out, depth + 1)
    elif isinstance(obj, list):
        for v in obj:
            extract_send_ids(v, out, depth + 1)
    return out


class MessageCache:
    def __init__(self, root: str | Path):
        self.path = Path(root) / "state" / "msg_cache.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _load(self) -> dict[str, dict[str, Any]]:
        try:
            d = json.loads(self.path.read_text())
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def _save(self, d: dict[str, dict[str, Any]]) -> None:
        cutoff = time.time() - MAX_AGE_S
        d = {k: v for k, v in d.items() if v.get("ts", 0) > cutoff}
        if len(d) > MAX_ENTRIES:
            keep = sorted(d.items(), key=lambda kv: kv[1].get("ts", 0),
                          reverse=True)[:MAX_ENTRIES]
            d = dict(keep)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False))
        os.replace(tmp, self.path)

    def remember(self, ids: list[str] | str, text: str = "",
                 sender_name: str = "", attachments: Optional[list] = None,
                 conversation_id: str = "", direction: str = "") -> None:
        if isinstance(ids, str):
            ids = [ids]
        ids = [i for i in ids if i]
        if not ids or not (text.strip() or attachments):
            return
        entry = {"text": text, "sender_name": sender_name,
                 "attachments": attachments or [],
                 "conversation_id": conversation_id,
                 "direction": direction, "ts": time.time()}
        with open(self.path.with_suffix(".lock"), "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                d = self._load()
                for i in ids:
                    # don't overwrite a richer entry with an empty one
                    old = d.get(i)
                    if old and old.get("text") and not text.strip():
                        continue
                    d[i] = entry
                self._save(d)
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    def lookup(self, ids: list[str] | str) -> Optional[dict[str, Any]]:
        if isinstance(ids, str):
            ids = [ids]
        d = self._load()
        for i in ids:
            if i and i in d:
                return d[i]
        return None

    def resolve_quote(self, quoted: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
        """Fill quoted text/sender/attachments from cache by msg_id."""
        if not quoted:
            return quoted
        if (quoted.get("text") or "").strip() or quoted.get("attachments"):
            if quoted.get("msg_id"):
                self.remember(quoted.get("msg_ids") or quoted["msg_id"],
                              quoted.get("text") or "",
                              quoted.get("sender_name") or "",
                              quoted.get("attachments") or [],
                              direction="quoted")
            return quoted
        hit = self.lookup(quoted.get("msg_ids") or quoted.get("msg_id") or "")
        if hit:
            quoted["text"] = hit.get("text") or ""
            quoted["sender_name"] = quoted.get("sender_name") or hit.get("sender_name") or ""
            if not quoted.get("attachments"):
                quoted["attachments"] = hit.get("attachments") or []
            quoted["resolved_from_cache"] = True
        else:
            quoted["text"] = "[原消息内容未提供]"
            quoted["cache_miss"] = True
        return quoted
