"""Owner auto-approval, others wait for approval, stuck/timeout feedback.

Rules (user-approved 2026-12-12):
- Owner's own messages: auto-approved, queued for the worker at once.
- Anyone else: held in `awaiting_approval` (never claimed by the
  worker), the owner gets a DingTalk notice with an approve/reject
  code, and the sender gets a "waiting for approval" reply — nobody
  is left in silence.
- Owner replies `批准 <code>` / `拒绝 <code>` (or 批准全部/拒绝全部)
  in DingTalk; approval releases the held message to `pending`.
- Watchdog: inbox pending/processing, awaiting-approval reminders and
  outbox stuck/failed past thresholds notify the owner (and the
  requester where different), throttled so it cannot spam, and
  notification messages themselves never trigger more notifications.

Owner identity: DINGTALK_OWNER_IDS env (comma-separated sender ids)
wins; otherwise inferred from private-chat history (the scan-code
creator is the one who has been talking to the bot), otherwise the
first private-chat sender is registered as owner. Group senders are
never auto-registered. Stored in runtime/state/owner.json (0600),
never packaged, never echoed.
"""
from __future__ import annotations

import json
import os
import re
import time
from collections import Counter
from pathlib import Path
from typing import Any, Optional

from .queue import FileQueue, Message

APPROVE_RE = re.compile(
    r"^\s*(批准|同意|approve|拒绝|驳回|reject)\s*(全部|all|[0-9a-fA-F]{4,})?\s*$",
    re.I)


def _env_s(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return default


class OwnerStore:
    def __init__(self, runtime: Path):
        self.path = Path(runtime) / "state" / "owner.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.data: dict[str, Any] = {}
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text())
            except Exception:
                self.data = {}
        env_ids = [s.strip() for s in
                   os.environ.get("DINGTALK_OWNER_IDS", "").split(",") if s.strip()]
        if env_ids:
            self.data["owner_ids"] = env_ids
            self.data["source"] = "env"

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False))
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    @property
    def owner_ids(self) -> list[str]:
        return list(self.data.get("owner_ids") or [])

    def is_owner(self, msg: Message) -> bool:
        return bool(msg.sender_id) and msg.sender_id in self.owner_ids

    def infer_from_history(self, q: FileQueue) -> bool:
        """Owner = most frequent private-chat sender in inbox history."""
        if self.owner_ids:
            return False
        counts: Counter[str] = Counter()
        latest: dict[str, Message] = {}
        for _p, m in q._list("inbox"):
            if m.conversation_type == "private" and m.sender_id:
                counts[m.sender_id] += 1
                latest[m.sender_id] = m
        if not counts:
            return False
        owner_id, _n = counts.most_common(1)[0]
        self.data["owner_ids"] = [owner_id]
        self.data["source"] = "history"
        self._remember_conversation(latest[owner_id])
        self.save()
        return True

    def register_first_private(self, msg: Message) -> bool:
        if self.owner_ids or msg.conversation_type != "private" or not msg.sender_id:
            return False
        self.data["owner_ids"] = [msg.sender_id]
        self.data["source"] = "first-private"
        self._remember_conversation(msg)
        self.save()
        return True

    def _remember_conversation(self, msg: Message) -> None:
        self.data["owner_name"] = msg.sender_name
        self.data["notify"] = {
            "sender_id": msg.sender_id,
            "conversation_id": msg.conversation_id,
            "conversation_type": "private",
            "robot_code": msg.robot_code,
            "session_webhook": msg.session_webhook,
            "session_webhook_expired_at": msg.session_webhook_expired_at,
        }

    def remember_owner(self, msg: Message) -> None:
        if self.is_owner(msg) and msg.conversation_type == "private":
            self._remember_conversation(msg)
            self.save()

    def notify_target(self) -> Optional[dict[str, Any]]:
        t = self.data.get("notify")
        return t if t and t.get("sender_id") else None


def _notify_msg(target: dict[str, Any], text: str, kind: str,
                turn: str) -> Message:
    return Message(
        conversation_id=target.get("conversation_id", ""),
        conversation_type=target.get("conversation_type", "private"),
        sender_id=target.get("sender_id", ""),
        text=text, session_webhook=target.get("session_webhook", ""),
        session_webhook_expired_at=int(target.get("session_webhook_expired_at") or 0),
        robot_code=target.get("robot_code", ""), turn_id=turn, seq=0,
        at_user_ids=[target["sender_id"]]
        if target.get("conversation_type") == "group" and target.get("sender_id")
        else [],
        raw={"notify": kind})


