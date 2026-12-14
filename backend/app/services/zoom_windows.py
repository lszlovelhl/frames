"""回看窗口定位：skim → zoom 里的 zoom 一步。

对标 Gemini 4 的 agentic video：不整片高帧率扫，只在值得看的几秒里提高采样。
区别在成本模型——**这里不调用任何模型**，只用库里已经有的信号（段落、转折点、
情绪曲线、已有镜头）按规则挑窗口，先把"选得准不准"验证出来，再决定窗口内要不要
接视觉复看。

设计原则：
- 纯函数：输入是普通 dict 列表，不连库，方便测试与离线回溯；
- 可解释：每个窗口都带 ``reasons``（为什么选它）和 ``evidence``（命中了哪一条）；
- 有预算：窗口数与总帧数都有上限，宁缺不滥，超预算按优先级截断；
- 不猜：缺信号时直接不产窗口，不做"猜一个大概位置"的兜底。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

# 默认预算：一条视频最多回看 5 个窗口、60 帧
MAX_WINDOWS = 5
MAX_FRAMES = 60

HOOK_MS = 3000  # 黄金三秒
TURN_PAD_MS = 2000  # 转折点前后各看 2 秒
PEAK_PAD_MS = 3000  # 情绪峰前后各看 3 秒
DENSE_CUT_MS = 1500  # 镜头间隔小于这个值视为快切
DENSE_MIN_CUTS = 3  # 连续快切至少这么多刀才算视觉爆点

# 单个窗口最长 12 秒：再长就不是"回看"而是"重扫"，帧率会掉到无意义的水平
MAX_WINDOW_MS = 12000
VERIFY_SLICE_MS = 10000  # 缺项复核只抽 10 秒
FRAME_MIN = 3
FRAME_MAX = 12

# 优先级（越大越优先），预算不够时先砍小的
P_HOOK = 100
P_TURN = 95
P_PEAK = 88
P_DENSE = 80
P_VERIFY = 70

RULE_LABEL = {
    "hook": "开场钩子",
    "turn": "转折点",
    "peak": "情绪峰",
    "dense_cut": "连切镜头",
    "missing_verify": "缺项复核",
}


@dataclass
class ZoomWindow:
    start_ms: int
    end_ms: int
    rule: str
    priority: int
    frames: int = 0
    strength: float = 0.0
    rules: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    evidence: list[dict[str, Any]] = field(default_factory=list)

    @property
    def duration_ms(self) -> int:
        return max(self.end_ms - self.start_ms, 0)

    def as_dict(self) -> dict[str, Any]:
        labels = [RULE_LABEL.get(r, r) for r in (self.rules or [self.rule])]
        return {
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "duration_ms": self.duration_ms,
            "rule": self.rule,
            "rules": list(self.rules or [self.rule]),
            "label": "+".join(dict.fromkeys(labels)),
            "priority": self.priority,
            "frames": self.frames,
            "fps": round(self.frames / (self.duration_ms / 1000), 2)
            if self.duration_ms
            else 0.0,
            "reasons": self.reasons,
            "evidence": self.evidence,
        }


def _frames_for(duration_ms: int, fps: float) -> int:
    """按窗口时长给帧数，但夹在 3~12 之间——太少看不清，太多等于整片扫。"""
    want = round(duration_ms / 1000 * fps)
    return max(FRAME_MIN, min(FRAME_MAX, want))


def _trim(win: ZoomWindow, anchor_ms: int | None = None, width: int = MAX_WINDOW_MS) -> None:
    """窗口超过上限就围绕锚点切一段，保证它是"看几秒"而不是"看半部片"。

    真实库里有段落本身长达 2565 秒（一段"干货"吃满 42 分钟），直接拿整段当窗口
    会得到 0.0fps 的假窗口——覆盖率高但什么也看不清。
    """
    if win.duration_ms <= width:
        return
    anchor = anchor_ms
    if anchor is None or not (win.start_ms < anchor < win.end_ms):
        anchor = (win.start_ms + win.end_ms) // 2
    start = max(win.start_ms, anchor - width // 2)
    win.start_ms = start
    win.end_ms = start + width
    win.reasons.append(f"原段 {win.duration_ms / 1000:.0f}s 过长，只取锚点前后 {width / 1000:.0f}s 抽样")


def _num(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _get(row: Mapping[str, Any] | Any, name: str, default: Any = None) -> Any:
    if isinstance(row, Mapping):
        return row.get(name, default)
    return getattr(row, name, default)


def _rows(rows: Iterable[Mapping[str, Any] | Any] | None) -> list[Any]:
    return list(rows or [])


# ------------------------------------------------------------------ 单条规则


def _hook_window(segments: Sequence[Any], duration_ms: int) -> ZoomWindow | None:
    """前 3 秒永远值得看：钩子成不成立只能在这里判定。"""
    if not segments and duration_ms <= 0:
        return None
    end = min(HOOK_MS, duration_ms or HOOK_MS)
    if end <= 0:
        return None
    marks: list[dict[str, Any]] = []
    for seg in segments:
        start = int(_num(_get(seg, "start_ms")))
        if start >= end:
            continue
        if int(_num(_get(seg, "hook_point"))) > 0:
            marks.append({"seg": int(_num(_get(seg, "seq"))), "signal": "hook_point"})
    return ZoomWindow(
        start_ms=0,
        end_ms=end,
        rule="hook",
        priority=P_HOOK,
        strength=10.0,
        rules=["hook"],
        reasons=["开场 3 秒决定留存，钩子只能在这里判"],
        evidence=marks or [{"signal": "opening"}],
    )


def _turn_windows(
    segments: Sequence[Any], turns: Sequence[Any]
) -> list[ZoomWindow]:
    """转折点前后各 2 秒；如果段落本身就被判成转折，扩到整段。"""
    out: list[ZoomWindow] = []
    turn_segments = [
        s for s in segments if (_get(s, "seg_type") or "") in ("转折", "冲突")
    ]
    covered: list[tuple[int, int]] = []
    for seg in turn_segments:
        start = int(_num(_get(seg, "start_ms")))
        end = int(_num(_get(seg, "end_ms")))
        if end <= start:
            continue
        covered.append((start, end))
        inside = [
            int(_num(_get(t, "t_ms")))
            for t in turns
            if start <= int(_num(_get(t, "t_ms"))) <= end
        ]
        win = ZoomWindow(
            start_ms=start,
            end_ms=end,
            rule="turn",
            priority=P_TURN,
            strength=9.0,
            rules=["turn"],
            reasons=["段落被判为转折，回看反转是否真的落地"],
            evidence=[{"seg": int(_num(_get(seg, "seq"))), "signal": "seg_type"}],
        )
        _trim(win, max(inside) if inside else None)
        out.append(win)

    for turn in turns:
        t = int(_num(_get(turn, "t_ms")))
        if t <= 0:
            continue
        start, end = max(t - TURN_PAD_MS, 0), t + TURN_PAD_MS
        if any(s <= t <= e for s, e in covered):
            continue  # 已经被整段覆盖
        out.append(
            ZoomWindow(
                start_ms=start,
                end_ms=end,
                rule="turn",
                priority=P_TURN,
                strength=_num(_get(turn, "intensity"), 5.0),
                rules=["turn"],
                reasons=["转折点前后 2 秒，切点与台词是否对得上要画面佐证"],
                evidence=[
                    {
                        "turn_type": _get(turn, "turn_type"),
                        "t_ms": t,
                        "intensity": _num(_get(turn, "intensity"), 0.0),
                    }
                ],
            )
        )
    return out


def _peak_window(
    segments: Sequence[Any], curve: Mapping[str, Any] | None, duration_ms: int
) -> ZoomWindow | None:
    """情绪峰：优先用曲线给的比例位置，没有曲线就退到段落 emotion_peak。"""
    center: float | None = None
    evidence: dict[str, Any] = {}

    if curve:
        ratio = _get(curve, "peak_position_ratio")
        total = _num(_get(curve, "duration_ms")) or duration_ms
        if ratio is not None and total > 0:
            center = _num(ratio) * total
            evidence = {
                "signal": "emotion_curve",
                "peak_position_ratio": round(_num(ratio), 3),
                "shape": _get(curve, "shape"),
            }

    if center is None and segments:
        best = max(segments, key=lambda s: _num(_get(s, "emotion_peak"), 0.0))
        if _num(_get(best, "emotion_peak"), 0.0) > 0:
            center = (
                int(_num(_get(best, "start_ms"))) + int(_num(_get(best, "end_ms")))
            ) / 2
            evidence = {
                "signal": "segment_emotion",
                "seg": int(_num(_get(best, "seq"))),
                "emotion_peak": _num(_get(best, "emotion_peak")),
            }

    if center is None:
        return None
    start = max(int(center - PEAK_PAD_MS), 0)
    end = int(center + PEAK_PAD_MS)
    if duration_ms > 0:
        end = min(end, duration_ms)
    if end <= start:
        return None
    return ZoomWindow(
        start_ms=start,
        end_ms=end,
        rule="peak",
        priority=P_PEAK,
        strength=10.0,
        rules=["peak"],
        reasons=["情绪峰前后 3 秒，看画面有没有跟上情绪（空镜/切走都会掉分）"],
        evidence=[evidence],
    )


def _densest_cluster(cuts: Sequence[int], width: int) -> list[int]:
    """在一串切点里找 width 毫秒内最密集的一段。

    整片散落的快切点如果直接取 min~max，会得到几分钟长的"窗口"——那不是回看，是重扫。
    """
    best: list[int] = [cuts[0], cuts[-1]]
    best_n = -1
    for i, head in enumerate(cuts):
        tail = [c for c in cuts[i:] if c - head <= width]
        if len(tail) > best_n:
            best, best_n = tail, len(tail)
    return best


def _dense_cut_window(shots: Sequence[Any]) -> ZoomWindow | None:
    """连续快切：镜头间隔 < 1.5s 出现 3 刀以上，视为视觉爆点段。"""
    if len(shots) < DENSE_MIN_CUTS + 1:
        return None
    ordered = sorted(shots, key=lambda s: _num(_get(s, "start_ms")))
    cuts: list[int] = []
    for prev, cur in zip(ordered, ordered[1:]):
        gap = int(_num(_get(cur, "start_ms"))) - int(_num(_get(prev, "start_ms")))
        if 0 < gap <= DENSE_CUT_MS:
            cuts.append(int(_num(_get(cur, "start_ms"))))
    if len(cuts) < DENSE_MIN_CUTS:
        return None
    cluster = _densest_cluster(cuts, MAX_WINDOW_MS)
    if len(cluster) < DENSE_MIN_CUTS:
        # 全片切点再多，最密的 12 秒里凑不满 3 刀，就谈不上"视觉爆点"
        return None
    start = max(cluster[0] - 500, 0)
    end = max(cluster[-1] + 1000, start + 1000)
    return ZoomWindow(
        start_ms=start,
        end_ms=end,
        rule="dense_cut",
        priority=P_DENSE,
        strength=float(len(cuts)),
        rules=["dense_cut"],
        reasons=[
            f"这 {round((end - start) / 1000, 1)} 秒里塞了 {len(cluster)} 刀"
            f"（全片共 {len(cuts)} 刀），视觉节奏是它抓人的地方"
        ],
        evidence=[
            {
                "signal": "shot_gap",
                "cuts": len(cuts),
                "cluster": len(cluster),
                "cluster_ms": [cluster[0], cluster[-1]],
            }
        ],
    )


def _densest_slice(
    sentences: Sequence[Any] | None, start_ms: int, end_ms: int, width: int
) -> int:
    """段内挑"话最密"的 width 毫秒作为回看锚点，没有句子就取中点。

    长段落的问题不是"哪里都没有结构"，而是"不知道在哪"。话最密的地方通常就是
    信息密度最高的地方，比盲取中点更可能撞上真正的高潮或转折。
    """
    if end_ms - start_ms <= width:
        return (start_ms + end_ms) // 2
    rows = [
        s
        for s in (sentences or [])
        if start_ms <= int(_num(_get(s, "start_ms"))) < end_ms
    ]
    if not rows:
        return (start_ms + end_ms) // 2
    best_anchor, best_score = (start_ms + end_ms) // 2, 0
    for row in rows:
        anchor = int(_num(_get(row, "start_ms")))
        lo, hi = anchor - width // 2, anchor + width // 2
        score = sum(
            len(str(_get(r, "text") or ""))
            for r in rows
            if lo <= int(_num(_get(r, "start_ms"))) < hi
        )
        if score > best_score:
            best_anchor, best_score = anchor, score
    return best_anchor


def _missing_verify_window(
    segments: Sequence[Any],
    roles_missing: Sequence[str],
    sentences: Sequence[Any] | None = None,
) -> ZoomWindow | None:
    """结构体检说缺高潮/转折时，回看最长的那一段推进——缺项多半是漏标，不是真没有。"""
    wanted = [m for m in ("高潮", "转折") if m in (roles_missing or [])]
    if not wanted:
        return None
    candidates = [
        s for s in segments if (_get(s, "seg_type") or "") in ("干货", "铺垫", "")
    ]
    if not candidates:
        return None
    longest = max(
        candidates,
        key=lambda s: _num(_get(s, "end_ms")) - _num(_get(s, "start_ms")),
    )
    start = int(_num(_get(longest, "start_ms")))
    end = int(_num(_get(longest, "end_ms")))
    if end <= start:
        return None
    anchor = _densest_slice(sentences, start, end, VERIFY_SLICE_MS)
    win = ZoomWindow(
        start_ms=start,
        end_ms=end,
        rule="missing_verify",
        priority=P_VERIFY,
        strength=5.0,
        rules=["missing_verify"],
        reasons=[f"结构缺 {'/'.join(wanted)}，回看信息最密的一段确认是漏标还是真没有"],
        evidence=[
            {
                "seg": int(_num(_get(longest, "seq"))),
                "signal": "longest_plain",
                "seg_ms": end - start,
                "anchor_ms": anchor,
            }
        ],
    )
    _trim(win, anchor, VERIFY_SLICE_MS)
    return win


# ------------------------------------------------------------------ 合并与预算


def _merge(windows: Sequence[ZoomWindow]) -> list[ZoomWindow]:
    """重叠超过较短窗口 60% 的合并成一个，保留最高优先级并记下所有命中的规则。

    合并后 ``label`` 会变成"转折点+情绪峰"这种复合标签——只留高优先级那个会让
    用户看到"转折点"却读到情绪峰的理由，是误导。
    """
    ordered = sorted(windows, key=lambda w: (w.start_ms, -w.priority))
    merged: list[ZoomWindow] = []
    for win in ordered:
        if not merged:
            merged.append(win)
            continue
        last = merged[-1]
        overlap = min(last.end_ms, win.end_ms) - max(last.start_ms, win.start_ms)
        span = min(last.duration_ms, win.duration_ms) or 1
        if overlap > 0 and overlap / span > 0.6:
            last.start_ms = min(last.start_ms, win.start_ms)
            last.end_ms = max(last.end_ms, win.end_ms)
            if win.priority > last.priority:
                last.rule, last.priority = win.rule, win.priority
            for r in win.rules or [win.rule]:
                if r not in last.rules:
                    last.rules.append(r)
            for r in win.reasons:
                if r not in last.reasons:
                    last.reasons.append(r)
            last.evidence.extend(win.evidence)
        else:
            merged.append(win)
    return merged


FPS_BY_RULE = {
    "hook": 2.0,  # 钩子看得更密：3 秒 6 帧，能看出有没有换镜
    "turn": 1.0,
    "peak": 1.0,
    "dense_cut": 1.0,
    "missing_verify": 1.0,
}


def _assign_frames(window: ZoomWindow) -> None:
    fps = max(FPS_BY_RULE.get(r, 1.0) for r in (window.rules or [window.rule]))
    window.frames = _frames_for(window.duration_ms, fps)


QUOTA_PER_RULE = 3


def _apply_budget(
    windows: Sequence[ZoomWindow],
    max_windows: int,
    max_frames: int,
    quota: int = QUOTA_PER_RULE,
) -> list[ZoomWindow]:
    """按优先级挑窗口，但同一规则最多占 quota 个。

    没有配额时，一条 42 分钟、转折点一堆的片子会把 5 个名额全给"转折点"，
    情绪峰永远进不来——那不是预算问题，是规则被同类挤死。
    """
    picked: list[ZoomWindow] = []
    used = 0
    per_rule: Counter[str] = Counter()
    for win in sorted(windows, key=lambda w: (-w.priority, -w.strength, w.start_ms)):
        if len(picked) >= max_windows:
            break
        if per_rule[win.rule] >= quota:
            continue
        if picked and used + win.frames > max_frames:
            continue
        picked.append(win)
        per_rule[win.rule] += 1
        used += win.frames
    return sorted(picked, key=lambda w: w.start_ms)


# ------------------------------------------------------------------ 对外入口


def locate(
    *,
    segments: Iterable[Any] | None = None,
    turns: Iterable[Any] | None = None,
    curve: Mapping[str, Any] | None = None,
    shots: Iterable[Any] | None = None,
    sentences: Iterable[Any] | None = None,
    duration_ms: int = 0,
    roles_missing: Sequence[str] | None = None,
    max_windows: int = MAX_WINDOWS,
    max_frames: int = MAX_FRAMES,
) -> dict[str, Any]:
    """挑出值得回看的窗口。纯规则，零模型调用。

    返回 ``windows``（按时间排序）+ 预算口径（``zoom_frames`` / ``baseline_frames``
    / ``saving_pct``），方便直接对比"整片 1fps"和"只看这几个窗口"的成本差。
    """
    segs = _rows(segments)
    total = int(duration_ms or 0)
    if not total and segs:
        total = max(int(_num(_get(s, "end_ms"))) for s in segs)

    raw: list[ZoomWindow] = []
    hook = _hook_window(segs, total)
    if hook:
        raw.append(hook)
    raw.extend(_turn_windows(segs, _rows(turns)))
    peak = _peak_window(segs, curve, total)
    if peak:
        raw.append(peak)
    dense = _dense_cut_window(_rows(shots))
    if dense:
        raw.append(dense)
    verify = _missing_verify_window(segs, roles_missing or [], _rows(sentences))
    if verify:
        raw.append(verify)

    if total:
        for win in raw:
            win.end_ms = min(win.end_ms, total)

    merged = _merge(raw)
    for win in merged:
        _assign_frames(win)
    windows = _apply_budget(merged, max_windows, max_frames)
    zoom_frames = sum(w.frames for w in windows)
    # 对照口径：整片按 1fps 静态抽帧（Gemini 默认行为）
    baseline = max(int(round(total / 1000)), 1) if total else 0
    saving = round((1 - zoom_frames / baseline) * 100, 1) if baseline else 0.0
    covered = sum(w.duration_ms for w in windows)

    return {
        "windows": [w.as_dict() for w in windows],
        "window_count": len(windows),
        "zoom_frames": zoom_frames,
        "baseline_frames": baseline,
        "saving_pct": saving,
        "coverage_ms": covered,
        "coverage_pct": round(covered / total * 100, 1) if total else 0.0,
        "min_fps": round(
            min(
                (w.frames / (w.duration_ms / 1000) for w in windows if w.duration_ms),
                default=0.0,
            ),
            2,
        ),
        "signals": {
            "segments": len(segs),
            "turns": len(_rows(turns)),
            "curve": bool(curve),
            "shots": len(_rows(shots)),
            "sentences": len(_rows(sentences)),
            "missing": list(roles_missing or []),
        },
    }