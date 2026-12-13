import json, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parents[1] / "src"))
from dingtalk_hook.dingtalk import (DingTalkClient, chunk_text, detect_control,
                                    parse_inbound, preview_title)
from dingtalk_hook.queue import Message

def test_parse_text_quote_deep():
    m = parse_inbound({
        "msgId": "m1", "msgtype": "text", "conversationType": "2",
        "conversationId": "cid", "senderStaffId": "u1", "senderNick": "luo",
        "text": {"content": "这个呢"}, "isInAtList": True,
        "atUsers": [{"staffId": "bot"}],
        "content": {"isReplyMsg": True, "repliedMsg": {
            "msgId": "m0", "senderNick": "Muse",
            "content": {"preview": {"nested": {"body": "原回答"}}}}}})
    assert m.conversation_type == "group" and m.quoted["text"] == "原回答"

def test_parse_picture_and_file():
    m = parse_inbound({"msgId": "m2", "msgtype": "picture",
                       "conversationType": "1", "conversationId": "c",
                       "content": {"downloadCode": "dc1"}})
    assert m.attachments[0]["kind"] == "image"
    m = parse_inbound({"msgId": "m3", "msgtype": "file",
                       "conversationType": "1", "conversationId": "c",
                       "content": {"downloadCode": "dc2", "fileName": "a.xlsx"}})
    assert m.attachments[0]["name"] == "a.xlsx"

def test_chunk_and_control():
    assert len(chunk_text("x" * 4000)) >= 3
    assert preview_title("# 标题\n正文") == "标题"
    assert detect_control("取消刚才的") == "cancel"
    assert detect_control("补充一下") == "append"
    assert detect_control("正常问题") is None

def fake_transport(calls):
    def t(method, url, body=None, headers=None, files=None):
        calls.append((method, url, body, files))
        if "accessToken" in url: return {"accessToken": "tok", "expireIn": 7200}
        if "gettoken" in url: return {"access_token": "otok", "expires_in": 7200}
        if "media/upload" in url: return {"errcode": 0, "media_id": "@mid"}
        return {"ok": True}
    return t

def test_send_proactive_first_at_and_ids(tmp_path):
    # Proactive first so send response processQueryKey can be cached for
    # later quote resolution; sessionWebhook (no id) is fallback only.
    calls = []
    def t(method, url, body=None, headers=None, files=None):
        calls.append((method, url, body, files))
        if "accessToken" in url: return {"accessToken": "tok", "expireIn": 7200}
        return {"processQueryKey": "pqk1"}
    c = DingTalkClient("k", "s", transport=t)
    m = Message(text="回答", conversation_type="group", conversation_id="cid",
                sender_id="u1", session_webhook="https://oapi.dingtalk.com/robot/sendBySession?session=x")
    res = c.send(m)
    body = calls[-1][2]
    assert "groupMessages/send" in calls[-1][1]
    assert body["atUserIds"] == ["u1"] and res["msg_ids"] == ["pqk1"]

def test_send_session_webhook_fallback(tmp_path):
    calls = []
    def t(method, url, body=None, headers=None, files=None):
        calls.append((method, url, body, files))
        if "accessToken" in url: return {"accessToken": "tok", "expireIn": 7200}
        if "groupMessages" in url: raise RuntimeError("proactive down")
        return {"errcode": 0}
    c = DingTalkClient("k", "s", transport=t)
    m = Message(text="回答", conversation_type="group", conversation_id="cid",
                sender_id="u1", session_webhook="https://oapi.dingtalk.com/robot/sendBySession?session=x")
    c.send(m)
    body = calls[-1][2]
    assert body["at"]["atUserIds"] == ["u1"] and "@u1" in body["markdown"]["text"]

