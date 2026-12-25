from collections import defaultdict
from pathlib import Path
from typing import NamedTuple

VIDEO = {".mp4", ".mkv", ".ts", ".m2ts", ".avi", ".mov", ".webm", ".m4v"}


def validate(cfg, folders):
    roots = []
    for name in ("normal", "link", "strm", "cloud"):
        path = Path(cfg[name])
        if not path.is_absolute() or not path.name or ".." in path.parts:
            raise ValueError
        if name == "cloud":
            break
        if not path.is_dir() or path.resolve(strict=True) != path:
            raise ValueError
        if any(path.is_relative_to(p) or p.is_relative_to(path) for p in roots):
            raise ValueError
        roots.append(path)
    matches = [f for f in folders if str(f["Id"]) == cfg["library"]]
    if len(matches) != 1 or {Path(p) for p in matches[0]["Path"]} != set(roots[1:]):
        raise ValueError
    return roots[1:]


def inventory(roots):
    files = defaultdict(lambda: [[], []])

    def fail(error):
        raise error

    for side, root in enumerate(roots):
        if root.resolve(strict=True) != root:
            raise ValueError
        for folder, _, names in root.walk(on_error=fail):
            for name in names:
                path = folder / name
                if path.suffix.lower() not in ({".strm"} if side else VIDEO):
                    continue
                if (
                    path.is_symlink()
                    or not path.is_file()
                    or path.resolve(strict=True) != path
                ):
                    continue
                files[path.relative_to(root).with_suffix("")][side].append(path)
    return files


class Emby:
    def __init__(self, instance):
        import httpx

        self.client = httpx.Client(
            base_url=instance._host.rstrip("/") + "/emby/",
            headers={"X-Emby-Token": instance._apikey},
            trust_env=False,
            timeout=10,
        )

    def index(self, library, stopped):
        index = defaultdict(list)
        shows = {}
        seen = set()
        for kind in ("Series", "Episode"):
            start = 0
            while not stopped():
                page = (
                    self.client.get(
                        "Items",
                        params={
                            "ParentId": library,
                            "Recursive": "true",
                            "IncludeItemTypes": kind,
                            "Fields": "Path,ProviderIds",
                            "StartIndex": start,
                            "Limit": 300,
                        },
                    )
                    .raise_for_status()
                    .json()
                )
                for item in page["Items"]:
                    if item["Type"] != kind or str(item["Id"]) in seen:
                        raise ValueError
                    seen.add(str(item["Id"]))
                    if kind == "Series":
                        shows[str(item["Id"])] = (item.get("ProviderIds") or {}).get(
                            "Tmdb"
                        )
                    elif item.get("Path"):
                        index[Path(item["Path"])].append(item)
                start += len(page["Items"])
                if start >= page["TotalRecordCount"]:
                    break
                if not page["Items"]:
                    raise ValueError
        return index, shows

    def sources(self, item):
        data = self.client.get(f"Items/{item}/PlaybackInfo").raise_for_status().json()
        return [
            Source(str(s.get("Id") or ""), s["Protocol"], s.get("Path") or "")
            for s in data["MediaSources"]
        ]

    def merge(self, cloud, local):
        self.client.post(
            "Videos/MergeVersions", params={"Ids": f"{cloud},{local}"}
        ).raise_for_status()


def identity(item, shows):
    show = str(shows.get(str(item.get("SeriesId"))))
    season, episode = item.get("ParentIndexNumber"), item.get("IndexNumber")
    if (
        show.isascii()
        and show.isdigit()
        and int(show) > 0
        and type(season) is int
        and season >= 0
        and type(episode) is int
        and episode >= 0
        and item.get("IndexNumberEnd") in (None, episode)
    ):
        return show, season, episode


class Source(NamedTuple):
    id: str
    protocol: str
    path: str = ""


class Result(NamedTuple):
    state: str
    episode: tuple | None = None
    title: str = ""
    cloud: str = ""
    local: str = ""

    def __str__(self):
        if not self.episode:
            return self.state
        show, season, number = self.episode
        return f"TMDB {show} S{season:02}E{number:02} · {self.state}"


def matches(source, side, paths, ids):
    if not source.id or source.protocol != ("File", "Http")[side]:
        return False
    if source.path and source.path.startswith("/"):
        return source.path == str(paths[side])
    if ids[side] and source.id.removeprefix("mediasource_") == ids[side]:
        return True
    # 隐藏的 STRM 只能用精确路径或完整指针内容确认，不请求或记录签名地址。
    if side and source.path.startswith(("https://", "http://")):
        pointer = paths[1]
        if pointer.resolve(strict=True) == pointer and pointer.stat().st_size <= 16384:
            return pointer.read_text(encoding="utf-8-sig").strip() == source.path
    return False


