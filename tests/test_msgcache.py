import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parents[1] / "src"))
from dingtalk_hook.dingtalk import parse_inbound, render_quote_prefix
from dingtalk_hook.msgcache import MessageCache, extract_send_ids


def test_quote_id_only_resolves_from_cache(tmp_path):
    mc = MessageCache(tmp_path)
    # outbound original cached under processQueryKey returned by send API
    mc.remember(["pqk1"], "机器人原回答", "Muse", direction="outbound")
    # inbound original cached under platform msg_id
    mc.remember("msg-user-1", "用户原话", "luo", direction="inbound")
    # real-device shape: repliedMsg only msgId, top-level original ids
    m = parse_inbound({
        "msgId": "m2", "msgtype": "text", "conversationType": "1",
        "conversationId": "c", "senderNick": "luo",
        "originalMsgId": "msgX", "originalProcessQueryKey": "pqk1",
        "text": {"content": "这个引用是什么", "isReplyMsg": True,
                 "repliedMsg": {"msgId": "msgY"}}})
    assert m.quoted["text"] == "" and "pqk1" in m.quoted["msg_ids"]
    mc.resolve_quote(m.quoted)
    assert m.quoted["text"] == "机器人原回答"
    assert m.quoted["resolved_from_cache"] is True
    m2 = parse_inbound({
        "msgId": "m3", "msgtype": "text", "conversationType": "1",
        "text": {"content": "呢", "isReplyMsg": True,
                 "repliedMsg": {"msgId": "msg-user-1"}}})
    mc.resolve_quote(m2.quoted)
    assert m2.quoted["text"] == "用户原话" and m2.quoted["sender_name"] == "luo"


def test_quote_cache_miss_placeholder(tmp_path):
    mc = MessageCache(tmp_path)
    q = {"msg_id": "nope", "msg_ids": ["nope"], "text": "",
         "sender_name": "", "attachments": []}
    mc.resolve_quote(q)
    assert q["text"] == "[原消息内容未提供]" and q["cache_miss"] is True
    assert render_quote_prefix(q) == ""  # placeholder not echoed to user


def test_extract_send_ids_nested():
    r = {"results": [{"processQueryKey": "pqk"}, {"errcode": 0},
                     {"data": {"msgId": "m9"}}]}
    assert extract_send_ids(r) == ["pqk", "m9"]
