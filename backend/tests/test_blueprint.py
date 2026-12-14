"""拆解蓝图（blueprint）纯函数测试。

只测"折叠口径"本身，不碰数据库：蓝图的价值全在这几条判定上——
段数上限、钩子不被吞、时间轴不重叠、采样帧不冒充切点、缺数据要明说。
"""
from __future__ import annotations

from types import SimpleNamespace

from app.services import blueprint as bp


def seg(seq, seg_type, start, end, *, hook=False, payoff=False, peak=False, title=""):
    return SimpleNamespace(
        id=f"s{seq}",
        seq=seq,
        seg_type=seg_type,
        start_ms=start,
        end_ms=end,
        hook_point="钩子" if hook else None,
        payoff_point="收尾" if payoff else None,
        emotion_peak=9.0 if peak else None,
        title=title or f"段{seq}",
        purpose=f"{seg_type}的目的",
    )


def sent(seq, start, quote="台词", *, is_hook=False, is_turn=False, is_peak=False, seg_id="s1"):
    return SimpleNamespace(
        id=f"t{seq}",
        seq=seq,
        segment_id=seg_id,
        quote=quote,
        start_ms=start,
        end_ms=start + 1000,
        sentence_function="钩子" if is_hook else "铺垫",
        function_reason="理由",
        is_hook=is_hook,
        is_turn=is_turn,
        is_peak=is_peak,
        emotion_intensity=5.0,
    )


def shot(seq, start, end, desc="画面"):
    return SimpleNamespace(seq=seq, start_ms=start, end_ms=end, desc=desc, text_overlay=None)


def seg_map(segments, sentences):
    out: dict[str, list] = {}
    for s in sentences:
        out.setdefault(str(s.segment_id), []).append(s)
    return out


# ---------- 折叠 ----------

def test_merge_keeps_hook_and_respects_cap():
    segments = [seg(i, "钩子" if i == 1 else "干货", i * 1000, (i + 1) * 1000) for i in range(1, 11)]
    groups = bp.merge_segments(segments, {}, cap=4)
    assert len(groups) <= 4
    # 钩子所在块必须单独存在
    assert any(any(s.seg_type == "钩子" for s in g) for g in groups)
    hook_group = next(g for g in groups if any(s.seg_type == "钩子" for s in g))
    assert len(hook_group) == 1


def test_merge_empty():
    assert bp.merge_segments([], {}, cap=6) == []


def test_build_skeleton_blocks_contiguous_and_full():
    segments = [
        seg(1, "钩子", 0, 5000, hook=True),
        seg(2, "铺垫", 5000, 20000),
        seg(3, "干货", 20000, 60000),
        seg(4, "CTA", 60000, 70000, payoff=True),
    ]
    sentences = [
        sent(1, 500, "钩子原话", is_hook=True, seg_id="s1"),
        sent(2, 6000, "铺垫原话", seg_id="s2"),
        sent(3, 30000, "干货原话", seg_id="s3"),
    ]
    blocks = bp.build_skeleton(
        segments, seg_map(segments, sentences), duration_ms=70000
    )
    assert len(blocks) == 4
    assert blocks[0]["start_ms"] == 0
    assert blocks[-1]["end_ms"] == 70000
    # 首尾相接，不留缝
    for prev, nxt in zip(blocks, blocks[1:]):
        assert prev["end_ms"] == nxt["start_ms"]
    assert abs(sum(b["duration_pct"] for b in blocks) - 100.0) < 0.5


def test_overlapping_segments_are_normalized():
    """存量数据里 L3 的时间段会重叠（80% + 63%），规整后必须单调不重叠。"""
    segments = [
        seg(1, "钩子", 0, 12000),
        seg(2, "干货", 12000, 40000),
        seg(3, "高潮", 40000, 160000),
        seg(4, "CTA", 150000, 166000),
    ]
    blocks = bp.build_skeleton(segments, {}, duration_ms=166000)
    for prev, nxt in zip(blocks, blocks[1:]):
        assert prev["end_ms"] <= nxt["start_ms"]
    assert blocks[-1]["end_ms"] == 166000


def test_unformed_structure_falls_back_to_timeline_split():
    """39 段全同一角色 = 结构没切出来，退化成按时间均分，并标注未成型。"""
    segments = [seg(i, "干货", (i - 1) * 2000, i * 2000) for i in range(1, 40)]
    blocks = bp.build_skeleton(segments, {}, duration_ms=78000)
    assert len(blocks) == bp.SEG_CAP
    assert all(b["role"] == "未成型" for b in blocks)


# ---------- 钩子 / 节奏 ----------

def test_hook_takes_first_five_seconds():
    sentences = [sent(1, 300, "前五秒钩子", is_hook=True), sent(2, 30000, "后面的话")]
    shots = [shot(1, 0, 1000, "吧台画面")]
    hook = bp.build_hook(sentences, shots)
    assert "前五秒钩子" in hook["quote"]
    assert "后面的话" not in hook["quote"]
    assert hook["visual"] == "吧台画面"
    assert hook["hook_type"] == "钩子"


def test_pacing_flags_sampled_frames_as_unreliable():
    """抽帧平均间隔 54 秒不是切点检测，不能给"慢镜头"结论。"""
    shots = [shot(1, 0, 54000), shot(2, 54000, 110000)]
    pacing = bp.build_pacing(shots, duration_ms=166000)
    assert pacing["reliable"] is False
    assert "未检测切点" in pacing["pace_label"]
    assert pacing["note"]


def test_pacing_reliable_when_cuts_dense():
    shots = [shot(i, i * 1500, (i + 1) * 1500) for i in range(20)]
    pacing = bp.build_pacing(shots, duration_ms=30000)
    assert pacing["reliable"] is True
    assert pacing["avg_shot_ms"] == 1500
    assert "偏快" in pacing["pace_label"]


def test_pacing_empty():
    pacing = bp.build_pacing([], duration_ms=10000)
    assert pacing["has_data"] is False
    assert pacing["cut_count"] == 0


# ---------- 数据参照系 / 缺口 ----------

def test_data_marks_douyin_missing_views():
    video = SimpleNamespace(
        platform="douyin", stats_snapshot={"like_count": 100, "view_count": 0}
    )
    data = bp.build_data(video)
    assert data["has_data"] is True
    assert all(i["key"] != "view_count" for i in data["items"])  # 0 不掺进去
    assert "抖音" in data["note"]


def test_data_without_snapshot():
    data = bp.build_data(SimpleNamespace(platform="bilibili", stats_snapshot={}))
    assert data["has_data"] is False


def test_gaps_call_out_every_missing_piece():
    gaps = bp.build_gaps(
        segments=[],
        sentences=[],
        shots=[],
        data_block={"has_data": False},
        reusable={"hooks": [], "copies": [], "quotes": []},
    )
    assert len(gaps) == 5


def test_fmt_helpers():
    assert bp.fmt_ms(0) == "0:00"
    assert bp.fmt_ms(83000) == "1:23"
    assert bp.fmt_duration(83000) == "1 分 23 秒"
    assert bp.fmt_duration(45000) == "45 秒"