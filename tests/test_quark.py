import json
import sqlite3

import httpx
import pytest
from fastapi.testclient import TestClient

from cinebridge import quark as quark_mod
from cinebridge.quark import (
    QuarkAuthError,
    QuarkDirect,
    qr_image,
    qr_login_url,
    qr_poll,
    qr_start,
    wg_decrypt,
    wg_encrypt,
)

COOKIE = "__pus=pus1; __puus=puus1; __kps=kps1; __ktd=ktd1; __uid=uid123"


@pytest.fixture(autouse=True)
def _clear_quark_download_cache():
    with quark_mod._DOWNLOAD_LINK_LOCK:
        quark_mod._DOWNLOAD_LINK_CACHE.clear()
    yield
    with quark_mod._DOWNLOAD_LINK_LOCK:
        quark_mod._DOWNLOAD_LINK_CACHE.clear()


def test_wg_envelope_golden_vector_and_roundtrip():
    assert wg_encrypt("hello") == "NxTFGiL/qySwJSpexPNDuS1r"
    payload = '{"token":"abc","selected_files":[1,2]}'
    assert wg_decrypt(wg_encrypt(payload)) == payload
    for bad in ("not-base64!", "AAAA", "PHN2Zz4="):
        with pytest.raises(ValueError):
            wg_decrypt(bad)


def test_qr_image_svg_and_login_url():
    url = qr_login_url("qtoken12345678")
    assert url.startswith("https://su.quark.cn/")
    assert "token=qtoken12345678" in url
    svg = qr_image("qtoken12345678").decode("utf-8")
    assert "<svg" in svg and "</svg>" in svg
    with pytest.raises(ValueError):
        qr_image("bad token")


def test_qr_start_with_mock_transport():
    seen = {}

    def handler(request):
        seen["client_id"] = request.url.params.get("client_id")
        return httpx.Response(
            200, json={"status": 2000000, "data": {"members": {"token": "qtoken12345678"}}}
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        res = qr_start(client)
    assert res["token"] == "qtoken12345678"
    assert res["login_url"] == qr_login_url("qtoken12345678")
    assert seen["client_id"] == "532"


@pytest.mark.parametrize(
    ("cas_status", "expected"),
    [
        (50004001, "waiting"),
        (50004003, "scanned"),
        (50004002, "expired"),
        (50004004, "cancelled"),
        (50001, "waiting"),
        (999999, "expired"),
    ],
)
def test_qr_poll_status_mapping(cas_status, expected):
    def handler(request):
        return httpx.Response(200, json={"status": cas_status})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        res = qr_poll("qtoken12345678", client)
    assert res["state"] == expected


def test_qr_poll_confirmed_exchanges_ticket_and_completes_auth_cookie():
    state = {"config_hits": 0}

    def handler(request):
        host = request.url.host or ""
        path = request.url.path
        if host == "uop.quark.cn" and path.endswith("getServiceTicketByQrcodeToken"):
            return httpx.Response(
                200,
                json={"status": 2000000, "data": {"members": {"service_ticket": "ST-abc"}}},
            )
        if host == "pan.quark.cn" and path == "/":
            return httpx.Response(200, headers={"set-cookie": "ctoken=csrf1; Path=/"}, text="<html>")
        if host == "pan.quark.cn" and path in ("/account/info", "/account/web/info"):
            if request.url.params.get("st") == "ST-abc":
                return httpx.Response(
                    302, headers={"location": "https://pan.quark.cn/account/web/info?ok=1"}
                )
            return httpx.Response(
                200,
                headers=[
                    ("set-cookie", "__pus=puss; Path=/"),
                    ("set-cookie", "__uid=uid777; Path=/"),
                ],
                json={"code": 0, "success": True, "data": {"nickname": "夸克影迷"}},
            )
        if host == "drive.quark.cn" and path.endswith("/config"):
            state["config_hits"] += 1
            return httpx.Response(
                200,
                headers={"set-cookie": "__puus=puus9; Path=/"},
                json={"status": 200, "code": 0, "data": {}},
            )
        if host == "drive.quark.cn" and path.endswith("/file/sort"):
            return httpx.Response(200, json={"status": 200, "code": 0, "data": {"list": []}})
        raise AssertionError(f"unexpected request {request.url}")

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False) as client:
        res = qr_poll("qtoken12345678", client)
    assert res["state"] == "confirmed"
    assert res["account"] == "夸克影迷"
    assert res["user_id"] == "uid777"
    cookie = res["cookie"]
    assert "__pus=puss" in cookie
    assert "__puus=puus9" in cookie
    assert "__uid=uid777" in cookie
    assert state["config_hits"] == 1


