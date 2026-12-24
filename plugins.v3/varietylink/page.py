from collections import Counter, defaultdict
from pathlib import Path
from typing import NamedTuple

from .pairing import Result


class Row(NamedTuple):
    key: Path
    result: Result
    local: int
    strm: int
    remote: str
    token: str

    @property
    def problem(self):
        return self.remote in {"服务不可用", "未找到"} or self.result.state not in {
            "双源已关联",
            "可合并",
            "待 Emby 入库",
        }

    @property
    def mergeable(self):
        return self.result.cloud and self.result.state in {
            "可合并",
            "合并未确认，请手动检查",
            "操作失败，请手动检查",
        }


def component(name, text="", children=(), **props):
    return {"component": name, "text": text, "content": list(children), "props": props}


def button(endpoint, label, action, token="", color="primary"):
    node = component("VBtn", label, size="small", variant="tonal", color=color)
    node["events"] = {
        "click": {
            "method": "POST",
            "api": endpoint,
            "params": {"action": action, "token": token},
        }
    }
    return node


def section(title, children):
    return component(
        "details",
        children=[
            component(
                "summary", title, style="cursor:pointer;padding:10px 0;font-weight:600"
            ),
            *children,
        ],
        style="border-top:1px solid rgba(var(--v-border-color),.16)",
    )


def detail(endpoint, row, session):
    result = row.result
    actions = [button(endpoint, "重查", "inspect", row.token)]
    if row.local == 1:
        actions.append(button(endpoint, "查询 115", "remote", row.token))
    if row.mergeable:
        actions.append(button(endpoint, "合并双源", "merge", row.token, "success"))
    label = f"第 {result.episode[2]} 集" if result.episode else "身份待确认"
    color = (
        "warning"
        if row.problem
        else "success"
        if result.state == "双源已关联"
        else "info"
    )
    info = f"本地 {row.local} · STRM {row.strm} · 115 {row.remote}"
    if row.mergeable:
        info += f" · 手动合并码 {session}/{result.cloud}"
    return component(
        "div",
        children=[
            component(
                "div",
                children=[
                    component("strong", label),
                    component("VChip", result.state, color=color, size="small"),
                ],
                **{"class": "d-flex align-center flex-wrap gap-2"},
            ),
            component("div", str(row.key), style="overflow-wrap:anywhere"),
            component("div", info, **{"class": "text-caption"}),
            component(
                "div", children=actions, **{"class": "d-flex flex-wrap gap-2 mt-2"}
            ),
        ],
        **{"class": "pa-3 mb-2 rounded bg-surface-variant"},
        style="background:rgba(var(--v-theme-on-surface),.04)",
    )


def render(rows, status, session, endpoint, active):
    page = [
        component(
            "VAlert",
            status,
            variant="tonal",
            type="error" if "失败" in status else "info",
        )
    ]
    if not active:
        return page
    counts = Counter(row.result.state for row in rows)
    page.append(
        component(
            "div",
            children=[
                button(endpoint, "全部重查", "refresh"),
                *[
                    component(
                        "VChip", f"{name} {count}", size="small", variant="outlined"
                    )
                    for name, count in sorted(counts.items())
                ],
            ],
            **{"class": "d-flex align-center flex-wrap gap-2 my-3"},
        )
    )
    if not rows and status.startswith("共"):
        page.append(component("div", "未发现视频或 STRM，请检查目录挂载。"))
    groups = defaultdict(list)
    problems = []
    for row in rows:
        if row.problem:
            problems.append(row)
        episode = row.result.episode
        groups[episode[:2] if episode else ("", -1)].append(row)
    if problems:
        page.append(
            section(
                f"仅看异常与缺失 · {len(problems)} 组",
                [detail(endpoint, r, session) for r in problems],
            )
        )
    for (show, season), items in sorted(groups.items()):
        title = next((r.result.title for r in items if r.result.title), "")
        label = (
            f"{title} · TMDB {show} · {'特别季' if season == 0 else f'第 {season} 季'}"
            if show
            else "待确认节目"
        )
        items.sort(key=lambda r: (r.result.episode or (), r.key))
        linked = sum(r.result.state == "双源已关联" for r in items)
        page.append(
            section(
                f"{label} · 已关联 {linked}/{len(items)} 组",
                [detail(endpoint, r, session) for r in items],
            )
        )
    page.append(
        component(
            "div",
            "关联不保证客户端默认顺序。补传和补建请在 115 STRM 助手处理。删除由现有清理插件按其配置处理。",
            **{"class": "text-caption mt-3"},
        )
    )
    return page
