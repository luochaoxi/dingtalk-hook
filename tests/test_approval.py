import sys, tempfile, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from dingtalk_hook.approval import OwnerStore, Watchdog, handle_inbound
from dingtalk_hook.queue import FileQueue, Message


def setup():
    d = tempfile.mkdtemp()
    q = FileQueue(Path(d) / "runtime")
    return d, q, OwnerStore(Path(d) / "runtime")


def msg(sender, name, text, conv="private", mid=None):
    return Message(platform_msg_id=mid or f"m-{sender}-{text}",
                   conversation_id=f"c-{sender}", conversation_type=conv,
                   sender_id=sender, sender_name=name, text=text,
                   robot_code="r")


def outbox_texts(q):
    return [m.text for _p, m in q._list("outbox")]


def test_first_private_registers_owner_then_auto_approved():
    _d, q, owner = setup()
    r = handle_inbound(q, owner, msg("owner1", "主人", "你好"))
    assert r["action"] == "owner-registered" and r["queued_for_worker"]
    r = handle_inbound(q, owner, msg("owner1", "主人", "再来一条"))
    assert r["action"] == "owner-auto-approved"
    assert q.stats()["inbox"]["pending"] == 2
    assert any("所有人消息自动处理" in t for t in outbox_texts(q))


def test_other_auto_processed_claimable_no_approval_notice():
    # 2026-12-14: others no longer wait per-message for owner approval.
    _d, q, owner = setup()
    handle_inbound(q, owner, msg("owner1", "主人", "你好"))
    r = handle_inbound(q, owner, msg("guest1", "客人", "帮我查下", conv="group"))
    assert r["action"] == "auto-approved" and r["queued_for_worker"]
    assert q.stats()["inbox"].get("awaiting_approval", 0) == 0
    assert q.stats()["inbox"]["pending"] == 2
    texts = outbox_texts(q)
    assert not any("待批准" in t or "等待主人批准" in t for t in texts)
    claimed = q.claim_inbox_batch()
    assert [m.sender_id for _p, m in claimed] == ["owner1", "guest1"]


def test_bare_approve_with_nothing_held_replies_not_queued():
    # Known stuck bug: bare 批准 with awaiting=0 fell into inbox.
    _d, q, owner = setup()
    handle_inbound(q, owner, msg("owner1", "主人", "你好"))
    for text in ("批准", "拒绝", "批准全部", "批准 abc123"):
        r = handle_inbound(q, owner, msg("owner1", "主人", text,
                                         mid=f"cmd-{text}"))
        assert r["action"] == "approval-none" and not r["queued_for_worker"]
    assert q.stats()["inbox"]["pending"] == 1  # only the hello
    assert outbox_texts(q).count("现在没有待批准的消息") == 4


def test_legacy_awaiting_released_to_pending():
    _d, q, owner = setup()
    handle_inbound(q, owner, msg("owner1", "主人", "你好"))
    held = msg("guest1", "客人", "旧的待批准")
    held.state = "awaiting_approval"
    q.enqueue_inbox(held)
    handle_inbound(q, owner, msg("guest2", "客人二", "新消息"))
    assert q.stats()["inbox"].get("awaiting_approval", 0) == 0
    assert q.stats()["inbox"]["pending"] == 3


def test_group_first_sender_not_owner_but_processed():
    _d, q, owner = setup()
    r = handle_inbound(q, owner, msg("g1", "客人", "hi", conv="group"))
    assert r["action"] == "auto-approved" and r["queued_for_worker"]
    assert not owner.owner_ids


def test_watchdog_stuck_feedback_throttled_no_loop():
    d, q, owner = setup()
    handle_inbound(q, owner, msg("owner1", "主人", "你好"))
    old = msg("owner1", "主人", "卡住的问题")
    old.created_at = time.time() - 1000
    q.enqueue_inbox(old)
    held = msg("g1", "客人", "旧待批准")
    held.created_at = time.time() - 1000
    held.state = "awaiting_approval"
    q.enqueue_inbox(held)
    stuck_out = Message(conversation_id="c-owner1", sender_id="owner1",
                        text="发不出的回复", state="failed", attempts=8,
                        next_retry_at=float("inf"), last_error="boom")
    stuck_out.created_at = time.time() - 1000
    q.enqueue_outbox(stuck_out)
    wd = Watchdog(Path(d) / "runtime")
    logs = wd.scan(q, owner)
    assert any("卡住" in x for x in logs)
    assert not any("仍待批准" in x for x in logs)
    assert q.stats()["inbox"].get("awaiting_approval", 0) == 0  # released
    assert any("发送失败" in x for x in logs)
    n = len(outbox_texts(q))
    assert wd.scan(q, owner) == []  # throttled, and notices don't re-notify
    assert len(outbox_texts(q)) == n
    # after repeat interval it reminds again (not silent forever)
    logs = wd.scan(q, owner, now=time.time() + wd.repeat_s + 1)
    assert logs
