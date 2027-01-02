import base64
import threading
import time
import xml.etree.ElementTree as ET
from email.utils import formatdate

import httpx
from fastapi.testclient import TestClient


class FakeClient:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class FakeResponse:
    def __init__(self, content=b"0123456789", status_code=200, headers=None):
        self.status_code = status_code
        self.headers = httpx.Headers(
            headers
            or {
                "content-type": "video/x-matroska",
                "content-length": str(len(content)),
            }
        )
        self._content = content
        self.closed = False

    def iter_bytes(self, chunk_size=65536):
        for i in range(0, len(self._content), chunk_size):
            yield self._content[i : i + chunk_size]

    def close(self):
        self.closed = True


class FakeQuark:
    instances = []
    download_calls = []
    stream_response = None

    def __init__(self, cfg):
        self.cfg = cfg
        self.closed = False
        FakeQuark.instances.append(self)

    def stat(self, path):
        if path == "/":
            return {"name": "", "path": "/", "is_dir": True, "size": 0, "fid": "0"}
        if path == "/Cue影音":
            return {"name": "Cue影音", "path": "/Cue影音", "is_dir": True, "size": 0, "fid": "d1"}
        if path == "/Cue影音/沙丘 2 (2024).mkv":
            return {
                "name": "沙丘 2 (2024).mkv",
                "path": path,
                "is_dir": False,
                "size": 10,
                "fid": "f1",
            }
        raise ValueError(f"夸克网盘中找不到文件 {path}")

    def ls(self, path):
        if path == "/":
            return [
                {"name": "Cue影音", "path": "/Cue影音", "is_dir": True, "size": 0, "fid": "d1"},
                {"name": "其他", "path": "/其他", "is_dir": True, "size": 0, "fid": "d2"},
            ]
        if path == "/Cue影音":
            return [
                {
                    "name": "沙丘 2 (2024).mkv",
                    "path": "/Cue影音/沙丘 2 (2024).mkv",
                    "is_dir": False,
                    "size": 10,
                    "fid": "f1",
                }
            ]
        return []

    def open_download(self, fid, range_header=""):
        FakeQuark.download_calls.append((fid, range_header))
        FakeQuark.last_client = FakeClient()
        if FakeQuark.stream_response is not None:
            return FakeQuark.last_client, FakeQuark.stream_response
        if range_header == "bytes=0-4":
            return FakeQuark.last_client, FakeResponse(
                content=b"01234",
                status_code=206,
                headers={
                    "content-type": "video/x-matroska",
                    "content-length": "5",
                    "content-range": "bytes 0-4/10",
                },
            )
        return FakeQuark.last_client, FakeResponse()

    def close(self):
        self.closed = True


def _make_app(tmp_path, monkeypatch, with_drive=True, adapter_cls=FakeQuark):
    from cinebridge import app as app_mod

    FakeQuark.instances = []
    FakeQuark.download_calls = []
    FakeQuark.stream_response = None
    monkeypatch.setattr(app_mod, "QuarkDirect", adapter_cls)
    monkeypatch.setattr(app_mod, "detect_lan_ip", lambda: "192.168.50.42")
    application = app_mod.create_app(tmp_path, worker=False, use_default_source=False)
    store = application.state.store
    if with_drive:
        store.save_connection(
            {
                "name": "夸克 · 测试",
                "kind": "quark",
                "config": {"cookie": "secretpus", "root": "/Cue影音"},
            }
        )
    client = TestClient(application)
    return client, application, store


def _dav_xml(text):
    return ET.fromstring(text)


