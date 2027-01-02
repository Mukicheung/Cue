"""Cue 原生夸克分享搜索（本机 PanSou 聚合 + 主动验链）与夸克网盘一键转存。"""

from __future__ import annotations

import os
import random
import re
import time
import urllib.parse

import httpx

from .core import normalize_magnet


def _pansou_base() -> str:
    return (os.environ.get("CUE_PANSOU_URL") or "http://127.0.0.1:8888").rstrip("/")
QUARK_BASE = "https://drive-pc.quark.cn"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "quark-cloud-drive/3.14.2 Chrome/112.0.5615.165 Electron/24.1.3.8 Safari/537.36 Channel/pckk_other_ch"
)
SHARE_RE = re.compile(r"pan\.quark\.cn/s/([A-Za-z0-9]+)")
PWD_RE = re.compile(r"(?:[?&]pwd=|提取码[:：\s]*)([A-Za-z0-9]{4})", re.I)


def _http_client(timeout: float = 22.0) -> httpx.Client:
    return httpx.Client(
        trust_env=False,
        timeout=httpx.Timeout(timeout, connect=4.0),
        headers={"User-Agent": UA, "Referer": "https://pan.quark.cn/"},
    )


def _pansou_post(path: str, payload: dict, timeout: float = 22.0, base_url: str = "") -> dict:
    root = (base_url or _pansou_base()).rstrip("/")
    with _http_client(timeout) as c:
        r = c.post(root + path, json=payload)
        r.raise_for_status()
        return r.json()


def _parse_size_bytes(text: str) -> int:
    m = re.search(r"(\d+(?:\.\d+)?)\s*(TB|GB|T|G)(?![A-Za-z])", text or "", re.I)
    if not m:
        return 0
    val = float(m.group(1))
    return int(val * (1024**4 if m.group(2)[0].upper() == "T" else 1024**3))


def _parse_res(text: str) -> int:
    if re.search(r"(?i)(2160p|4k|uhd)", text or ""):
        return 2160
    if re.search(r"(?i)1080[pi]", text or ""):
        return 1080
    if re.search(r"(?i)720p", text or ""):
        return 720
    return 0


