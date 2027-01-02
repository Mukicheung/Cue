"""Behavioral tests for the optional, decoupled local extensions.

All external services (PanSou and the official Quark CLI) are mocked here. Unit tests
never contact real cloud accounts or external search endpoints (see CONTRIBUTING.md).
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from cinebridge import quark_official, quark_pan
from cinebridge.app import create_app
from cinebridge.batch_import import extract_candidates

MAG1 = "magnet:?xt=urn:btih:1111111111111111111111111111111111111111&dn=%E6%B2%99%E4%B8%982.2024.2160p"
MAG2 = "magnet:?xt=urn:btih:2222222222222222222222222222222222222222"
MAG3 = "magnet:?xt=urn:btih:3333333333333333333333333333333333333333"

LONG_TIMEOUT_MSG = (
    "你好像还没完成授权？如果已经扫码确认了，发任意消息，或是复制授权码给我，我来检测一下；"
    "还没完成的话，点下方链接重新操作就好。🔗[前往授权]https://pan.quark.cn/open/v1/oauth/agent?abc=1#/agent-oauth\n\n"
    "绑定夸克网盘后，对话文件随时归档" + "很长的营销文案" * 80
)


def _make_client(tmp_path):
    app = create_app(tmp_path, worker=False)
    client = TestClient(app)
    csrf = client.get("/api/cue/state").json()["csrf_token"]
    return app, client, {"X-Cue-Csrf": csrf, "X-Cue-Request": "1"}


def _seed_waiting_item(app, wid="w1", title="突如其来的我们测试") -> None:
    store = app.state.store
    store.save_subscription({"id": "sub1", "enabled": True, "initialized": True})
    with store.write_db() as db:
        db.execute(
            "INSERT INTO watchlist(id, subscription_id, subject_id, title, year, status, last_search) "
            "VALUES (?,?,?,?,?,?,?)",
            (wid, "sub1", "douban-1", title, 2024, "waiting", 0),
        )


class _FinishedProc:
    """Minimal fake subprocess that has already exited with the given NDJSON output."""

    def __init__(self, out: str):
        self._out = out

    def poll(self):
        return 1

    def communicate(self, timeout=8):
        return self._out, ""


def test_extract_candidates_dedup_titles_and_limits():
    text = (
        f"一些混杂文字 {MAG1}。\n"
        f"自定义片名 | {MAG2}\n"
        f"重复条目 {MAG1.upper()}\n"
        "没有哈希的 magnet:?xt=badvalue 跳过\n"
        f"{MAG3},"
    )
    out = extract_candidates(text)
    assert len(out) == 3
    titles = [t for t, _ in out]
    mags = [m for _, m in out]
    assert titles[0].startswith("沙丘2.2024")
    assert titles[1] == "自定义片名"
    assert all(m.startswith("magnet:?xt=urn:btih:") for m in mags)
    assert mags[2].endswith("3333")
    many = "\n".join(f"magnet:?xt=urn:btih:{i:040x}" for i in range(20))
    assert len(extract_candidates(many, max_items=5)) == 5


def test_batch_import_route_toggle_and_persistence(tmp_path):
    app, client, headers = _make_client(tmp_path)
    with client:
        cfg = client.get("/api/ext/config").json()
        assert cfg["batch_import_enabled"] is True

        r = client.post("/api/import/batch", json={"text": f"{MAG1}\n{MAG1}\n{MAG2}"}, headers=headers)
        assert r.status_code == 200
        body = r.json()
        assert body["total"] == 2 and body["success"] == 2
        assert len(app.state.store.imported_resources("沙丘2")) == 1

        off = client.post("/api/ext/config", json={"batch_import_enabled": False}, headers=headers)
        assert off.status_code == 200 and off.json()["batch_import_enabled"] is False
        headers["X-Cue-Csrf"] = client.get("/api/cue/state").json()["csrf_token"]

        r_off = client.post("/api/import/batch", json={"text": MAG3}, headers=headers)
        assert r_off.status_code == 400
        r_native = client.post(
            "/api/import", json={"title": "原生单条", "magnet": MAG3}, headers=headers
        )
        assert r_native.status_code == 200
        assert len(app.state.store.imported_resources("原生单条")) == 1

        from cinebridge.core import Store

        reopened = Store(tmp_path)
        assert reopened.get_setting("ext_batch_import_enabled") == "0"

        st = client.get("/api/cue/state").json()
        assert "quark_auto_save" not in st
        assert all("quark_url" not in w for w in st["watchlist"])


def test_pick_best_share_strict_title_matching():
    shares = [
        {"title": "突如其来的我们", "validity": "valid", "tags": []},
        {"title": "沙丘（2024） 4K", "validity": "valid", "tags": ["4K"]},
    ]
    assert quark_pan.pick_best_share("突如其来", shares) is None
    assert quark_pan.pick_best_share("沙丘2", shares) is None

    s2 = [
        {"title": "沙丘2 全2集", "validity": "invalid", "tags": []},
        {"title": "沙丘2（2024） 4K HDR", "validity": "valid", "tags": ["4K"]},
    ]
    best = quark_pan.pick_best_share("沙丘2", s2)
    assert best is not None and best["validity"] == "valid"
    assert quark_pan.pick_best_share("人生切割术 第二季", [
        {"title": "人生切割术 第一季 全09集 4K", "validity": "valid"}
    ]) is None
    assert quark_pan.pick_best_share("人生切割术 第二季", [
        {"title": "人生切割术 第二季 全09集 4K", "validity": "valid"}
    ]) is not None


def test_quark_master_toggle_search_and_watchlist_isolation(tmp_path, monkeypatch):
    fake_status = {"cli_installed": True, "authorized": False, "nickname": "", "msg": "未登录"}
    monkeypatch.setattr(quark_official, "get_status", lambda force=False: fake_status)
    monkeypatch.setattr(quark_official, "is_authorized", lambda: False)

    fake_share = {
        "title": "测试剧集名（2024） 4K HDR",
        "url": "https://pan.quark.cn/s/abcdef123456",
        "password": "",
        "tags": ["4K"],
        "validity": "valid",
        "source": "plugin:test",
        "datetime": "",
    }
    monkeypatch.setattr(
        quark_pan,
        "search_shares",
        lambda query, max_items=80, verify_limit=80, pansou_url="": {
            "items": [fake_share],
            "magnets": [],
        },
    )

    app, client, headers = _make_client(tmp_path)
    _seed_waiting_item(app, wid="w1", title="测试剧集名")
    with client:
        st = client.get("/api/cue/state").json()
        assert st["watchlist"][0]["status"] == "waiting"
        assert "quark_url" not in st["watchlist"][0]

        s = client.get("/api/quark/search", params={"q": "测试剧集名"})
        assert s.status_code == 200 and s.json()["ok"] is True

        wm = client.get("/api/quark/watch-matches").json()
        assert wm["items"][0]["url"] == fake_share["url"]
        assert app.state.store.watchlist_item("w1")["status"] == "waiting"
        st_after = client.get("/api/cue/state").json()
        assert "quark_url" not in st_after["watchlist"][0]

        r_off = client.post("/api/ext/config", json={"quark_enabled": False}, headers=headers)
        assert r_off.status_code == 200 and r_off.json()["quark_enabled"] is False
        headers["X-Cue-Csrf"] = client.get("/api/cue/state").json()["csrf_token"]

        for method, url, body in [
            ("GET", "/api/quark/search?q=x", None),
            ("POST", "/api/quark/save", {"url": fake_share["url"]}),
            ("GET", "/api/quark/watch-matches", None),
            ("POST", "/api/quark/match-now", {}),
            ("POST", "/api/quark/oauth/start", {}),
            ("POST", "/api/quark/oauth/code", {"code": "abc"}),
        ]:
            if body is not None:
                resp = client.request(method, url, json=body, headers=headers)
            else:
                resp = client.request(method, url, headers=headers)
            assert resp.status_code == 400, url

        assert client.get("/api/ext/config").json()["quark_enabled"] is False
        client.post("/api/ext/config", json={"quark_enabled": True}, headers=headers)
        assert client.get("/api/quark/search?q=测试剧集名").status_code == 200


def test_quark_official_bridge_status_and_save_error_mapping(tmp_path, monkeypatch):
    monkeypatch.setenv("CUE_QUARK_CLI_DIR", str(tmp_path / "qcli"))
    monkeypatch.setattr(quark_official, "cli_available", lambda: True)
    with quark_official._status_lock:
        quark_official._status_cache["ts"] = 0.0
        quark_official._status_cache["data"] = None

    def fake_cli(args, timeout=120.0):
        if args[0] == "get-user-info":
            return {"code": -103, "msg": "未登录", "type": "result"}
        if args[0] == "saveas":
            return {"code": -103, "msg": "未登录，请先执行 login 命令", "type": "result"}
        if args[0] == "login" and "--token" in args:
            return {"code": -104, "msg": "授权码已过期", "type": "result"}
        return {"code": 1, "msg": "unexpected", "type": "result"}

    monkeypatch.setattr(quark_official, "_run_cli", fake_cli)
    st = quark_official.get_status(force=True)
    assert st["authorized"] is False and st["cli_installed"] is True

    with pytest.raises(ValueError, match="授权"):
        quark_official.save_as("https://pan.quark.cn/s/abc123", "", "/Cue影音")
    with pytest.raises(ValueError, match="授权码已过期"):
        quark_official.login_with_code("bad-code")

    monkeypatch.setattr(
        quark_official,
        "_run_cli",
        lambda args, timeout=120.0: {"code": 0, "msg": "已保存到「夸克网盘/Cue影音/片名」", "type": "result"},
    )
    ok = quark_official.save_as("https://pan.quark.cn/s/abc123", "abcd", "/Cue影音")
    assert ok["ok"] is True and "Cue影音" in ok["message"]


def test_clean_short_msg_strips_urls_and_promo():
    clean = quark_official._clean_short_msg(LONG_TIMEOUT_MSG)
    assert "http" not in clean
    assert "绑定夸克网盘" not in clean
    assert len(clean) <= 80


def test_watch_login_prefers_real_auth_over_exit_code(monkeypatch):
    out = json.dumps({"code": -100, "msg": LONG_TIMEOUT_MSG, "type": "result"}, ensure_ascii=False)
    proc = _FinishedProc(out)
    monkeypatch.setattr(quark_official, "_read_url_log", lambda: "https://pan.quark.cn/open/v1/oauth/agent?x=1")
    monkeypatch.setattr(
        quark_official,
        "get_status",
        lambda force=False: {"cli_installed": True, "authorized": True, "nickname": "测试昵称", "msg": "ok"},
    )
    monkeypatch.setattr(quark_official, "_cancel_requested", False, raising=False)
    monkeypatch.setattr(quark_official, "_login_proc", proc)
    monkeypatch.setattr(
        quark_official,
        "_login_state",
        {"status": "pending", "url": "", "msg": "", "nickname": "", "started_at": 0.0},
    )
    quark_official._watch_login(proc)
    st = quark_official.get_login_state()
    assert st["status"] == "success"
    assert "测试昵称" in st["msg"]
    assert "http" not in st["msg"] and len(st["msg"]) <= 80
    assert st["url"] == ""


def test_watch_login_failure_has_no_stale_url_or_long_text(monkeypatch):
    out = json.dumps({"code": -100, "msg": LONG_TIMEOUT_MSG, "type": "result"}, ensure_ascii=False)
    proc = _FinishedProc(out)
    monkeypatch.setattr(quark_official, "_read_url_log", lambda: "https://pan.quark.cn/open/v1/oauth/agent?stale=1")
    monkeypatch.setattr(
        quark_official,
        "get_status",
        lambda force=False: {"cli_installed": True, "authorized": False, "nickname": "", "msg": "未登录"},
    )
    monkeypatch.setattr(quark_official, "_cancel_requested", False, raising=False)
    monkeypatch.setattr(quark_official, "_login_proc", proc)
    monkeypatch.setattr(
        quark_official,
        "_login_state",
        {"status": "pending", "url": "", "msg": "", "nickname": "", "started_at": 0.0},
    )
    quark_official._watch_login(proc)
    st = quark_official.get_login_state()
    assert st["status"] == "error"
    assert st["url"] == ""  # never offer the expired page_code link
    assert "http" not in st["msg"] and len(st["msg"]) <= 80