def test_webdav_options_and_propfind_listing(tmp_path, monkeypatch):
    client, _, _ = _make_app(tmp_path, monkeypatch)

    opt = client.request("OPTIONS", "/dav")
    assert opt.status_code == 200
    assert opt.headers["dav"] == "1"
    allow = opt.headers["allow"]
    assert "PROPFIND" in allow and "GET" in allow
    assert "PUT" not in allow
    assert opt.headers["accept-ranges"] == "bytes"

    res = client.request("PROPFIND", "/dav", headers={"Depth": "1"})
    assert res.status_code == 207
    assert "xml" in res.headers["content-type"]
    root = _dav_xml(res.text)
    ns = {"d": "DAV:"}
    responses = root.findall("d:response", ns)
    hrefs = [r.find("d:href", ns).text for r in responses]
    assert hrefs[0] == "/dav/"
    assert "/dav/Cue%E5%BD%B1%E9%9F%B3/" in hrefs
    assert "/dav/%E5%85%B6%E4%BB%96/" in hrefs
    assert len(responses) == 3
    # Root is a collection
    assert responses[0].find(".//d:resourcetype/d:collection", ns) is not None
    # Display name is unescaped Chinese
    names = [r.find(".//d:displayname", ns).text for r in responses]
    assert "Cue影音" in names

    depth0 = client.request("PROPFIND", "/dav", headers={"Depth": "0"})
    assert depth0.status_code == 207
    assert len(_dav_xml(depth0.text).findall("d:response", {"d": "DAV:"})) == 1


def test_webdav_propfind_file_and_subdir(tmp_path, monkeypatch):
    client, _, _ = _make_app(tmp_path, monkeypatch)
    ns = {"d": "DAV:"}

    sub = client.request("PROPFIND", "/dav/Cue影音", headers={"Depth": "1"})
    assert sub.status_code == 207
    responses = _dav_xml(sub.text).findall("d:response", ns)
    hrefs = [r.find("d:href", ns).text for r in responses]
    assert hrefs[0] == "/dav/Cue%E5%BD%B1%E9%9F%B3/"
    assert "/dav/Cue%E5%BD%B1%E9%9F%B3/%E6%B2%99%E4%B8%98%202%20%282024%29.mkv" in hrefs
    file_node = responses[1]
    assert file_node.find(".//d:getcontentlength", ns).text == "10"
    assert file_node.find(".//d:getcontenttype", ns).text == "video/x-matroska"
    assert file_node.find(".//d:resourcetype/d:collection", ns) is None

    miss = client.request("PROPFIND", "/dav/不存在", headers={"Depth": "0"})
    assert miss.status_code == 404


def test_webdav_get_head_and_range_proxy(tmp_path, monkeypatch):
    client, _, _ = _make_app(tmp_path, monkeypatch)
    path = "/dav/Cue%E5%BD%B1%E9%9F%B3/%E6%B2%99%E4%B8%98%202%20%282024%29.mkv"

    got = client.get(path)
    assert got.status_code == 200
    assert got.content == b"0123456789"
    assert got.headers["content-type"] == "video/x-matroska"
    assert got.headers["accept-ranges"] == "bytes"
    assert FakeQuark.download_calls[-1] == ("f1", "bytes=0-9")
    assert FakeQuark.last_client.closed is True

    ranged = client.get(path, headers={"Range": "bytes=0-4"})
    assert ranged.status_code == 206
    assert ranged.content == b"01234"
    assert ranged.headers["content-range"] == "bytes 0-4/10"
    assert ranged.headers["content-length"] == "5"
    # The full chunk was already fetched and cached, so the range request is a cache hit.
    assert FakeQuark.download_calls == [("f1", "bytes=0-9")]

    calls_before_head = list(FakeQuark.download_calls)
    head = client.head(path)
    assert head.status_code == 200
    assert head.content == b""
    assert head.headers["content-length"] == "10"
    assert FakeQuark.download_calls == calls_before_head
    assert FakeQuark.last_client.closed is True