def search_shares(query: str, max_items: int = 80, verify_limit: int = 80, pansou_url: str = "") -> dict:
    """通过本机 PanSou 并发聚合夸克分享与额外磁力，并对夸克链接做主动验链。"""
    payload = {
        "kw": query,
        "src": "all",
        "res": "merged_by_type",
        "cloud_types": ["quark", "magnet"],
        "tags": True,
        "validity": "all",
    }
    raw_quark: list[dict] = []
    raw_magnets: list[dict] = []

    def collect(resp: dict):
        nonlocal raw_quark, raw_magnets
        data = resp.get("data") if isinstance(resp, dict) else None
        if not isinstance(data, dict):
            return 0
        merged = data.get("merged_by_type") or {}
        q_list = merged.get("quark") or []
        m_list = merged.get("magnet") or []
        # 合并视图偶发按 (url,note) 分组，扁平展开防御
        for it in q_list:
            if isinstance(it, dict) and it.get("url"):
                raw_quark.append(it)
            elif isinstance(it, dict) and isinstance(it.get("links"), list):
                raw_quark.extend(x for x in it["links"] if isinstance(x, dict) and x.get("url"))
        for it in m_list:
            if isinstance(it, dict) and it.get("url"):
                raw_magnets.append(it)
            elif isinstance(it, dict) and isinstance(it.get("links"), list):
                raw_magnets.extend(x for x in it["links"] if isinstance(x, dict) and x.get("url"))
        pending = int(data.get("pending_sources") or 0)
        return pending

    first = _pansou_post("/api/search", payload, timeout=25.0, base_url=pansou_url)
    pending = collect(first)
    if pending > 0:
        time.sleep(2.2)
        try:
            second = _pansou_post("/api/search", payload, timeout=20.0, base_url=pansou_url)
            collect(second)
        except Exception:
            pass

    # 整理夸克分享：按 pwd_id 去重，优先保留带提取码/带标签的条目
    by_pid: dict[str, dict] = {}
    for it in raw_quark:
        m = SHARE_RE.search(str(it.get("url") or ""))
        if not m:
            continue
        pid = m.group(1)
        note = re.sub(r"\s+", " ", str(it.get("note") or it.get("title") or query)).strip()
        pwd = str(it.get("password") or "").strip()
        if not pwd:
            pm = PWD_RE.search(note)
            if pm and f"pwd={pm.group(1)}" in str(it.get("url")):
                pwd = pm.group(1)
        tags = [str(t) for t in (it.get("tags") or []) if isinstance(t, str)][:8]
        entry = {
            "pwd_id": pid,
            "url": f"https://pan.quark.cn/s/{pid}",
            "password": pwd,
            "title": (note or query)[:200],
            "tags": tags,
            "source": str(it.get("source") or "")[:60],
            "datetime": str(it.get("datetime") or "")[:40],
            "validity": "unknown",
            "validity_msg": "",
        }
        prev = by_pid.get(pid)
        if prev is None:
            by_pid[pid] = entry
        else:
            if not prev["password"] and entry["password"]:
                prev["password"] = entry["password"]
            if len(entry["title"]) > len(prev["title"]):
                prev["title"] = entry["title"]
            merged_tags = list(dict.fromkeys(prev["tags"] + entry["tags"]))[:8]
            prev["tags"] = merged_tags

    items = list(by_pid.values())

    # 主动验链（PanSou 批量缓存检测，失败则降级 unknown 不影响展示）
    check_items = items[:verify_limit]
    if check_items:
        try:
            payload_check = {
                "items": [{"disk_type": "quark", "url": it["url"], "password": it["password"]} for it in check_items]
            }
            chk = _pansou_post(
                "/api/check/links", payload_check, timeout=20.0, base_url=pansou_url
            )
            results = chk.get("results") or []
            for idx, it in enumerate(check_items):
                if idx >= len(results) or not isinstance(results[idx], dict):
                    continue
                st = str((results[idx].get("validity") or {}).get("status") or "unknown")
                it["validity"] = st if st in ("valid", "invalid", "unknown") else "unknown"
                it["validity_msg"] = str(results[idx].get("summary") or "")[:80]
        except Exception:
            pass

    rank = {"valid": 0, "unknown": 1, "invalid": 2}
    items.sort(key=lambda x: rank.get(x["validity"], 1))

    # 额外磁力：归一化并按 InfoHash 去重
    seen_h: set[str] = set()
    magnets: list[dict] = []
    for it in raw_magnets:
        u = str(it.get("url") or "")
        if not u.lower().startswith("magnet:?"):
            continue
        try:
            norm_mag, h = normalize_magnet(u)
        except Exception:
            continue
        if h.lower() in seen_h:
            continue
        seen_h.add(h.lower())
        note = re.sub(r"\s+", " ", str(it.get("note") or it.get("title") or "")).strip()
        if not note or note.lower().startswith("magnet:"):
            try:
                dn = (urllib.parse.parse_qs(urllib.parse.urlsplit(norm_mag).query).get("dn") or [""])[0]
                note = dn or f"磁力_{h[:8]}"
            except Exception:
                note = f"磁力_{h[:8]}"
        ym = re.search(r"(?<!\d)((?:19|20)\d{2})(?!\d)", note)
        magnets.append(
            {
                "id": f"pansou_{h.lower()}",
                "ref": f"pansou-{h.lower()}",
                "title": note[:200],
                "name": note[:500],
                "year": int(ym.group(1)) if ym else None,
                "resolution": _parse_res(note),
                "size": _parse_size_bytes(note),
                "magnet": norm_mag,
                "format": "magnet",
            }
        )
        if len(magnets) >= 60:
            break

    return {"items": items[:max_items], "magnets": magnets}


def _quark_client(cookie: str) -> httpx.Client:
    headers = {
        "User-Agent": UA,
        "Content-Type": "application/json",
        "Origin": "https://pan.quark.cn",
        "Referer": "https://pan.quark.cn/",
    }
    if cookie:
        headers["Cookie"] = cookie
    return httpx.Client(trust_env=False, timeout=httpx.Timeout(20.0, connect=5.0), headers=headers)


