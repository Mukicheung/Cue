"""Conservative, task-scoped Quark media naming."""
import posixpath as path
import re
from collections import Counter

from .connectors import _extract_seasons, _strip_season_words, numbered_title, parse_release
from .core import clean_folder_title
from .quark import MEDIA_EXTS

EP = re.compile(r"(?i)(?:S(\d{1,2})[ ._-]*)?(?<![A-Za-z])(?:EP?|第)[ ._-]*(\d{1,3})(?!\d|\s*季)(?:集|话)?")
EXTRA = re.compile(r"(?i)更多高清剧集下载|下载请访问|花絮|预告|样片|特典|幕后|广告|(?:^|[ ._-])(?:sample|trailer|extras?|bonus|featurette)(?:[ ._-]|$)")
SUB = {".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".sup"}


def plan(store, drive, task, files, *, layout=False):
    watch = store.watchlist_by_task_id(task["id"]) or {}
    resource = store.resource_by_info_hash(task["info_hash"]) or {}
    recovered = numbered_title(resource.get("name"))
    raw = watch.get("title") or (recovered[0] if recovered else task["title"])
    title = raw if watch else clean_folder_title(re.split(r"[【\[]", raw, 1)[0] or raw)
    title = re.sub(r"(?i)S\d{1,2}E\d{1,3}.*$", "", title)
    title = _strip_season_words(title)
    title = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", title)
    title = " ".join(title.split()).strip(" .-_")
    if not title or title in ("Untitled", "夸克分享", "夸克分享转存"):
        return []
    root = task["folder"].rstrip("/") + "/"
    videos = [f for f in files if isinstance(f, str) and f.startswith(root)
              and path.normpath(f) == f and path.splitext(f)[1].lower() in MEDIA_EXTS
              and not EXTRA.search(f[len(root):])]
    if not videos:
        return []
    entries = {}
    for parent in sorted({path.dirname(f) for f in videos}):
        for item in drive.ls(parent):
            entries[item["path"]] = item
    if any(f not in entries for f in videos):
        return []
    names = {f.casefold() for f in entries}
    series = any(EP.search(path.basename(f)) for f in videos)
    if series:
        # A Douban season year is not the series premiere year.
        if not watch:
            title = re.sub(r"\s*[(（](?:19|20)\d{2}[)）]$", "", title).strip()
        title = re.split(r"\[|【", title, 1)[0].strip() or title
        if re.fullmatch(r"生活大爆炸(?:\s+The Big Bang Theory)?", title, re.I):
            title = "The Big Bang Theory"
        if not title or title in (".", ".."):
            return []
    if not series and len(videos) > 1:
        videos.sort(key=lambda f: entries[f]["size"], reverse=True)
        if entries[videos[0]]["size"] < max(500_000_000, 10 * entries[videos[1]]["size"]):
            return []
        videos = videos[:1]
    groups = []
    folders = set()
    for f in videos:
        base, ext = path.splitext(path.basename(f))
        parent = path.dirname(f)
        year = watch.get("year") or parse_release(base)["year"] or resource.get("year") or parse_release(raw)["year"]
        if recovered and not watch:
            year = recovered[1] or (year if str(year) != recovered[0][-4:] else None)
        stem = title
        if not series and year and re.fullmatch(r"(19|20)\d{2}", str(year)):
            if not watch:
                stem = re.sub(r"\s+\(?"+str(year)+r"\)?$", "", stem)
            stem += f" ({year})"
        folder_name = stem
        episodes = list(EP.finditer(base))
        seasons = _extract_seasons(raw + " " + f[len(root):])
        if series:
            if len(episodes) != 1 or re.search(r"(?i)(?:E|第)\d+\s*[-~至]\s*\d+", base):
                continue
            match = episodes[0]
            if match[1]:
                seasons.add(int(match[1]))
            if len(seasons) != 1 or int(match[2]) == 0:
                continue
            season = next(iter(seasons))
            folder_name = path.join(title, f"Season {season:02d}")
            stem += f" S{season:02d}E{int(match[2]):02d}"
        elif not year or seasons or re.search(r"(?i)第.+[集话]|全\d+集|season|合集|[ ._-]part[ ._-]*\d", raw+" "+base):
            continue
        if len(stem.encode()) > 215:
            continue
        folders.add(folder_name)
        output = task["folder"] if layout else parent
        targets = [(f, path.join(output, stem + ext))]
        for other in entries:
            name = path.basename(other)
            if path.dirname(other) != parent or not name.casefold().startswith(base.casefold() + "."):
                continue
            suffix = name[len(base):]
            if path.splitext(name)[1].lower() in SUB and re.fullmatch(r"(?:\.[^/\\]+)+", suffix):
                targets.append((other, path.join(output, stem + suffix)))
        groups.append(targets)
    if layout:
        names.update(r["path"].casefold() for r in drive.ls(task["folder"]))
    counts = Counter(dst.casefold() for group in groups for _, dst in group)
    changes = [(src, dst) for group in groups
            if all((src == dst or dst.casefold() not in names) and counts[dst.casefold()] == 1
                   and (path.basename(src) == path.basename(dst)
                        or path.join(path.dirname(src), path.basename(dst)).casefold() not in names)
                   and not entries[src]["is_dir"] and len(path.basename(dst).encode()) <= 250 for src, dst in group)
            for src, dst in group if src != dst]
    if layout and len(folders) == 1:
        old = task["folder"]
        parent = path.dirname(old)
        if series and (re.fullmatch(r"Season [0-9]+", path.basename(old))
                       or path.basename(parent) == title):
            parent = path.dirname(parent)
        new = path.join(parent, next(iter(folders)))
        if old == new:
            return changes
        siblings = {r["path"].casefold() for r in drive.ls(parent)}
        if series and path.dirname(new).casefold() in siblings:
            if path.dirname(new) == old:
                return changes
            siblings = {r["path"].casefold() for r in drive.ls(path.dirname(new))}
        if new.casefold() not in siblings:
            changes.append((old, new))
    return changes


def apply_plan(drive, files, changes):
    updated = list(files)
    done = 0
    for src, dst in changes:
        try:
            drive.rename_media(src, dst)
        except Exception:
            break
        if src in updated:
            updated[updated.index(src)] = dst
        done += 1
    message = f"已规范命名 {done} 个文件" if changes else "无须改名或信息不足，已保留原名"
    if done < len(changes):
        message += "，其余请核对网盘后重试"
    return updated, message


def organize(drive, task, files, changes):
    """Rename first, move related files together, then rename the task root."""
    folder = task["folder"]
    updated = list(files)
    moves = {}
    new_root = folder
    count = 0
    try:
        for source, target in changes:
            if source == folder:
                new_root = target
                continue
            renamed = path.join(path.dirname(source), path.basename(target))
            if source != renamed:
                drive.rename_media(source, renamed)
                if source in updated:
                    updated[updated.index(source)] = renamed
            if renamed != target:
                moves.setdefault(path.dirname(renamed), {})[renamed] = target
            else:
                count += 1
        for group in moves.values():
            drive.move_files(list(group), folder)
            updated = [group.get(f, f) for f in updated]
            count += len(group)
        if new_root != folder:
            if path.dirname(folder) != path.dirname(new_root):
                show = path.dirname(new_root)
                drive.prepare(show)
                drive.move_files([folder], show, directory=True)
                moved = path.join(show, path.basename(folder))
                updated = [moved + f[len(folder):] if f.startswith(folder + "/") else f for f in updated]
                folder = moved
            drive.rename_media(folder, new_root, directory=True)
            updated = [new_root + f[len(folder):] if f.startswith(folder + "/") else f for f in updated]
            folder = new_root
    except Exception:
        return folder, updated, "整理未全部完成，请核对网盘后重新预览"
    note = f"已整理 {count} 个文件" if count else "文件已规范或不满足改名条件"
    if folder != task["folder"]:
        note += "，已同步文件夹名"
    return folder, updated, note


def check_files(drive, task):
    from .quark import MissingDirectory
    root = task["folder"] + "/"
    expected = [f for f in task["files"] if isinstance(f, str) and f.startswith(root)
                and not EXTRA.search(f[len(root):])]
    if not expected:
        return None
    # Prefer organized main videos over ancillary files left inside the release folder.
    direct = [f for f in expected if path.dirname(f) == task["folder"]]
    if direct and (path.basename(task["folder"]).startswith("Season ") or any(path.basename(f).startswith(path.basename(task["folder"])) for f in direct)):
        expected = direct
    present = set()
    for parent in {path.dirname(f) for f in expected}:
        try:
            present.update(r["path"] for r in drive.ls(parent) if not r["is_dir"] and r["size"] > 0)
        except MissingDirectory:
            continue
    return len(set(expected) - present)
