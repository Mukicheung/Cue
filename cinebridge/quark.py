"""Direct Quark Cloud Drive adapter with native QR login, folder browsing, and offline magnet submission.

Mirrors the native 115 adapter (``p115.py``) so Cue can save movies straight into a Quark account
without CloudDrive2 or AList. Offline parse/submit use Quark's public ``wg`` envelope (AES-128-CBC).
"""

from __future__ import annotations

import base64
import hashlib
import html as html_lib
import json
import posixpath
import re
import ssl
import threading
import time
import uuid
from urllib.parse import urlencode, urljoin, urlsplit

import httpx
from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .connectors import _classify_resolved_ip, _discover_system_http_proxy
from .core import normalize_cloud_path, normalize_magnet
from .p115 import BROWSER_UA, MEDIA_EXTS
from .qr import qr_svg

# Quark's edge rejects the X25519-only shared context used for Cloudflare hosts.
_QUARK_TLS_CTX = ssl.create_default_context()


class QuarkAuthError(ValueError):
    """Raised when the Quark cookie/session is invalid, expired, or rejected."""


class QuarkNotFoundError(ValueError):
    """Raised when a requested Quark folder or file does not exist."""


class _QuarkApiError(ValueError):
    def __init__(self, message: str, code: int = 0, status: int = 0):
        super().__init__(message)
        self.code = code
        self.status = status


BASE = "https://drive.quark.cn/1/clouddrive"
PC_BASE = "https://drive-pc.quark.cn/1/clouddrive"
# Quark rejects the browser UA on /file/download for large media with code 23018; desktop client UA is accepted.
QUARK_DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "quark-cloud-drive/2.5.20 Chrome/100.0.4896.160 Electron/18.3.5.4-b478491100 "
    "Safari/537.36 Channel/pckk_other_ch"
)
CAS_TOKEN_URL = "https://uop.quark.cn/cas/ajax/getTokenForQrcodeLogin"
CAS_TICKET_URL = "https://uop.quark.cn/cas/ajax/getServiceTicketByQrcodeToken"
QR_CLIENT_ID = "532"
AUTH_COOKIE_NAMES = ("__pus", "__puus", "__kp", "__kps", "__ktd", "__uid")
_AUTH_ERR_CODES = {20002, 31001, 31004, 43004}
_QR_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_REDIRECT_CODES = {301, 302, 303, 307, 308}
_ALLOWED_AUTH_HOSTS = {
    "pan.quark.cn",
    "drive.quark.cn",
    "drive-pc.quark.cn",
    "uop.quark.cn",
    "su.quark.cn",
}

# Quark's wg request envelope: two-byte big-endian secure number + AES-128-CBC ciphertext.
# The 16-byte protocol key is a published constant, not an account credential.
WG_SECURE_NO = 14100
WG_KEY = b"e21247a68938d36f"

_API_ERROR_MESSAGES = {
    32007: "夸克离线任务已存在（请勿重复提交）",
    32005: "夸克离线下载次数或配额已用尽",
    32006: "夸克离线下载次数或配额已用尽",
    32018: "夸克离线下载次数或配额已用尽",
    32022: "夸克离线下载次数或配额已用尽",
    25005: "夸克无法解析该磁力链接",
    14014: "该资源内容受限，夸克拒绝离线下载",
    14016: "该资源内容受限，夸克拒绝离线下载",
    22001: "该资源内容受限，夸克拒绝离线下载",
    32003: "夸克网盘剩余空间不足",
    32004: "文件超过夸克离线下载大小限制",
    25003: "文件超过夸克离线下载大小限制",
    25004: "文件超过夸克离线下载大小限制",
    15000: "夸克离线服务暂时不可用，请稍后重试",
    14013: "夸克离线任务不存在或已失效",
    23018: "文件超过夸克下载大小限制",
}

# Keep short-lived download URLs and one pooled CDN HTTP client so repeated Range requests
# (seeking / chapter probes) do not pay a Quark API round-trip and TLS handshake every time.
_DOWNLOAD_LINK_TTL = 300.0
_DOWNLOAD_LINK_CACHE: dict[tuple[str, str], tuple[float, str]] = {}
_DOWNLOAD_LINK_LOCK = threading.Lock()
_CDN_CLIENT_LOCK = threading.Lock()
_CDN_CLIENT: httpx.Client | None = None
_API_CLIENT_LOCK = threading.Lock()
_API_CLIENT: httpx.Client | None = None
_DOWNLOAD_LINK_SHARDS = tuple(threading.Lock() for _ in range(16))


class _SharedClientLease:
    """Per-response handle that leaves the pooled CDN client open."""

    def close(self) -> None:
        return None


def _download_http_client() -> httpx.Client:
    global _CDN_CLIENT
    client = _CDN_CLIENT
    if client is not None and not client.is_closed:
        return client
    with _CDN_CLIENT_LOCK:
        if _CDN_CLIENT is None or _CDN_CLIENT.is_closed:
            _CDN_CLIENT = httpx.Client(
                verify=_QUARK_TLS_CTX,
                timeout=httpx.Timeout(5.0, connect=4.0),
                follow_redirects=True,
                trust_env=False,
                limits=httpx.Limits(max_connections=32, max_keepalive_connections=16, keepalive_expiry=60.0),
                headers={
                    "User-Agent": QUARK_DESKTOP_UA,
                    "Accept": "*/*",
                    "Accept-Encoding": "identity",
                },
            )
        return _CDN_CLIENT


