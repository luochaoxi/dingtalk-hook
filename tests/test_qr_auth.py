import os, stat, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from dingtalk_hook import qr_auth

def test_begin_poll_write_env(tmp_path=None):
    import tempfile, pathlib
    calls = []
    def fake_post(path, payload, timeout=15):
        calls.append((path, payload))
        if path.endswith("/init"): return {"errcode": 0, "nonce": "n1"}
        if path.endswith("/begin"):
            return {"errcode": 0, "device_code": "dc", "verification_uri_complete": "https://x/y",
                    "expires_in": 7200, "interval": 5}
        return {"errcode": 0, "status": "SUCCESS", "client_id": "id1", "client_secret": "s1"}
    qr_auth._post_orig = qr_auth._post
    qr_auth._post = fake_post
    try:
        reg = qr_auth.begin()
        assert reg["expires_in"] == 7200 and calls[0][1]["source"] == "DING_DWS_CLAW"
        with tempfile.TemporaryDirectory() as td:
            env = pathlib.Path(td) / ".env"
            env.write_text("OTHER=1\nDINGTALK_APP_KEY=old\n")
            assert qr_auth.wait_and_save(reg, env) == "SUCCESS"
            txt = env.read_text()
            assert "OTHER=1" in txt and "DINGTALK_APP_KEY=id1" in txt and "old" not in txt
            assert stat.S_IMODE(os.stat(env).st_mode) == 0o600
    finally:
        qr_auth._post = qr_auth._post_orig

if __name__ == "__main__":
    test_begin_poll_write_env(); print("ok")