def _direct(handler, **config):
    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    d = QuarkDirect({"cookie": COOKIE, "account": "测试", **config}, http=client)
    d._sleep = lambda _: None
    return d


def test_quark_direct_user_info_listing_and_folder_creation():
    created = []

    def handler(request):
        host = request.url.host or ""
        path = request.url.path
        if host == "pan.quark.cn" and path == "/account/info":
            return httpx.Response(200, json={"success": True, "code": 0, "data": {"nickname": "阿夸"}})
        if path == "/1/clouddrive/member":
            return httpx.Response(
                200,
                json={
                    "status": 200,
                    "code": 0,
                    "data": {
                        "total_capacity": 4 * 1024**4,
                        "use_capacity": 1 * 1024**4,
                    },
                },
            )
        if path == "/1/clouddrive/file/sort":
            fid = request.url.params.get("pdir_fid")
            if fid == "0":
                return httpx.Response(
                    200,
                    json={
                        "status": 200,
                        "code": 0,
                        "metadata": {"_total": 3},
                        "data": {
                            "list": [
                                {"fid": "f1", "file_name": "Cue影音", "dir": True, "size": 0},
                                {"fid": "f2", "file_name": "电影 &amp; 剧集", "dir": True, "size": 0},
                                {"fid": "f3", "file_name": "readme.txt", "file": True, "size": 12},
                            ]
                        },
                    },
                )
            if fid == "f1":
                return httpx.Response(
                    200,
                    json={
                        "status": 200,
                        "code": 0,
                        "data": {
                            "list": [
                                {"fid": "m1", "file_name": "Movie.2024.2160p.mkv", "file": True, "size": 100}
                            ]
                        },
                    },
                )
            return httpx.Response(200, json={"status": 200, "code": 0, "data": {"list": []}})
        if path == "/1/clouddrive/file" and request.method == "POST":
            created.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"status": 200, "code": 0, "data": {"fid": "newfid"}})
        raise AssertionError(f"unexpected request {request.url}")

    d = _direct(handler)
    info = d.user_info()
    assert info == {"ok": True, "account": "阿夸", "uid": "uid123", "space_remain": "3.0 TB"}

    items = d.ls("/")
    assert [x["name"] for x in items] == ["Cue影音", "电影 & 剧集", "readme.txt"]
    assert items[1]["path"] == "/电影 & 剧集"
    assert [x["name"] for x in d.ls_dirs("/")] == ["Cue影音", "电影 & 剧集"]

    assert d.prepare("/新建目录") == "newfid"
    assert created == [
        {"pdir_fid": "0", "file_name": "新建目录", "dir_path": "", "dir_init_lock": False}
    ]
    nested = d.ls("/Cue影音")
    assert [x["path"] for x in nested] == ["/Cue影音/Movie.2024.2160p.mkv"]
    with pytest.raises(ValueError, match="找不到目录"):
        d.ls("/不存在")


