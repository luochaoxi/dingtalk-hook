"""DingTalk Stream inbound parsing + outbound payload/client.

Facts sourced in research-dingtalk.md. Outbound native quote-reply has no
reliable official field, so quote is rendered as excerpt + @ asker.
Local images: upload media then sampleImageMsg with photoURL=media_id so
DingTalk renders a preview (sampleFile arrives as a non-previewable file,
confirmed on a real device 2026-12-12). Set image_via_file=True
(DINGTALK_IMAGE_VIA_FILE=1) to fall back to the file route.
"""
from __future__ import annotations

import json
import mimetypes
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from .msgcache import extract_send_ids
from .queue import Message

API = "https://api.dingtalk.com"
OAPI = "https://oapi.dingtalk.com"


# ---------- quote deep search (restored MuseConnect lesson) ----------
def _json_maybe(v: Any) -> Any:
    if isinstance(v, str) and v.strip()[:1] in "{[":
        try:
            return json.loads(v)
        except Exception:
            return v
    return v


def _deep_replied_text(obj: Any, depth: int = 0) -> str:
    if depth > 6:
        return ""
    obj = _json_maybe(obj)
    if isinstance(obj, dict):
        for k in ("content", "text", "body", "preview", "title"):
            v = _json_maybe(obj.get(k))
            if isinstance(v, str) and v.strip():
                # avoid returning the outer message text itself is caller's job
                return v.strip()
            if isinstance(v, (dict, list)):
                t = _deep_replied_text(v, depth + 1)
                if t:
                    return t
        for v in obj.values():
            t = _deep_replied_text(v, depth + 1)
            if t:
                return t
    elif isinstance(obj, list):
        for v in obj:
            t = _deep_replied_text(v, depth + 1)
            if t:
                return t
    return ""


QUOTE_KEYS = ("repliedMsg", "replyMsg", "quotedMsg", "quoteMessage", "quote")


def _quote_candidates(obj: Any, out: list[Any], depth: int = 0) -> None:
    """Recursively find quote objects anywhere in the payload.

    Real-device quote payloads (2026-12-12) arrived with quoted=None under
    the old payload/content/text-only search, and raw was discarded, so the
    exact nesting is unknown. Walk everything (incl. JSON strings and
    richText lists) instead of guessing one location.
    """
    if depth > 6:
        return
    obj = _json_maybe(obj)
    if isinstance(obj, dict):
        for k in QUOTE_KEYS:
            if obj.get(k):
                out.append(obj[k])
        for v in obj.values():
            _quote_candidates(v, out, depth + 1)
    elif isinstance(obj, list):
        for v in obj:
            _quote_candidates(v, out, depth + 1)