def wg_encrypt(plain: str) -> str:
    """Encrypt a JSON payload using Quark's versioned wg envelope and return base64 text."""
    if len(WG_KEY) != 16:
        raise ValueError("无效的 wg 加密密钥")
    padder = sym_padding.PKCS7(128).padder()
    padded = padder.update(plain.encode("utf-8")) + padder.finalize()
    encryptor = Cipher(algorithms.AES(WG_KEY), modes.CBC(WG_KEY)).encryptor()
    cipher = encryptor.update(padded) + encryptor.finalize()
    return base64.b64encode(WG_SECURE_NO.to_bytes(2, "big") + cipher).decode("ascii")


def wg_decrypt(body: str) -> str:
    """Decrypt a wg-enveloped response body back into its plaintext JSON text."""
    text = (body or "").strip()
    if not text or len(text) % 4 != 0 or len(text) > 64 * 1024 * 1024:
        raise ValueError("夸克加密响应格式异常")
    try:
        raw = base64.b64decode(text, validate=True)
    except Exception:
        raise ValueError("夸克加密响应无法解码") from None
    if len(raw) < 18:
        raise ValueError("夸克加密响应不完整")
    number = int.from_bytes(raw[:2], "big")
    if number != WG_SECURE_NO:
        raise ValueError(f"不支持的夸克加密协议版本：{number}")
    decryptor = Cipher(algorithms.AES(WG_KEY), modes.CBC(WG_KEY)).decryptor()
    padded = decryptor.update(raw[2:]) + decryptor.finalize()
    unpadder = sym_padding.PKCS7(128).unpadder()
    try:
        return (unpadder.update(padded) + unpadder.finalize()).decode("utf-8")
    except Exception:
        raise ValueError("夸克加密响应解密失败") from None


def _http_client(
    cookie: str = "",
    host_hint: str = "drive.quark.cn",
    follow_redirects: bool = True,
    headers: dict[str, str] | None = None,
) -> httpx.Client:
    req_headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Origin": "https://pan.quark.cn",
        "Referer": "https://pan.quark.cn/",
    }
    if cookie:
        req_headers["Cookie"] = cookie
    if headers:
        req_headers.update(headers)
    proxy_url = ""
    if _classify_resolved_ip(host_hint) == "fake_ip":
        proxy_url = _discover_system_http_proxy(allow_port_probe=True)
    return httpx.Client(
        verify=_QUARK_TLS_CTX,
        timeout=httpx.Timeout(15.0, connect=6.0),
        follow_redirects=follow_redirects,
        trust_env=False,
        proxy=proxy_url or None,
        headers=req_headers,
    )


def _api_http_client() -> httpx.Client:
    global _API_CLIENT
    client = _API_CLIENT
    if client is not None and not client.is_closed:
        return client
    with _API_CLIENT_LOCK:
        if _API_CLIENT is None or _API_CLIENT.is_closed:
            _API_CLIENT = _http_client("", "drive.quark.cn")
        return _API_CLIENT


def qr_login_url(token: str) -> str:
    query = urlencode(
        {
            "token": token,
            "client_id": QR_CLIENT_ID,
            "ssb": "weblogin",
            "uc_param_str": "",
            "uc_biz_str": "S:custom|OPT:SAREA@0|OPT:IMMERSIVE@1|OPT:BACK_BTN_STYLE@0",
        }
    )
    return "https://su.quark.cn/4_eMHBJ?" + query


def _valid_qr_token(token: str) -> str:
    tok = str(token or "").strip()
    if not _QR_TOKEN_RE.fullmatch(tok):
        raise ValueError("无效的二维码标识")
    return tok


def _login_headers(accept: str = "application/json, text/plain, */*") -> dict[str, str]:
    return {
        "User-Agent": BROWSER_UA,
        "Accept": accept,
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Origin": "https://pan.quark.cn",
        "Referer": "https://pan.quark.cn/",
    }


def _response_cookie_pairs(response: httpx.Response) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        raw_values = response.headers.get_list("set-cookie")
    except Exception:
        raw_values = []
    for raw in raw_values:
        pair = str(raw).split(";", 1)[0].strip()
        if "=" not in pair:
            continue
        name, value = pair.split("=", 1)
        name = name.strip()
        value = value.strip()
        if name and value:
            out[name] = value
    return out


def _jar_dict(http: httpx.Client) -> dict[str, str]:
    out: dict[str, str] = {}
    for cookie in http.cookies.jar:
        if cookie.name and cookie.value:
            out[cookie.name] = cookie.value
    return out


def _build_auth_cookie(auth: dict[str, str]) -> str:
    return "; ".join(f"{name}={auth[name]}" for name in AUTH_COOKIE_NAMES if auth.get(name))


def _complete_auth_cookies(http: httpx.Client, auth: dict[str, str]) -> dict[str, str]:
    """A web ticket can issue only __pus; /config or a directory read completes __puus."""
    sort_params = {
        "pr": "ucpro",
        "fr": "pc",
        "uc_param_str": "",
        "pdir_fid": "0",
        "_page": "1",
        "_size": "1",
        "_fetch_total": "1",
    }
    steps = [
        (f"{BASE}/config", {"pr": "ucpro", "fr": "pc", "uc_param_str": ""}),
        (f"{PC_BASE}/file/sort", sort_params),
        (f"{BASE}/file/sort", sort_params),
    ]
    for url, params in steps:
        if auth.get("__puus"):
            break
        try:
            r = http.get(
                url,
                params=params,
                headers={
                    "Cookie": _build_auth_cookie(auth),
                    "User-Agent": BROWSER_UA,
                    "Accept": "application/json, text/plain, */*",
                    "Referer": "https://pan.quark.cn/",
                },
            )
        except httpx.HTTPError:
            continue
        for name, value in _response_cookie_pairs(r).items():
            if name in AUTH_COOKIE_NAMES and value:
                auth[name] = value
    return auth