def _qcall(c: httpx.Client, method: str, path: str, params: dict | None = None, body: dict | None = None) -> dict:
    base_params = {"pr": "ucpro", "fr": "pc"}
    if params:
        base_params.update(params)
    try:
        r = c.request(method, QUARK_BASE + path, params=base_params, json=body)
    except Exception as exc:
        raise ValueError(f"无法连接夸克服务器：{type(exc).__name__}") from None
    try:
        obj = r.json()
    except Exception:
        raise ValueError(f"夸克接口响应异常（HTTP {r.status_code}），请稍后重试") from None
    if not isinstance(obj, dict):
        raise ValueError("夸克接口响应格式异常")
    return obj


def _api_failed(obj: dict) -> bool:
    code = obj.get("code")
    status = obj.get("status")
    return not (code == 0 or (code is None and status == 200))


def _api_err(obj: dict, default_msg: str) -> str:
    code = obj.get("code")
    msg = str(obj.get("message") or default_msg)
    if code in (31001, 31002, 32001, 401) or obj.get("status") == 401:
        return f"夸克 Cookie 已失效或登录态不足，请在设置里重新粘贴 Cookie（{msg}）"
    if code == 41006:
        return "夸克分享不存在或已失效"
    return f"{msg}（code={code}）" if code is not None else msg


def normalize_folder_path(raw: str) -> str:
    p = (raw or "").strip() or "/Cue影音"
    if not p.startswith("/"):
        p = "/" + p
    parts = [seg.strip() for seg in p.split("/") if seg.strip()]
    if any(seg in (".", "..") for seg in parts):
        raise ValueError("转存目录不能包含 . 或 ..")
    return "/" + "/".join(parts) if parts else "/"


def verify_cookie(cookie: str) -> None:
    c_clean = (cookie or "").strip()
    if len(c_clean) < 40 or "=" not in c_clean:
        raise ValueError("Cookie 格式过短，请从 pan.quark.cn 浏览器请求头复制完整 Cookie")
    with _quark_client(c_clean) as c:
        resp = _qcall(
            c,
            "GET",
            "/1/clouddrive/file/sort",
            params={"pdir_fid": "0", "_page": "1", "_size": "1", "_fetch_total": "1", "_sort": "file_type:asc"},
        )
    if _api_failed(resp):
        raise ValueError(_api_err(resp, "Cookie 校验失败"))


def _resolve_folder_fid(c: httpx.Client, folder_path: str) -> str:
    if folder_path == "/":
        return "0"
    body = {"file_path": [folder_path], "namespace": "0"}
    resp = _qcall(c, "POST", "/1/clouddrive/file/info/path_list", body=body)
    data = resp.get("data")
    if not _api_failed(resp) and isinstance(data, list) and data and isinstance(data[0], dict) and data[0].get("fid"):
        return str(data[0]["fid"])

    mk = _qcall(
        c,
        "POST",
        "/1/clouddrive/file",
        params={"uc_param_str": ""},
        body={"pdir_fid": "0", "file_name": "", "dir_path": folder_path, "dir_init_lock": False},
    )
    if not _api_failed(mk) and isinstance(mk.get("data"), dict) and mk["data"].get("fid"):
        return str(mk["data"]["fid"])

    resp2 = _qcall(c, "POST", "/1/clouddrive/file/info/path_list", body=body)
    data2 = resp2.get("data")
    if isinstance(data2, list) and data2 and isinstance(data2[0], dict) and data2[0].get("fid"):
        return str(data2[0]["fid"])
    raise ValueError(f"无法创建或定位夸克转存目录 {folder_path}：{_api_err(mk, '目录创建失败')}")


def save_share(url: str, password: str, folder_path: str, cookie: str = "") -> dict:
    """统一转存入口：优先走夸克官方 CLI（OAuth 开放平台 token），未装官方 CLI 时才回退 Cookie 直连。"""
    from . import quark_official

    if quark_official.cli_available():
        return quark_official.save_as(url, password, folder_path)
    return _save_share_cookie(url, password, folder_path, cookie)


