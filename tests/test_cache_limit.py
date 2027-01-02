import os
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from cinebridge.poster_cache import PosterCache


def test_recent_survives(tmp_path):
    block = tmp_path.stat().st_blksize
    cache = PosterCache(tmp_path, block*2, 0)
    a,b,c = (tmp_path/f"{i}.jpg" for i in range(3))
    for p in [a,b]:
        p.write_bytes(b"x"*block)
        os.utime(p, (10,10))
    cache.startup()
    assert cache.read(a)
    cache.put(c,b"z"*block)
    assert a.exists() and not b.exists() and c.exists()


def test_startup_and_concurrent_bound(tmp_path):
    block = tmp_path.stat().st_blksize
    cache = PosterCache(tmp_path,block*3,0)
    for name in ["master.key","other.jpg","1.jpg","2.jpg","3.jpg","4.jpg"]:
        (tmp_path/name).write_bytes(b"x"*block)
    cache.startup()
    assert len(list(tmp_path.iterdir()))==5
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda i:cache.put(tmp_path/f"{i}.jpg",b"v"*block), range(10,50)))
    assert (tmp_path/"master.key").exists() and (tmp_path/"other.jpg").exists()
    assert len(list(tmp_path.iterdir()))==5


def test_low_space_keeps_existing(tmp_path,monkeypatch):
    cache=PosterCache(tmp_path)
    (tmp_path/"1.jpg").write_bytes(b"a"*200)
    monkeypatch.setattr("cinebridge.poster_cache.shutil.disk_usage",lambda _:SimpleNamespace(free=1024**3))
    cache.put(tmp_path/"2.jpg", b"b"*200)
    assert not (tmp_path/"2.jpg").exists()
    assert cache.read(tmp_path/"1.jpg")==b"a"*200


def test_low_space_endpoint(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from cinebridge.app import create_app
    app = create_app(tmp_path, worker=False)
    image = b"\xff\xd8\xff" + b"x"*200
    monkeypatch.setattr(app.state.store, "watchlist_cover", lambda _: "example")
    monkeypatch.setattr("cinebridge.app.fetch_poster", lambda _: image)
    monkeypatch.setattr("cinebridge.poster_cache.shutil.disk_usage",lambda _:SimpleNamespace(free=1234))
    with TestClient(app) as c:
        assert c.get("/api/posters/222").content == image
        assert not (tmp_path/"posters"/"222.jpg").exists()