def _verify_cookie_read(http: httpx.Client, auth: dict[str, str]) -> dict[str, str]:
    try:
        r = http.get(
            f"{BASE}/file/sort",
            params={
                "pr": "ucpro",
                "fr": "pc",
                "uc_param_str": "",
                "pdir_fid": "0",
                "_page": "1",
                "_size": "1",
                "_fetch_total": "1",
            },
            headers={
                "Cookie": _build_auth_cookie(auth),
                "User-Agent": BROWSER_UA,
                "Accept": "application/json, text/plain, */*",
                "Referer": "https://pan.quark.cn/",
            },
        )
    except httpx.HTTPError:
        raise ValueError("无法连接夸克网盘，请稍后重试") from None
    for name, value in _response_cookie_pairs(r).items():
        if name in AUTH_COOKIE_NAMES and value:
            auth[name] = value
    if r.status_code in (401, 403):
        raise ValueError("夸克登录凭证无法访问网盘，请重新扫码")
    try:
        obj = r.json()
    except Exception:
        raise ValueError("夸克登录凭证校验失败，请重新扫码") from None
    if not isinstance(obj, dict):
        raise ValueError("夸克登录凭证校验失败，请重新扫码")
    status = _as_int(obj.get("status"), 200)
    code = _as_int(obj.get("code"), 0)
    if r.status_code >= 400 or status in (401, 403) or code in _AUTH_ERR_CODES:
        raise ValueError("夸克登录凭证无法访问网盘，请重新扫码")
    if status not in (0, 200) or (obj.get("code") is not None and code != 0):
        raise ValueError("夸克登录凭证校验失败，请重新扫码")
    return auth


def _exchange_ticket(ticket: str, http: httpx.Client) -> dict:
    """Exchange a one-shot CAS service ticket for a Quark drive cookie string."""
    try:
        http.get("https://pan.quark.cn/", headers=_login_headers("text/html,application/xhtml+xml,*/*;q=0.8"))
    except httpx.HTTPError:
        pass
    ctoken = _jar_dict(http).get("ctoken", "")
    url = "https://pan.quark.cn/account/info?" + urlencode({"st": ticket, "lw": "scan"})
    headers = _login_headers()
    if ctoken:
        headers["X-CSRF-Token"] = ctoken
    body_obj: dict = {}
    for _ in range(6):
        try:
            r = http.get(url, headers=headers)
        except httpx.HTTPError:
            raise ValueError("无法连接夸克账号服务，请刷新二维码重试") from None
        if r.status_code in _REDIRECT_CODES:
            location = r.headers.get("location") or ""
            if not location:
                break
            nxt = urljoin(url, location)
            if (urlsplit(nxt).hostname or "").lower() not in _ALLOWED_AUTH_HOSTS:
                raise ValueError("夸克登录跳转地址异常，请刷新二维码重试")
            url = nxt
            headers.pop("X-CSRF-Token", None)
            continue
        if r.status_code in (401, 403):
            raise ValueError("夸克登录票据已失效，请刷新二维码重试")
        try:
            parsed = r.json()
        except Exception:
            parsed = {}
        body_obj = parsed if isinstance(parsed, dict) else {}
        break
    else:
        raise ValueError("夸克登录跳转次数过多，请刷新二维码重试")
    if body_obj:
        code = str(body_obj.get("code") or "").upper()
        if body_obj.get("success") is False or (code and code not in ("0", "OK")):
            raise ValueError("夸克拒绝签发登录凭证，请刷新二维码重试")

    jar = _jar_dict(http)
    auth = {name: jar[name] for name in AUTH_COOKIE_NAMES if jar.get(name)}
    if not auth.get("__puus"):
        if not auth.get("__pus") and not auth.get("__kps"):
            raise ValueError("扫码已确认，但夸克没有返回登录 Cookie，请刷新二维码重试")
        auth = _complete_auth_cookies(http, auth)
    if not auth.get("__puus"):
        raise ValueError("扫码已确认，但夸克没有返回完整登录凭证，请刷新二维码重试")
    auth = _verify_cookie_read(http, auth)
    cookie = _build_auth_cookie(auth)
    data = body_obj.get("data") if isinstance(body_obj.get("data"), dict) else {}
    account = str(data.get("nickname") or "").strip() or "我的夸克"
    return {"cookie": cookie, "account": account, "user_id": str(auth.get("__uid") or "")}