def _save_share_cookie(url: str, password: str, folder_path: str, cookie: str) -> dict:
    cookie_clean = (cookie or "").strip()
    if not cookie_clean:
        raise ValueError("尚未配置夸克 Cookie：请在「设置 → 夸克网盘一键转存」粘贴 Cookie，或点「打开链接」手动保存")

    m = SHARE_RE.search(url or "")
    if not m:
        raise ValueError("不是有效的夸克分享链接（应包含 pan.quark.cn/s/...）")
    pwd_id = m.group(1)
    passcode = (password or "").strip()
    if not passcode:
        pm = PWD_RE.search(url or "")
        if pm:
            passcode = pm.group(1)

    folder = normalize_folder_path(folder_path)
    with _quark_client(cookie_clean) as c:
        tok = _qcall(
            c,
            "POST",
            "/1/clouddrive/share/sharepage/token",
            body={"pwd_id": pwd_id, "passcode": passcode},
        )
        if _api_failed(tok) or not (tok.get("data") or {}).get("stoken"):
            raise ValueError("获取分享凭证失败：" + _api_err(tok, "提取码错误或分享已失效"))
        stoken = tok["data"]["stoken"]

        fids: list[str] = []
        tokens: list[str] = []
        page = 1
        while page <= 4 and len(fids) < 200:
            det = _qcall(
                c,
                "GET",
                "/1/clouddrive/share/sharepage/detail",
                params={
                    "pwd_id": pwd_id,
                    "stoken": stoken,
                    "pdir_fid": "0",
                    "force": "0",
                    "_page": str(page),
                    "_size": "50",
                    "_fetch_banner": "0",
                    "_fetch_share": "0",
                    "_fetch_total": "1",
                    "_sort": "file_type:asc,updated_at:desc",
                    "ver": "2",
                },
            )
            if _api_failed(det):
                raise ValueError("读取分享文件列表失败：" + _api_err(det, "无法读取分享目录"))
            d = det.get("data") or {}
            lst = d.get("list") or []
            for item in lst:
                if isinstance(item, dict) and item.get("fid") and item.get("share_fid_token"):
                    fids.append(str(item["fid"]))
                    tokens.append(str(item["share_fid_token"]))
            total = int(((det.get("metadata") or {}).get("_total")) or len(fids))
            if not lst or len(fids) >= total:
                break
            page += 1

        if not fids:
            raise ValueError("分享内没有可转存的文件（链接可能已失效）")

        to_pdir_fid = _resolve_folder_fid(c, folder)

        task_ids: list[str] = []
        for start in range(0, len(fids), 100):
            save_resp = _qcall(
                c,
                "POST",
                "/1/clouddrive/share/sharepage/save",
                params={
                    "uc_param_str": "",
                    "app": "clouddrive",
                    "__dt": str(int(random.uniform(1, 5) * 60 * 1000)),
                    "__t": f"{time.time():.3f}",
                },
                body={
                    "fid_list": fids[start : start + 100],
                    "fid_token_list": tokens[start : start + 100],
                    "to_pdir_fid": to_pdir_fid,
                    "pwd_id": pwd_id,
                    "stoken": stoken,
                    "pdir_fid": "0",
                    "scene": "link",
                },
            )
            if _api_failed(save_resp) or not (save_resp.get("data") or {}).get("task_id"):
                raise ValueError("转存请求失败：" + _api_err(save_resp, "夸克拒绝转存"))
            task_ids.append(str(save_resp["data"]["task_id"]))

        # 轮询任务结果，最多等约 6 秒；超时未完成则提示后台处理中
        remaining = set(task_ids)
        for retry_index in range(12):
            for tid in list(remaining):
                tr = _qcall(
                    c,
                    "GET",
                    "/1/clouddrive/task",
                    params={
                        "uc_param_str": "",
                        "task_id": tid,
                        "retry_index": str(retry_index),
                        "__dt": str(int(random.uniform(1, 5) * 60 * 1000)),
                        "__t": f"{time.time():.3f}",
                    },
                )
                if tr.get("status") == 200 and (tr.get("data") or {}).get("status") == 2:
                    remaining.discard(tid)
            if not remaining:
                break
            if retry_index < 11:
                time.sleep(0.5)

        pending = bool(remaining)
        return {
            "ok": True,
            "pending": pending,
            "file_count": len(fids),
            "folder": folder,
            "message": (
                f"已提交转存任务（{len(fids)} 项），夸克后台处理中，稍后到「{folder}」查看"
                if pending
                else f"转存完成（{len(fids)} 项），已存入夸克「{folder}」"
            ),
        }


