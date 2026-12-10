"""爆款元素标签：给话术 / 金句 / 钩子打可解释标签，做覆盖体检。

和选题五型是同一套思路——**规则标注，不调模型、不改表**：
- 标签回答「这条素材里能看到什么爆款元素」，不是质量评分，也不参与排序；
- 体检回答「库里缺哪类元素」，缺什么补什么，比"文案要更有爆点"这种话可执行。

八个元素都要求能在正文里指出命中词（``hits``），不给出无法复核的分数。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

ELEMENTS: tuple[str, ...] = (
    "数字锚点",
    "价格利益",
    "对比反差",
    "悬念设问",
    "极端断言",
    "时间锚点",
    "具体佐证",
    "行动指令",
)

# 打标前先摘掉噪声：
# 1) 模板占位符 [变量] —— 那是配方不是口播，"[提出一个观点]" 会让「数字锚点」虚高；
# 2) llm 写的 mechanism 里常带 "43820ms → 49820ms" 时间码。
# 不清这两样，「数字锚点」覆盖率会虚高到六成以上（实测 65.4%），完全不反映真实文案。
_NOISE: tuple[re.Pattern[str], ...] = (
    re.compile(r"\[[^\]]{0,40}\]"),
    re.compile(r"\d+\s*ms"),
    re.compile(r"\d{4,}"),  # 五位数以上基本是时间戳/毫秒，不是口播里的数字锚
)

# 元素 → 判定模式。中文数字带量词的写法单独补一条，避免"三个阶段"这种漏判。
_PATTERNS: dict[str, tuple[re.Pattern[str], ...]] = {
    "数字锚点": (
        re.compile(r"\d"),
        # 中文数字不带「一」：一个/一点/一样 是口水词，不是锚点。
        re.compile(r"[二三四五六七八九十百千万两]+[个条项步种倍分秒时天周年人台款]"),
    ),
    "价格利益": (
        re.compile(r"钱|元|打折|折扣|免费|便宜|省钱|省下|优惠|价格|到手|白嫖"),
    ),
    "对比反差": (
        re.compile(r"不是.{0,12}而是|反而|对比|其实|竟然|居然|却|比.{0,8}还"),
    ),
    "悬念设问": (
        re.compile(r"[?？]|为什么|怎么做到|你知道|有没有|敢不敢|猜猜"),
    ),
    "极端断言": (
        re.compile(r"最[好坏强贵便宜难怕]|绝对|一定|千万|必须|没人|所有人|全网"),
    ),
    "时间锚点": (
        re.compile(r"\d+\s*[秒分时天周年]|第一次|最后一次|上个月|去年|今年|小时候"),
    ),
    "具体佐证": (
        re.compile(r"实测|亲测|截图|数据|参数|型号|日志|对比图|原片"),
    ),
    "行动指令": (
        re.compile(r"评论区|私信|主页|下单|收藏|关注|领取|链接|小黄车"),
    ),
}

# 黄金三秒：前 3 秒的钩子至少要带一个「能立刻抓住人」的元素，否则标弱钩子。
_STRONG_FOR_HOOK: frozenset[str] = frozenset(
    {"数字锚点", "价格利益", "对比反差", "悬念设问", "极端断言"}
)

# 参与打标的文本字段：覆盖 copywriting / quote / hook 三张表的主要正文列。
_TEXT_FIELDS: tuple[str, ...] = (
    "name",
    "sentence_pattern",
    "example_text",
    "text",
    "structure",
    "rewrite_template",
    "mechanism",
    "expected_effect",
    "usage_steps",
)


def _get(row: Mapping[str, Any] | Any, key: str) -> Any:
    if isinstance(row, Mapping):
        return row.get(key)
    return getattr(row, key, None)


def text_of(row: Mapping[str, Any] | Any) -> str:
    """把一行元素的正文拼起来打标。"""
    parts = []
    for field in _TEXT_FIELDS:
        val = _get(row, field)
        if isinstance(val, str) and val.strip():
            parts.append(val)
    return "\n".join(parts)


def strip_noise(text: str) -> str:
    """去掉时间码这类会污染数字判定的噪声。"""
    out = text
    for pat in _NOISE:
        out = pat.sub(" ", out)
    return out


def tag_text(text: str) -> dict[str, list[str]]:
    """文本 → {元素: 命中词}。命中词去重保序，同一个词只记一次。"""
    hits: dict[str, list[str]] = {}
    if not text:
        return hits
    text = strip_noise(text)
    for element, patterns in _PATTERNS.items():
        found: list[str] = []
        for pat in patterns:
            for m in pat.finditer(text):
                token = m.group(0).strip()
                if token and token not in found:
                    found.append(token)
        if found:
            hits[element] = found[:6]
    return hits


def tag_row(row: Mapping[str, Any] | Any) -> dict[str, Any]:
    """一行元素 → 标签结果。``elements`` 按 ELEMENTS 固定顺序输出，方便对表。"""
    hits = tag_text(text_of(row))
    ordered = [e for e in ELEMENTS if e in hits]
    return {
        "elements": ordered,
        "hits": {e: hits[e] for e in ordered},
        "count": len(ordered),
    }


def summarize(rows: Iterable[Mapping[str, Any] | Any]) -> dict[str, Any]:
    """覆盖体检：每个元素的覆盖率、缺位、以及一条爆款元素都没有的「裸素材」数量。"""
    total = 0
    counts = dict.fromkeys(ELEMENTS, 0)
    bare = 0
    tag_sum = 0
    for row in rows:
        res = tag_row(row)
        total += 1
        tag_sum += res["count"]
        if res["count"] == 0:
            bare += 1
        for e in res["elements"]:
            counts[e] += 1

    coverage = [
        {
            "element": e,
            "count": counts[e],
            "pct": round(counts[e] / total * 100, 1) if total else 0.0,
        }
        for e in ELEMENTS
    ]
    gaps = [c["element"] for c in coverage if total and c["count"] / total < 0.05]
    return {
        "total": total,
        "coverage": coverage,
        "gaps": gaps,
        "bare": bare,
        "avg_tags": round(tag_sum / total, 2) if total else 0.0,
    }


def hook_check(rows: Iterable[Mapping[str, Any] | Any]) -> dict[str, Any]:
    """黄金三秒体检：只看 position 标注为前 3 秒的钩子，缺强元素即弱钩子。"""
    checked = 0
    weak: list[dict[str, Any]] = []
    for row in rows:
        pos = str(_get(row, "position") or "")
        if "前3" not in pos and "3秒" not in pos and "前三" not in pos:
            continue
        checked += 1
        res = tag_row(row)
        if not (set(res["elements"]) & _STRONG_FOR_HOOK):
            weak.append(
                {
                    "id": str(_get(row, "id") or ""),
                    "name": _get(row, "name") or "",
                    "position": pos,
                    "elements": res["elements"],
                }
            )
    return {
        "checked": checked,
        "weak": len(weak),
        "items": weak[:20],
    }
