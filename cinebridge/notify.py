"""Outbound webhook notifications: Feishu / Lark custom bot and Telegram Bot API.

Stored as a "webhook" connection (kind=webhook, config keys: url, secret, chat_id, events).
No user credentials are printed; the URL/secret are encrypted by Store like any other config.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from urllib.parse import urlsplit

import httpx

_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
EVENTS = ("task_completed", "task_failed", "watchlist_new", "daily_digest")


def _feishu_sign(secret: str, timestamp: str) -> str:
    """Feishu custom-bot signature: hmac(key=timestamp+"\n"+secret)."""
    string_to_sign = f"{timestamp}\n{secret}"
    digest = hmac.new(string_to_sign.encode("utf-8"), b"", hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def _feishu_payload(title: str, text: str, url: str, secret: str) -> dict:
    payload = {
        "msg_type": "post",
        "content": {
            "post": {
                "zh_cn": {
                    "title": title,
                    "content": [[{"tag": "text", "text": text}]],
                }
            }
        },
    }
    if secret:
        ts = str(int(time.time()))
        payload["timestamp"] = ts
        payload["sign"] = _feishu_sign(secret, ts)
    if url:
        payload["content"]["post"]["zh_cn"]["content"].append(
            [{"tag": "a", "text": "打开 Cue", "href": url}]
        )
    return payload


def _telegram_payload(title: str, text: str, url: str) -> dict:
    body = f"<b>{_esc(title)}</b>\n{_esc(text)}"
    if url:
        body += f'\n<a href="{_esc(url)}">打开 Cue</a>'
    return {"text": body, "parse_mode": "HTML", "disable_web_page_preview": True}


def _esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _kind(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    if "feishu" in host or "lark" in host or "dingtalk" in host:
        return "feishu"
    if "telegram" in host or "api.telegram.org" in host:
        return "telegram"
    return "generic"


class Notifier:
    def __init__(self, config):
        self.url = (config.get("url") or "").strip()
        self.secret = (config.get("secret") or "").strip()
        self.chat_id = (config.get("chat_id") or "").strip()
        raw_events = config.get("events") or ""
        self.events = {e.strip() for e in raw_events.split(",") if e.strip()} or set(EVENTS)
        if not self.url:
            raise ValueError("通知地址为空")
        self.http = httpx.Client(timeout=_TIMEOUT, trust_env=False)

    def close(self):
        try:
            self.http.close()
        except Exception:
            pass

    def wants(self, event: str) -> bool:
        return not self.events or event in self.events or "*" in self.events

    def send(self, title: str, text: str, link: str = "", event: str = "") -> dict:
        if event and not self.wants(event):
            return {"ok": True, "skipped": True, "kind": _kind(self.url)}
        kind = _kind(self.url)
        try:
            if kind == "telegram":
                parts = [x for x in urlsplit(self.url).path.split("/") if x]
                token_part = parts[0] if parts else ""
                token_part = token_part.removeprefix("bot")
                api = f"https://api.telegram.org/bot{token_part}/sendMessage"
                if not self.chat_id:
                    raise ValueError("Telegram 需要填写 chat_id")
                body = _telegram_payload(title, text, link)
                body["chat_id"] = self.chat_id
                r = self.http.post(api, json=body)
                if r.status_code != 200:
                    raise ValueError("Telegram 推送失败：" + r.text[:120])
                return {"ok": True, "kind": "telegram"}
            if kind == "feishu":
                body = _feishu_payload(title, text, link, self.secret)
                r = self.http.post(self.url, json=body)
                if r.status_code != 200:
                    raise ValueError("飞书推送失败：" + r.text[:120])
                try:
                    obj = r.json()
                    if obj.get("code", 0) not in (0, 200):
                        raise ValueError("飞书推送失败：" + str(obj.get("msg") or obj)[:120])
                except ValueError:
                    raise
                return {"ok": True, "kind": "feishu"}
            # Generic webhook: JSON {title, text, link}
            r = self.http.post(self.url, json={"title": title, "text": text, "link": link})
            if r.status_code >= 300:
                raise ValueError("Webhook 推送失败：" + str(r.status_code))
            return {"ok": True, "kind": "generic"}
        finally:
            self.close()