# ---------------- 片单「自动追更中」的夸克匹配与自动转存 ----------------


def ensure_match_table(store) -> None:
    with store.write_db() as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS quark_watch_matches("
            "wl_id TEXT PRIMARY KEY, url TEXT NOT NULL DEFAULT '', password TEXT NOT NULL DEFAULT '', "
            "title TEXT NOT NULL DEFAULT '', validity TEXT NOT NULL DEFAULT '', "
            "updated REAL NOT NULL DEFAULT 0, saved_at REAL NOT NULL DEFAULT 0, save_msg TEXT NOT NULL DEFAULT '')"
        )


def get_matches_map(store) -> dict[str, dict]:
    """只读返回独立匹配表内容，绝不改动原生片单数据。"""
    ensure_match_table(store)
    with store.db() as db:
        rows = db.execute(
            "SELECT wl_id,url,password,title,validity,updated,saved_at FROM quark_watch_matches"
        ).fetchall()
    mp = {}
    for r in rows:
        if hasattr(r, "keys"):
            d = dict(r)
        else:
            d = {"wl_id": r[0], "url": r[1], "password": r[2], "title": r[3], "validity": r[4], "updated": r[5], "saved_at": r[6]}
        mp[d["wl_id"]] = d
    return mp


def mark_watch_saved(store, wl_id: str, url: str, password: str, title: str, msg: str) -> None:
    ensure_match_table(store)
    now = time.time()
    with store.write_db() as db:
        db.execute(
            "INSERT INTO quark_watch_matches(wl_id,url,password,title,validity,updated,saved_at,save_msg) "
            "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(wl_id) DO UPDATE SET "
            "url=excluded.url,password=excluded.password,title=excluded.title,updated=excluded.updated,"
            "saved_at=excluded.saved_at,save_msg=excluded.save_msg",
            (wl_id, url, password or "", (title or "")[:200], "valid", now, now, (msg or "")[:300]),
        )


def _norm_text(s: str) -> str:
    return re.sub(r"[^\w]|_", "", (s or "").casefold())


def _share_title_bases(note: str) -> set[str]:
    import unicodedata

    s = unicodedata.normalize("NFKC", note or "")
    s = re.sub(r"\.(?:mkv|mp4|torrent)$", "", s, flags=re.I)
    mb = re.match(r"^[【\[]([^】\]]+)[】\]]\s*[._\s-]+(.+)$", s)
    if mb and not re.search(r"(?i)4k|1080p|2160p|hdr", mb.group(1)):
        s = mb.group(2)
    cut = re.search(
        r"[（(\[【]|\s+(?:19|20)\d{2}\b|\s+(?:2160p|1080p|720p|4k|uhd|hdr|remux)\b|(?:19|20)\d{2}|\s+全\s*\d+\s*[集话期季]|\s+更至\s*\d+",
        s,
        re.I,
    )
    prefix = s[: cut.start()] if cut else s
    prefix = re.sub(r"[._]+", " ", prefix).strip(" ._-:：")
    stripped = re.sub(r"(?:电影版|剧场版|加长版|导演剪辑版|未删减版|完整版)$", "", prefix).strip()
    return {n for n in (_norm_text(prefix), _norm_text(stripped)) if n}


def pick_best_share(title: str, shares: list[dict]) -> dict | None:
    nt = _norm_text(title)
    if not nt:
        return None
    best_pool = [
        s for s in shares if s.get("validity") != "invalid" and nt in _share_title_bases(s.get("title") or "")
    ]
    if not best_pool:
        return None

    def score(s):
        tags = s.get("tags") or []
        has_4k = any(t in ("4K", "8K", "原盘", "REMUX") for t in tags) or bool(re.search(r"(?i)4k|2160p|原盘", s.get("title") or ""))
        return (1 if s.get("validity") == "valid" else 0, 1 if has_4k else 0)

    return max(best_pool, key=score)


def _upsert_match_row(store, wl_id: str, url: str, password: str, title: str, validity: str, saved_at: float = 0) -> None:
    with store.write_db() as db:
        db.execute(
            "INSERT INTO quark_watch_matches(wl_id,url,password,title,validity,updated,saved_at,save_msg) "
            "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(wl_id) DO UPDATE SET "
            "url=excluded.url,password=excluded.password,title=excluded.title,validity=excluded.validity,updated=excluded.updated",
            (wl_id, url, password or "", (title or "")[:200], validity or "", time.time(), saved_at, ""),
        )


