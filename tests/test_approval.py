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
    assert any("自动批准" in t for t in outbox_texts(q))


def test_other_held_owner_and_sender_notified_not_claimable():
    _d, q, owner = setup()
    handle_inbound(q, owner, msg("owner1", "主人", "你好"))
    r = handle_inbound(q, owner, msg("guest1", "客人", "帮我查下", conv="group"))
    assert r["action"] == "awaiting-approval" and r["owner_notified"]
    assert q.stats()["inbox"].get("awaiting_approval") == 1
    texts = outbox_texts(q)
    assert any("待批准" in t and f"批准 {r['code']}" in t for t in texts)
    assert any("等待主人批准" in t for t in texts)
    claimed = q.claim_inbox_batch()
    assert [m.sender_id for _p, m in claimed] == ["owner1"]  # guest held


def test_owner_approve_code_releases_and_reject_discards():
    _d, q, owner = setup()
    handle_inbound(q, owner, msg("owner1", "主人", "你好"))
    r1 = handle_inbound(q, owner, msg("guest1", "客人", "问题一"))
    r2 = handle_inbound(q, owner, msg("guest2", "客人二", "问题二"))
    r = handle_inbound(q, owner, msg("owner1", "主人", f"批准 {r1['code']}"))
    assert r["action"] == "approved" and r["applied"] == 1
    assert q.stats()["inbox"]["pending"] == 2  # owner hello + released
    assert any("已批准" in t for t in outbox_texts(q))
    r = handle_inbound(q, owner, msg("owner1", "主人", f"拒绝 {r2['code']}"))
    assert r["action"] == "rejected"
    assert q.stats()["inbox"].get("awaiting_approval", 0) == 0


def test_approve_all_and_ambiguous():
    _d, q, owner = setup()
    handle_inbound(q, owner, msg("owner1", "主人", "你好"))
    handle_inbound(q, owner, msg("g1", "客一", "一"))
    handle_inbound(q, owner, msg("g2", "客二", "二"))
    r = handle_inbound(q, owner, msg("owner1", "主人", "批准"))
    assert r["action"] == "approval-ambiguous"
    r = handle_inbound(q, owner, msg("owner1", "主人", "批准全部"))
    assert r["applied"] == 2
    assert q.stats()["inbox"].get("awaiting_approval", 0) == 0


def test_group_first_sender_not_owner():
    _d, q, owner = setup()
    r = handle_inbound(q, owner, msg("g1", "客人", "hi", conv="group"))
    assert r["action"] == "awaiting-approval"
    assert not owner.owner_ids and not r["owner_notified"]


def test_watchdog_stuck_feedback_throttled_no_loop():
    d, q, owner = setup()
    handle_inbound(q, owner, msg("owner1", "主人", "你好"))
    old = msg("owner1", "主人", "卡住的问题")
    old.created_at = time.time() - 1000
    q.enqueue_inbox(old)
    held = msg("g1", "客人", "等批准")
    held.created_at = time.time() - 1000
    handle_inbound(q, owner, held)
    stuck_out = Message(conversation_id="c-owner1", sender_id="owner1",
                        text="发不出的回复", state="failed", attempts=8,
                        next_retry_at=float("inf"), last_error="boom")
    stuck_out.created_at = time.time() - 1000
    q.enqueue_outbox(stuck_out)
    wd = Watchdog(Path(d) / "runtime")
    logs = wd.scan(q, owner)
    assert any("卡住" in x for x in logs)
    assert any("仍待批准" in x for x in logs)
    assert any("发送失败" in x for x in logs)
    n = len(outbox_texts(q))
    assert wd.scan(q, owner) == []  # throttled, and notices don't re-notify
    assert len(outbox_texts(q)) == n
    # after repeat interval it reminds again (not silent forever)
    logs = wd.scan(q, owner, now=time.time() + wd.repeat_s + 1)
    assert logs
