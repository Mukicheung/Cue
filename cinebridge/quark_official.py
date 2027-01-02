"""Optional bridge to the official quarkclouddrive CLI (Quark Open Platform OAuth).

The official CLI is an external runtime (not bundled in Cue). By default it is looked up in
``$CUE_QUARK_CLI_DIR`` or ``~/.local/share/cinebridge/quark-cli``. OAuth tokens are kept inside
that directory by the official CLI and refreshed by it; no manual Cookie is required.

This module is part of the optional local extensions controlled by the master toggle
``ext_quark_enabled``; it never writes to native watchlist rows.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

URL_ONLY_RE = re.compile(r"https?://[^\s]+")
PROMO_SPLIT_RE = re.compile(r"(?:绑定夸克网盘|对话文件随时归档|授权登录成功我能做这些事)")


def _cli_dir() -> Path:
    raw = (os.environ.get("CUE_QUARK_CLI_DIR") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".local" / "share" / "cinebridge" / "quark-cli"


def _cli_script() -> Path:
    return _cli_dir() / "scripts" / "quark-drive.cjs"


def _node_bin() -> str:
    override = (os.environ.get("CUE_NODE_BIN") or "").strip()
    if override:
        return override
    for p in ("/opt/homebrew/bin/node", "/usr/local/bin/node", "/usr/bin/node"):
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return shutil.which("node") or "node"


def _clean_short_msg(raw: str, fallback: str = "") -> str:
    """Strip raw URLs and long promo copy from CLI messages; keep a concise user-readable sentence."""
    t = URL_ONLY_RE.sub("", str(raw or ""))
    t = t.replace("[前往授权]", "").replace("🔗", " ").replace("**", "")
    t = PROMO_SPLIT_RE.split(t)[0]
    t = re.sub(r"[ \t]+", " ", t).strip(" \n\r；;，,")
    if not t:
        t = fallback
    if len(t) > 80:
        t = t[:80].rstrip() + "…"
    return t


def _url_from_text(raw: str) -> str:
    m = URL_ONLY_RE.search(str(raw or ""))
    return m.group(0) if m else ""


def _ensure_clock_hook() -> str:
    """Node preload hook extending the CLI's 60s poll window ~4x without modifying official files."""
    wrapper_dir = _cli_dir() / "ext-bin"
    wrapper_dir.mkdir(parents=True, exist_ok=True)
    hook = wrapper_dir / "slow_clock.cjs"
    content = """(() => {
  const realNow = Date.now.bind(Date);
  const origin = realNow();
  Date.now = () => Math.floor(origin + (realNow() - origin) * 0.25);
})();
"""
    if not hook.is_file() or hook.read_text() != content:
        hook.write_text(content)
    return str(hook)


def cli_available() -> bool:
    node = _node_bin()
    has_node = (os.path.isfile(node) and os.access(node, os.X_OK)) or bool(shutil.which(node))
    return _cli_script().is_file() and has_node


def _url_log() -> Path:
    return _cli_dir() / "last_login_url.txt"


def _ensure_open_wrapper() -> None:
    """On macOS, wrap ``open`` only for the login subprocess so the OAuth URL is visible in the Web UI too."""
    if sys.platform != "darwin":
        return
    wrapper_dir = _cli_dir() / "ext-bin"
    wrapper_dir.mkdir(parents=True, exist_ok=True)
    script = wrapper_dir / "open"
    content = f"""#!/bin/zsh
for u in "$@"; do
  case "$u" in
    http*) printf '%s\\n' "$u" >> "{_url_log()}" ;;
  esac
done
/usr/bin/open "$@"
"""
    cur = script.read_text() if script.is_file() else ""
    if cur != content:
        script.write_text(content)
        os.chmod(script, 0o755)


def _env(for_login: bool = False) -> dict:
    env = dict(os.environ)
    # Keep TLS certificate verification enabled for subprocesses.
    env.pop("NODE_TLS_REJECT_UNAUTHORIZED", None)
    env["TZ"] = "Asia/Shanghai"
    # The official CLI requires a known host-agent channel marker; openclaw is officially supported.
    # Its config directory is kept inside _cli_dir() and is independent of QwenWork directories.
    env["OPENCLAW_CLI"] = "1"
    base_path = env.get("PATH", "")
    parts = []
    if for_login and sys.platform == "darwin":
        parts.append(str(_cli_dir() / "ext-bin"))
    parts += ["/opt/homebrew/bin", "/usr/local/bin"]
    if base_path:
        parts.append(base_path)
    parts.append("/usr/bin:/usr/sbin:/sbin:/bin")
    env["PATH"] = ":".join(parts)
    return env