def test_quark_direct_submit_status_and_media_files():
    state = {"parse_calls": 0, "task_status": 0, "task_progress": 0, "submitted": None}
    submit_payload = {
        "status": 200,
        "code": 0,
        "data": {"task_id": "tid-999"},
    }

    def handler(request):
        host = request.url.host or ""
        path = request.url.path
        if host == "pan.quark.cn" and path == "/account/info":
            return httpx.Response(200, json={"success": True, "code": 0, "data": {"nickname": "阿夸"}})
        if path == "/1/clouddrive/file/sort":
            fid = request.url.params.get("pdir_fid")
            if fid == "0":
                return httpx.Response(
                    200,
                    json={
                        "status": 200,
                        "code": 0,
                        "metadata": {"_total": 1},
                        "data": {"list": [{"fid": "dir1", "file_name": "Cue影音", "dir": True, "size": 0}]},
                    },
                )
            if fid == "dir1":
                rows = []
                if state["task_status"] == 2:
                    rows = [{"fid": "m1", "file_name": "Dune.2024.2160p.mkv", "file": True, "size": 987}]
                return httpx.Response(
                    200,
                    json={
                        "status": 200,
                        "code": 0,
                        "metadata": {"_total": len(rows)},
                        "data": {"list": rows},
                    },
                )
            return httpx.Response(200, json={"status": 200, "code": 0, "data": {"list": []}})
        if path == "/1/clouddrive/offline/download/parse":
            assert request.headers.get("x-u-content-encoding") == "wg"
            payload = json.loads(wg_decrypt(request.content.decode("utf-8")))
            assert payload["url"].startswith("magnet:?xt=urn:btih:")
            assert payload["entry"] == "download"
            state["parse_calls"] += 1
            if state["parse_calls"] == 1:
                return httpx.Response(200, json={"status": 200, "code": 0, "data": {"token": "ptok"}})
            return httpx.Response(
                200,
                json={
                    "status": 200,
                    "code": 0,
                    "data": {
                        "token": "ptok",
                        "finished": True,
                        "title": "Dune.2024",
                        "files": [{"file_no": 12}, {"file_no": "13,14"}],
                    },
                },
            )
        if path == "/1/clouddrive/offline/download/submit":
            assert request.headers.get("x-u-content-encoding") == "wg"
            state["submitted"] = json.loads(wg_decrypt(request.content.decode("utf-8")))
            return httpx.Response(
                200,
                headers={"x-u-content-encoding": "wg"},
                content=wg_encrypt(json.dumps(submit_payload)).encode("utf-8"),
            )
        if path == "/1/clouddrive/task":
            task_id = request.url.params.get("task_id")
            if task_id == "gone":
                return httpx.Response(200, json={"status": 404, "code": 14013, "message": "not found"})
            return httpx.Response(
                200,
                json={
                    "status": 200,
                    "code": 0,
                    "data": {"status": state["task_status"], "progress": state["task_progress"]},
                },
            )
        raise AssertionError(f"unexpected request {request.url}")

    d = _direct(handler)
    magnet = "magnet:?xt=urn:btih:" + "ab" * 20
    result = d.submit(magnet, "/Cue影音")
    assert result == {"remote_id": "tid-999"}
    assert state["parse_calls"] == 2
    assert state["submitted"]["token"] == "ptok"
    assert state["submitted"]["pdir_fid"] == "dir1"
    assert state["submitted"]["selected_files"] == [12, 13, 14]
    assert state["submitted"]["title"] == "Dune.2024"

    assert d.status("hash", "", remote_id="tid-999") == {
        "status": "pending",
        "progress": 0.0,
    }
    state["task_status"], state["task_progress"] = 1, 500
    assert d.status("hash", "", remote_id="tid-999") == {
        "status": "downloading",
        "progress": 50.0,
    }
    state["task_status"] = 3
    assert d.status("hash", "", remote_id="tid-999")["status"] == "error"
    state["task_status"], state["task_progress"] = 2, 1000
    finished = d.status("hash", "/Cue影音", remote_id="tid-999")
    assert finished == {"status": "finished", "progress": 100.0, "file_id": "dir1"}
    assert d.media_files("/Cue影音") == ["/Cue影音/Dune.2024.2160p.mkv"]
    assert d.media_files_by_cid("dir1", prefix="/Cue影音") == ["/Cue影音/Dune.2024.2160p.mkv"]
    assert d.status("hash", "", remote_id="gone") == {"status": "unknown", "progress": 0.0}


def test_quark_direct_error_mapping_and_auth_errors():
    def handler(request):
        path = request.url.path
        if path == "/1/clouddrive/file/sort":
            if request.url.params.get("pdir_fid") == "0":
                return httpx.Response(
                    200,
                    json={
                        "status": 200,
                        "code": 0,
                        "metadata": {"_total": 1},
                        "data": {"list": [{"fid": "dir1", "file_name": "Cue影音", "dir": True, "size": 0}]},
                    },
                )
            return httpx.Response(200, json={"status": 200, "code": 0, "data": {"list": []}})
        if "offline/download/parse" in path:
            return httpx.Response(200, json={"status": 200, "code": 25005, "message": "bad url"})
        return httpx.Response(200, json={"status": 200, "code": 0, "data": {}})

    d = _direct(handler)
    with pytest.raises(ValueError, match="无法解析该磁力链接"):
        d.submit("magnet:?xt=urn:btih:" + "cd" * 20, "/Cue影音")

    def auth_failed(request):
        return httpx.Response(200, json={"status": 400, "code": 31001, "message": "require login"})

    with pytest.raises(QuarkAuthError):
        _direct(auth_failed).ls("/")

    def unauthorized(request):
        return httpx.Response(401, json={"status": 401, "code": 401})

    d2 = _direct(unauthorized)
    with pytest.raises(QuarkAuthError):
        d2.status("hash", "", remote_id="tid-1")


