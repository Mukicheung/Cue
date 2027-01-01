"""Cue 二次开发测试：豆瓣「看过」扩展、Follow 博主、qBittorrent/Aria2 下载器、飞书/Telegram 通知。"""

from __future__ import annotations

import base64
import hashlib
import hmac

import pytest
from fastapi.testclient import TestClient

from cinebridge import notify as notify_mod
from cinebridge.app import create_app
from cinebridge.connectors import _douban_stars
from cinebridge.core import Store
from cinebridge.downloaders import Aria2, Qbittorrent
from cinebridge.engine import Engine

MAGNET = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=Dune.2024.2160p"
HASH = "0123456789abcdef0123456789abcdef01234567"


class _FakeResponse:
    def __init__(self, status_code=200, text="", json_body=None):
        self.status_code = status_code
        self.text = text
        self._json = json_body

    def json(self):
        if self._json is not None:
            return self._json
        raise ValueError("no json")


# ---------------------------------------------------------------------------
# 1. Douban 星级解析（Follow 博主依赖）
# ---------------------------------------------------------------------------


def test_douban_stars_parsing():
    from bs4 import BeautifulSoup

    html = '<div class="item"><div class="rating"><span class="allstar40rating rating4"></span></div></div>'
    item = BeautifulSoup(html, "html.parser").select_one(".item")
    assert _douban_stars(item) == 4
    html2 = '<div class="item"><span class="rating5-t"></span></div>'
    assert _douban_stars(BeautifulSoup(html2, "html.parser").select_one(".item")) == 0


# ---------------------------------------------------------------------------
# 2. qBittorrent adapter
# ---------------------------------------------------------------------------


def test_qbittorrent_submit_and_status(monkeypatch):
    calls = []

    class QbHttp:
        def __init__(self, *a, **kw):
            pass

        def post(self, url, **kw):
            calls.append(("POST", url, kw))
            if url.endswith("/api/v2/auth/login"):
                return _FakeResponse(200, "Ok.")
            if url.endswith("/api/v2/torrents/add"):
                return _FakeResponse(200, "Ok.")
            return _FakeResponse(404)

        def get(self, url, **kw):
            calls.append(("GET", url, kw))
            if url.endswith("/api/v2/app/version"):
                return _FakeResponse(200, "v4.6.0")
            if url.endswith("/api/v2/torrents/info"):
                return _FakeResponse(200, json_body=[{"hash": HASH, "state": "downloading", "progress": 0.4}])
            return _FakeResponse(404)

        def close(self):
            pass

    monkeypatch.setattr("cinebridge.downloaders._base_http", lambda url: QbHttp())
    qb = Qbittorrent({"url": "http://192.168.1.10:8080", "username": "admin", "password": "pw", "root": "/downloads"})
    qb.submit(MAGNET, "/downloads/电影")
    assert any(c[1].endswith("/api/v2/torrents/add") for c in calls)
    st = qb.status(HASH, "/downloads/电影")
    assert st["status"] == "downloading" and st["progress"] == 40.0


def test_qbittorrent_login_failure(monkeypatch):
    class QbHttp:
        def __init__(self, *a, **kw):
            pass

        def post(self, url, **kw):
            return _FakeResponse(200, "Fails.")

        def get(self, url, **kw):
            return _FakeResponse(404)

        def close(self):
            pass

    monkeypatch.setattr("cinebridge.downloaders._base_http", lambda url: QbHttp())
    qb = Qbittorrent({"url": "http://x:8080", "username": "a", "password": "b"})
    with pytest.raises(ValueError, match="登录失败"):
        qb.submit(MAGNET, "/downloads")


# ---------------------------------------------------------------------------
# 3. Aria2 adapter
# ---------------------------------------------------------------------------