def test_webdav_is_read_only_and_reports_errors(tmp_path, monkeypatch):
    client, _, _ = _make_app(tmp_path, monkeypatch)
    for method in ("PUT", "DELETE", "MKCOL", "MOVE", "COPY", "PROPPATCH"):
        res = client.request(method, "/dav/Cue影音/new.txt", content=b"x")
        assert res.status_code == 405
        assert "PROPFIND" in res.headers["allow"]
    dir_get = client.get("/dav/Cue%E5%BD%B1%E9%9F%B3")
    assert dir_get.status_code == 405

    FakeQuark.stream_response = FakeResponse(status_code=404, content=b"")
    path = "/dav/Cue%E5%BD%B1%E9%9F%B3/%E6%B2%99%E4%B8%98%202%20%282024%29.mkv"
    bad = client.get(path)
    assert bad.status_code == 502
    assert FakeQuark.last_client.closed is True

    FakeQuark.stream_response = FakeResponse(status_code=416, content=b"", headers={"content-range": "bytes */10"})
    unsat = client.get(path, headers={"Range": "bytes=99-100"})
    assert unsat.status_code == 416
    assert unsat.headers["content-range"] == "bytes */10"


def test_webdav_without_quark_and_demo_mode(tmp_path, monkeypatch):
    client, _, _ = _make_app(tmp_path, monkeypatch, with_drive=False)
    res = client.request("PROPFIND", "/dav", headers={"Depth": "1"})
    assert res.status_code == 503
    assert "夸克" in res.text

    from cinebridge import app as app_mod

    demo = app_mod.create_app(tmp_path / "demo", demo_mode=True, worker=False, use_default_source=False)
    dc = TestClient(demo)
    assert dc.request("PROPFIND", "/dav").status_code == 403
    assert dc.request("OPTIONS", "/dav").status_code == 403


def test_webdav_external_auth_and_lan_access(tmp_path, monkeypatch):
    client, _, store = _make_app(tmp_path, monkeypatch)
    external = {"Host": "cue.example.com"}

    blocked = client.request("PROPFIND", "/dav", headers=external)
    assert blocked.status_code == 403
    assert "外网访问未开启" in blocked.text

    store.set_remote_password("pass1234")
    need = client.request("PROPFIND", "/dav", headers=external)
    assert need.status_code == 401
    assert need.headers["www-authenticate"].startswith("Basic ")
    assert "需要 Cue 访问密码" in need.text

    wrong = base64.b64encode(b"cue:wrongpass").decode()
    bad = client.request(
        "PROPFIND", "/dav", headers={**external, "Authorization": f"Basic {wrong}"}
    )
    assert bad.status_code == 401

    good = base64.b64encode(b"cue:pass1234").decode()
    ok = client.request(
        "PROPFIND", "/dav", headers={**external, "Depth": "0", "Authorization": f"Basic {good}"}
    )
    assert ok.status_code == 207

    token_ok = client.request(
        "PROPFIND", "/dav", headers={**external, "Depth": "0", "Authorization": f"Bearer {store.token}"}
    )
    assert token_ok.status_code == 207

    lan = client.request("PROPFIND", "/dav", headers={"Host": "192.168.50.42:8766", "Depth": "0"})
    assert lan.status_code == 207


def test_cue_state_exposes_webdav_url(tmp_path, monkeypatch):
    client, _, _ = _make_app(tmp_path, monkeypatch)
    st = client.get("/api/cue/state").json()
    assert st["has_webdav"] is True
    assert st["webdav_url"] == "http://192.168.50.42:8766/dav"


class RangeQuark(FakeQuark):
    content = b"0123456789abcdefghijklmnopqrstuvwxyz"
    calls = []
    responses = []
    clients = []

    def stat(self, path):
        if path == "/Cue影音/沙丘 2 (2024).mkv":
            return {
                "name": "沙丘 2 (2024).mkv",
                "path": path,
                "is_dir": False,
                "size": len(self.content),
                "fid": "f1",
            }
        return super().stat(path)

    def open_download(self, fid, range_header=""):
        RangeQuark.calls.append((fid, range_header))
        start, end = 0, len(self.content) - 1
        if range_header.startswith("bytes="):
            first, _, last = range_header.split("=", 1)[1].partition("-")
            start = int(first)
            if last:
                end = min(int(last), len(self.content) - 1)
        data = self.content[start : end + 1]
        response = FakeResponse(
            content=data,
            status_code=206,
            headers={
                "content-type": "video/x-matroska",
                "content-length": str(len(data)),
                "content-range": f"bytes {start}-{end}/{len(self.content)}",
            },
        )
        client = FakeClient()
        RangeQuark.clients.append(client)
        RangeQuark.responses.append(response)
        return client, response