def test_quark_direct_stat_download_link_and_open_download(monkeypatch):
    hits = {"download": 0}

    def handler(request):
        path = request.url.path
        if request.url.host == "drive-pc.quark.cn" and path == "/1/clouddrive/file/download":
            hits["download"] += 1
            assert json.loads(request.content.decode("utf-8")) == {"fids": ["f1"]}
            assert "__pus=pus1" in request.headers.get("cookie", "")
            assert request.headers.get("user-agent") == quark_mod.QUARK_DESKTOP_UA
            return httpx.Response(
                200,
                json={
                    "status": 200,
                    "code": 0,
                    "data": [
                        {
                            "fid": "f1",
                            "file_name": "Movie.mkv",
                            "download_url": "https://cdn.example/quark/file?sign=1",
                        }
                    ],
                },
            )
        if path == "/1/clouddrive/file/sort":
            fid = request.url.params.get("pdir_fid")
            if fid == "0":
                return httpx.Response(
                    200,
                    json={
                        "status": 200,
                        "code": 0,
                        "metadata": {"_total": 1},
                        "data": {
                            "list": [
                                {"fid": "d1", "file_name": "Cue影音", "dir": True, "size": 0}
                            ]
                        },
                    },
                )
            if fid == "d1":
                return httpx.Response(
                    200,
                    json={
                        "status": 200,
                        "code": 0,
                        "metadata": {"_total": 1},
                        "data": {
                            "list": [
                                {
                                    "fid": "f1",
                                    "file_name": "Movie.mkv",
                                    "file": True,
                                    "size": 10,
                                }
                            ]
                        },
                    },
                )
            return httpx.Response(200, json={"status": 200, "code": 0, "data": {"list": []}})
        raise AssertionError(f"unexpected request {request.url}")

    d = _direct(handler)
    root = d.stat("/")
    assert root["is_dir"] is True and root["path"] == "/"
    movie = d.stat("/Cue影音/Movie.mkv")
    assert movie == {
        "name": "Movie.mkv",
        "path": "/Cue影音/Movie.mkv",
        "is_dir": False,
        "size": 10,
        "fid": "f1",
    }
    with pytest.raises(ValueError, match="找不到"):
        d.stat("/Cue影音/missing.mkv")

    link = d.download_link("f1")
    assert link["url"] == "https://cdn.example/quark/file?sign=1"
    assert "__pus=pus1" in link["headers"]["Cookie"]
    assert link["headers"]["User-Agent"] == quark_mod.QUARK_DESKTOP_UA
    assert link["headers"]["Referer"] == "https://pan.quark.cn/"
    # Repeated range requests reuse the cached short-lived link instead of hitting Quark API again.
    assert d.download_link("f1")["url"] == link["url"]
    assert hits["download"] == 1

    seen = {}

    def dl_handler(request):
        seen["url"] = str(request.url)
        seen["range"] = request.headers.get("range")
        seen["cookie"] = request.headers.get("cookie")
        seen["accept_encoding"] = request.headers.get("accept-encoding")
        return httpx.Response(
            206,
            headers={
                "content-type": "video/x-matroska",
                "content-range": "bytes 0-4/10",
                "content-length": "5",
            },
            content=b"01234",
        )

    dl_client = httpx.Client(transport=httpx.MockTransport(dl_handler))
    monkeypatch.setattr(quark_mod, "_download_http_client", lambda: dl_client)
    client, resp = d.open_download("f1", "bytes=0-4")
    assert resp.status_code == 206
    assert resp.read() == b"01234"
    assert seen["url"].startswith("https://cdn.example/quark/file")
    assert seen["range"] == "bytes=0-4"
    assert "__pus=pus1" in seen["cookie"]
    assert seen["accept_encoding"] == "identity"
    resp.close()
    client.close()
    assert dl_client.is_closed is False
    dl_client.close()


def test_quark_direct_media_files_ignores_empty_and_non_media():
    def handler(request):
        fid = request.url.params.get("pdir_fid")
        if "file/sort" not in request.url.path:
            raise AssertionError(f"unexpected request {request.url}")
        if fid == "c1":
            rows = [
                {"fid": "c2", "file_name": "子目录", "dir": True, "size": 0},
                {"fid": "a", "file_name": "a.mkv", "file": True, "size": 100},
                {"fid": "b", "file_name": "empty.mkv", "file": True, "size": 0},
                {"fid": "t", "file_name": "note.txt", "file": True, "size": 10},
            ]
        elif fid == "c2":
            rows = [{"fid": "d", "file_name": "d.mp4", "file": True, "size": 200}]
        else:
            rows = []
        return httpx.Response(
            200, json={"status": 200, "code": 0, "data": {"list": rows}}
        )

    d = _direct(handler)
    found = d.media_files_by_cid("c1")
    assert sorted(found) == ["a.mkv", "子目录/d.mp4"]


