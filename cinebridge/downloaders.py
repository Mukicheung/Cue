"""Local downloader adapters: qBittorrent WebUI and Aria2 JSON-RPC.

Both expose the same interface as P115Direct / CD2 so the engine can drive them through the
existing DRIVE_KINDS registry:
    prepare(folder) -> None
    submit(magnet, save_path) -> None
    status(info_hash, save_path) -> {"status": pending|downloading|finished|error|unknown, "progress": float}
    media_files(save_path) -> list[dict]   # filesystem scan, may be unavailable in containers
    close() -> None
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import time
from urllib.parse import urlsplit

import httpx

from .core import normalize_magnet

MEDIA_EXTS = {
    ".mkv", ".mp4", ".avi", ".mov", ".m4v", ".ts", ".m2ts", ".iso", ".wmv", ".flv", ".webm", ".rmvb"
}

_TIMEOUT = httpx.Timeout(15.0, connect=5.0)


def _base_http(url: str) -> httpx.Client:
    return httpx.Client(timeout=_TIMEOUT, follow_redirects=False, trust_env=False)


class Qbittorrent:
    """qBittorrent WebUI (v4.x / v5.x) adapter."""

    def __init__(self, config):
        self.url = (config.get("url") or "").rstrip("/")
        u = urlsplit(self.url)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError("qBittorrent 地址须包含 http(s) 协议和端口")
        self.username = config.get("username", "")
        self.password = config.get("password", "")
        self.save_path = (config.get("root") or "").strip() or ""
        self.http = _base_http(self.url)
        self._logged_in = False

    # --- session -----------------------------------------------------------
    def _login(self):
        if self._logged_in:
            return
        r = self.http.post(
            "/api/v2/auth/login",
            data={"username": self.username, "password": self.password},
            headers={"Referer": self.url + "/"},
        )
        if r.status_code != 200 or "Ok." not in (r.text or ""):
            raise ValueError("qBittorrent 登录失败，请检查用户名密码（或是否被 IP 封禁）")
        self._logged_in = True

    def close(self):
        try:
            self.http.close()
        except Exception:
            pass

    # --- interface ---------------------------------------------------------
    def prepare(self, folder):
        # qBittorrent creates the save path itself; nothing to do.
        return None

    def submit(self, magnet, save_path):
        self._login()
        canonical, _ = normalize_magnet(magnet)
        data = {"urls": canonical, "savepath": save_path or self.save_path or "", "paused": "false"}
        r = self.http.post("/api/v2/torrents/add", data=data)
        if r.status_code != 200:
            raise ValueError("qBittorrent 提交失败，请检查任务是否已存在或磁盘权限")
        return None

    def status(self, info_hash, save_path):
        self._login()
        h = (info_hash or "").lower()
        r = self.http.get("/api/v2/torrents/info")
        if r.status_code != 200:
            raise ValueError("qBittorrent 状态读取失败")
        for t in r.json():
            if str(t.get("hash", "")).lower() != h:
                continue
            st = str(t.get("state", ""))
            prog = float(t.get("progress", 0) or 0) * 100.0
            if st in ("downloading", "metaDL", "stalledDL", "queuedDL", "checkingDL", "forcedDL", "allocating"):
                return {"status": "downloading", "progress": round(prog, 1)}
            if st in ("uploading", "stalledUP", "queuedUP", "forcedUP", "pausedUP", "stoppedUP"):
                return {"status": "finished", "progress": 100.0}
            if st == "error":
                return {"status": "error", "progress": round(prog, 1)}
            if st in ("checkingUP", "checkingResumeData"):
                return {"status": "finished", "progress": 100.0}
            return {"status": "pending", "progress": round(prog, 1)}
        return {"status": "unknown", "progress": 0}

    def media_files(self, save_path):
        base = (save_path or self.save_path or "").strip()
        if not base or not os.path.isdir(base):
            return []
        out = []
        for dirpath, _dirs, files in os.walk(base):
            for f in files:
                if posixpath.splitext(f)[1].lower() in MEDIA_EXTS:
                    full = posixpath.join(dirpath, f)
                    try:
                        size = os.path.getsize(full)
                    except OSError:
                        size = 0
                    out.append({"name": f, "path": full, "size": size, "is_dir": False})
            if len(out) > 500:
                break
        return out


class Aria2:
    """Aria2 JSON-RPC over HTTP(S)."""

    def __init__(self, config):
        self.url = (config.get("url") or "").rstrip("/")
        u = urlsplit(self.url)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError("Aria2 地址须包含 http(s) 协议和端口")
        if not u.path.endswith("/jsonrpc"):
            self.url += "/jsonrpc"
        self.secret = config.get("token", "")
        self.save_path = (config.get("root") or "").strip() or ""
        self.http = _base_http(self.url)
        self._gid_by_hash: dict[str, str] = {}
        self._lock_seq = 0

    def _call(self, method, params):
        self._lock_seq += 1
        payload = {"jsonrpc": "2.0", "id": str(self._lock_seq), "method": method, "params": params}
        r = self.http.post(self.url, json=payload)
        if r.status_code != 200:
            raise ValueError("Aria2 RPC 调用失败")
        try:
            obj = r.json()
        except ValueError:
            raise ValueError("Aria2 RPC 返回异常") from None
        if obj.get("error"):
            msg = str(obj["error"].get("message") or "Aria2 RPC 错误")
            if "unauthorized" in msg.lower() or "secret" in msg.lower():
                raise ValueError("Aria2 RPC 密钥不正确")
            raise ValueError("Aria2 RPC 调用失败：" + msg[:120])
        return obj.get("result")

    def close(self):
        try:
            self.http.close()
        except Exception:
            pass

    def _token(self):
        return ["token:" + self.secret] if self.secret else []

    def prepare(self, folder):
        return None

    def submit(self, magnet, save_path):
        canonical, _ = normalize_magnet(magnet)
        params = self._token() + [canonical]
        if save_path or self.save_path:
            params.append({"dir": save_path or self.save_path})
        gid = self._call("aria2.addUri", params)
        if isinstance(gid, str) and gid:
            h = canonical.split("btih:")[1].split("&")[0].lower()
            self._gid_by_hash[h] = gid
        return None

    def status(self, info_hash, save_path):
        h = (info_hash or "").lower()
        gid = self._gid_by_hash.get(h)
        if not gid:
            # Resolve by scanning active/waiting/stopped lists for the infoHash.
            for method in ("aria2.tellActive", "aria2.tellWaiting", "aria2.tellStopped"):
                if method == "aria2.tellActive":
                    params = self._token()
                else:
                    params = self._token() + [0, 100]
                try:
                    res = self._call(method, params) or []
                except ValueError:
                    continue
                for item in res:
                    if str(item.get("infoHash", "")).lower() == h:
                        gid = item["gid"]
                        self._gid_by_hash[h] = gid
                        break
                if gid:
                    break
        if not gid:
            return {"status": "unknown", "progress": 0}
        try:
            st = self._call("aria2.tellStatus", self._token() + [gid])
        except ValueError:
            return {"status": "unknown", "progress": 0}
        state = st.get("status", "")
        total = int(st.get("totalLength", 0) or 0)
        done = int(st.get("completedLength", 0) or 0)
        prog = (done / total * 100.0) if total else 0.0
        if state in ("active", "waiting", "paused"):
            return {"status": "downloading" if state != "waiting" else "pending", "progress": round(prog, 1)}
        if state == "complete":
            return {"status": "finished", "progress": 100.0}
        if state == "error":
            return {"status": "error", "progress": round(prog, 1)}
        return {"status": "pending", "progress": round(prog, 1)}

    def media_files(self, save_path):
        base = (save_path or self.save_path or "").strip()
        if not base or not os.path.isdir(base):
            return []
        out = []
        for dirpath, _dirs, files in os.walk(base):
            for f in files:
                if posixpath.splitext(f)[1].lower() in MEDIA_EXTS:
                    full = posixpath.join(dirpath, f)
                    try:
                        size = os.path.getsize(full)
                    except OSError:
                        size = 0
                    out.append({"name": f, "path": full, "size": size, "is_dir": False})
            if len(out) > 500:
                break
        return out