def test_webdav_parallel_stream_uses_bounded_segments(tmp_path, monkeypatch):
    from cinebridge import app as app_mod

    RangeQuark.calls = []
    RangeQuark.responses = []
    RangeQuark.clients = []
    monkeypatch.setattr(app_mod, "_DAV_FIRST_SEGMENT_SIZE", 8)
    monkeypatch.setattr(app_mod, "_DAV_SEGMENT_SIZE", 8)
    monkeypatch.setattr(app_mod, "_DAV_PREFETCH_SEGMENTS", 2)
    client, _, _ = _make_app(tmp_path, monkeypatch, adapter_cls=RangeQuark)
    path = "/dav/Cue%E5%BD%B1%E9%9F%B3/%E6%B2%99%E4%B8%98%202%20%282024%29.mkv"

    got = client.get(path, headers={"Range": "bytes=3-"})
    assert got.status_code == 206
    assert got.content == RangeQuark.content[3:]
    assert got.headers["content-range"] == f"bytes 3-{len(RangeQuark.content) - 1}/{len(RangeQuark.content)}"
    assert got.headers["content-length"] == str(len(RangeQuark.content) - 3)
    assert sorted(call[1] for call in RangeQuark.calls) == [
        "bytes=0-7",
        "bytes=16-23",
        "bytes=24-31",
        "bytes=32-35",
        "bytes=8-15",
    ]
    assert all(resp.closed for resp in RangeQuark.responses)
    assert all(cli.closed for cli in RangeQuark.clients)
    assert all(inst.closed for inst in FakeQuark.instances)


def test_webdav_range_probe_does_not_overfetch(tmp_path, monkeypatch):
    client, _, _ = _make_app(tmp_path, monkeypatch)
    path = "/dav/Cue%E5%BD%B1%E9%9F%B3/%E6%B2%99%E4%B8%98%202%20%282024%29.mkv"

    probe = client.get(path, headers={"Range": "bytes=0-4"})
    assert probe.status_code == 206
    assert probe.content == b"01234"
    assert FakeQuark.download_calls == [("f1", "bytes=0-4")]


def test_webdav_chunk_cache_single_flight_and_eviction(monkeypatch):
    from cinebridge import app as app_mod

    monkeypatch.setattr(app_mod, "_DAV_CHUNK_CACHE_BYTES", 8)
    monkeypatch.setattr(app_mod, "_DAV_CHUNK_CACHE_TTL", 60.0)
    cache = app_mod._DavChunkCache()
    started = threading.Event()
    release = threading.Event()
    calls = []

    def loader():
        calls.append("first")
        started.set()
        assert release.wait(2)
        return b"12345678"

    try:
        key0 = ("c1", "f1", 16, 0)
        fut1 = cache.get_or_schedule(key0, loader)
        assert started.wait(2)
        fut2 = cache.get_or_schedule(key0, lambda: b"duplicate")
        assert fut2 is fut1
        release.set()
        assert fut1.result(timeout=2) == b"12345678"
        assert calls == ["first"]
        assert cache.get_or_schedule(key0, lambda: b"duplicate") is fut1

        key1 = ("c1", "f1", 16, 1)
        fut4 = cache.get_or_schedule(key1, lambda: b"abcdefgh")
        assert fut4.result(timeout=2) == b"abcdefgh"
        deadline = time.time() + 2
        while time.time() < deadline and cache.peek_existing(key0) is not None:
            time.sleep(0.01)
        assert cache.peek_existing(key0) is None
        assert cache.peek_existing(key1) is not None
    finally:
        release.set()
        cache.close()


