"""结构角色推导：把段落切分结果标注成可读的叙事角色。

输入是 script_segment 的段落列表（seq / seg_type / 时间 / hook / payoff / 情绪峰值），
输出每段的叙事角色（钩子/铺垫/推进/转折/高潮/落点）与阶段色带（开场/展开/转折/高潮/收束）。

设计口径：
- 角色是"这段在全片叙事里干什么活"，不是段落类型本身。段落类型有 7 个受控值
  （钩子/铺垫/冲突/转折/高潮/干货/CTA），角色把冲突/干货/CTA 等归并到 6 个叙事角色上，
  方便前端做一条连续色带。
- 首段固定钩子，末段固定落点（段数 ≥3 时），其余按类型与情绪峰值推导。
- 全片最多一个高潮、最多一个落点：高潮取中段情绪峰值最高者，避免"每段都是高潮"。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

ROLES: tuple[str, ...] = ("钩子", "铺垫", "推进", "转折", "高潮", "落点")

PHASE_OF_ROLE: dict[str, str] = {
    "钩子": "开场",
    "铺垫": "展开",
    "推进": "展开",
    "转折": "转折",
    "高潮": "高潮",
    "落点": "收束",
}

PHASES: tuple[str, ...] = ("开场", "展开", "转折", "高潮", "收束")

# 段落类型 → 默认角色（首末段会被覆盖）
_TYPE_ROLE: dict[str, str] = {
    "钩子": "钩子",
    "铺垫": "铺垫",
    "冲突": "转折",
    "转折": "转折",
    "高潮": "高潮",
    "干货": "推进",
    "CTA": "落点",
}

# 高潮判定门槛：情绪峰值必须同时高于均值与绝对下限
_PEAK_ABS_MIN = 7.0
_PEAK_MARGIN = 0.5


@dataclass
class SegmentRole:
    """单段的结构标注结果。"""

    seq: int
    role: str
    phase: str
    start_ms: int
    end_ms: int
    ratio: float  # 占全片时长比例，0~1
    emotion: float | None
    label: str  # 给人看的一句话：角色 · 段标题/类型
    hint: str  # 判定依据，用于前端 tooltip
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "role": self.role,
            "phase": self.phase,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "ratio": round(self.ratio, 4),
            "emotion": self.emotion,
            "label": self.label,
            "hint": self.hint,
        }


def _num(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _field(seg: Any, name: str, default: Any = None) -> Any:
    """同时兼容 ORM 对象、dataclass 与 dict。"""

    if isinstance(seg, Mapping):
        return seg.get(name, default)
    return getattr(seg, name, default)


def _as_list(segments: Iterable[Any]) -> list[Any]:
    items = list(segments or [])
    return sorted(items, key=lambda s: (int(_num(_field(s, "seq"))), _num(_field(s, "start_ms"))))


def build_roles(segments: Sequence[Any] | Iterable[Any] | None) -> list[SegmentRole]:
    """把段落列表标注成结构角色；输入为空时返回空列表。"""

    items = _as_list(segments or [])
    if not items:
        return []

    total_span = max(
        _num(_field(items[-1], "end_ms")) - _num(_field(items[0], "start_ms")), 0.0
    )
    if total_span <= 0:
        total_span = sum(
            max(_num(_field(s, "end_ms")) - _num(_field(s, "start_ms")), 0.0) for s in items
        )
    if total_span <= 0:
        total_span = float(len(items))

    emotions = [_num(_field(s, "emotion_peak"), _num(_field(s, "emotion_level"), 0.0)) for s in items]
    valid_emotions = [e for e in emotions if e > 0]
    mean_emotion = sum(valid_emotions) / len(valid_emotions) if valid_emotions else 0.0

    roles: list[str] = []
    hints: list[str] = []

    for idx, seg in enumerate(items):
        seg_type = str(_field(seg, "seg_type") or _field(seg, "type") or "").strip()
        role = _TYPE_ROLE.get(seg_type, "推进")
        hint = f"段落类型「{seg_type or '未标注'}」" if seg_type else "段落类型未标注，按推进处理"

        if idx == 0 and len(items) >= 2:
            role, hint = "钩子", "首段承担开场抓人"
        elif idx == len(items) - 1 and len(items) >= 3:
            role, hint = "落点", "末段承担收束与留记忆点"

        roles.append(role)
        hints.append(hint)

    # 高潮收敛：中段里情绪最高、且过门槛的段落置为高潮，其余降级。
    # 显式「转折」不参与争夺——转折是叙事骨架，不能被情绪峰值覆盖掉；
    # 若中段没有可争夺的段，则高潮留空，由 summarize 作为结构缺项报出。
    middle_idx = [
        i
        for i in range(len(items))
        if 0 < i < len(items) - 1 and roles[i] in ("高潮", "推进", "铺垫")
    ]
    if middle_idx and len(items) >= 4:
        best_i = max(middle_idx, key=lambda i: emotions[i])
        best = emotions[best_i]
        if best >= _PEAK_ABS_MIN and best >= mean_emotion + _PEAK_MARGIN:
            for i in middle_idx:
                if roles[i] == "高潮" and i != best_i:
                    roles[i] = "推进"
                    hints[i] = "情绪未达全片峰值，按推进处理"
            roles[best_i] = "高潮"
            hints[best_i] = f"中段情绪峰值 {best:.1f}，为全片最高情绪点"

    # 落点收敛：只保留最后一个落点（CTA 在中间时记推进）
    last_landing = max((i for i, r in enumerate(roles) if r == "落点"), default=-1)
    for i, r in enumerate(roles):
        if r == "落点" and i != last_landing:
            roles[i] = "推进"
            hints[i] = "非末段 CTA，按推进处理"

    out: list[SegmentRole] = []
    for idx, seg in enumerate(items):
        start_ms = int(_num(_field(seg, "start_ms")))
        end_ms = int(_num(_field(seg, "end_ms")))
        span = max(end_ms - start_ms, 0)
        title = str(_field(seg, "title") or "").strip()
        seg_type = str(_field(seg, "seg_type") or _field(seg, "type") or "").strip()
        tail = title or seg_type or f"段{idx + 1}"
        out.append(
            SegmentRole(
                seq=int(_num(_field(seg, "seq"), idx + 1)),
                role=roles[idx],
                phase=PHASE_OF_ROLE[roles[idx]],
                start_ms=start_ms,
                end_ms=end_ms,
                ratio=(span / total_span) if total_span else 0.0,
                emotion=emotions[idx] if emotions[idx] > 0 else None,
                label=f"{roles[idx]} · {tail}",
                hint=hints[idx],
            )
        )
    return out


def ribbon(segments: Sequence[Any] | Iterable[Any] | None) -> list[dict[str, Any]]:
    """给前端的色带数据：每段一条，含角色、阶段、时长占比。"""

    return [r.as_dict() for r in build_roles(segments)]


def summarize(roles: Sequence[SegmentRole]) -> dict[str, Any]:
    """结构体检摘要：角色序列 + 缺项。"""

    seq = [r.role for r in roles]
    missing: list[str] = []
    if roles:
        if "钩子" not in seq:
            missing.append("钩子")
        if "高潮" not in seq and len(roles) >= 4:
            missing.append("高潮")
        if "落点" not in seq:
            missing.append("落点")
        if len(roles) >= 5 and "转折" not in seq:
            missing.append("转折")
    return {"role_sequence": seq, "missing": missing, "count": len(roles)}
