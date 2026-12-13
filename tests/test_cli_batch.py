import io, json, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parents[1] / "src"))
from dingtalk_hook import cli
from dingtalk_hook.queue import FileQueue, Message

def test_claim_all_slim_and_reply_batch(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DINGTALK_HOOK_HOME", str(tmp_path))
    q = FileQueue(tmp_path / "runtime")
    for i in range(2):
        q.enqueue_inbox(Message(platform_msg_id=f"c{i}", text=f"q{i}",
                                conversation_id="conv",
                                session_webhook="https://secret.example/x",
                                robot_code="r"))
    class A: all = True; limit = 20
    assert cli.cmd_claim(A()) == 0
    out = json.loads(capsys.readouterr().out)
    assert len(out["messages"]) == 2
    assert "session_webhook" not in out["messages"][0]["message"]
    items = [{"to": m["path"], "text": "答" + m["message"]["text"]}
             for m in out["messages"]]
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(items)))
    assert cli.cmd_reply_batch(None) == 0
    assert json.loads(capsys.readouterr().out) == {"queued": 2, "replies": 2}
    st = FileQueue(tmp_path / "runtime").stats()
    assert st["inbox"] == {"done": 2} and st["outbox"] == {"pending": 2}

def test_reply_idempotent_and_supersedes_resend(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DINGTALK_HOOK_HOME", str(tmp_path))
    q = FileQueue(tmp_path / "runtime")
    for mid in ("d1", "d2"):  # same group text sent twice while processing
        q.enqueue_inbox(Message(platform_msg_id=mid, text="发一个测试图片",
                                conversation_id="g", conversation_type="group",
                                sender_id="u1", robot_code="r"))
    paths = [str(p) for p, _m in q.claim_inbox_batch()]
    class A:
        text = "图来了"; file = []
    for path in paths:  # both workers reply: second must queue nothing
        a = A(); a.to = path
        assert cli.cmd_reply(a) == 0
    outs = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    assert outs[0]["queued"] == 1 and outs[0]["superseded"] == 1
    assert outs[1] == {"queued": 0, "duplicate": True}
    st = FileQueue(tmp_path / "runtime").stats()
    assert st["inbox"] == {"done": 2} and st["outbox"] == {"pending": 1}