def _parse_ndjson(out: str) -> dict | None:
    result = None
    for line in (out or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if isinstance(obj, dict) and "code" in obj:
            result = obj
            if obj.get("type") == "result":
                break
    return result


def _run_cli(args: list[str], timeout: float = 120.0) -> dict:
    try:
        proc = subprocess.run(
            [_node_bin(), str(_cli_script())] + args,
            cwd=str(_cli_dir()),
            env=_env(False),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise ValueError("夸克官方 CLI 执行超时，请稍后重试") from None
    except Exception as exc:
        raise ValueError(f"无法启动夸克官方 CLI：{exc}") from None
    obj = _parse_ndjson(proc.stdout)
    if obj is None:
        raise ValueError("夸克官方 CLI 未返回有效结果，请稍后重试")
    return obj


def _extract_nickname(obj: dict) -> str:
    data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
    for k in ("nickname", "nick_name", "user_name", "userName", "name"):
        if data.get(k):
            return str(data[k])
    nested = data.get("user") if isinstance(data.get("user"), dict) else {}
    if nested.get("nickname"):
        return str(nested["nickname"])
    return ""


_status_lock = threading.Lock()
_status_cache: dict = {"ts": 0.0, "data": None}


def get_status(force: bool = False) -> dict:
    if not cli_available():
        return {
            "cli_installed": False,
            "authorized": False,
            "nickname": "",
            "msg": "官方夸克 CLI 未安装（可配置 CUE_QUARK_CLI_DIR）",
        }
    now = time.time()
    with _status_lock:
        if not force and _status_cache["data"] is not None and now - _status_cache["ts"] < 15.0:
            return dict(_status_cache["data"])
    try:
        obj = _run_cli(["get-user-info"], timeout=25.0)
        if obj.get("code") == 0:
            out = {
                "cli_installed": True,
                "authorized": True,
                "nickname": _extract_nickname(obj),
                "msg": obj.get("msg") or "已授权",
            }
        else:
            out = {
                "cli_installed": True,
                "authorized": False,
                "nickname": "",
                "msg": obj.get("msg") or "未登录",
            }
    except Exception as exc:
        with _status_lock:
            prev = _status_cache["data"]
        if prev and prev.get("authorized"):
            return dict(prev)
        out = {"cli_installed": True, "authorized": False, "nickname": "", "msg": str(exc)[:120]}
    with _status_lock:
        _status_cache["ts"] = time.time()
        _status_cache["data"] = out
    return dict(out)


def is_authorized() -> bool:
    try:
        return bool(get_status().get("authorized"))
    except Exception:
        return False


_login_lock = threading.Lock()
_login_proc: subprocess.Popen | None = None
_cancel_requested = False
_login_state: dict = {"status": "idle", "url": "", "msg": "", "nickname": "", "started_at": 0.0}


def _read_url_log() -> str:
    try:
        log = _url_log()
        if log.is_file():
            lines = [line.strip() for line in log.read_text().splitlines() if line.strip().startswith("http")]
            return lines[-1] if lines else ""
    except Exception:
        pass
    return ""


def get_login_state() -> dict:
    with _login_lock:
        st = dict(_login_state)
    if st["status"] == "pending" and not st["url"]:
        u = _read_url_log()
        if u:
            with _login_lock:
                _login_state["url"] = u
            st["url"] = u
    return st


def _kill_proc(proc: subprocess.Popen) -> None:
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.kill()
    except Exception:
        pass


def start_login() -> dict:
    global _login_proc, _login_state, _cancel_requested
    if not cli_available():
        raise ValueError("夸克官方 CLI 未安装（请先安装官方 CLI 或配置 CUE_QUARK_CLI_DIR）")
    _ensure_open_wrapper()

    with _login_lock:
        if _login_state["status"] == "pending" and _login_proc and _login_proc.poll() is None:
            if time.time() - float(_login_state.get("started_at") or 0) < 120:
                st = dict(_login_state)
                if not st["url"]:
                    st["url"] = _read_url_log()
                return st
        if _login_proc and _login_proc.poll() is None:
            _kill_proc(_login_proc)
            _login_proc = None

    try:
        log = _url_log()
        if log.exists():
            log.unlink()
    except Exception:
        pass

    hook = _ensure_clock_hook()
    _cancel_requested = False
    proc = subprocess.Popen(
        [_node_bin(), "--require", hook, str(_cli_script()), "login"],
        cwd=str(_cli_dir()),
        env=_env(True),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    with _login_lock:
        _login_proc = proc
        _login_state = {
            "status": "pending",
            "url": "",
            "msg": "请在刚打开的夸克官方页面点「允许」（约 4 分钟内有效）",
            "nickname": "",
            "started_at": time.time(),
        }

    t = threading.Thread(target=_watch_login, args=(proc,), daemon=True, name="cue-ext-quark-login")
    t.start()
    time.sleep(0.8)
    return get_login_state()


def _watch_login(proc: subprocess.Popen) -> None:
    start = time.time()
    while time.time() - start < 300:
        if proc.poll() is not None:
            break
        u = _read_url_log()
        if u:
            with _login_lock:
                if not _login_state.get("url"):
                    _login_state["url"] = u
        time.sleep(0.5)
    else:
        _kill_proc(proc)
        with _login_lock:
            if _login_proc is proc:
                _login_state.update({"status": "error", "msg": "授权等待超时，请点「重新生成授权链接」再试一次"})
        return

    try:
        out, err = proc.communicate(timeout=8)
    except Exception:
        out, err = "", ""
    obj = _parse_ndjson(out)
    code = obj.get("code") if obj else None
    raw_msg = (obj.get("msg") if obj else "") or (err or "").strip()
    u = _read_url_log() or _url_from_text(raw_msg)

    # Always trust the actual local credential check over CLI exit codes.
    real_st = get_status(force=True)
    canceled_by_user = _cancel_requested

    with _login_lock:
        if _login_proc is not proc:
            return
        if real_st.get("authorized") or code in (0, -118):
            nick = real_st.get("nickname") or _extract_nickname(obj or {})
            msg = f"已授权连接{f'（{nick}）' if nick else ''}，现在可以一键转存了"
            _login_state.update({"status": "success", "url": "", "msg": msg, "nickname": nick})
        elif canceled_by_user or code == -114:
            _login_state.update({"status": "canceled", "url": "", "msg": "已取消本次授权", "nickname": ""})
        else:
            short = _clean_short_msg(raw_msg, "")
            if "还没完成授权" in short or not short or "取消" in short:
                short = "还没拿到本机登录凭证（刚才那次授权会话已结束）。请点「重新生成授权链接」重试"
            _login_state.update({"status": "error", "url": "", "msg": short, "nickname": ""})

    with _status_lock:
        _status_cache["ts"] = 0.0


def cancel_login() -> dict:
    global _login_proc, _cancel_requested
    with _login_lock:
        proc = _login_proc
    if proc and proc.poll() is None:
        _cancel_requested = True
        _kill_proc(proc)
    with _login_lock:
        if _login_state["status"] == "pending":
            _login_state.update({"status": "canceled", "msg": "已取消本次授权等待"})
        _login_proc = None
    return get_login_state()


def login_with_code(code: str) -> dict:
    c = (code or "").strip()
    if not c or len(c) > 512:
        raise ValueError("请输入页面上显示的授权码（code 值）")
    obj = _run_cli(["login", "--token", c], timeout=60.0)
    code_val = obj.get("code")
    if code_val == 0 or code_val == -118:
        with _status_lock:
            _status_cache["ts"] = 0.0
        return {"ok": True, "msg": obj.get("msg") or "授权登录成功", "nickname": _extract_nickname(obj)}
    raise ValueError(obj.get("msg") or "授权码无效或已过期，请重新获取")


def clear_local_auth() -> dict:
    """Remove local cached OAuth config files only; never touches the CLI runtime or Cue database."""
    cancel_login()
    base = _cli_dir()
    removed = 0
    if base.is_dir():
        for p in list(base.glob("config.json")) + list(base.glob("*/config.json")):
            try:
                if p.is_file() and base in p.resolve().parents:
                    p.unlink()
                    removed += 1
            except Exception:
                pass
    with _status_lock:
        _status_cache["ts"] = 0.0
        _status_cache["data"] = {"cli_installed": True, "authorized": False, "nickname": "", "msg": "未登录"}
    return {"ok": True, "removed": removed}


def save_as(url: str, password: str, folder_path: str) -> dict:
    if not cli_available():
        raise ValueError("夸克官方 CLI 未安装（或配置 CUE_QUARK_CLI_DIR 指向官方 CLI 目录）")
    share_url = (url or "").strip()
    if not share_url.startswith("http"):
        raise ValueError("无效的夸克分享链接")
    pwd = (password or "").strip()
    if pwd and "pwd=" not in share_url:
        share_url = f"{share_url}{'&' if '?' in share_url else '?'}pwd={pwd}"

    args = ["saveas", "--url", share_url]
    folder = (folder_path or "").strip()
    if folder:
        args += ["--to-pdir-path", folder]
    if pwd:
        args += ["--passcode", pwd]

    obj = _run_cli(args, timeout=240.0)
    code_val = obj.get("code")
    msg = obj.get("msg") or ""
    if code_val == 0:
        return {"ok": True, "pending": False, "folder": folder or "默认目录", "message": msg or "转存成功"}

    low_msg = msg.lower()
    if code_val == -103 or "未登录" in msg or "未授权" in msg or "token" in low_msg:
        raise ValueError("夸克账号尚未授权或授权已过期：请先在「连接夸克账号（一键授权）」完成授权")
    raise ValueError(msg or f"官方转存失败（code={code_val}）")
