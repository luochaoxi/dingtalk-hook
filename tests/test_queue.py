import sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parents[1] / "src"))
from dingtalk_hook.queue import FileQueue, Message

def test_dedup(tmp_path):
    q = FileQueue(tmp_path)
    m = Message(platform_msg_id="a1", text="hi")
    assert q.enqueue_inbox(m)
    assert not q.enqueue_inbox(Message(platform_msg_id="a1", text="dup"))

def test_seq_order_and_late_resend(tmp_path):
    q = FileQueue(tmp_path)
    for seq, txt in [(0, "first"), (1, "second"), (2, "late-final")]:
        q.enqueue_outbox(Message(turn_id="t1", seq=seq, text=txt,
                                 conversation_id="c1"))
    p, m = q.claim_outbox(); assert m.text == "first"
    q.finish(p, m, ok=False, error="boom")  # retryable, backoff
    # seq1 must not jump ahead of failed seq0 while backoff pending?
    # claim returns None or seq0 after forcing due:
    m.next_retry_at = 0; q._rewrite(p, m)
    p2, m2 = q.claim_outbox(); assert m2.text == "first"  # resend first
    q.finish(p2, m2, ok=True)
    p3, m3 = q.claim_outbox(); assert m3.text == "second"
    q.finish(p3, m3, ok=True)
    p4, m4 = q.claim_outbox(); assert m4.text == "late-final"

def test_stuck_sending_reclaimed(tmp_path):
    q = FileQueue(tmp_path)
    q.enqueue_outbox(Message(text="x"))
    p, m = q.claim_outbox()
    m.updated_at = time.time() - 9999; q._rewrite(p, m)
    # _rewrite bumps updated_at; simulate stuck by editing file directly
    import json
    d = json.loads(p.read_text()); d["updated_at"] = time.time() - 9999
    p.write_text(json.dumps(d))
    p2, m2 = q.claim_outbox(lease_s=300)
    assert m2 is not None and m2.attempts == 2

def test_claim_batch_and_prune(tmp_path):
    q = FileQueue(tmp_path)
    for i in range(3):
        q.enqueue_inbox(Message(platform_msg_id=f"b{i}", text=f"m{i}"))
    got = q.claim_inbox_batch()
    assert [m.text for _, m in got] == ["m0", "m1", "m2"]
    assert q.claim_inbox_batch() == []  # all processing, no double-claim
    for p, m in got:
        q.finish(p, m, ok=True)
    assert q.prune(days=7) == 0       # fresh done kept
    assert q.prune(days=-1) == 3      # past cutoff drops finished
    assert q.stats()["inbox"] == {}

def test_outbox_enqueue_dedup_and_supersede(tmp_path):
    q = FileQueue(tmp_path)
    m = Message(turn_id="t9", seq=0, text="答", conversation_id="c",
                conversation_type="group", sender_id="u1")
    p1 = q.enqueue_outbox(m)
    p2 = q.enqueue_outbox(Message(turn_id="t9", seq=0, text="答",
                                  conversation_id="c",
                                  conversation_type="group", sender_id="u1"))
    assert p1 == p2 and q.stats()["outbox"] == {"pending": 1}
    # identical resend superseded once original answered
    q.enqueue_inbox(Message(platform_msg_id="s1", text="发图",
                            conversation_id="c", sender_id="u1"))
    q.enqueue_inbox(Message(platform_msg_id="s2", text="发图",
                            conversation_id="c", sender_id="u1"))
    got = q.claim_inbox_batch()
    src = got[0][1]
    assert q.supersede_duplicates(src) == 1
    states = sorted(m.state for _p, m in q._list("inbox"))
    assert states == ["done", "processing"]