def test_send_file_proactive(tmp_path):
    f = tmp_path / "报告.xlsx"; f.write_bytes(b"123")
    calls = []
    c = DingTalkClient("k", "s", transport=fake_transport(calls))
    m = Message(text="", conversation_type="private", sender_id="u1",
                robot_code="rc", attachments=[{"kind": "file", "path": str(f), "name": "报告.xlsx"}])
    c.send(m)
    send = [x for x in calls if "batchSend" in x[1]][0]
    assert send[2]["msgKey"] == "sampleFile"
    assert json.loads(send[2]["msgParam"])["mediaId"] == "@mid"

def test_send_image_previewable_by_default(tmp_path):
    # sampleFile images arrive non-previewable on a real device; default
    # must be sampleImageMsg with photoURL=media_id.
    f = tmp_path / "图.png"; f.write_bytes(b"\x89PNG")
    calls = []
    c = DingTalkClient("k", "s", transport=fake_transport(calls))
    m = Message(text="", conversation_type="private", sender_id="u1",
                robot_code="rc", attachments=[{"kind": "image", "path": str(f), "name": "图.png"}])
    c.send(m)
    send = [x for x in calls if "batchSend" in x[1]][0]
    assert send[2]["msgKey"] == "sampleImageMsg"
    assert json.loads(send[2]["msgParam"])["photoURL"] == "@mid"

def test_expired_webhook_falls_back():
    calls = []
    c = DingTalkClient("k", "s", transport=fake_transport(calls))
    m = Message(text="hi", conversation_type="private", sender_id="u1",
                session_webhook="https://oapi.dingtalk.com/x",
                session_webhook_expired_at=1)
    c.send(m)
    assert any("batchSend" in x[1] for x in calls)

def test_parse_quote_nested_richtext_picture():
    # Quote buried in richText list, quoted msg is a picture with downloadCode
    m = parse_inbound({
        "msgId": "m9", "msgtype": "richText", "conversationType": "1",
        "conversationId": "c", "senderStaffId": "u1",
        "content": {"richText": [
            {"text": "你能看到这个图片吗"},
            {"isReplyMsg": True, "repliedMsg": {
                "msgId": "m0", "msgType": "picture", "senderNick": "luo",
                "content": {"downloadCode": "dcq"}}}]}})
    assert m.quoted and m.quoted["attachments"][0]["download_code"] == "dcq"
    assert "keys" in m.raw and "content_keys" in m.raw

def test_parse_quote_json_string_content():
    m = parse_inbound({
        "msgId": "m10", "msgtype": "text", "conversationType": "1",
        "conversationId": "c", "text": {"content": "这个呢"},
        "content": json.dumps({"repliedMsg": {
            "msgId": "m0", "content": {"content": "原文字"}}})})
    assert m.quoted["text"] == "原文字"

def test_send_group_image_ats_asker(tmp_path):
    # Group text @'d the asker but the image segment didn't, and the
    # image never showed in the group (real device 2026-12-12).
    f = tmp_path / "图.png"; f.write_bytes(b"\x89PNG")
    calls = []
    c = DingTalkClient("k", "s", transport=fake_transport(calls))
    m = Message(text="", conversation_type="group", conversation_id="cid",
                sender_id="u1", robot_code="rc",
                attachments=[{"kind": "image", "path": str(f), "name": "图.png"}])
    c.send(m)
    send = [x for x in calls if "groupMessages/send" in x[1]][0]
    assert send[2]["msgKey"] == "sampleImageMsg"
    assert send[2]["atUserIds"] == ["u1"]
    assert json.loads(send[2]["msgParam"])["photoURL"] == "@mid"

def test_send_errcode_in_200_raises(tmp_path):
    # oapi-style errcode in an HTTP 200 body must not be marked sent.
    def t(method, url, body=None, headers=None, files=None):
        if "accessToken" in url: return {"accessToken": "tok", "expireIn": 7200}
        return {"errcode": 40035, "errmsg": "bad param"}
    c = DingTalkClient("k", "s", transport=t)
    m = Message(text="hi", conversation_type="group", conversation_id="cid",
                sender_id="u1")
    try:
        c.send(m)
        raise AssertionError("should have raised")
    except RuntimeError as e:
        assert "40035" in str(e)
