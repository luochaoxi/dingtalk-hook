"""CLI: daemon | supervise | hook-peek | claim | reply | notify | stats | qr

Credentials come from env DINGTALK_APP_KEY / DINGTALK_APP_SECRET, filled by
the user in .env (never in chat). Runtime dir: DINGTALK_HOOK_HOME or
~/.dingtalk-hook
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from .approval import (OwnerStore, Watchdog, apply_approval,
                       handle_inbound, notify_owner_proactive)
from .dingtalk import DingTalkClient, chunk_text, detect_control, parse_inbound
from .msgcache import MessageCache
from .queue import FileQueue, Message


def home() -> Path:
    return Path(os.environ.get("DINGTALK_HOOK_HOME", "~/.dingtalk-hook")).expanduser()


def queue() -> FileQueue:
    return FileQueue(home() / "runtime")


def cache() -> MessageCache:
    return MessageCache(home() / "runtime")


def backfill_cache(q: FileQueue, mc: MessageCache) -> int:
    """Seed cache from existing inbox originals (pre-cache messages)."""
    n = 0
    for _p, m in q._list("inbox"):
        if m.platform_msg_id and (m.text.strip() or m.attachments):
            mc.remember(m.platform_msg_id, m.text, m.sender_name,
                        m.attachments, m.conversation_id, "inbound")
            n += 1
    return n


def client() -> DingTalkClient:
    return DingTalkClient(
        os.environ.get("DINGTALK_APP_KEY", ""),
        os.environ.get("DINGTALK_APP_SECRET", ""),
        image_via_file=os.environ.get("DINGTALK_IMAGE_VIA_FILE", "") == "1")


def cmd_hook_peek(_a) -> int:
    """Muse hook: wake if inbox pending. Read-only, never claims.

    Legacy awaiting_approval counts are reported so nothing is
    silent; new messages from everyone queue pending at once.
    """
    q = queue()
    inbox = q.stats()["inbox"]
    pending = inbox.get("pending", 0)
    print(json.dumps({"wake": pending > 0, "pending": pending,
                      "awaiting_approval": inbox.get("awaiting_approval", 0),
                      "processing": inbox.get("processing", 0)}))
    return 0


def cmd_approve(a) -> int:
    """Manual approve/reject of any legacy held messages."""
    applied = apply_approval(queue(), a.approve, a.code.lower())
    print(json.dumps({"applied": len(applied),
                      "senders": [m.sender_name for m in applied]},
                     ensure_ascii=False))
    return 0


def cmd_owner(_a) -> int:
    """Owner status without echoing the owner id."""
    q = queue()
    owner = OwnerStore(home() / "runtime")
    owner.infer_from_history(q)
    print(json.dumps({"owner_set": bool(owner.owner_ids),
                      "source": owner.data.get("source", ""),
                      "owner_name": owner.data.get("owner_name", ""),
                      "notify_target_set": bool(owner.notify_target())},
                     ensure_ascii=False))
    return 0


def _slim(p: Path, m: Message) -> dict:
    """Worker-facing view: drop webhook/robot/raw bulk (reply re-reads
    the file by path), keep only what answering needs. Smaller claim
    output = faster worker turns."""
    d = json.loads(m.to_json())
    for k in ("session_webhook", "session_webhook_expired_at", "robot_code",
              "raw", "state", "attempts", "last_error", "next_retry_at",
              "updated_at", "turn_id", "seq"):
        d.pop(k, None)
    d["control"] = detect_control(m.text)
    return {"path": str(p), "message": d}


def cmd_claim(a) -> int:
    q = queue()
    if getattr(a, "all", False):
        got = q.claim_inbox_batch(limit=a.limit)
        print(json.dumps({"messages": [_slim(p, m) for p, m in got]},
                         ensure_ascii=False))
        return 0
    got = q.claim_inbox()
    if not got:
        print(json.dumps({"empty": True})); return 0
    print(json.dumps(_slim(*got), ensure_ascii=False))
    return 0


def cmd_reply_batch(_a) -> int:
    """Reply to many claimed messages in one exec.

    stdin: JSON list of {"to": path, "text": str, "files": [path...]}
    """
    items = json.loads(sys.stdin.read() or "[]")
    total = 0
    for it in items:
        class A:  # reuse cmd_reply logic per item
            to = it.get("to"); text = it.get("text", "")
            file = it.get("files") or []
        # cmd_reply prints per item; capture its queued count instead
        import io, contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cmd_reply(A())
        total += json.loads(buf.getvalue() or "{}").get("queued", 0)
    print(json.dumps({"queued": total, "replies": len(items)}))
    return 0


def cmd_reply(a) -> int:
    """Enqueue reply segments (multi-segment, seq ordered, late-safe).

    Idempotent: check+enqueue+finish under the claim lock, and an
    already-done inbox (answered by another worker after lease
    expiry, or an identical resend superseded) queues nothing —
    duplicate replies were the 2026-12-12 group complaint.
    """
    q = queue()
    with q._claim_lock():
        src = Message.from_json(Path(a.to).read_text()) if a.to else Message()
        if a.to and src.state == "done":
            print(json.dumps({"queued": 0, "duplicate": True}))
            return 0
        turn = src.platform_msg_id or src.id
        chunks = chunk_text(a.text) if a.text else [""]
        at_ids = [src.sender_id] if src.conversation_type == "group" \
            and src.sender_id else []
        for i, chunk in enumerate(chunks):
            q.enqueue_outbox(Message(
                conversation_id=src.conversation_id,
                conversation_type=src.conversation_type,
                sender_id=src.sender_id,
                text=chunk, quoted=src.quoted if i == 0 else None,
                session_webhook=src.session_webhook,
                session_webhook_expired_at=src.session_webhook_expired_at,
                robot_code=src.robot_code, turn_id=turn, seq=i,
                at_user_ids=at_ids))
        if a.file:
            for j, f in enumerate(a.file):
                kind = "image" if Path(f).suffix.lower() in (
                    ".png", ".jpg", ".jpeg", ".gif", ".webp") else "file"
                q.enqueue_outbox(Message(
                    conversation_id=src.conversation_id,
                    conversation_type=src.conversation_type,
                    sender_id=src.sender_id,
                    attachments=[{"kind": kind,
                                  "path": str(Path(f).resolve()),
                                  "name": Path(f).name}],
                    session_webhook=src.session_webhook,
                    session_webhook_expired_at=src.session_webhook_expired_at,
                    robot_code=src.robot_code, turn_id=turn,
                    seq=len(chunks) + j,
                    # Group attachment segment must @ the asker too:
                    # text segment @'d, image segment didn't, and the
                    # image never showed in the group (2026-12-12).
                    at_user_ids=at_ids))
        superseded = 0
        if a.to:
            q.finish(Path(a.to), src, ok=True)
            superseded = q.supersede_duplicates(src)
    print(json.dumps({"queued": len(chunks) + len(a.file or []),
                      "superseded": superseded}))
    return 0


def cmd_notify(a) -> int:
    """Proactive push to owner's DingTalk private chat.

    Hook cannot see Muse proactive messages; Muse calls this itself
    (scheduled task / reminder) and daemon delivers. --text inline,
    --text-file for long text, --file attachment (repeatable).
    """
    text = a.text or ""
    if getattr(a, "text_file", ""):
        text = Path(a.text_file).read_text()
    files = list(a.file or [])
    if not text.strip() and not files:
        print(json.dumps({"queued": 0, "error": "empty: give --text/--text-file/--file"},
                         ensure_ascii=False))
        return 2
    for f in files:
        if not Path(f).exists():
            print(json.dumps({"queued": 0, "error": f"file not found: {f}"},
                             ensure_ascii=False))
            return 2
    q = queue()
    owner = OwnerStore(home() / "runtime")
    owner.infer_from_history(q)
    import uuid
    turn = f"proactive-{int(time.time())}-{uuid.uuid4().hex[:8]}"
    chunks = chunk_text(text) if text.strip() else []
    n = notify_owner_proactive(q, owner, chunks, files, turn)
    if not n:
        print(json.dumps({"queued": 0,
                          "error": "owner notify target unknown: owner must private-chat the bot once first"},
                         ensure_ascii=False))
        return 2
    print(json.dumps({"queued": n, "turn": turn}, ensure_ascii=False))
    return 0


def cmd_daemon(_a) -> int:
    """Stream receive + outbox sender loop. Needs dingtalk-stream SDK."""
    try:
        from dingtalk_stream import AckMessage, ChatbotHandler, DingTalkStreamClient, Credential
    except ImportError:
        print("缺少 dingtalk-stream：pip install dingtalk-stream", file=sys.stderr)
        return 2
    q, c, mc = queue(), client(), cache()
    owner_store = OwnerStore(home() / "runtime")
    owner_store.infer_from_history(q)
    watchdog = Watchdog(home() / "runtime")
    # Single-instance lock: a leftover old daemon racing the supervised
    # one split inbound traffic and broke quote cache (2026-12-12,
    # pid 6510 pre-cache vs 8363). Second daemon must exit, not compete.
    import fcntl
    root = Path(__file__).resolve().parents[2]
    lock_fh = open(root / "daemon.lock", "w")
    try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("daemon already running (daemon.lock held); exiting",
              file=sys.stderr, flush=True)
        return 3
    if not c.app_key or not c.app_secret:
        print("未填 DINGTALK_APP_KEY/SECRET（自己填 .env）", file=sys.stderr)
        return 2

    def log(*args):
        print(time.strftime("%Y-%m-%d %H:%M:%S"), *args, file=sys.stderr, flush=True)

    class Handler(ChatbotHandler):
        async def process(self, callback):  # noqa: ANN001
            try:
                payload = callback.data or {}
                msg = parse_inbound(payload)
                # Quote = id only, no original: resolve from cache first
                # (before attachment download, cached atts may carry urls).
                if msg.quoted:
                    mc.resolve_quote(msg.quoted)
                # download attachments immediately (downloadCode short-lived);
                # quoted attachments too, else a quoted image is unseeable.
                atts = list(msg.attachments)
                if msg.quoted:
                    atts += msg.quoted.get("attachments") or []
                for att in atts:
                    if not att.get("download_code"):
                        continue
                    try:
                        att["download_url"] = c.download_url(
                            att["download_code"], msg.robot_code)
                    except Exception as e:  # keep message, note error
                        att["error"] = str(e)[:200]
                mc.remember(msg.platform_msg_id, msg.text, msg.sender_name,
                            msg.attachments, msg.conversation_id, "inbound")
                # Everyone queued pending at once (2026-12-14);
                # owner's 批准/拒绝 commands intercepted (approval.py).
                gate = handle_inbound(q, owner_store, msg)
                queued = gate["queued_for_worker"]
                log("inbound", msg.platform_msg_id, msg.raw.get("msgtype"),
                    "quoted" if msg.quoted else "-",
                    "cache-hit" if msg.quoted and msg.quoted.get("resolved_from_cache")
                    else "cache-miss" if msg.quoted and msg.quoted.get("cache_miss") else "-",
                    # quote ids (not secrets): verify processQueryKey
                    # mapping against outbound cache keys on real quotes
                    "qids=" + ",".join(msg.quoted.get("msg_ids") or [])
                    if msg.quoted else "-",
                    gate["action"],
                    repr(msg.text[:40]))
                if queued and gate["action"] in (
                        "owner-auto-approved", "owner-registered", "auto-approved"):
                    # 🤔思考中 off the ACK path: a slow emotion API must
                    # not delay stream ack / next inbound message.
                    import threading as _t
                    def _emo():
                        try:
                            c.emotion(msg)
                        except Exception as e:
                            log("emotion failed", type(e).__name__, str(e)[:120])
                    _t.Thread(target=_emo, daemon=True).start()
                return AckMessage.STATUS_OK, "OK"
            except Exception as e:
                # Never let a parse/enqueue error kill the stream handler
                # silently; ask DingTalk to redeliver instead.
                log("inbound ERROR", type(e).__name__, str(e)[:300])
                return AckMessage.STATUS_SYSTEM_EXCEPTION, "retry"

    stream = DingTalkStreamClient(Credential(c.app_key, c.app_secret))
    stream.register_callback_handler("/v1.0/im/bot/messages/get", Handler())

    import signal
    import threading
    pid_path = Path(__file__).resolve().parents[2] / "daemon.pid"
    pid_path.write_text(str(os.getpid()))
    log("daemon start pid", os.getpid(), "cache backfill", backfill_cache(q, mc))
    # os._exit: sys.exit in the handler does not stop start_forever's
    # threads (daemon survived SIGTERM, needed SIGKILL, 2026-12-12).
    signal.signal(signal.SIGTERM, lambda *_: (log("daemon SIGTERM"), os._exit(0)))

    hb = home() / "runtime" / "state" / "daemon.heartbeat"
    def sender():
        last_prune = 0.0
        last_watchdog = 0.0
        while True:
            try:
                hb.write_text(str(time.time()))
                if time.time() - last_prune > 3600:
                    last_prune = time.time()
                    q.prune()  # keep queue listing fast as history grows
                if time.time() - last_watchdog > 30:
                    # Stuck/timeout feedback: never leave a message
                    # pending/processing/awaiting/unsent in silence.
                    last_watchdog = time.time()
                    for line in watchdog.scan(q, owner_store):
                        log("watchdog", line)
                got = q.claim_outbox()
                if not got:
                    time.sleep(0.2); continue
                p, m = got
                try:
                    res = c.send(m); q.finish(p, m, ok=True)
                    # Cache sent original under every id the API returned
                    # (processQueryKey/msgId) so a later quote resolves.
                    mc.remember(res.get("msg_ids") or [], m.text, "Muse",
                                m.attachments, m.conversation_id, "outbound")
                    log("outbound sent", m.turn_id, m.seq,
                        m.conversation_type,
                        "atts=" + ",".join(a.get("kind", "?")
                                           for a in m.attachments),
                        "ids=" + str(len(res.get("msg_ids") or [])),
                        repr(m.text[:40]))
                except Exception as e:
                    log("outbound ERROR", type(e).__name__, str(e)[:300])
                    q.finish(p, m, ok=False, error=f"{type(e).__name__}: {e}")
            except Exception as e:
                # claim/finish errors must not kill the sender thread
                # silently (that left outbox pending with no log at all).
                log("sender loop ERROR", type(e).__name__, str(e)[:300])
                time.sleep(2)
    threading.Thread(target=sender, daemon=True).start()
    # SDK handles reconnect/ticket; loop guards against silent death.
    while True:
        try:
            stream.start_forever()
        except Exception as e:
            print(f"stream error {type(e).__name__}: {e}; retry 10s", file=sys.stderr)
            time.sleep(10)


def cmd_supervise(_a) -> int:
    """Keepalive: run daemon as child, restart on exit with backoff.

    Single instance via flock; supervisor.pid next to daemon.pid.
    The Muse hook script also revives this supervisor if it dies.
    """
    import fcntl
    import signal
    import subprocess
    root = Path(__file__).resolve().parents[2]
    lock = open(root / "supervisor.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("supervisor already running", file=sys.stderr); return 0
    (root / "supervisor.pid").write_text(str(os.getpid()))
    child = None
    def stop(*_):
        if child and child.poll() is None:
            child.terminate()
        sys.exit(0)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    backoff = 2
    while True:
        started = time.time()
        child = subprocess.Popen(
            [sys.executable, "-m", "dingtalk_hook.cli", "daemon"])
        print(time.strftime("%Y-%m-%d %H:%M:%S"),
              f"supervisor: daemon pid {child.pid}", file=sys.stderr, flush=True)
        rc = child.wait()
        ran = time.time() - started
        print(time.strftime("%Y-%m-%d %H:%M:%S"),
              f"supervisor: daemon exited rc={rc} after {ran:.0f}s, "
              f"restart in {backoff}s", file=sys.stderr, flush=True)
        if ran > 300:
            backoff = 2
        time.sleep(backoff)
        backoff = min(60, backoff * 2)


def cmd_qr(a) -> int:
    """QR device-flow: generate qr.png, poll, credentials -> local .env."""
    from datetime import datetime, timezone
    from .qr_auth import RegistrationError, begin, render_qr_png, wait_and_save
    root = Path(__file__).resolve().parents[2]
    out = Path(a.out).expanduser() if a.out else root / "qr.png"
    env = Path(a.env).expanduser() if a.env else root / ".env"
    status = root / "qr-status.json"
    try:
        reg = begin()
        render_qr_png(reg["verification_url"], out)
    except RegistrationError as e:
        print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
        return 2
    exp = datetime.fromtimestamp(reg["expires_at"], timezone.utc).isoformat()
    status.write_text(json.dumps({"status": "WAITING", "expires_at": reg["expires_at"],
                                  "updated_at": time.time()}))
    print(json.dumps({"ok": True, "qr": str(out), "expires_in": reg["expires_in"],
                      "expires_at_utc": exp, "interval": reg["interval"],
                      "env": str(env)}, ensure_ascii=False), flush=True)
    if a.no_wait:
        # device_code is a credential-equivalent: stash 0600 for qr-wait
        stash = root / ".qr-device.json"
        stash.write_text(json.dumps(reg)); os.chmod(stash, 0o600)
        return 0
    final = wait_and_save(reg, env, status)
    print(json.dumps({"status": final, "env": str(env)}, ensure_ascii=False))
    return 0 if final == "SUCCESS" else 3


def cmd_qr_wait(a) -> int:
    from .qr_auth import wait_and_save
    root = Path(__file__).resolve().parents[2]
    stash = root / ".qr-device.json"
    reg = json.loads(stash.read_text())
    env = Path(a.env).expanduser() if a.env else root / ".env"
    final = wait_and_save(reg, env, root / "qr-status.json")
    stash.unlink(missing_ok=True)
    print(json.dumps({"status": final, "env": str(env)}, ensure_ascii=False))
    return 0 if final == "SUCCESS" else 3


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="dingtalk-hook")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("daemon").set_defaults(fn=cmd_daemon)
    sub.add_parser("supervise").set_defaults(fn=cmd_supervise)
    sub.add_parser("hook-peek").set_defaults(fn=cmd_hook_peek)
    cp = sub.add_parser("claim")
    cp.add_argument("--all", action="store_true",
                    help="claim all pending at once (batch)")
    cp.add_argument("--limit", type=int, default=20)
    cp.set_defaults(fn=cmd_claim)
    sub.add_parser("reply-batch").set_defaults(fn=cmd_reply_batch)
    qp = sub.add_parser("qr")
    qp.add_argument("--out", default="")
    qp.add_argument("--env", default="")
    qp.add_argument("--no-wait", action="store_true")
    qp.set_defaults(fn=cmd_qr)
    qw = sub.add_parser("qr-wait")
    qw.add_argument("--env", default="")
    qw.set_defaults(fn=cmd_qr_wait)
    sub.add_parser("stats").set_defaults(
        fn=lambda _a: (print(json.dumps(queue().stats())), 0)[1])
    sub.add_parser("owner").set_defaults(fn=cmd_owner)
    for name, approve in (("approve", True), ("reject", False)):
        sp = sub.add_parser(name)
        sp.add_argument("code", help="approval code from the notice, or all")
        sp.set_defaults(fn=cmd_approve, approve=approve)
    r = sub.add_parser("reply")
    r.add_argument("--to", help="inbox message file path from claim")
    r.add_argument("--text", default="")
    r.add_argument("--file", action="append", default=[])
    r.set_defaults(fn=cmd_reply)
    nt = sub.add_parser("notify", help="proactive push to owner private chat")
    nt.add_argument("--text", default="")
    nt.add_argument("--text-file", default="", help="read text from file")
    nt.add_argument("--file", action="append", default=[],
                    help="attachment path (repeatable)")
    nt.set_defaults(fn=cmd_notify)
    a = ap.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    raise SystemExit(main())