class QuarkLikeRemote:
    def __init__(self):
        self.submissions = 0
        self.remote_ids = []
        self.state = "downloading"
        self.files = []

    def prepare(self, folder):
        return "dir1"

    def submit(self, magnet, folder):
        self.submissions += 1
        return {"remote_id": "task-xyz"}

    def status(self, info_hash, folder, remote_id=""):
        self.remote_ids.append(remote_id)
        return {"status": self.state, "progress": 40}

    def media_files(self, folder):
        return self.files


def test_engine_persists_and_polls_quark_remote_id(tmp_path):
    from cinebridge.core import Store
    from cinebridge.engine import Engine

    remote = QuarkLikeRemote()
    store = Store(tmp_path)
    conn = store.save_connection(
        {
            "name": "夸克 · 测试",
            "kind": "quark",
            "config": {"cookie": "__pus=secretpus; __puus=p", "root": "/Cue影音"},
        }
    )
    task = store.enqueue("Test", "magnet:?xt=urn:btih:" + "cd" * 20, conn["id"], "/Cue影音")
    engine = Engine(store, downloader_factory=lambda c: remote)
    engine.tick()
    saved = store.task(task["id"])
    assert saved["status"] in ("submitted", "downloading")
    assert saved["remote_id"] == "task-xyz"
    assert remote.submissions == 1
    assert remote.remote_ids == ["task-xyz"]

    engine.tick()
    assert remote.remote_ids == ["task-xyz", "task-xyz"]
    assert store.task(task["id"])["status"] == "downloading"

    remote.state = "finished"
    engine.tick()
    assert store.task(task["id"])["status"] == "downloaded"
    remote.files = [{"name": "Test.mkv", "path": "/Cue影音/Test/Test.mkv", "size": 100}]
    engine.tick()
    saved = store.task(task["id"])
    assert saved["status"] == "completed"
    assert remote.submissions == 1


def test_store_migrates_legacy_tasks_table_remote_id(tmp_path):
    from cinebridge.core import Store

    Store(tmp_path)
    with sqlite3.connect(tmp_path / "cinebridge.db") as db:
        db.execute("ALTER TABLE tasks DROP COLUMN remote_id")
    Store(tmp_path)
    with sqlite3.connect(tmp_path / "cinebridge.db") as db:
        cols = {row[1] for row in db.execute("PRAGMA table_info(tasks)")}
    assert "remote_id" in cols


def test_store_active_drive_prefers_most_recent_binding_and_falls_back(tmp_path):
    from cinebridge.core import Store

    store = Store(tmp_path)
    p115 = store.save_connection(
        {"name": "115", "kind": "p115", "config": {"cookie": "__pus=a", "root": "/Cue影音"}}
    )
    quark = store.save_connection(
        {"name": "夸克", "kind": "quark", "config": {"cookie": "__pus=b", "root": "/Cue影音"}}
    )
    assert store.active_drive()["id"] == p115["id"]
    store.set_active_drive(quark["id"])
    assert store.active_drive()["id"] == quark["id"]
    sub = store.save_subscription(
        {
            "name": "Mine",
            "user_id": "example",
            "statuses": ["wish"],
            "downloader_id": quark["id"],
            "auto_download": True,
        }
    )
    store.unbind_drive("quark")
    assert store.active_drive()["id"] == p115["id"]
    assert store.subscription(sub["id"])["downloader_id"] == p115["id"]
    store.unbind_drive("p115")
    assert store.active_drive() is None
    assert store.subscription(sub["id"])["auto_download"] is False


def _client(tmp_path):
    from cinebridge.app import create_app

    application = create_app(tmp_path, worker=False, use_default_source=False)
    client = TestClient(application)
    return client, application