def qr_start(http: httpx.Client | None = None) -> dict:
    client = http or _http_client(host_hint="uop.quark.cn", follow_redirects=False)
    own = http is None
    try:
        r = client.get(
            CAS_TOKEN_URL,
            params={"client_id": QR_CLIENT_ID, "v": "1.2", "request_id": str(uuid.uuid4())},
            headers=_login_headers(),
        )
        if r.status_code >= 400:
            raise ValueError("无法获取夸克登录二维码，请稍后重试")
        try:
            obj = r.json()
        except Exception:
            raise ValueError("无法获取夸克登录二维码，请稍后重试") from None
    except httpx.HTTPError:
        raise ValueError("无法获取夸克登录二维码，请检查网络后重试") from None
    finally:
        if own:
            client.close()
    if not isinstance(obj, dict) or _as_int(obj.get("status"), 0) != 2000000:
        raise ValueError("无法获取夸克登录二维码，请稍后重试")
    members = ((obj.get("data") or {}).get("members") or {}) if isinstance(obj.get("data"), dict) else {}
    token = str(members.get("token") or "")
    if not _QR_TOKEN_RE.fullmatch(token):
        raise ValueError("无法获取夸克登录二维码，请稍后重试")
    return {"token": token, "login_url": qr_login_url(token)}


def qr_image(token: str) -> bytes:
    tok = _valid_qr_token(token)
    return qr_svg(qr_login_url(tok)).encode("utf-8")


def qr_poll(token: str, http: httpx.Client | None = None) -> dict:
    tok = _valid_qr_token(token)
    client = http or _http_client(host_hint="uop.quark.cn", follow_redirects=False)
    own = http is None
    try:
        try:
            r = client.get(
                CAS_TICKET_URL,
                params={
                    "client_id": QR_CLIENT_ID,
                    "v": "1.2",
                    "token": tok,
                    "request_id": str(uuid.uuid4()),
                },
                headers=_login_headers(),
                timeout=12,
            )
            if r.status_code >= 500 or r.status_code == 429:
                return {"state": "waiting", "message": "等待手机扫码"}
            if r.status_code >= 400:
                return {"state": "expired", "message": "夸克登录状态查询失败，请刷新二维码重试"}
            obj = r.json()
        except (httpx.HTTPError, ValueError):
            return {"state": "waiting", "message": "等待手机扫码"}
        if not isinstance(obj, dict):
            return {"state": "expired", "message": "夸克登录状态查询失败，请刷新二维码重试"}
        status = _as_int(obj.get("status"), 0)
        if status == 50004001:
            return {"state": "waiting", "message": "打开夸克 App 扫一扫"}
        if status == 50004003:
            return {"state": "scanned", "message": "已扫码，请在手机上点确认登录"}
        if status == 50004002:
            return {"state": "expired", "message": "二维码已过期，请点击刷新"}
        if status == 50004004:
            return {"state": "cancelled", "message": "你取消了登录，请重试"}
        if status == 50001:
            return {"state": "waiting", "message": "夸克登录服务繁忙，继续等待扫码"}
        if status != 2000000:
            return {"state": "expired", "message": "夸克登录状态查询失败，请刷新二维码重试"}
        members = ((obj.get("data") or {}).get("members") or {}) if isinstance(obj.get("data"), dict) else {}
        ticket = str(members.get("service_ticket") or "")
        if not ticket:
            return {"state": "expired", "message": "夸克登录未返回授权票据，请刷新二维码重试"}
        try:
            res = _exchange_ticket(ticket, client)
        except ValueError as exc:
            return {"state": "expired", "message": str(exc) or "夸克登录凭证获取失败，请刷新二维码重试"}
        except Exception:
            return {"state": "expired", "message": "夸克登录凭证获取失败，请刷新二维码重试"}
        return {
            "state": "confirmed",
            "cookie": res["cookie"],
            "account": res["account"],
            "user_id": res["user_id"],
        }
    finally:
        if own:
            client.close()


def _as_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _format_size(num: int) -> str:
    value = float(max(0, num))
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if value < 1024 or unit == "PB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return ""


def _entry_is_dir(entry: dict) -> bool:
    if isinstance(entry.get("dir"), bool):
        return entry["dir"]
    if "dir" in entry and isinstance(entry.get("dir"), (int, float)):
        return bool(entry.get("dir"))
    file_type = entry.get("file_type")
    if isinstance(file_type, str):
        return file_type.lower() == "folder"
    if isinstance(file_type, int):
        return file_type == 0
    if isinstance(entry.get("file"), bool):
        return not entry["file"]
    return False


def _entry_fid(entry: dict) -> str:
    return str(entry.get("fid") or entry.get("cid") or "").strip()


def _entry_name(entry: dict) -> str:
    return html_lib.unescape(str(entry.get("file_name") or entry.get("name") or ""))


def _entry_mtime(entry: dict) -> float:
    for key in ("updated_at", "last_update_at", "created_at"):
        raw = entry.get(key)
        if raw is None:
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if value <= 0:
            continue
        if value > 1e12:
            value /= 1000.0
        return value
    return 0.0


def _parse_file_nos(files) -> list[int]:
    selected: set[int] = set()
    if not isinstance(files, list):
        return []
    for item in files:
        if not isinstance(item, dict):
            continue
        raw = item.get("file_no")
        parts = str(raw).split(",") if raw is not None else []
        for part in parts:
            part = part.strip()
            if part.isdigit():
                selected.add(int(part))
    return sorted(selected)


def _parsed_title(data: dict) -> str:
    for key in ("title", "name", "file_name"):
        value = data.get(key)
        if value:
            return str(value).strip()
    files = data.get("files")
    if isinstance(files, list) and files and isinstance(files[0], dict):
        for key in ("file_name", "name", "title"):
            value = files[0].get(key)
            if value:
                return str(value).strip()
    return ""