def extract_quote(payload: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Find quoted message in known keys, nested anywhere, or deep."""
    candidates: list[Any] = []
    _quote_candidates(payload, candidates)
    # Quote callbacks carry only ids, no original text (real device
    # 2026-12-12): repliedMsg.msgId + top-level originalMsgId /
    # originalProcessQueryKey. Keep every id for cache lookup.
    top_ids = [payload.get(k) for k in
               ("originalMsgId", "originalProcessQueryKey")]
    for c in candidates:
        c = _json_maybe(c)
        if isinstance(c, dict):
            text = _deep_replied_text(c.get("content") or c)
            atts = extract_attachments(c)
            ids = [c.get(k) for k in ("msgId", "msg_id", "processQueryKey",
                                      "openMsgId")] + top_ids
            ids = list(dict.fromkeys(i for i in ids if i))
            return {
                "msg_id": ids[0] if ids else "",
                "msg_ids": ids,
                "sender_name": c.get("senderNick") or c.get("senderName") or "",
                "text": text,
                "attachments": atts,
            }
        if isinstance(c, str) and c.strip():
            return {"msg_id": "", "msg_ids": [i for i in top_ids if i],
                    "sender_name": "", "text": c.strip(), "attachments": []}
    return None


def extract_attachments(payload: dict[str, Any]) -> list[dict[str, Any]]:
    atts: list[dict[str, Any]] = []
    msgtype = (payload.get("msgtype") or payload.get("msgType") or "").lower()
    content = payload.get("content") or {}
    if isinstance(content, str):
        content = _json_maybe(content)
        if not isinstance(content, dict):
            content = {}
    kind_map = {"picture": "image", "image": "image", "file": "file",
                "audio": "voice", "video": "video"}
    if msgtype in kind_map and content.get("downloadCode"):
        atts.append({"kind": kind_map[msgtype],
                     "download_code": content["downloadCode"],
                     "name": content.get("fileName") or "",
                     "duration_ms": content.get("duration") or 0})
    # richText pictures
    rich = content.get("richText") or payload.get("richText") or []
    if isinstance(rich, list):
        for el in rich:
            if isinstance(el, dict):
                pic = el.get("picture") or el
                if isinstance(pic, dict) and pic.get("downloadCode"):
                    atts.append({"kind": "image",
                                 "download_code": pic["downloadCode"],
                                 "name": "", "duration_ms": 0})
    return atts


def parse_inbound(payload: dict[str, Any]) -> Message:
    msgtype = (payload.get("msgtype") or "").lower()
    content = payload.get("content") or {}
    if isinstance(content, str):
        content = _json_maybe(content) or {}
    text = ""
    if msgtype == "text":
        text = ((payload.get("text") or {}).get("content") or "").strip()
    elif msgtype == "richtext":
        parts = []
        for el in (content.get("richText") or []):
            if isinstance(el, dict) and el.get("text"):
                parts.append(el["text"])
        text = "\n".join(parts).strip()
    elif msgtype == "audio":
        text = (content.get("recognition") or "").strip()
    if not text and isinstance(content, dict):
        text = (content.get("content") or content.get("text") or "")
        if not isinstance(text, str):
            text = ""
    # strip leading @bot mention text conservatively
    at_ids = [u.get("staffId") or u.get("dingtalkId") or ""
              for u in (payload.get("atUsers") or []) if isinstance(u, dict)]
    return Message(
        platform_msg_id=payload.get("msgId") or "",
        conversation_id=payload.get("conversationId") or "",
        conversation_type="group" if str(payload.get("conversationType")) == "2" else "private",
        sender_id=payload.get("senderStaffId") or payload.get("senderId") or "",
        sender_name=payload.get("senderNick") or "",
        text=text.strip(),
        attachments=extract_attachments(payload),
        at_user_ids=[a for a in at_ids if a],
        quoted=extract_quote(payload),
        session_webhook=payload.get("sessionWebhook") or "",
        session_webhook_expired_at=int(payload.get("sessionWebhookExpiredTime") or 0),
        robot_code=payload.get("robotCode") or "",
        # Structural keys only (no values/webhook/downloadCode): enough to
        # diagnose unknown quote nesting from a real callback, which the
        # old msgtype-only raw made impossible.
        raw={"msgtype": msgtype, "isInAtList": bool(payload.get("isInAtList")),
             "keys": sorted(payload.keys()),
             "content_keys": sorted(content.keys()) if isinstance(content, dict) else [],
             "text_keys": sorted((payload.get("text") or {}).keys())
             if isinstance(payload.get("text"), dict) else []},
    )


# ---------- interjection / control ----------
CONTROL_PATTERNS = [
    ("cancel", re.compile(r"^\s*(取消|停下|别做了|不用了|cancel|stop)", re.I)),
    ("correct", re.compile(r"^\s*(更正|改一下|不是|错了|correction)", re.I)),
    ("append", re.compile(r"^\s*(补充|另外|还有|append)", re.I)),
    ("urgent", re.compile(r"^\s*(紧急|urgent|asap)", re.I)),
]


def detect_control(text: str) -> Optional[str]:
    for name, pat in CONTROL_PATTERNS:
        if pat.search(text or ""):
            return name
    return None


# ---------- outbound ----------
def chunk_text(text: str, limit: int = 1800) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks, cur = [], ""
    for para in text.split("\n"):
        piece = para + "\n"
        while len(piece) > limit:
            if cur:
                chunks.append(cur); cur = ""
            chunks.append(piece[:limit]); piece = piece[limit:]
        if len(cur) + len(piece) > limit:
            chunks.append(cur); cur = piece
        else:
            cur += piece
    if cur.strip():
        chunks.append(cur)
    return [c for c in chunks if c.strip()]


def preview_title(text: str, limit: int = 60) -> str:
    for line in (text or "").splitlines():
        line = line.strip().lstrip("#").strip()
        if line:
            return line[:limit]
    return "回复"


def render_quote_prefix(quoted: Optional[dict[str, Any]]) -> str:
    if not quoted or quoted.get("cache_miss"):
        return ""
    who = quoted.get("sender_name") or "原消息"
    excerpt = (quoted.get("text") or "").strip().replace("\n", " ")[:120]
    if not excerpt and quoted.get("attachments"):
        kinds = ",".join(a.get("kind", "附件") for a in quoted["attachments"])
        excerpt = f"[{kinds}]"
    if not excerpt:
        return ""
    return f"> {who}：{excerpt}\n\n"


class DingTalkClient:
    """HTTP client with injectable transport for tests (no creds in code)."""

    def __init__(self, app_key: str = "", app_secret: str = "",
                 transport: Optional[Callable[..., Any]] = None,
                 image_via_file: bool = False):
        self.app_key, self.app_secret = app_key, app_secret
        self.transport = transport or self._urllib
        self.image_via_file = image_via_file
        self._token, self._token_exp = "", 0.0
        self._oapi_token, self._oapi_exp = "", 0.0

    def _urllib(self, method: str, url: str, body: Any = None,
                headers: Optional[dict] = None, files: Any = None) -> Any:
        data, hdrs = None, dict(headers or {})
        if files:
            # minimal multipart
            boundary = "----dingtalkhook"
            fname, blob, mime = files
            data = (f"--{boundary}\r\nContent-Disposition: form-data; "
                    f'name="media"; filename="{fname}"\r\n'
                    f"Content-Type: {mime}\r\n\r\n").encode() + blob + \
                   f"\r\n--{boundary}--\r\n".encode()
            hdrs["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        elif body is not None:
            data = json.dumps(body, ensure_ascii=False).encode()
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            # Surface DingTalk's error body (code/message) instead of a
            # bare HTTPError; a rejected group image must not look sent.
            detail = ""
            try:
                body = json.loads(e.read() or b"{}")
                detail = str(body.get("code") or body.get("errcode") or "") \
                    + " " + str(body.get("message") or body.get("errmsg") or "")
            except Exception:
                pass
            raise RuntimeError(f"HTTP {e.code} {detail.strip()}") from e

    def token(self) -> str:
        if self._token and time.time() < self._token_exp - 300:
            return self._token
        r = self.transport("POST", f"{API}/v1.0/oauth2/accessToken",
                           {"appKey": self.app_key, "appSecret": self.app_secret})
        self._token = r["accessToken"]
        self._token_exp = time.time() + int(r.get("expireIn") or 7200)
        return self._token

    def _hdr(self) -> dict:
        return {"x-acs-dingtalk-access-token": self.token()}

    def download_url(self, download_code: str, robot_code: str) -> str:
        r = self.transport("POST", f"{API}/v1.0/robot/messageFiles/download",
                           {"downloadCode": download_code, "robotCode": robot_code},
                           headers=self._hdr())
        return r.get("downloadUrl") or r.get("url") or ""

    def upload_media(self, path: str, kind: str = "file") -> str:
        p = Path(path)
        mime = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
        # oapi token (separate cache; reuse app creds via gettoken)
        if not (self._oapi_token and time.time() < self._oapi_exp - 300):
            r = self.transport(
                "GET", f"{OAPI}/gettoken?appkey={self.app_key}&appsecret={self.app_secret}")
            self._oapi_token = r.get("access_token") or ""
            self._oapi_exp = time.time() + int(r.get("expires_in") or 7200)
        r = self.transport(
            "POST", f"{OAPI}/media/upload?access_token={self._oapi_token}&type={kind}",
            files=(p.name, p.read_bytes(), mime))
        if r.get("errcode") not in (0, None) or not r.get("media_id"):
            raise RuntimeError(f"media upload failed: {r}")
        return r["media_id"]

    def emotion(self, msg: Message, text: str = "🤔思考中", recall: bool = False) -> Any:
        path = "recall" if recall else "reply"
        return self.transport("POST", f"{API}/v1.0/robot/emotion/{path}", {
            "robotCode": msg.robot_code or self.app_key,
            "openMsgId": msg.platform_msg_id,
            "openConversationId": msg.conversation_id,
            "emotionType": 2, "emotionName": text,
            "textEmotion": {"emotionId": "2659900", "emotionName": text,
                            "text": text, "backgroundId": "im_bg_1"},
        }, headers=self._hdr())

    def _session_ok(self, msg: Message) -> bool:
        if not msg.session_webhook:
            return False
        host = urlparse(msg.session_webhook).hostname or ""
        if host not in ("oapi.dingtalk.com", "api.dingtalk.com"):
            return False
        if msg.session_webhook_expired_at:
            return time.time() * 1000 < msg.session_webhook_expired_at - 300_000
        return True

    def send(self, msg: Message) -> dict[str, Any]:
        """Send one outbox segment. Attachments go via proactive API."""
        atts = msg.attachments or []
        results = []
        text = render_quote_prefix(msg.quoted) + (msg.text or "")
        if text.strip():
            results.append(self._send_text(msg, text))
        for att in atts:
            results.append(self._send_attachment(msg, att))
        return {"results": results, "msg_ids": extract_send_ids(results)}

    def _send_text(self, msg: Message, text: str) -> Any:
        at_ids = msg.at_user_ids or (
            [msg.sender_id] if msg.conversation_type == "group" and msg.sender_id else [])
        # Proactive API first: its response carries processQueryKey, which
        # the quote callback returns as originalProcessQueryKey, so the
        # sent original can be cached by id and quoted back later.
        # sessionWebhook returns no id; keep it as fallback only.
        can_proactive = bool((msg.robot_code or self.app_key) and
                             (msg.conversation_id if msg.conversation_type == "group"
                              else msg.sender_id))
        if can_proactive:
            try:
                return self._proactive(msg, "sampleMarkdown",
                                       {"title": preview_title(text), "text": text},
                                       at_ids)
            except Exception:
                if not self._session_ok(msg):
                    raise
        if self._session_ok(msg):
            body_text = text
            for uid in at_ids:
                if f"@{uid}" not in body_text:
                    body_text = f"@{uid} " + body_text
            return self._check(self.transport("POST", msg.session_webhook, {
                "msgtype": "markdown",
                "markdown": {"title": preview_title(text), "text": body_text},
                "at": {"atUserIds": at_ids, "isAtAll": False},
            }))
        return self._proactive(msg, "sampleMarkdown",
                               {"title": preview_title(text), "text": text}, at_ids)

    @staticmethod
    def _check(result: Any) -> Any:
        """oapi/sessionWebhook report errors as errcode in an HTTP 200
        body; unchecked, a rejected send was marked sent."""
        if isinstance(result, dict):
            err = result.get("errcode")
            if err not in (0, None):
                raise RuntimeError(
                    f"dingtalk errcode {err}: {result.get('errmsg', '')}")
        return result

    def _send_attachment(self, msg: Message, att: dict[str, Any]) -> Any:
        path = att.get("path") or ""
        kind = att.get("kind") or "file"
        if att.get("media_id"):
            media_id = att["media_id"]
        elif path:
            media_id = self.upload_media(path, "image" if kind == "image" else "file")
        else:
            raise RuntimeError("attachment has no path/media_id")
        name = att.get("name") or (Path(path).name if path else "file")
        # @ the asker on group media too (text did, image didn't, and
        # the group image never showed, 2026-12-12).
        at_ids = msg.at_user_ids or (
            [msg.sender_id] if msg.conversation_type == "group"
            and msg.sender_id else [])
        if kind == "image" and not self.image_via_file:
            return self._proactive(msg, "sampleImageMsg",
                                   {"photoURL": media_id}, at_ids)
        ext = Path(name).suffix.lstrip(".").lower() or "bin"
        return self._proactive(msg, "sampleFile",
                               {"mediaId": media_id, "fileName": name,
                                "fileType": ext}, at_ids)

    def _proactive(self, msg: Message, msg_key: str, param: dict,
                   at_ids: list[str]) -> Any:
        robot = msg.robot_code or self.app_key
        if msg.conversation_type == "group":
            body: dict[str, Any] = {
                "robotCode": robot, "openConversationId": msg.conversation_id,
                "msgKey": msg_key, "msgParam": json.dumps(param, ensure_ascii=False)}
            if at_ids:
                body["atUserIds"] = at_ids
            return self._check(self.transport(
                "POST", f"{API}/v1.0/robot/groupMessages/send",
                body, headers=self._hdr()))
        return self._check(self.transport(
            "POST", f"{API}/v1.0/robot/oToMessages/batchSend", {
                "robotCode": robot, "userIds": [msg.sender_id],
                "msgKey": msg_key,
                "msgParam": json.dumps(param, ensure_ascii=False),
            }, headers=self._hdr()))
