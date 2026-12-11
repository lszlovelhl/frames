"""同行结构对标的判定口径（纯函数，不连库）。"""

from __future__ import annotations

from app.services import peer_compare


def _seg(seq, start, end, role=None, phase=None, seg_type="推进"):
    return {
        "seq": seq,
        "type": seg_type,
        "start_ms": start,
        "end_ms": end,
        "role": role,
        "phase": phase,
    }


def _result(segments, elements=None):
    return {
        "layers": [
            {"layer": 3, "segments": segments, "content": {"structure": {}}},
            {"layer": 5, "elements": elements or []},
        ]
    }


def _talk(name, **kw):
    return {"category": "话术", "name": name, **kw}


MINE = _result(
    [
        _seg(1, 0, 3000, "钩子", "开场", "钩子"),
        _seg(2, 3000, 12000, "推进", "展开", "干货"),
        _seg(3, 12000, 20000, "推进", "展开", "干货"),
        _seg(4, 20000, 24000, "高潮", "高潮", "高潮"),
        _seg(5, 24000, 28000, "落点", "收束", "CTA"),
    ],
    elements=[_talk("开场直接抛问题"), _talk("结尾给行动指令")],
)

PEER = _result(
    [
        _seg(1, 0, 6000, "钩子", "开场", "钩子"),
        _seg(2, 6000, 14000, "铺垫", "展开", "铺垫"),
        _seg(3, 14000, 22000, "转折", "转折", "转折"),
        _seg(4, 22000, 30000, "高潮", "高潮", "高潮"),
        _seg(5, 30000, 34000, "落点", "收束", "CTA"),
    ],
    elements=[
        _talk("3 个方法，第 2 个最狠"),
        _talk("99% 的人都做反了"),
        _talk("原来不是努力问题，而是顺序问题"),
    ],
)


def test_profile_basic_metrics():
    p = peer_compare.profile(MINE)
    assert p["segment_count"] == 5
    assert p["duration_s"] == 28.0
    assert p["avg_segment_s"] == 5.6
    assert abs(sum(p["phase_pct"].values()) - 100) < 0.5
    assert p["density_per_min"] == round(5 / max(28 / 60, 0.1), 2)
    assert p["coverage_pct"] == 100.0
    assert p["role_sequence"] == ["钩子", "推进", "推进", "高潮", "落点"]
    assert p["peak_at_pct"] == round((22000 / 28000) * 100, 1)
    assert p["has_turn"] is False


def test_profile_missing_turn_when_flat():
    p = peer_compare.profile(MINE)
    assert "转折" in p["missing"]


def test_profile_empty_result_is_safe():
    p = peer_compare.profile({"layers": []})
    assert p["segment_count"] == 0
    assert p["phase_pct"]["开场"] == 0.0
    assert p["peak_at_pct"] is None


def test_compare_dimensions_cover_structure_and_phase():
    out = peer_compare.compare(MINE, PEER, mine_title="我的", peer_title="对方")
    keys = [d["key"] for d in out["dimensions"]]
    assert keys[:4] == ["segment_count", "density_per_min", "duration_s", "avg_segment_s"]
    assert "phase.开场" in keys and "phase.收束" in keys
    assert keys[-1] == "peak_at_pct"
    open_dim = next(d for d in out["dimensions"] if d["key"] == "phase.开场")
    assert open_dim["mine"] == 10.7 and open_dim["peer"] == 17.6
    assert open_dim["verdict"] == "你偏少"


def test_suggestions_point_at_gap_not_copy():
    out = peer_compare.compare(MINE, PEER)
    dims = [s["dimension"] for s in out["suggestions"]]
    assert "开场" in dims
    assert "转折" in dims
    for s in out["suggestions"]:
        assert set(s) == {"dimension", "action", "why"}
    joined = " ".join(s["action"] for s in out["suggestions"])
    assert "99%" not in joined  # 不回显对方原文


def test_element_gap_becomes_suggestion():
    out = peer_compare.compare(MINE, PEER)
    dims = [s["dimension"] for s in out["suggestions"]]
    assert any(d.startswith("元素·") for d in dims)


def test_compliance_mode_is_structure_only():
    out = peer_compare.compare(MINE, PEER)
    assert out["compliance"]["mode"] == "structure_only"
    assert "不产出可替换文案" in out["compliance"]["note"]


def test_legacy_rows_without_role_fall_back():
    legacy = _result(
        [
            _seg(1, 0, 2000, seg_type="钩子"),
            _seg(2, 2000, 6000, seg_type="冲突"),
            _seg(3, 6000, 8000, seg_type="CTA"),
        ]
    )
    p = peer_compare.profile(legacy)
    assert p["role_sequence"] == ["钩子", "转折", "落点"]
    assert p["has_cta"] is True


def test_short_coverage_is_flagged():
    long_video = {
        "video": {"duration_ms": 600000},
        "layers": [
            {"layer": 3, "segments": [_seg(1, 0, 60000, "钩子", "开场", "钩子")], "content": {"structure": {}}},
            {"layer": 5, "elements": []},
        ],
    }
    p = peer_compare.profile(long_video)
    assert p["coverage_pct"] == 10.0
    assert any("只覆盖成片前 60 秒" in n for n in p["data_quality"])


def test_zero_elements_surfaces_extraction_gap():
    mine = _result([_seg(1, 0, 3000, "钩子", "开场", "钩子"), _seg(2, 3000, 6000, "落点", "收束", "CTA")])
    out = peer_compare.compare(mine, PEER)
    dims = [s["dimension"] for s in out["suggestions"]]
    assert "元素抽取" in dims


def test_absolute_metrics_are_reference_only():
    out = peer_compare.compare(MINE, PEER)
    verdicts = {d["key"]: d["verdict"] for d in out["dimensions"]}
    assert verdicts["segment_count"] == "参考"
    assert verdicts["duration_s"] == "参考"
    assert verdicts["density_per_min"] != "参考"