def test_aria2_add_and_progress(monkeypatch):
    class AriaHttp:
        def __init__(self, *a, **kw):
            pass

        def post(self, url, json=None, **kw):
            method = json["method"]
            if method == "aria2.addUri":
                return _FakeResponse(200, json_body={"jsonrpc": "2.0", "id": "1", "result": "gid123"})
            if method == "aria2.tellStatus":
                return _FakeResponse(
                    200,
                    json_body={
                        "jsonrpc": "2.0",
                        "id": "1",
                        "result": {"status": "active", "totalLength": "1000", "completedLength": "250"},
                    },
                )
            return _FakeResponse(200, json_body={"jsonrpc": "2.0", "id": "1", "error": {"message": "unauthorized"}})

        def close(self):
            pass

    monkeypatch.setattr("cinebridge.downloaders._base_http", lambda url: AriaHttp())
    ar = Aria2({"url": "http://192.168.1.10:6800/jsonrpc", "token": "sec", "root": "/downloads"})
    ar.submit(MAGNET, "/downloads/电影")
    st = ar.status(HASH, "/downloads/电影")
    assert st["status"] == "downloading" and st["progress"] == 25.0


# ---------------------------------------------------------------------------
# 4. Notify: Feishu signing, Telegram payload, event filter
# ---------------------------------------------------------------------------


def test_feishu_sign():
    secret = "sec123"
    ts = "1700000000"
    expect = base64.b64encode(hmac.new(f"{ts}\n{secret}".encode(), b"", hashlib.sha256).digest()).decode()
    assert notify_mod._feishu_sign(secret, ts) == expect


def _patch_notify_http(monkeypatch, sink):
    class FakeHttp:
        def __init__(self, *a, **kw):
            pass

        def post(self, url, json=None, **kw):
            sink["url"] = url
            sink["json"] = json
            return _FakeResponse(200, json_body={"code": 0, "ok": True})

        def close(self):
            pass

    monkeypatch.setattr("cinebridge.notify.httpx.Client", lambda *a, **kw: FakeHttp())


def test_notifier_event_filter_and_payload(monkeypatch):
    sent = {}
    _patch_notify_http(monkeypatch, sent)
    n = notify_mod.Notifier(
        {"url": "https://open.feishu.cn/open-apis/bot/v2/hook/abc", "secret": "s", "events": "task_completed"}
    )
    assert n.send("t", "x", event="watchlist_new").get("skipped") is True
    n.send("标题", "内容", event="task_completed")
    assert sent["url"].startswith("https://open.feishu.cn")
    assert sent["json"]["msg_type"] == "post"
    assert sent["json"]["sign"] and sent["json"]["timestamp"]


def test_notifier_telegram(monkeypatch):
    got = {}
    _patch_notify_http(monkeypatch, got)
    n = notify_mod.Notifier({"url": "https://api.telegram.org/bot12345:ABC/sendMessage", "chat_id": "987"})
    n.send("标题", "内容", event="task_failed")
    assert got["url"] == "https://api.telegram.org/bot12345:ABC/sendMessage"
    assert got["json"]["chat_id"] == "987"
    assert "<b>标题</b>" in got["json"]["text"]


# ---------------------------------------------------------------------------
# 5. Engine wiring
# ---------------------------------------------------------------------------


def test_engine_downloader_registry(tmp_path):
    s = Store(tmp_path)
    c = s.save_connection(
        {"name": "qb", "kind": "qbittorrent", "config": {"url": "http://127.0.0.1:8080"}, "enabled": True}
    )
    eng = Engine(s)
    assert isinstance(eng.downloader_factory(s.connection(c["id"], private=True)), Qbittorrent)
    c2 = s.save_connection(
        {"name": "ar", "kind": "aria2", "config": {"url": "http://127.0.0.1:6800/jsonrpc"}, "enabled": True}
    )
    assert isinstance(eng.downloader_factory(s.connection(c2["id"], private=True)), Aria2)


def test_engine_notify_fanout_and_disable(tmp_path, monkeypatch):
    s = Store(tmp_path)
    s.save_connection(
        {"name": "飞书", "kind": "webhook", "config": {"url": "https://open.feishu.cn/open-apis/bot/v2/hook/x"}, "enabled": True}
    )
    eng = Engine(s)
    seen = []
    monkeypatch.setattr(
        notify_mod.Notifier, "send", lambda self, t, x, link="", event="": seen.append((t, x, event)) or {"ok": True}
    )
    eng.notify("task_completed", "完成", "详情")
    assert seen and seen[0][2] == "task_completed"
    s.set_setting("notify_enabled", "0")
    eng.notify("task_completed", "完成", "详情")
    assert len(seen) == 1


