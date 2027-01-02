"""批量磁力链接提取与标题解析（Cue 内置原生模块）。"""

from __future__ import annotations

import re
import urllib.parse

MAGNET_RE = re.compile(r"magnet:\?[^\s\"'<>，。；、]+", re.IGNORECASE)
TRAILING_PUNCT = ".,;:!?)]}）】」』、"
HASH_RE = re.compile(r"xt=urn:btih:([a-z0-9]+)", re.IGNORECASE)


def _title_from_magnet(mag: str) -> str:
    try:
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(mag).query)
        dn = (q.get("dn") or [""])[0].strip()
        if dn:
            return dn[:200]
    except Exception:
        pass
    hm = HASH_RE.search(mag)
    return f"磁力_{hm.group(1)[:8]}" if hm else "未命名磁力"


def extract_candidates(text: str, max_items: int = 500) -> list[tuple[str | None, str]]:
    """从混杂文本中提取磁力，按 InfoHash 去重；支持「片名 | 磁力」逐行格式。"""
    out: list[tuple[str | None, str]] = []
    seen_hashes: set[str] = set()
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        matches = list(MAGNET_RE.finditer(line))
        if not matches:
            continue
        for m in matches:
            if len(out) >= max_items:
                return out
            mag = m.group(0).rstrip(TRAILING_PUNCT)
            hm = HASH_RE.search(mag)
            if not hm:
                continue
            hkey = hm.group(1).lower()
            if hkey in seen_hashes:
                continue
            seen_hashes.add(hkey)

            custom_title: str | None = None
            if len(matches) == 1:
                prefix = line[: m.start()].strip()
                for sep in ("\t", "|", "=>"):
                    if sep in prefix:
                        parts = [p.strip() for p in prefix.split(sep) if p.strip()]
                        candidate = parts[0] if sep == "|" and parts else (parts[-1] if parts else "")
                        if candidate and not candidate.lower().startswith("magnet:") and len(candidate) <= 200:
                            custom_title = candidate
                        break
            if custom_title is None:
                custom_title = _title_from_magnet(mag)
            out.append((custom_title, mag))
    return out