def test_webdav_prefetcher_keeps_inflight_chunks_after_disconnect(monkeypatch):
    from cinebridge import app as app_mod

    monkeypatch.setattr(app_mod, "_DAV_FIRST_SEGMENT_SIZE", 8)
    monkeypatch.setattr(app_mod, "_DAV_SEGMENT_SIZE", 4)
    monkeypatch.setattr(app_mod, "_DAV_PREFETCH_SEGMENTS", 2)
    monkeypatch.setattr(app_mod, "_DAV_CHUNK_CACHE_BYTES", 1024 * 1024)
    content = b"0123456789abcdefghijklmnopqrstuvwxyz"
    started = threading.Event()
    release = threading.Event()
    calls = []

    class SlowAdapter:
        def __init__(self):
            self.closed = False

        def open_download(self, fid, range_header=""):
            calls.append(range_header)
            if range_header != "bytes=0-7":
                started.set()
                release.wait(2)
            start, end = 0, len(content) - 1
            if range_header.startswith("bytes="):
                first, _, last = range_header.split("=", 1)[1].partition("-")
                start = int(first)
                if last:
                    end = min(int(last), len(content) - 1)
            data = content[start : end + 1]
            return FakeClient(), FakeResponse(
                content=data,
                status_code=206,
                headers={
                    "content-length": str(len(data)),
                    "content-range": f"bytes {start}-{end}/{len(content)}",
                },
            )

        def close(self):
            self.closed = True

    cache = app_mod._DavChunkCache()
    adapter1 = SlowAdapter()
    lease1 = app_mod._DavAdapterLease(adapter1)
    p1 = app_mod._DavSegmentPrefetcher(
        lease1, cache, "c1", "f1", len(content), 0, len(content) - 1
    )
    try:
        p1.prefetch_initial()
        assert p1.result(0) == content[:8]
        assert started.wait(2)
        p1.close()
        assert adapter1.closed is False
        release.set()
        full_key = ("c1", "f1", len(content), 1)
        deadline = time.time() + 3
        fut = None
        while time.time() < deadline:
            fut = cache.peek_existing(full_key)
            if fut is not None:
                try:
                    if fut.result(timeout=1) == content[8:12]:
                        break
                except Exception:
                    pass
            time.sleep(0.01)
        assert fut is not None
        deadline = time.time() + 2
        while not adapter1.closed and time.time() < deadline:
            time.sleep(0.01)
        assert adapter1.closed is True

        adapter2 = SlowAdapter()
        calls.clear()
        lease2 = app_mod._DavAdapterLease(adapter2)
        p2 = app_mod._DavSegmentPrefetcher(lease2, cache, "c1", "f1", len(content), 8, 11)
        try:
            p2.prefetch_initial()
            assert p2.result(0) == content[8:12]
        finally:
            p2.close()
        assert calls == []
        assert adapter2.closed is True
    finally:
        release.set()
        p1.close()
        cache.close()


def test_webdav_prefetcher_reads_ahead_beyond_bounded_range(monkeypatch):
    from cinebridge import app as app_mod

    RangeQuark.calls = []
    RangeQuark.responses = []
    RangeQuark.clients = []
    monkeypatch.setattr(app_mod, "_DAV_FIRST_SEGMENT_SIZE", 8)
    monkeypatch.setattr(app_mod, "_DAV_SEGMENT_SIZE", 8)
    monkeypatch.setattr(app_mod, "_DAV_PREFETCH_SEGMENTS", 2)
    monkeypatch.setattr(app_mod, "_DAV_CHUNK_CACHE_BYTES", 1024 * 1024)
    cache = app_mod._DavChunkCache()
    adapter = RangeQuark({"cookie": "x"})
    lease = app_mod._DavAdapterLease(adapter)
    p = app_mod._DavSegmentPrefetcher(
        lease, cache, "c-readahead", "f1", len(RangeQuark.content), 0, 7
    )
    try:
        assert p.deliver_count == 1
        assert p.segment_count == 3
        p.prefetch_initial()
        assert p.result(0) == RangeQuark.content[:8]
        deadline = time.time() + 2
        while time.time() < deadline and len(RangeQuark.calls) < 3:
            time.sleep(0.01)
        assert sorted(call[1] for call in RangeQuark.calls) == [
            "bytes=0-7",
            "bytes=16-23",
            "bytes=8-15",
        ]
        assert cache.peek_existing(("c-readahead", "f1", len(RangeQuark.content), 1)) is not None
        assert cache.peek_existing(("c-readahead", "f1", len(RangeQuark.content), 2)) is not None
    finally:
        p.close()
        cache.close()


