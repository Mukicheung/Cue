from types import SimpleNamespace

from cinebridge.naming import apply_plan, plan


def preview(files, title="示例", year=2024):
    store = SimpleNamespace(watchlist_by_task_id=lambda _: dict(title=title, year=year),
                            resource_by_info_hash=lambda _: None)
    drive = SimpleNamespace(ls=lambda _: [dict(path="/t/"+n, size=v, is_dir=False) for n,v in files.items()])
    return plan(store, drive, dict(id="a", info_hash="b", folder="/t", title=title), ["/t/"+n for n in files])


def test_movie_and_subtitles():
    assert preview({"foo.mp4":10**9,"foo.zh.srt":100,"ad.mp4":1000}) == [
        ("/t/foo.mp4","/t/示例 (2024).mp4"),("/t/foo.zh.srt","/t/示例 (2024).zh.srt")]


def test_episodes():
    assert [dst for _,dst in preview({"foo.S02E01.mkv":5,"第2季第02集.mkv":4},"示例 第二季")] == [
        "/t/示例 S02E01.mkv","/t/示例 S02E02.mkv"]


def test_skip_ambiguous():
    assert not preview({"foo.mp4":5,"bar.mp4":4})
    assert not preview({"foo.mp4":5},year=None)
    assert not preview({"EP07.mkv":5})
    assert not preview({"x.S01E01.mkv":5,"y.S01E01.mkv":4})
    assert not preview({"foo.mp4":10**9,"示例 (2024).mp4":1})
    assert not preview({"foo.S01E01E02.mkv":5})


def test_failure_keeps_progress():
    def rename(src, dst):
        if src=="b":
            raise ValueError()
    result, note = apply_plan(SimpleNamespace(rename_media=rename), ["a","b"], [("a","c"),("b","d")])
    assert result == ["c","b"] and "核对" in note


def test_flatten_subtitles_and_sync_folder():
    from cinebridge.naming import organize
    store = SimpleNamespace(watchlist_by_task_id=lambda _: dict(title="示例",year=2024),
                            resource_by_info_hash=lambda _: None)
    folder = "/库/原名 [12345678]"
    sub = folder + "/压制组"
    files = [sub+"/raw.mp4"]
    entries = [dict(path=sub+"/"+n,size=100,is_dir=False) for n in
               ("raw.mp4","RAW.chs.forced.srt","raw.ass","other.srt")]
    actions = []
    drive = SimpleNamespace(ls=lambda p: entries if p == sub else [],
                            rename_media=lambda a,b,**kw:actions.append((a,b,kw)),
                            move_files=lambda a,b:actions.append((a,b)))
    task = dict(folder=folder,id="tid",title="test",info_hash="h")
    changes = plan(store,drive,task,files,layout=True)
    assert len(changes)==4
    assert changes[1][1]==folder+"/示例 (2024).chs.forced.srt"
    root, result, _ = organize(drive,task,files,changes)
    assert result==["/库/示例 (2024)/示例 (2024).mp4"]
    assert root=="/库/示例 (2024)" and actions[-1][-1]=={"directory":True}
    assert len(actions[-2][0])==3


def test_lost_file_retry_and_remove(tmp_path):
    from fastapi.testclient import TestClient

    from cinebridge.app import create_app
    from cinebridge.quark import MissingDirectory
    app=create_app(tmp_path,worker=False)
    client=TestClient(app)
    store=app.state.store
    store.save_connection(dict(id="q",kind="quark",name="q",config={"root":"/库","cookie":"fake"}))
    magnet="magnet:?xt=urn:btih:"+"b"*40
    task=store.enqueue("示例",magnet,"q","/库")
    tid=task["id"]
    store.update_task(tid,status="completed",files=[task["folder"]+"/a.mp4"])
    def fail(parent):
        raise TimeoutError()
    remote=SimpleNamespace(ls=fail,close=lambda:None)
    app.state.engine.downloader_factory=lambda _:remote
    check="/api/quark/check/"+tid
    assert client.post(check).status_code==400
    assert store.task(tid)["status"]=="completed"
    def gone(parent):
        raise MissingDirectory()
    remote.ls=gone
    assert client.post(check).json()["status"]=="missing"
    remote.ls=lambda p:[dict(path=p+"/a.mp4",size=1,is_dir=False)]
    assert client.post(check).json()["status"]=="completed"
    remote.ls=lambda p:[]
    assert client.post(check).json()["status"]=="missing"
    assert client.post("/api/tasks/"+tid+"/retry",json={}).status_code==200
    assert store.task(tid)["status"]=="queued" and not store.task(tid)["files"]
    store.update_task(tid,status="completed")
    assert client.delete("/api/tasks/"+tid).status_code==200
    assert store.enqueue("示例",magnet,"q","/库")["id"]!=tid


def test_infuse_season_year_and_subtitle():
    store = SimpleNamespace(watchlist_by_task_id=lambda _: dict(title="生活大爆炸 第十二季",year=2018),
                            resource_by_info_hash=lambda _: None)
    old = "/库/生活大爆炸 (2018)"
    base = old+"/生活大爆炸 (2018) - S12E01"
    rows = [dict(path=base+ext, size=100, is_dir=False) for ext in [".mkv",".zh.srt"]]
    drive = SimpleNamespace(ls=lambda p: rows if p == old else [])
    task = dict(id="t",info_hash="h",folder=old,title="生活大爆炸 第十二季")
    changes = plan(store,drive,task,[base+".mkv"],layout=True)
    assert changes[-1] == (old,"/库/The Big Bang Theory/Season 12")
    assert changes[0][1].endswith("/The Big Bang Theory S12E01.mkv")
    assert changes[1][1].endswith("/The Big Bang Theory S12E01.zh.srt")


def test_title_numbers_and_separate_release_year():
    from cinebridge.connectors import choose_candidate, parse_release, repair_release
    for suffix, year in [(1988, 2015), (1997, 2012), (1994, 2013)]:
        title = f"请回答{suffix}"
        name = f"{title}[全20集][中文字幕].Reply.{suffix}.S01.{year}.2160p"
        row = dict(title="请回答", year=suffix, name=name)
        assert choose_candidate(title, year, [row]) == row
        assert not choose_candidate("请回答1999", year, [row])
        for r in [parse_release(name), repair_release(row)]:
            assert (r["title"], r["year"]) == (title, year)
        assert parse_release(title)["year"] is None
    for title, year in [("银翼杀手2049",2017), ("神奇女侠1984",2020), ("1917",2019)]:
        row = parse_release(f"{title}.{year}.1080p")
        assert (row["title"],row["year"]) == (title,year)
    assert parse_release("沙丘.2021.1080p")["title"] == "沙丘"


def test_cached_number_repair_and_douban_priority():
    store = SimpleNamespace(watchlist_by_task_id=lambda _: None,resource_by_info_hash=lambda _:
                            dict(name="请回答1988[全20集].Reply.1988.S01.2015",year=1988))
    src="/t/请回答 (2015) - S01E01.mkv"
    drive=SimpleNamespace(ls=lambda _:[dict(path=src,size=1,is_dir=False)])
    task=dict(id="id",info_hash="h",folder="/t",title="请回答")
    assert plan(store,drive,task,[src])[0][1]=="/t/请回答1988 S01E01.mkv"
    store.watchlist_by_task_id=lambda _:dict(title="豆瓣剧名",year=2015)
    assert plan(store,drive,task,[src])[0][1]=="/t/豆瓣剧名 S01E01.mkv"