def test_quark_qr_api_binds_connection_and_redacts_cookie(tmp_path, monkeypatch):
    client, _ = _client(tmp_path)
    app_mod = __import__("cinebridge.app", fromlist=["x"])
    monkeypatch.setattr(
        app_mod, "quark_qr_start", lambda: {"token": "qtoken12345678", "login_url": "https://su.quark.cn/x"}
    )
    monkeypatch.setattr(app_mod, "quark_qr_image", lambda token: f"<svg><!--{token}--></svg>".encode())
    monkeypatch.setattr(app_mod, "quark_qr_poll", lambda token: {"state": "waiting", "message": "等待"})

    client.post("/api/cue/douban", json={"input": "11223344", "enabled": True})

    s = client.post("/api/quark/qr/start")
    assert s.status_code == 200
    tok = s.json()
    assert tok["token"] == "qtoken12345678"
    assert tok["image_url"] == "/api/quark/qr/image?token=qtoken12345678"

    img = client.get(tok["image_url"])
    assert img.status_code == 200
    assert img.headers["content-type"] == "image/svg+xml"
    assert img.headers["cache-control"] == "no-store"

    poll = client.post("/api/quark/qr/poll", json={"token": tok["token"], "root": "/Cue影音"})
    assert poll.status_code == 200
    assert poll.json()["state"] == "waiting"

    monkeypatch.setattr(
        app_mod,
        "quark_qr_poll",
        lambda token: {
            "state": "confirmed",
            "cookie": "__pus=secretpus; __puus=puus; __uid=u1",
            "account": "夸克测试",
            "user_id": "u1",
        },
    )
    poll = client.post("/api/quark/qr/poll", json={"token": tok["token"], "root": "/电影"})
    assert poll.status_code == 200
    body = poll.json()
    assert body["state"] == "confirmed"
    assert body["account"] == "夸克测试"
    assert "secretpus" not in json.dumps(body)
    assert body["connection"]["has_cookie"] is True
    assert body["connection"]["config"]["root"] == "/电影"

    st = client.get("/api/cue/state").json()
    assert st["setup_done"] is True
    assert st["mode"] == "115"
    assert st["has_115"] is True
    assert st["has_quark"] is True
    assert st["drive_kind"] == "quark"
    assert st["drive"]["kind"] == "quark"
    assert st["douban"]["auto_download"] is True
    assert "secretpus" not in json.dumps(st)

    conns = client.get("/api/connections")
    assert "secretpus" not in conns.text
    diag = client.get("/api/diagnostics")
    raw_diag = json.dumps(diag.json(), ensure_ascii=False)
    assert "secretpus" not in raw_diag
    assert any(c["kind"] == "quark" and c["name"] == "夸克网盘" for c in diag.json()["connections"])

    app_state = client.app.state
    rid = app_state.store.cache_resource(
        {
            "title": "星际穿越",
            "name": "Interstellar.2014.2160p",
            "year": 2014,
            "resolution": 2160,
            "size": 20_000_000_000,
            "magnet": "magnet:?xt=urn:btih:" + "ef" * 20,
            "format": "magnet",
        },
        "import",
    )["id"]
    task = client.post("/api/tasks", json={"resource_id": rid})
    assert task.status_code == 200
    assert task.json()["downloader_id"] == "quark-direct"

    unbind = client.delete("/api/cue/quark")
    assert unbind.status_code == 200
    after = unbind.json()
    assert after["has_115"] is False
    assert after["has_quark"] is False
    assert after["mode"] == "magnet"


def test_quark_connection_validation_and_field_preservation(tmp_path):
    client, _ = _client(tmp_path)
    missing = client.post(
        "/api/connections",
        json={"name": "夸克", "kind": "quark", "config": {"root": "/Cue影音"}, "enabled": True},
    )
    assert missing.status_code in (400, 422)
    assert "夸克 App 扫码登录" in missing.text

    bad_field = client.post(
        "/api/connections",
        json={
            "name": "夸克",
            "kind": "quark",
            "config": {"cookie": "x", "token": "nope"},
            "enabled": True,
        },
    )
    assert bad_field.status_code in (400, 422)

    saved = client.post(
        "/api/connections",
        json={
            "name": "夸克",
            "kind": "quark",
            "config": {"cookie": "__pus=secretpus; __uid=u9", "root": "/Cue影音", "account": "测试"},
            "enabled": True,
        },
    )
    assert saved.status_code == 200
    cid = saved.json()["id"]
    assert "secretpus" not in saved.text
    updated = client.post(
        "/api/connections",
        json={"id": cid, "name": "夸克改名", "kind": "quark", "config": {"root": "/电影"}, "enabled": True},
    )
    assert updated.status_code == 200
    store = client.app.state.store
    full = store.connection(cid, private=True)
    assert full["config"]["cookie"] == "__pus=secretpus; __uid=u9"
    assert full["config"]["root"] == "/电影"
    assert full["config"]["account"] == "测试"