class QuarkDirect:
    """Native Quark adapter implementing prepare / submit / status / media_files / ls / user_info."""

    def __init__(self, config: dict, http: httpx.Client | None = None):
        self.config = dict(config or {})
        self.cookie = str(self.config.get("cookie") or "").strip()
        if not self.cookie:
            raise ValueError("尚未扫码登录夸克网盘")
        self.http = http if http is not None else _api_http_client()
        self._own_http = False
        self._uid = self._parse_uid(self.cookie)
        self._fid_cache: dict[str, str] = {"/": "0"}
        self.parse_interval = 1.5
        self.parse_attempts = 8
        self._sleep = time.sleep

    def close(self):
        if self._own_http:
            self.http.close()

    @staticmethod
    def _parse_uid(cookie: str) -> str:
        m = re.search(r"(?:^|;\s*)__uid=([^;\s]+)", cookie)
        return m.group(1) if m else ""

    def _headers(self, cookie: str | None = None) -> dict[str, str]:
        return {
            "Cookie": self.cookie if cookie is None else cookie,
            "User-Agent": BROWSER_UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Origin": "https://pan.quark.cn",
            "Referer": "https://pan.quark.cn/",
            "Content-Type": "application/json",
        }

    def _refresh_cookie(self, response: httpx.Response) -> None:
        updates = {
            name: value
            for name, value in _response_cookie_pairs(response).items()
            if name in AUTH_COOKIE_NAMES and value
        }
        if not updates:
            return
        pairs: dict[str, str] = {}
        for part in self.cookie.split(";"):
            part = part.strip()
            if "=" in part:
                name, value = part.split("=", 1)
                if name.strip():
                    pairs[name.strip()] = value.strip()
        pairs.update(updates)
        self.cookie = "; ".join(f"{k}={v}" for k, v in pairs.items() if k)

    @staticmethod
    def _base_params(extra: dict | None = None) -> dict:
        params = {
            "pr": "ucpro",
            "fr": "pc",
            "uc_param_str": "",
            "__t": str(int(time.time() * 1000)),
            "__dt": "1000",
        }
        if extra:
            params.update(extra)
        return params

    @staticmethod
    def _parse_json_response(r: httpx.Response, action: str, encrypted: bool = False) -> dict:
        if r.status_code in (401, 403):
            raise QuarkAuthError("夸克网盘登录态已过期，请重新扫码绑定")
        if r.status_code >= 400:
            raise _QuarkApiError(f"{action}失败（HTTP {r.status_code}）", status=r.status_code)
        text = (r.text or "").strip()
        marker = (r.headers.get("x-u-content-encoding") or "").strip().lower()
        if marker == "wg":
            try:
                obj = json.loads(wg_decrypt(text))
            except ValueError as exc:
                raise _QuarkApiError(f"{action}失败：{exc}") from None
            except json.JSONDecodeError:
                raise _QuarkApiError(f"{action}失败：夸克加密响应格式异常") from None
        else:
            try:
                obj = json.loads(text)
            except json.JSONDecodeError:
                # Some offline endpoints return wg ciphertext without the response marker.
                if encrypted:
                    try:
                        obj = json.loads(wg_decrypt(text))
                    except ValueError as exc:
                        raise _QuarkApiError(f"{action}失败：{exc}") from None
                    except json.JSONDecodeError:
                        raise _QuarkApiError(f"{action}失败：夸克加密响应格式异常") from None
                else:
                    raise QuarkAuthError(
                        f"{action}失败：夸克登录态可能已失效，请重新扫码绑定"
                    ) from None
        if not isinstance(obj, dict):
            raise ValueError(f"{action}返回格式异常")
        return obj

    @staticmethod
    def _check_envelope(obj: dict, action: str) -> dict:
        code_raw = obj.get("code")
        status_raw = obj.get("status")
        code = _as_int(code_raw, 0)
        status = _as_int(status_raw, 200)
        if status in (401, 403) or code in _AUTH_ERR_CODES:
            raise QuarkAuthError("夸克网盘登录态已过期，请重新扫码绑定")
        message = str(obj.get("message") or obj.get("msg") or "").strip()
        ok = (
            (code_raw is None or code == 0)
            and (status_raw is None or status in (0, 200))
            and obj.get("success") is not False
        )
        if not ok:
            if "login" in message.lower() or "登录" in message:
                raise QuarkAuthError("夸克网盘登录态已过期，请重新扫码绑定")
            if code in _API_ERROR_MESSAGES:
                raise _QuarkApiError(_API_ERROR_MESSAGES[code], code=code, status=status)
            detail = message[:120] or f"错误码 {code or status}"
            raise _QuarkApiError(f"{action}失败：{detail}", code=code, status=status)
        return obj

    def _api(
        self,
        method: str,
        endpoint: str,
        *,
        params: dict | None = None,
        json_body: dict | None = None,
        action: str,
        base: str = BASE,
    ) -> dict:
        url = base + endpoint
        headers = self._headers()
        kwargs: dict = {"params": self._base_params(params), "headers": headers}
        if json_body is not None:
            kwargs["json"] = json_body
        r = self.http.request(method, url, **kwargs)
        self._refresh_cookie(r)
        obj = self._parse_json_response(r, action)
        return self._check_envelope(obj, action)

    def _offline_post(self, endpoint: str, payload: dict, action: str) -> dict:
        headers = self._headers()
        headers["X-U-Content-Encoding"] = "wg"
        params = self._base_params({"api_ver": "2"})
        body = wg_encrypt(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        r = self.http.post(BASE + endpoint, params=params, content=body.encode("utf-8"), headers=headers)
        self._refresh_cookie(r)
        obj = self._parse_json_response(r, action, encrypted=True)
        self._check_envelope(obj, action)
        data = obj.get("data")
        return data if isinstance(data, dict) else {}

    def user_info(self) -> dict:
        try:
            r = self.http.get(
                "https://pan.quark.cn/account/info",
                params={"fr": "pc", "platform": "pc"},
                headers=self._headers(),
            )
        except httpx.HTTPError:
            raise ValueError("无法连接夸克账号服务，请检查网络") from None
        self._refresh_cookie(r)
        if r.status_code in (401, 403):
            raise QuarkAuthError("夸克网盘登录态已过期，请重新扫码绑定")
        if r.status_code >= 400:
            raise ValueError(f"读取夸克账号状态失败（HTTP {r.status_code}）")
        try:
            obj = r.json()
        except Exception:
            raise QuarkAuthError("读取夸克账号状态失败：夸克登录态可能已失效，请重新扫码绑定") from None
        if not isinstance(obj, dict):
            raise ValueError("读取夸克账号状态返回格式异常")
        code = obj.get("code")
        if obj.get("success") is False or (code is not None and str(code) not in ("0", "OK")):
            raise QuarkAuthError("夸克网盘登录态已过期，请重新扫码绑定")
        data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
        account = str(
            data.get("nickname") or data.get("mobilekps") or self.config.get("account") or "我的夸克"
        ).strip() or "我的夸克"
        remain = ""
        try:
            member = self._api("GET", "/member", action="读取夸克空间")
            md = member.get("data") if isinstance(member.get("data"), dict) else {}
            total = _as_int(md.get("total_capacity"), 0)
            used = _as_int(md.get("use_capacity"), 0)
            if total > 0:
                remain = _format_size(max(0, total - used))
        except QuarkAuthError:
            raise
        except Exception:
            pass
        return {"ok": True, "account": account, "uid": self._uid, "space_remain": remain}

    def _list_by_fid(self, fid: str, limit: int = 300, max_pages: int = 10) -> list[dict]:
        all_rows: list[dict] = []
        page = 1
        page_size = max(1, min(int(limit), 100))
        total: int | None = None
        seen_pages: set[tuple] = set()
        for _ in range(max_pages):
            obj = self._api(
                "GET",
                "/file/sort",
                params={
                    "pdir_fid": str(fid),
                    "_page": str(page),
                    "_size": str(page_size),
                    "_fetch_total": "1",
                    "_fetch_sub_dirs": "0",
                    "_sort": "file_type:asc,file_name:asc",
                    "fetch_all_file": "1",
                    "fetch_risk_file_name": "1",
                },
                action="读取夸克目录",
            )
            data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
            batch = data.get("list") if isinstance(data, dict) else []
            if not isinstance(batch, list):
                break
            batch = [item for item in batch if isinstance(item, dict)]
            signature = tuple(str(item.get("fid") or "") for item in batch[:3])
            if batch and signature in seen_pages:
                break
            if batch:
                seen_pages.add(signature)
            all_rows.extend(batch)
            metadata = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
            if total is None and metadata.get("_total") is not None:
                total = _as_int(metadata.get("_total"), 0)
            if not batch:
                break
            if total is not None and len(all_rows) >= total:
                break
            if total is None and len(batch) < page_size:
                break
            page += 1
        return all_rows

    def _resolve_fid(self, path: str, create: bool = False) -> str:
        norm = normalize_cloud_path(path or "/", default="/")
        if norm in self._fid_cache:
            return self._fid_cache[norm]
        parts = [p for p in norm.split("/") if p]
        fid = "0"
        cur_path = ""
        for part in parts:
            cur_path = cur_path + "/" + part
            if cur_path in self._fid_cache:
                fid = self._fid_cache[cur_path]
                continue
            entries = self._list_by_fid(fid, limit=500)
            found = ""
            for e in entries:
                if _entry_is_dir(e) and _entry_name(e) == part:
                    found = _entry_fid(e)
                    break
            if not found:
                if not create:
                    raise QuarkNotFoundError(f"夸克网盘中找不到目录 {cur_path}")
                create_err: ValueError | None = None
                try:
                    obj = self._api(
                        "POST",
                        "/file",
                        json_body={
                            "pdir_fid": fid,
                            "file_name": part,
                            "dir_path": "",
                            "dir_init_lock": False,
                        },
                        action="创建夸克目录",
                    )
                    data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
                    found = str(data.get("fid") or obj.get("fid") or "")
                except QuarkAuthError:
                    raise
                except ValueError as exc:
                    create_err = exc
                if not found:
                    # Folder may already exist concurrently or the create response omitted fid.
                    try:
                        for e in self._list_by_fid(fid, limit=500):
                            if _entry_is_dir(e) and _entry_name(e) == part:
                                found = _entry_fid(e)
                                break
                    except QuarkAuthError:
                        raise
                    except Exception:
                        found = ""
                if not found:
                    if create_err is not None:
                        raise create_err
                    raise ValueError(f"无法在夸克创建目录 {cur_path}：权限不足")
            fid = found
            self._fid_cache[cur_path] = fid
        return fid

    def ls(self, path: str = "/", only_dirs: bool = False) -> list[dict]:
        norm = normalize_cloud_path(path or "/", default="/")
        fid = self._resolve_fid(norm, create=False)
        out: list[dict] = []
        for e in self._list_by_fid(fid, limit=300):
            name = _entry_name(e)
            if not name:
                continue
            is_dir = _entry_is_dir(e)
            if only_dirs and not is_dir:
                continue
            full = (norm.rstrip("/") + "/" + name) if norm != "/" else ("/" + name)
            item = {
                "name": name,
                "path": full,
                "is_dir": is_dir,
                "size": _as_int(e.get("size"), 0),
            }
            efid = _entry_fid(e)
            if efid:
                item["fid"] = efid
                if is_dir:
                    self._fid_cache[full] = efid
            mtime = _entry_mtime(e)
            if mtime > 0:
                item["mtime"] = mtime
            out.append(item)
        return out

    def stat(self, path: str) -> dict:
        norm = normalize_cloud_path(path or "/", default="/")
        if norm == "/":
            return {"name": "", "path": "/", "is_dir": True, "size": 0, "fid": "0"}
        parent = posixpath.dirname(norm) or "/"
        name = posixpath.basename(norm)
        for item in self.ls(parent):
            if item["name"] == name:
                return item
        raise QuarkNotFoundError(f"夸克网盘中找不到文件 {norm}")

    @staticmethod
    def _link_cache_key(cookie: str, file_id: str) -> tuple[str, str]:
        return (hashlib.sha256(cookie.encode("utf-8")).hexdigest()[:16], file_id)

    def invalidate_download_link(self, fid: str) -> None:
        file_id = str(fid or "").strip()
        if not file_id:
            return
        cache_key = self._link_cache_key(self.cookie, file_id)
        shard = _DOWNLOAD_LINK_SHARDS[hash(cache_key) % len(_DOWNLOAD_LINK_SHARDS)]
        with shard, _DOWNLOAD_LINK_LOCK:
            _DOWNLOAD_LINK_CACHE.pop(cache_key, None)

    def download_link(self, fid: str) -> dict:
        file_id = str(fid or "").strip()
        if not file_id:
            raise ValueError("缺少夸克文件编号")
        cache_key = self._link_cache_key(self.cookie, file_id)
        shard = _DOWNLOAD_LINK_SHARDS[hash(cache_key) % len(_DOWNLOAD_LINK_SHARDS)]
        with shard:
            now = time.time()
            with _DOWNLOAD_LINK_LOCK:
                cached = _DOWNLOAD_LINK_CACHE.get(cache_key)
                url = cached[1] if cached and cached[0] > now else ""
            if not url:
                r = self.http.post(
                    PC_BASE + "/file/download",
                    params=self._base_params(),
                    json={"fids": [file_id]},
                    headers={**self._headers(), "User-Agent": QUARK_DESKTOP_UA},
                )
                self._refresh_cookie(r)
                obj = self._parse_json_response(r, "获取夸克下载链接", encrypted=True)
                self._check_envelope(obj, "获取夸克下载链接")
                data = obj.get("data")
                entry = data[0] if isinstance(data, list) and data else {}
                url = str(entry.get("download_url") or "").strip() if isinstance(entry, dict) else ""
                if not url.startswith(("http://", "https://")):
                    raise ValueError("夸克未返回可用下载链接")
                with _DOWNLOAD_LINK_LOCK:
                    if len(_DOWNLOAD_LINK_CACHE) > 256:
                        for k, (expiry, _) in list(_DOWNLOAD_LINK_CACHE.items()):
                            if expiry <= now:
                                _DOWNLOAD_LINK_CACHE.pop(k, None)
                    _DOWNLOAD_LINK_CACHE[cache_key] = (now + _DOWNLOAD_LINK_TTL, url)
        return {
            "url": url,
            "headers": {
                "Cookie": self.cookie,
                "User-Agent": QUARK_DESKTOP_UA,
                "Referer": "https://pan.quark.cn/",
                "Origin": "https://pan.quark.cn",
            },
        }

    def open_download(self, fid: str, range_header: str = "") -> tuple[object, httpx.Response]:
        link = self.download_link(fid)
        headers = dict(link["headers"])
        headers["Accept-Encoding"] = "identity"
        if range_header:
            headers["Range"] = range_header
        client = _download_http_client()
        req = client.build_request("GET", link["url"], headers=headers)
        resp = client.send(req, stream=True)
        return _SharedClientLease(), resp

    def ls_dirs(self, path: str = "/") -> list[dict]:
        return self.ls(path, only_dirs=True)

    def prepare(self, folder: str) -> str:
        return self._resolve_fid(normalize_cloud_path(folder, default="/Cue影音"), create=True)

    def _offline_parse(self, magnet: str) -> dict:
        base_payload = {
            "url": magnet,
            "fid": "",
            "title": "",
            "parse_mode": 0,
            "cookie": "",
            "referer": "",
            "page_url": "",
            "entry": "download",
            "req_info": {"method": "", "body": "", "is_multipart": False},
            "conflict_mode": 4,
            "save_path": "",
            "auto_download": False,
            "support_v2_play": True,
        }
        token = ""
        attempts = max(1, int(self.parse_attempts))
        for attempt in range(attempts):
            payload = dict(base_payload)
            if token:
                payload["token"] = token
            data = self._offline_post("/offline/download/parse", payload, action="解析夸克磁力链接")
            token = str(data.get("token") or token)
            if data.get("finished"):
                if not token or not isinstance(data.get("files"), list):
                    raise ValueError("夸克磁力解析结果不完整，请稍后重试")
                return data
            if attempt + 1 < attempts:
                pause = float(self.parse_interval or 0)
                if pause > 0:
                    self._sleep(pause)
        raise ValueError("夸克解析磁力链接超时，请稍后重试")

    def submit(self, magnet: str, folder: str) -> dict:
        canonical_magnet, _ = normalize_magnet(magnet)
        pdir_fid = self._resolve_fid(normalize_cloud_path(folder, default="/Cue影音"), create=True)
        parsed = self._offline_parse(canonical_magnet)
        token = str(parsed.get("token") or "")
        selected = _parse_file_nos(parsed.get("files"))
        if not selected:
            raise ValueError("夸克未能解析出可下载的文件")
        payload: dict = {
            "token": token,
            "entry": "download",
            "parse_mode": 0,
            "pdir_fid": pdir_fid,
            "auto_select": False,
            "selected_files": selected,
        }
        title = _parsed_title(parsed)
        if title:
            payload["title"] = title[:200]
        data = self._offline_post("/offline/download/submit", payload, action="提交夸克离线任务")
        task_id = str(data.get("task_id") or "").strip()
        if not task_id:
            raise ValueError("夸克离线提交未返回任务编号，请稍后在网盘核对")
        return {"remote_id": task_id}

    def _safe_folder_fid(self, folder: str) -> str:
        if not folder:
            return ""
        try:
            return self._resolve_fid(normalize_cloud_path(folder, default="/Cue影音"), create=False)
        except Exception:
            return ""

    def status(self, info_hash: str, folder: str = "", remote_id: str = "") -> dict:
        task_id = str(remote_id or "").strip()
        if task_id:
            try:
                obj = self._api(
                    "GET",
                    "/task",
                    params={"task_id": task_id},
                    action="查询夸克离线进度",
                )
            except QuarkAuthError:
                raise
            except _QuarkApiError as exc:
                if exc.code != 14013 and exc.status != 404:
                    raise
            except ValueError:
                pass
            else:
                data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
                state = _as_int(data.get("status"), 0)
                try:
                    progress = float(data.get("progress") or 0) / 10.0
                except (TypeError, ValueError):
                    progress = 0.0
                progress = max(0.0, min(100.0, progress))
                if state == 2:
                    return {
                        "status": "finished",
                        "progress": 100.0,
                        "file_id": self._safe_folder_fid(folder),
                    }
                if state in (3, 4):
                    return {"status": "error", "progress": progress}
                if state == 1:
                    return {"status": "downloading", "progress": progress}
                if state == 0:
                    return {"status": "pending", "progress": progress}
        if folder:
            try:
                if self.media_files(folder):
                    return {
                        "status": "finished",
                        "progress": 100.0,
                        "file_id": self._safe_folder_fid(folder),
                    }
            except QuarkAuthError:
                raise
            except Exception:
                pass
        return {"status": "unknown", "progress": 0.0}

    def media_files_by_cid(self, cid: str, prefix: str = "") -> list[str]:
        if not cid or cid == "0":
            return []
        found: list[str] = []

        def walk_cid(cur_cid: str, rel_prefix: str, depth: int):
            if depth > 5:
                return
            try:
                rows = self._list_by_fid(cur_cid, limit=300)
            except QuarkAuthError:
                raise
            except Exception:
                return
            for e in rows:
                name = _entry_name(e)
                if not name:
                    continue
                full = f"{rel_prefix}/{name}" if rel_prefix else name
                if _entry_is_dir(e):
                    efid = _entry_fid(e)
                    if efid:
                        walk_cid(efid, full, depth + 1)
                else:
                    ext = posixpath.splitext(name)[1].lower()
                    if ext in MEDIA_EXTS and _as_int(e.get("size"), 0) > 0:
                        found.append(full)

        walk_cid(str(cid), prefix.rstrip("/"), 0)
        return found

    def media_files(self, folder: str) -> list[str]:
        found: list[str] = []

        def walk(path: str, depth: int):
            if depth > 5:
                return
            try:
                items = self.ls(path)
            except QuarkAuthError:
                raise
            except Exception:
                return
            for it in items:
                if it["is_dir"]:
                    walk(it["path"], depth + 1)
                else:
                    ext = posixpath.splitext(it["name"])[1].lower()
                    if ext in MEDIA_EXTS and int(it.get("size") or 0) > 0:
                        found.append(it["path"])

        walk(normalize_cloud_path(folder, default="/Cue影音"), 0)
        return found

    def media_files_strict(self, folder: str) -> list[str]:
        """Like media_files, but only a missing folder counts as empty; network errors propagate."""
        found: list[str] = []

        def walk(path: str, depth: int):
            if depth > 5:
                return
            for it in self.ls(path):
                if it["is_dir"]:
                    walk(it["path"], depth + 1)
                else:
                    ext = posixpath.splitext(it["name"])[1].lower()
                    if ext in MEDIA_EXTS and int(it.get("size") or 0) > 0:
                        found.append(it["path"])

        try:
            walk(normalize_cloud_path(folder, default="/Cue影音"), 0)
        except QuarkNotFoundError:
            return []
        return found