def record_search_match_for_watchlist(store, query: str, items: list[dict]) -> int:
    """用户在夸克分享里手动搜到了结果时，立即为同名「自动追更中」片单条目写入独立匹配记录。"""
    if not items:
        return 0
    ensure_match_table(store)
    nq = _norm_text(query)
    if not nq:
        return 0
    with store.db() as db:
        raw_rows = db.execute("SELECT wl_id,url,saved_at FROM quark_watch_matches").fetchall()
    cur_map = {}
    for r in raw_rows:
        if hasattr(r, "keys"):
            cur_map[r["wl_id"]] = dict(r)
        else:
            cur_map[r[0]] = {"wl_id": r[0], "url": r[1], "saved_at": r[2]}

    n = 0
    for w in store.watchlist():
        if w.get("status") != "waiting" or _norm_text(w.get("title")) != nq:
            continue
        prev = cur_map.get(w["id"])
        if prev and (prev.get("saved_at") or prev.get("url")):
            continue
        best = pick_best_share(w["title"], items)
        if best:
            _upsert_match_row(store, w["id"], best["url"], best.get("password", ""), best.get("title", ""), best.get("validity", ""))
            n += 1
    return n


def run_quark_watch_pass(store, get_cookie, limit: int = 4) -> int:
    if store.get_setting("ext_quark_enabled", "1") == "0":
        return 0
    ensure_match_table(store)
    if store.get_setting("quark_bg_match", "1") == "0":
        return 0
    enabled_subs = {s["id"] for s in store.subscriptions() if s.get("enabled")}
    from . import quark_official

    cookie = get_cookie() if get_cookie else ""
    auto_save = store.get_setting("quark_auto_save", "0") == "1" and (bool(cookie) or quark_official.is_authorized())
    save_root = store.get_setting("quark_save_root", "") or "/Cue影音"
    now = time.time()

    with store.db() as db:
        raw_rows = db.execute("SELECT wl_id,url,updated,saved_at FROM quark_watch_matches").fetchall()
    cur_map = {}
    for r in raw_rows:
        if hasattr(r, "keys"):
            cur_map[r["wl_id"]] = dict(r)
        else:
            cur_map[r[0]] = {"wl_id": r[0], "url": r[1], "updated": r[2], "saved_at": r[3]}

    processed = 0
    for w in store.watchlist():
        if processed >= limit:
            break
        if w.get("status") != "waiting" or w.get("subscription_id") not in enabled_subs:
            continue
        prev = cur_map.get(w["id"])
        if prev:
            if prev.get("saved_at"):
                continue
            cooldown = 24 * 3600 if prev.get("url") else 2 * 3600
            if now - float(prev.get("updated") or 0) < cooldown:
                continue
        processed += 1
        try:
            res = search_shares(w["title"], max_items=30, verify_limit=30)
            best = pick_best_share(w["title"], res.get("items") or [])
        except Exception:
            continue
        if best:
            _upsert_match_row(store, w["id"], best["url"], best["password"], best["title"], best["validity"])
            if auto_save:
                try:
                    r = save_share(best["url"], best.get("password", ""), save_root, cookie)
                    if r.get("ok"):
                        mark_watch_saved(store, w["id"], best["url"], best.get("password", ""), best["title"], r.get("message", ""))
                except Exception:
                    pass
        else:
            _upsert_match_row(store, w["id"], "", "", "", "")
    return processed


def run_quark_worker(store, get_cookie, stop_event) -> None:
    # 线程常驻但严格受总开关控制：关闭开关立即暂停，重新开启后自动恢复，无需重启 Cue
    stop_event.wait(8)
    first = True
    while not stop_event.is_set():
        if store.get_setting("ext_quark_enabled", "1") != "0":
            try:
                run_quark_watch_pass(store, get_cookie, limit=8 if first else 4)
            except Exception:
                pass
            first = False
            stop_event.wait(60)
        else:
            first = True
            stop_event.wait(5)