def test_quark_folder_endpoints_browse_and_save(tmp_path, monkeypatch):
    client, _ = _client(tmp_path)
    app_mod = __import__("cinebridge.app", fromlist=["x"])
    calls = []

    class DummyQuark:
        def __init__(self, cfg):
            self.cfg = cfg

        def ls_dirs(self, path="/"):
            calls.append(("ls_dirs", path))
            return [
                {"name": "Cue影音", "path": "/Cue影音", "is_dir": True, "size": 0},
                {"name": "电影", "path": "/电影", "is_dir": True, "size": 0},
            ]

        def prepare(self, folder):
            calls.append(("prepare", folder))
            return "fid"

        def close(self):
            calls.append(("close", None))

    monkeypatch.setattr(app_mod, "QuarkDirect", DummyQuark)
    store = client.app.state.store
    store.save_connection(
        {"name": "夸克", "kind": "quark", "config": {"cookie": "__pus=x", "root": "/Cue影音"}}
    )
    fl = client.get("/api/115/folders", params={"path": "/"})
    assert fl.status_code == 200
    body = fl.json()
    assert body["path"] == "/"
    assert [f["name"] for f in body["folders"]] == ["Cue影音", "电影"]
    assert body["current_root"] == "/Cue影音"

    upd = client.post("/api/115/folder", json={"root": "/电影", "create": True})
    assert upd.status_code == 200
    assert upd.json()["config"]["root"] == "/电影"
    assert ("prepare", "/电影") in calls
    assert ("close", None) in calls


def test_quark_routes_blocked_in_demo_mode(tmp_path):
    from cinebridge.app import create_app

    application = create_app(tmp_path, demo_mode=True, worker=False, use_default_source=False)
    client = TestClient(application)
    for method, path, payload in [
        ("POST", "/api/quark/qr/start", None),
        ("POST", "/api/quark/qr/poll", {"token": "qtoken12345678"}),
        ("DELETE", "/api/cue/quark", None),
    ]:
        resp = client.request(method, path, json=payload)
        assert resp.status_code == 403
        assert resp.json().get("demo_mode") is True
    img = client.get("/api/quark/qr/image", params={"token": "qtoken12345678"})
    assert img.status_code == 403
    st = client.get("/api/cue/state").json()
    assert st["has_quark"] is False
    assert st["drive_kind"] == ""


def test_quark_direct_media_files_strict_detects_missing_and_propagates_network_errors():
    state = {"fail": False}

    def handler(request):
        if state["fail"]:
            raise httpx.ConnectError("boom", request=request)
        if "file/sort" not in request.url.path:
            raise AssertionError(f"unexpected request {request.url}")
        fid = request.url.params.get("pdir_fid")
        if fid == "0":
            rows = [{"fid": "root1", "file_name": "Cue影音", "dir": True, "size": 0}]
        elif fid == "root1":
            rows = [
                {"fid": "v1", "file_name": "a.mkv", "file": True, "size": 123},
                {"fid": "m1", "file_name": "Movie", "dir": True, "size": 0},
            ]
        elif fid == "m1":
            rows = [{"fid": "v2", "file_name": "b.mp4", "file": True, "size": 456}]
        else:
            rows = []
        return httpx.Response(200, json={"status": 200, "code": 0, "data": {"list": rows}})

    d = _direct(handler)
    assert sorted(d.media_files_strict("/Cue影音")) == ["/Cue影音/Movie/b.mp4", "/Cue影音/a.mkv"]
    assert d.media_files_strict("/Cue影音/Missing") == []
    state["fail"] = True
    with pytest.raises(httpx.ConnectError):
        d.media_files_strict("/Cue影音/Movie")


class StrictQuarkRemote(QuarkLikeRemote):
    def __init__(self):
        super().__init__()
        self.strict_files = []

    def media_files_strict(self, folder):
        return list(self.strict_files)


def test_engine_marks_completed_task_failed_when_quark_files_deleted(tmp_path):
    from cinebridge.core import Store
    from cinebridge.engine import Engine

    remote = StrictQuarkRemote()
    store = Store(tmp_path)
    conn = store.save_connection(
        {
            "name": "夸克 · 测试",
            "kind": "quark",
            "config": {"cookie": "__pus=secretpus; __puus=p", "root": "/Cue影音"},
        }
    )
    task = store.enqueue("Test", "magnet:?xt=urn:btih:" + "cd" * 20, conn["id"], "/Cue影音")
    engine = Engine(store, downloader_factory=lambda c: remote)
    engine.tick()
    remote.state = "finished"
    engine.tick()
    remote.files = ["/Cue影音/Test/Test.mkv"]
    remote.strict_files = ["/Cue影音/Test/Test.mkv"]
    engine.tick()
    assert store.task(task["id"])["status"] == "completed"

    engine._last_completed_check = 0
    engine.tick()
    assert store.task(task["id"])["status"] == "completed"

    remote.strict_files = []
    engine._last_completed_check = 0
    engine.tick()
    failed = store.task(task["id"])
    assert failed["status"] == "failed"
    assert "已被删除" in failed["message"]
    assert failed["files"] == []
    assert failed["remote_id"] == ""

    again = store.enqueue("Test", task["magnet"], conn["id"], "/Cue影音")
    assert again["id"] == task["id"]
    assert again["status"] == "queued"
    assert again["files"] == []
    assert again["message"] == "已重新提交"

    remote.state = "finished"
    remote.files = ["/Cue影音/Test/Test.mkv", "/Cue影音/Test/Extra.mkv"]
    engine.tick()
    remote.strict_files = ["/Cue影音/Test/Extra.mkv"]
    engine._last_completed_check = 0
    engine.tick()
    partial = store.task(task["id"])
    assert partial["status"] == "failed"
    assert "已被删除" in partial["message"]