def notify_owner(q: FileQueue, owner: OwnerStore, text: str, kind: str,
                 turn: str) -> bool:
    t = owner.notify_target()
    if not t:
        return False
    q.enqueue_outbox(_notify_msg(t, text, kind, turn))
    return True


def notify_sender(q: FileQueue, msg: Message, text: str, kind: str) -> None:
    q.enqueue_outbox(_notify_msg(
        {"sender_id": msg.sender_id, "conversation_id": msg.conversation_id,
         "conversation_type": msg.conversation_type,
         "robot_code": msg.robot_code,
         "session_webhook": msg.session_webhook,
         "session_webhook_expired_at": msg.session_webhook_expired_at},
        text, kind, f"notify-{msg.id}"))


def parse_approval_command(text: str) -> Optional[tuple[bool, str]]:
    """Return (approve?, code|'all'|'') or None."""
    m = APPROVE_RE.match((text or "").strip())
    if not m:
        return None
    approve = m.group(1).lower() in ("批准", "同意", "approve")
    code = (m.group(2) or "").lower()
    return approve, ("all" if code in ("全部", "all") else code)


def awaiting(q: FileQueue) -> list[tuple[Path, Message]]:
    return [(p, m) for p, m in q._list("inbox")
            if m.state == "awaiting_approval"]


def apply_approval(q: FileQueue, approve: bool, code: str) -> list[Message]:
    """Release (pending) or discard (done) held messages matching code."""
    done = []
    for p, m in awaiting(q):
        if code == "all" or (code and m.id.startswith(code)) or \
                (not code and len(awaiting(q)) == 1):
            m.state = "pending" if approve else "done"
            m.last_error = "" if approve else "rejected by owner"
            q._rewrite(p, m)
            done.append(m)
            if code != "all":
                break
    return done


def handle_inbound(q: FileQueue, owner: OwnerStore, msg: Message) -> dict:
    """Gate one inbound message. Returns {action, queued_for_worker}."""
    if q.seen(msg.platform_msg_id):
        return {"action": "dup", "queued_for_worker": False}
    owner.infer_from_history(q)
    if not owner.owner_ids and owner.register_first_private(msg):
        q.enqueue_inbox(msg)
        notify_sender(q, msg,
                      "✅ 已将你设为本人：你的消息自动批准处理；"
                      "其他人的消息会先等你批准。", "owner-registered")
        return {"action": "owner-registered", "queued_for_worker": True}
    if owner.is_owner(msg):
        owner.remember_owner(msg)
        cmd = parse_approval_command(msg.text)
        held = awaiting(q)
        if cmd and (cmd[1] or held):
            approve, code = cmd
            if not code and len(held) > 1:
                codes = "、".join(m.id[:6] for _p, m in held)
                notify_sender(q, msg,
                              f"⏳ 有 {len(held)} 条待批准，请带代码："
                              f"批准 <代码>（{codes}），或批准全部。",
                              "approval-ambiguous")
                q.mark_seen(msg.platform_msg_id)
                return {"action": "approval-ambiguous",
                        "queued_for_worker": False}
            applied = apply_approval(q, approve, code)
            q.mark_seen(msg.platform_msg_id)
            if applied:
                who = "、".join(m.sender_name or "对方" for m in applied)
                notify_sender(
                    q, msg,
                    (f"✅ 已批准 {len(applied)} 条（{who}），开始处理。"
                     if approve else f"🚫 已拒绝 {len(applied)} 条（{who}）。"),
                    "approval-ack")
                for m in applied:
                    if approve:
                        notify_sender(q, m, "✅ 主人已批准，开始处理。",
                                      "approved")
            else:
                notify_sender(q, msg, "没有找到这条待批准消息（代码对吗？）",
                              "approval-not-found")
            return {"action": "approved" if approve else "rejected",
                    "queued_for_worker": bool(applied and approve),
                    "applied": len(applied)}
        q.enqueue_inbox(msg)
        return {"action": "owner-auto-approved", "queued_for_worker": True}
    # Anyone else: hold, tell owner, tell sender. Never silent.
    msg.state = "awaiting_approval"
    q.enqueue_inbox(msg)
    where = "群聊" if msg.conversation_type == "group" else "私聊"
    preview = (msg.text or "").strip().replace("\n", " ")[:80] or \
        ("[图片/文件]" if msg.attachments else "[空消息]")
    code = msg.id[:6]
    notified = notify_owner(
        q, owner,
        f"⏳ 待批准：{msg.sender_name or '有人'} 在{where}说：{preview}\n"
        f"回复「批准 {code}」处理，或「拒绝 {code}」丢弃。",
        "awaiting-approval", f"notify-{msg.id}")
    notify_sender(q, msg, "⏳ 已收到，等待主人批准后处理。", "awaiting")
    return {"action": "awaiting-approval", "queued_for_worker": False,
            "code": code, "owner_notified": notified}


