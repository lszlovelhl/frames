"""人工标注校验与命中率计算回归。"""

import pytest

from app.services import eval_annotation as ann


def test_kind_whitelist_rejects_unknown():
    with pytest.raises(ValueError):
        ann.validate_point("铺垫", 1000, 60000)


def test_negative_time_rejected():
    with pytest.raises(ValueError):
        ann.validate_point("高潮", -1, 60000)


def test_time_beyond_duration_rejected():
    with pytest.raises(ValueError) as exc:
        ann.validate_point("高潮", 90000, 60000)
    assert "超出视频时长" in str(exc.value)


def test_small_overshoot_allowed_for_player_jitter():
    kind, t_ms = ann.validate_point("高潮", 60500, 60000)
    assert kind == "高潮" and t_ms == 60500


def test_note_is_trimmed_and_capped():
    assert ann.clean_note("   ") is None
    assert ann.clean_note("  说得对  ") == "说得对"
    assert len(ann.clean_note("啊" * 500)) == ann.MAX_NOTE_LEN


def test_summary_counts_and_enough_flag():
    s = ann.summarize(
        [
            {"kind": "钩子", "t_ms": 0},
            {"kind": "高潮", "t_ms": 30000},
            {"kind": "高潮", "t_ms": 40000},
            {"kind": "胡说", "t_ms": 5000},
        ]
    )
    assert s["count"] == 4
    assert s["by_kind"]["高潮"] == 2
    assert s["by_kind"]["转折"] == 0
    assert s["enough_for_eval"] is True
    assert s["first_ms"] == 0 and s["last_ms"] == 40000


def test_summary_flags_insufficient_points():
    s = ann.summarize([{"kind": "钩子", "t_ms": 0}])
    assert s["enough_for_eval"] is False


def test_evaluate_recall_hits_point_inside_window():
    windows = [{"start_ms": 10000, "end_ms": 14000, "label": "转折点"}]
    r = ann.evaluate([{"kind": "转折", "t_ms": 12000}], windows)
    assert r["recall_pct"] == 100.0 and r["precision_pct"] == 100.0


def test_evaluate_recall_uses_tolerance():
    windows = [{"start_ms": 10000, "end_ms": 14000, "label": "转折点"}]
    assert ann.evaluate([{"kind": "转折", "t_ms": 16500}], windows)["recall_pct"] == 100.0
    assert ann.evaluate([{"kind": "转折", "t_ms": 18000}], windows)["recall_pct"] == 0.0


def test_evaluate_reports_missed_points_and_empty_windows():
    windows = [
        {"start_ms": 0, "end_ms": 3000, "label": "开场钩子"},
        {"start_ms": 80000, "end_ms": 92000, "label": "情绪峰"},
    ]
    r = ann.evaluate(
        [{"kind": "钩子", "t_ms": 1000}, {"kind": "高潮", "t_ms": 50000}], windows
    )
    assert r["recall_pct"] == 50.0
    assert r["precision_pct"] == 50.0
    assert [m["kind"] for m in r["misses"]] == ["高潮"]
    assert r["empty_windows"][0]["label"] == "情绪峰"


def test_evaluate_without_annotations_is_not_a_zero_score():
    r = ann.evaluate([], [{"start_ms": 0, "end_ms": 3000}])
    assert r["ok"] is False


def test_by_kind_breaks_down_recall():
    windows = [{"start_ms": 0, "end_ms": 3000, "label": "开场钩子"}]
    r = ann.evaluate(
        [
            {"kind": "钩子", "t_ms": 1000},
            {"kind": "高潮", "t_ms": 60000},
            {"kind": "高潮", "t_ms": 70000},
        ],
        windows,
    )
    assert r["by_kind"]["钩子"]["recall_pct"] == 100.0
    assert r["by_kind"]["高潮"]["recall_pct"] == 0.0


def test_aggregate_uses_mean_and_reports_worst():
    results = [
        {"ok": True, "points": 4, "recall_pct": 100.0, "precision_pct": 80.0},
        {"ok": True, "points": 6, "recall_pct": 60.0, "precision_pct": 40.0},
        {"ok": False},
    ]
    a = ann.aggregate(results)
    assert a["videos"] == 2 and a["points"] == 10
    assert a["recall_pct"] == 80.0 and a["worst_recall_pct"] == 60.0
    assert a["precision_pct"] == 60.0