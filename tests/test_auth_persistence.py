import hashlib
import time

from agent_slack.auth import AuthStore


def test_remembered_browser_survives_restart_without_plaintext(tmp_path, monkeypatch):
    store = AuthStore(tmp_path)
    store.setup("test-password", store.data["setup_token"])
    token, _ = store.login("test-password", remember=True)
    assert token not in store.path.read_text()
    assert hashlib.sha256(token.encode()).hexdigest() in store.path.read_text()
    restored = AuthStore(tmp_path)
    assert restored.authorized(None, token, None, None)
    assert not restored.authorized(None, token + "x", None, None)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 91 * 86400)
    assert not AuthStore(tmp_path).authorized(None, token, None, None)


def test_remembered_session_logout_revocation_and_password_change(tmp_path):
    store = AuthStore(tmp_path)
    store.setup("test-password", store.data["setup_token"])
    token, _ = store.login("test-password", remember=True)
    store.logout(token)
    assert not AuthStore(tmp_path).authorized(None, token, None, None)
    token, _ = store.login("test-password", remember=True)
    device, _ = store.login("test-password", "iPhone")
    assert store.revoke_devices() == 2
    assert not AuthStore(tmp_path).authorized(None, token, None, None)
    assert not AuthStore(tmp_path).authorized(device, None, None, None)
    token, _ = store.login("test-password", remember=True)
    store.change_password("test-password", "new-test-password")
    assert not AuthStore(tmp_path).authorized(None, token, None, None)


def test_desktop_only_before_password_setup(tmp_path):
    store = AuthStore(tmp_path)
    assert store.authorized(None, None, "desktop", "desktop")
    assert not store.authorized(None, None, None, "desktop")