class Watchdog:
    """Stuck/timeout status feedback, throttled, no notification loops."""

    def __init__(self, runtime: Path):
        self.path = Path(runtime) / "state" / "watchdog.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.sent: dict[str, float] = json.loads(self.path.read_text())
        except Exception:
            self.sent = {}
        self.pending_s = _env_s("DINGTALK_STUCK_PENDING_S", 120)
        self.processing_s = _env_s("DINGTALK_STUCK_PROCESSING_S", 300)
        self.awaiting_s = _env_s("DINGTALK_AWAITING_REMIND_S", 600)
        self.outbox_s = _env_s("DINGTALK_STUCK_OUTBOX_S", 300)
        self.repeat_s = _env_s("DINGTALK_STUCK_REPEAT_S", 600)

    def _due(self, key: str, now: float) -> bool:
        return now - self.sent.get(key, 0) >= self.repeat_s

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.sent))
        os.replace(tmp, self.path)

    def scan(self, q: FileQueue, owner: OwnerStore,
             now: Optional[float] = None) -> list[str]:
        now = now or time.time()
        logs: list[str] = []
        live_keys: set[str] = set()

        def alert(key: str, owner_text: str, msg: Optional[Message] = None,
                  sender_text: str = "") -> None:
            live_keys.add(key)
            if not self._due(key, now):
                return
            self.sent[key] = now
            # Bucket by repeat window: outbox dedup (turn+seq+content)
            # must not swallow the next throttled reminder.
            bucket = int(now // max(1, self.repeat_s))
            notify_owner(q, owner, owner_text, "watchdog",
                         f"watchdog-{key}-{bucket}")
            # Feedback to the requester too, unless that is the owner
            # conversation already notified above.
            if msg and sender_text and not owner.is_owner(msg):
                notify_sender(q, msg, sender_text, "watchdog")
            logs.append(owner_text.splitlines()[0])

        for _p, m in q._list("inbox"):
            age = now - m.created_at
            mins = max(1, int(age // 60))
            who = m.sender_name or "有人"
            preview = (m.text or "").strip().replace("\n", " ")[:60]
            if m.state == "pending" and age > self.pending_s:
                alert(f"inbox:{m.id}:pending",
                      f"⚠️ 卡住：{who} 的消息等待处理已 {mins} 分钟：{preview}",
                      m, f"⏳ 还在排队处理中，已等待 {mins} 分钟，请稍等。")
            elif m.state == "processing" and now - m.updated_at > self.processing_s:
                alert(f"inbox:{m.id}:processing",
                      f"⚠️ 超时：{who} 的消息处理中已 {mins} 分钟未回复：{preview}",
                      m, f"⏳ 还在处理中，已等待 {mins} 分钟，没有丢，请稍等。")
            elif m.state == "awaiting_approval" and age > self.awaiting_s:
                alert(f"inbox:{m.id}:awaiting",
                      f"⏳ 仍待批准（{mins} 分钟）：{who}：{preview}\n"
                      f"回复「批准 {m.id[:6]}」或「拒绝 {m.id[:6]}」。",
                      m, "⏳ 仍在等待主人批准。")
        for _p, m in q._list("outbox"):
            if (m.raw or {}).get("notify"):
                continue  # notifications never notify about themselves
            age = now - m.created_at
            mins = max(1, int(age // 60))
            if m.state == "failed" and m.next_retry_at == float("inf"):
                alert(f"outbox:{m.id}:failed",
                      f"❌ 发送失败（已放弃重试）：{(m.text or '')[:60]}"
                      f"\n原因：{m.last_error[:120]}")
            elif m.state in ("pending", "sending", "failed") and age > self.outbox_s:
                alert(f"outbox:{m.id}:{m.state}",
                      f"⚠️ 发送卡住：一条回复等待发出已 {mins} 分钟"
                      f"（状态 {m.state}）：{(m.text or '')[:60]}")
        # Drop throttle entries for resolved items so state stays small.
        self.sent = {k: v for k, v in self.sent.items() if k in live_keys}
        self._save()
        return logs