def test_task_readd_rechecks_quark_and_requeues_deleted_task(tmp_path, monkeypatch):
    from cinebridge import app as app_mod

    class FakeQuark:
        existing = []
        instances = []

        def __init__(self, cfg):
            self.cfg = cfg
            self.closed = False
            FakeQuark.instances.append(self)

        def media_files_strict(self, folder):
            return list(FakeQuark.existing)

        def close(self):
            self.closed = True

    monkeypatch.setattr(app_mod, "QuarkDirect", FakeQuark)
    monkeypatch.setattr(app_mod, "detect_lan_ip", lambda: "192.168.50.42")
    application = app_mod.create_app(tmp_path, worker=False, use_default_source=False)
    store = application.state.store
    conn = store.save_connection(
        {
            "name": "夸克 · 测试",
            "kind": "quark",
            "config": {"cookie": "__pus=secretpus; __puus=p", "root": "/Cue影音"},
        }
    )
    task = store.enqueue("Test", "magnet:?xt=urn:btih:" + "ef" * 20, conn["id"], "/Cue影音")
    expected_file = f"{task['folder']}/Test.mkv"
    store.update_task(
        task["id"],
        status="completed",
        progress=100,
        files=[expected_file],
        remote_id="rid-1",
        message="done",
    )
    client = TestClient(application)

    FakeQuark.existing = [expected_file]
    res = client.post(f"/api/tasks/{task['id']}/readd")
    assert res.status_code == 200
    assert res.json()["state"] == "exists"
    assert store.task(task["id"])["status"] == "completed"
    assert FakeQuark.instances[-1].closed is True

    FakeQuark.existing = []
    res = client.post(f"/api/tasks/{task['id']}/readd")
    assert res.status_code == 200
    assert res.json()["state"] == "requeued"
    requeued = store.task(task["id"])
    assert requeued["status"] == "queued"
    assert requeued["files"] == []
    assert requeued["remote_id"] == ""
    assert "重新添加" in requeued["message"]

    store.update_task(task["id"], status="failed", message="x")
    before = len(FakeQuark.instances)
    res = client.post(f"/api/tasks/{task['id']}/readd")
    assert res.status_code == 200
    assert res.json()["state"] == "requeued"
    assert len(FakeQuark.instances) == before


def test_quark_direct_ls_exposes_mtime():
    def handler(request):
        if request.url.path.endswith("/file/sort"):
            return httpx.Response(
                200,
                json={
                    "status": 200,
                    "code": 0,
                    "data": {
                        "list": [
                            {
                                "fid": "f1",
                                "file_name": "Movie.mkv",
                                "size": 10,
                                "dir": False,
                                "updated_at": 1700000000000,
                            }
                        ]
                    },
                },
            )
        raise AssertionError(f"unexpected request {request.url}")

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False) as client:
        d = QuarkDirect({"cookie": COOKIE}, http=client)
        items = d.ls("/")
    assert items == [
        {
            "name": "Movie.mkv",
            "path": "/Movie.mkv",
            "is_dir": False,
            "size": 10,
            "fid": "f1",
            "mtime": 1700000000.0,
        }
    ]


def test_quark_direct_reuses_shared_api_http_client(monkeypatch):
    fake = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={})))
    monkeypatch.setattr(quark_mod, "_API_CLIENT", None)
    monkeypatch.setattr(quark_mod, "_http_client", lambda *a, **k: fake)
    d1 = QuarkDirect({"cookie": COOKIE})
    d2 = QuarkDirect({"cookie": COOKIE})
    assert d1.http is fake
    assert d2.http is fake
    fake.close()