def linked(sources, paths, ids):
    return (
        len(sources) == 2
        and sources[0].id != sources[1].id
        and all(any(matches(s, side, paths, ids) for s in sources) for side in (0, 1))
    )


def inspect_pair(api, files, index, shows, requested, blocked, stopped):
    if any(len(side) > 1 for side in files):
        return Result("多候选")
    paths = [side[0] if side else None for side in files]
    entries = [index.get(p, []) if p else [] for p in paths]
    if any(len(items) > 1 for items in entries):
        return Result("Emby 多候选")
    visible = [items[0] for items in entries if items]
    identities = [identity(item, shows) for item in visible]
    if visible and (not all(identities) or len(set(identities)) != 1):
        return Result("身份冲突或资料不足")
    episode = identities[0] if visible else None
    title = (visible[0].get("SeriesName") or "") if visible else ""
    if not all(files):
        return Result("仅本地" if files[0] else "仅 STRM", episode, title)
    if not visible:
        return Result("待 Emby 入库")
    ids = [str(items[0].get("Id")) if items else "" for items in entries]
    local, cloud = ids
    if local == cloud or not all(
        i.isascii() and i.isdigit()
        for i, items in zip(ids, entries, strict=True)
        if items
    ):
        return Result("条目 ID 异常")
    if len(visible) == 1:
        try:
            sources = api.sources(local or cloud)
            if linked(sources, paths, ids):
                by_protocol = {
                    s.protocol: s.id.removeprefix("mediasource_") for s in sources
                }
                return Result(
                    "双源已关联",
                    episode,
                    title,
                    cloud or by_protocol["Http"],
                    local or by_protocol["File"],
                )
            state = (
                "待 Emby 入库"
                if len(sources) == 1
                and matches(sources[0], int(bool(cloud)), paths, ids)
                else "待核验"
            )
            return Result(state, episode, title)
        except Exception:  # noqa: BLE001 - 隔离第三方异常
            return Result("来源查询失败", episode, title)

    def result(state):
        return Result(state, episode, title, cloud, local)

    pair = (cloud, local)
    try:
        # 列表可能暂时保留已隐藏条目。任一来源查询失败时只允许确认已有双源。
        sources = []
        for item in ids:
            try:
                group = api.sources(item)
            except Exception:  # noqa: BLE001 - 隐藏条目可能返回 404
                group = None
            if group and linked(group, paths, ids):
                blocked.pop(pair, None)
                return result("双源已关联")
            sources.append(group)
        if None in sources:
            return result("来源查询失败")
        if (
            not all(
                len(group) == 1 and matches(group[0], side, paths, ids)
                for side, group in enumerate(sources)
            )
            or sources[0][0].id == sources[1][0].id
        ):
            return result("来源不明确")
        if isinstance(requested, Result):
            if (
                requested.cloud,
                requested.local,
            ) != pair or requested.episode != episode:
                return result("条目已变化，请重查")
            requested = cloud
        if requested is True and pair in blocked:
            return result(blocked[pair])
        if requested not in (True, cloud):
            return result(blocked.get(pair, "可合并"))
        if (
            any(p.resolve(strict=True) != p or not p.is_file() for p in paths)
            or stopped()
        ):
            return result("已中止")
        blocked[pair] = "合并未确认，请手动检查"
        api.merge(*pair)
        for item in pair:
            try:
                if linked(api.sources(item), paths, ids):
                    blocked.pop(pair, None)
                    return result("双源已关联")
            except Exception:  # noqa: BLE001, S112 - 合并后可能只保留一个可见条目
                continue
        return result(blocked[pair])
    except Exception:  # noqa: BLE001 - 仅返回脱敏状态，禁止自动重试
        if requested in (True, cloud):
            blocked[pair] = "操作失败，请手动检查"
        return result("操作失败，请手动检查")


def presentation_index(rows, index):
    """只向同进程入口共享已关联的数字 ID 和季集，不共享文件名、网址或凭据。"""
    servers = {entry.get("ServerId") for entries in index.values() for entry in entries}
    if len(servers) != 1 or not (server := servers.pop()):
        return None
    visible = {str(entry["Id"]) for entries in index.values() for entry in entries}
    pairs = {}
    for row in rows:
        r = row.result
        if r.state != "双源已关联" or not r.episode:
            continue
        if (
            not all(i.isascii() and i.isdigit() for i in (r.cloud, r.local))
            or r.cloud == r.local
        ):
            continue
        if not visible.intersection((r.cloud, r.local)):
            continue
        if r.cloud in pairs or r.local in pairs:
            return None
        pairs[r.local] = pairs[r.cloud] = (r.cloud, r.local, *r.episode[1:])
    return (server, pairs) if pairs else None
