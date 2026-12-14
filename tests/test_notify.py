import json, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parents[1] / "src"))
from dingtalk_hook import cli
from dingtalk_hook.approval import OwnerStore
from dingtalk_hook.queue import FileQueue

def _seed_owner(tmp_path):
    o = OwnerStore(tmp_path / "runtime")
    o.data = {"owner_ids": ["owner1"], "source": "test",
              "notify": {"sender_id": "owner1", "conversation_id": "conv1",
                         "conversation_type": "private", "robot_code": "r",
                         "session_webhook": "", "session_webhook_expired_at": 0}}
    o.save()

class A:
    text = ""; text_file = ""; file = []

def test_notify_text_queues_to_owner(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DINGTALK_HOOK_HOME", str(tmp_path))
    _seed_owner(tmp_path)
    a = A(); a.text = "主动推送测试"; a.file = []
    assert cli.cmd_notify(a) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["queued"] == 1 and out["turn"].startswith("proactive-")
    q = FileQueue(tmp_path / "runtime")
    msgs = [m for _p, m in q._list("outbox")]
    assert len(msgs) == 1 and msgs[0].text == "主动推送测试"
    assert msgs[0].sender_id == "owner1"
    assert msgs[0].conversation_type == "private"
    assert msgs[0].raw == {"notify": "proactive"}

def test_notify_text_file_and_attachment(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DINGTALK_HOOK_HOME", str(tmp_path))
    _seed_owner(tmp_path)
    tf = tmp_path / "msg.txt"; tf.write_text("长文本" * 1000)
    att = tmp_path / "报告.xlsx"; att.write_bytes(b"x")
    a = A(); a.text = ""; a.text_file = str(tf); a.file = [str(att)]
    assert cli.cmd_notify(a) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["queued"] >= 3  # chunked text + 1 attachment
    msgs = sorted((m for _p, m in FileQueue(tmp_path / "runtime")._list("outbox")),
                  key=lambda m: m.seq)
    assert msgs[-1].attachments[0]["name"] == "报告.xlsx"
    assert [m.seq for m in msgs] == list(range(len(msgs)))

def test_notify_no_owner_and_empty(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DINGTALK_HOOK_HOME", str(tmp_path))
    a = A(); a.text = "hi"; a.file = []
    assert cli.cmd_notify(a) == 2  # owner unknown yet
    _seed_owner(tmp_path)
    a.text = "  "
    assert cli.cmd_notify(a) == 2  # empty
    a.text = ""; a.file = [str(tmp_path / "nope.png")]
    assert cli.cmd_notify(a) == 2  # missing attachment
    assert FileQueue(tmp_path / "runtime").stats()["outbox"] == {}
