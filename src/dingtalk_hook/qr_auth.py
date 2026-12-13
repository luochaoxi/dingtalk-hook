"""DingTalk QR device-flow bot creation (dsh-im / official connector flow).

init -> begin -> poll against https://oapi.dingtalk.com/app/registration/*
Credentials are written only to a local .env (0600), never printed.
"""
from __future__ import annotations

import json
import os
import time
import urllib.request
from pathlib import Path

BASE = os.environ.get("DINGTALK_REGISTRATION_BASE_URL",
                      "https://oapi.dingtalk.com").rstrip("/")
SOURCE = os.environ.get("DINGTALK_REGISTRATION_SOURCE", "DING_DWS_CLAW")


class RegistrationError(RuntimeError):
    pass


def _post(path: str, payload: dict, timeout: float = 15) -> dict:
    req = urllib.request.Request(
        BASE + path, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json",
                 "Accept": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode())
    except Exception as e:  # network / http / json
        raise RegistrationError(f"{path} request failed: {type(e).__name__}") from e
    if not isinstance(data, dict) or int(data.get("errcode") or 0) != 0:
        # errcode/errmsg are not credentials; safe to surface
        raise RegistrationError(
            f"{path} rejected errcode={data.get('errcode') if isinstance(data, dict) else '?'} "
            f"errmsg={str(data.get('errmsg', ''))[:120] if isinstance(data, dict) else ''}")
    return data


def begin() -> dict:
    nonce = str(_post("/app/registration/init", {"source": SOURCE})
                .get("nonce", "")).strip()
    if not nonce:
        raise RegistrationError("init response missing nonce")
    d = _post("/app/registration/begin", {"nonce": nonce})
    device_code = str(d.get("device_code", "")).strip()
    url = str(d.get("verification_uri_complete", "")).strip()
    if not device_code or not url:
        raise RegistrationError("begin response missing device_code/verification_uri_complete")
    expires_in = int(d.get("expires_in") or 7200)
    interval = max(1, int(d.get("interval") or 5))
    return {"device_code": device_code, "verification_url": url,
            "expires_in": expires_in, "interval": interval,
            "expires_at": time.time() + expires_in}


def poll_once(device_code: str) -> dict:
    d = _post("/app/registration/poll", {"device_code": device_code})
    return {"status": str(d.get("status", "")).strip().upper() or "UNKNOWN",
            "client_id": str(d.get("client_id", "")).strip(),
            "client_secret": str(d.get("client_secret", "")).strip(),
            "fail_reason": str(d.get("fail_reason", "")).strip()[:200]}


def render_qr_png(url: str, out: Path) -> Path:
    try:
        import qrcode  # pip install qrcode[pil]
    except ImportError as e:
        raise RegistrationError("缺少 qrcode：pip install 'qrcode[pil]'") from e
    img = qrcode.make(url, box_size=12, border=4)
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(str(out))
    return out


def write_env(env_path: Path, client_id: str, client_secret: str) -> None:
    """Merge credentials into .env, preserving other lines, mode 0600."""
    lines: list[str] = []
    if env_path.exists():
        lines = [ln for ln in env_path.read_text().splitlines()
                 if not ln.startswith(("DINGTALK_APP_KEY=",
                                        "DINGTALK_APP_SECRET="))]
    lines += [f"DINGTALK_APP_KEY={client_id}",
              f"DINGTALK_APP_SECRET={client_secret}"]
    env_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = env_path.with_suffix(env_path.suffix + ".tmp")
    tmp.write_text("\n".join(lines) + "\n")
    os.chmod(tmp, 0o600)
    tmp.replace(env_path)
    os.chmod(env_path, 0o600)


def wait_and_save(reg: dict, env_path: Path, status_path: Path | None = None) -> str:
    """Poll until SUCCESS/FAIL/EXPIRED/deadline. Returns final status.

    Transient poll errors are tolerated for 2 minutes (connector behaviour),
    then keep retrying until expiry. Status file never contains secrets
    or the device_code.
    """
    deadline = reg["expires_at"]
    interval = reg["interval"]
    last_err_at = None
    while time.time() < deadline:
        try:
            r = poll_once(reg["device_code"])
            last_err_at = None
        except RegistrationError:
            if last_err_at is None:
                last_err_at = time.time()
            time.sleep(interval)
            continue
        status = r["status"]
        if status_path:
            status_path.write_text(json.dumps(
                {"status": status, "fail_reason": r["fail_reason"],
                 "expires_at": deadline, "updated_at": time.time()}))
        if status == "SUCCESS":
            if not r["client_id"] or not r["client_secret"]:
                return "SUCCESS_NO_CREDENTIALS"
            write_env(env_path, r["client_id"], r["client_secret"])
            return "SUCCESS"
        if status in ("FAIL", "EXPIRED"):
            return status
        time.sleep(interval)
    if status_path:
        status_path.write_text(json.dumps(
            {"status": "EXPIRED", "fail_reason": "deadline",
             "expires_at": deadline, "updated_at": time.time()}))
    return "EXPIRED"