class MtimeQuark(FakeQuark):
    def stat(self, path):
        item = super().stat(path)
        if path == "/Cue影音/沙丘 2 (2024).mkv":
            item = dict(item, mtime=1700000000.0)
        return item


def test_webdav_stable_mtime_and_conditional_requests(tmp_path, monkeypatch):
    client, _, _ = _make_app(tmp_path, monkeypatch, adapter_cls=MtimeQuark)
    path = "/dav/Cue%E5%BD%B1%E9%9F%B3/%E6%B2%99%E4%B8%98%202%20%282024%29.mkv"
    expected_mtime = formatdate(1700000000, usegmt=True)

    prop = client.request("PROPFIND", "/dav/Cue%E5%BD%B1%E9%9F%B3/%E6%B2%99%E4%B8%98%202%20%282024%29.mkv", headers={"Depth": "0"})
    assert prop.status_code == 207
    ns = {"d": "DAV:"}
    node = _dav_xml(prop.text).find("d:response", ns)
    assert node.find(".//d:getlastmodified", ns).text == expected_mtime

    got = client.get(path, headers={"Range": "bytes=0-4"})
    assert got.status_code == 206
    assert got.headers["last-modified"] == expected_mtime
    etag = got.headers["etag"]
    assert etag == '"f1-10"'

    calls = list(FakeQuark.download_calls)
    cached = client.get(path, headers={"If-None-Match": etag})
    assert cached.status_code == 304
    assert cached.content == b""
    assert cached.headers["last-modified"] == expected_mtime
    assert FakeQuark.download_calls == calls

    fresh = client.get(path, headers={"If-Modified-Since": formatdate(1700000100, usegmt=True)})
    assert fresh.status_code == 304
    assert FakeQuark.download_calls == calls


class CountingQuark(FakeQuark):
    calls = []

    def stat(self, path):
        CountingQuark.calls.append(("stat", path))
        return super().stat(path)

    def ls(self, path):
        CountingQuark.calls.append(("ls", path))
        return super().ls(path)


def test_webdav_listing_primes_metadata_cache_for_playback(tmp_path, monkeypatch):
    CountingQuark.calls = []
    client, _, _ = _make_app(tmp_path, monkeypatch, adapter_cls=CountingQuark)
    dir_path = "/dav/Cue%E5%BD%B1%E9%9F%B3"
    file_path = "/dav/Cue%E5%BD%B1%E9%9F%B3/%E6%B2%99%E4%B8%98%202%20%282024%29.mkv"

    first = client.request("PROPFIND", dir_path, headers={"Depth": "1"})
    assert first.status_code == 207
    calls_after_listing = list(CountingQuark.calls)
    assert ("ls", "/Cue影音") in calls_after_listing

    second = client.request("PROPFIND", dir_path, headers={"Depth": "1"})
    assert second.status_code == 207
    assert CountingQuark.calls == calls_after_listing

    got = client.get(file_path, headers={"Range": "bytes=0-4"})
    assert got.status_code == 206
    assert got.content == b"01234"
    assert CountingQuark.calls == calls_after_listing