# ---------------------------------------------------------------------------
# 6. API endpoints
# ---------------------------------------------------------------------------


def test_api_downloader_and_notify_crud(tmp_path):
    client = TestClient(create_app(tmp_path, worker=False))

    r = client.post(
        "/api/connections",
        json={
            "name": "qb",
            "kind": "qbittorrent",
            "config": {"url": "http://192.168.1.10:8080", "username": "admin", "password": "pw", "root": "/downloads"},
            "enabled": True,
        },
    )
    assert r.status_code == 200, r.text
    assert "password" not in r.json()["config"]

    r2 = client.post(
        "/api/connections",
        json={"name": "飞书通知", "kind": "webhook", "config": {"url": "https://open.feishu.cn/open-apis/bot/v2/hook/x"}, "enabled": True},
    )
    assert r2.status_code == 200, r2.text

    st = client.get("/api/cue/state").json()
    assert any(c["kind"] == "qbittorrent" for c in st["connections"])
    assert any(n["name"] == "飞书通知" for n in st["notify"])
    assert not any(s["kind"] == "webhook" for s in st["sources"])
    assert st["notify_enabled"] is True


def test_api_people_follow_and_sync(tmp_path, monkeypatch):
    app = create_app(tmp_path, worker=False)
    client = TestClient(app)
    engine = app.state.engine

    fake_items = [
        {"subject_id": "1001", "title": "旧片", "year": 2000, "stars": 5, "cover": "", "marked_date": "2024-01-01"},
        {"subject_id": "1002", "title": "新片", "year": 2024, "stars": 5, "cover": "", "marked_date": "2025-01-01"},
        {"subject_id": "1003", "title": "三星片", "year": 2024, "stars": 3, "cover": "", "marked_date": "2025-01-02"},
    ]

    class FakeSource:
        def __init__(self, *a, **kw):
            self.http = type("H", (), {"close": lambda s: None})()
            self.snapshot = {"visible": 3, "declared": 3}
            self.nickname = "影评人"

        def fetch(self, user_id, statuses, on_preview=None):
            return list(fake_items)

    monkeypatch.setattr("cinebridge.engine.DoubanSource", FakeSource)
    # avoid actually running the search pipeline in the background
    monkeypatch.setattr(engine, "trigger_search_async", lambda: None)

    engine.store.save_subscription(
        {"name": "我的豆瓣想看", "user_id": "111", "statuses": ["wish"], "enabled": True, "initialized": True}
    )

    r = client.post("/api/people", json={"input": "https://movie.douban.com/people/critic1/", "min_stars": 4})
    assert r.status_code == 200, r.text
    person = r.json()["person"]
    assert person["user_id"] == "critic1"
    assert person["initialized"] is True
    assert client.get("/api/watchlist").json() == []  # first sync = baseline

    fake_items.append(
        {"subject_id": "1004", "title": "更新片", "year": 2025, "stars": 4, "cover": "", "marked_date": "2025-02-01"}
    )
    r2 = client.post(f"/api/people/{person['id']}/sync")
    assert r2.status_code == 200, r2.text
    assert r2.json()["message"].endswith("新增 1 部")
    wl = client.get("/api/watchlist").json()
    assert [w["title"] for w in wl] == ["更新片"]
    assert wl[0]["status"] == "waiting"


def test_api_notify_test_endpoint(tmp_path, monkeypatch):
    client = TestClient(create_app(tmp_path, worker=False))
    client.post(
        "/api/connections",
        json={"name": "飞书", "kind": "webhook", "config": {"url": "https://open.feishu.cn/open-apis/bot/v2/hook/x"}, "enabled": True},
    )
    sent = []
    monkeypatch.setattr(
        notify_mod.Notifier, "send", lambda self, t, x, link="", event="": sent.append(t) or {"ok": True}
    )
    r = client.post("/api/notify/test", json={})
    assert r.status_code == 200
    assert r.json()["results"][0]["ok"] is True
    assert sent
