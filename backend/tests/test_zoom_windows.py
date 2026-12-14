"""回看窗口定位（zoom）回归。"""

from app.services import zoom_windows as zw


def _seg(seq, start, end, seg_type="推进", emotion=None, hook=0):
    return {
        "seq": seq,
        "seg_type": seg_type,
        "start_ms": start,
        "end_ms": end,
        "emotion_peak": emotion,
        "hook_point": hook,
    }


def test_hook_window_always_covers_first_three_seconds():
    r = zw.locate(segments=[_seg(1, 0, 5000, "钩子", hook=1)], duration_ms=60000)
    hook = [w for w in r["windows"] if w["rule"] == "hook"]
    assert hook and hook[0]["start_ms"] == 0 and hook[0]["end_ms"] == 3000


def test_short_video_hook_is_clipped_to_duration():
    r = zw.locate(segments=[_seg(1, 0, 2000, "钩子")], duration_ms=2000)
    hook = [w for w in r["windows"] if w["rule"] == "hook"][0]
    assert hook["end_ms"] == 2000


def test_turn_point_gets_padded_window():
    r = zw.locate(
        segments=[_seg(1, 0, 3000, "钩子"), _seg(2, 3000, 20000, "干货")],
        turns=[{"t_ms": 12000, "turn_type": "反转", "intensity": 7.5}],
        duration_ms=60000,
    )
    turns = [w for w in r["windows"] if w["rule"] == "turn"]
    assert turns and turns[0]["start_ms"] == 10000 and turns[0]["end_ms"] == 14000


def test_turn_segment_expands_to_whole_segment():
    r = zw.locate(
        segments=[_seg(1, 0, 3000, "钩子"), _seg(2, 8000, 20000, "转折")],
        turns=[{"t_ms": 12000, "turn_type": "反转"}],
        duration_ms=60000,
    )
    turns = [w for w in r["windows"] if w["rule"] == "turn"]
    assert len(turns) == 1  # 转折点被整段吸收，不重复出窗
    assert turns[0]["start_ms"] == 8000 and turns[0]["end_ms"] == 20000


def test_peak_prefers_emotion_curve_over_segment_field():
    r = zw.locate(
        segments=[_seg(1, 0, 3000, "钩子"), _seg(2, 3000, 60000, "干货", emotion=9.0)],
        curve={"peak_position_ratio": 0.25, "duration_ms": 100000, "shape": "单峰"},
        duration_ms=100000,
    )
    peak = [w for w in r["windows"] if w["rule"] == "peak"][0]
    assert peak["start_ms"] == 22000 and peak["end_ms"] == 28000
    assert peak["evidence"][0]["signal"] == "emotion_curve"


def test_peak_falls_back_to_longest_emotion_segment():
    r = zw.locate(
        segments=[
            _seg(1, 0, 3000, "钩子"),
            _seg(2, 3000, 9000, "干货", emotion=8.4),
            _seg(3, 9000, 15000, "干货", emotion=3.0),
        ],
        duration_ms=60000,
    )
    peak = [w for w in r["windows"] if w["rule"] == "peak"][0]
    assert peak["evidence"][0]["signal"] == "segment_emotion"
    assert peak["start_ms"] == 3000 and peak["end_ms"] == 9000


def test_dense_cut_needs_three_quick_cuts():
    slow = [{"start_ms": i * 4000} for i in range(6)]
    slow_r = zw.locate(segments=[], shots=slow, duration_ms=30000)
    assert not [w for w in slow_r["windows"] if w["rule"] == "dense_cut"]

    fast = [{"start_ms": 10000 + i * 900} for i in range(6)]
    r = zw.locate(segments=[], shots=fast, duration_ms=30000)
    dense = [w for w in r["windows"] if w["rule"] == "dense_cut"]
    assert dense and dense[0]["evidence"][0]["cuts"] == 5


def test_missing_structure_produces_verify_window_on_longest_plain_segment():
    r = zw.locate(
        segments=[
            _seg(1, 0, 3000, "钩子"),
            _seg(2, 3000, 9000, "干货"),
            _seg(3, 9000, 40000, "铺垫"),
        ],
        duration_ms=60000,
        roles_missing=["高潮"],
    )
    verify = [w for w in r["windows"] if w["rule"] == "missing_verify"]
    assert verify
    # 段本身 31 秒，不可能整段回看，必须裁成短窗口
    assert verify[0]["duration_ms"] <= zw.MAX_WINDOW_MS
    assert verify[0]["start_ms"] >= 9000 and verify[0]["end_ms"] <= 40000


def test_oversized_segment_is_trimmed_not_returned_whole():
    """真实库里有段落吃满 42 分钟，整段当窗口会得到 0.0fps 的假窗口。"""
    r = zw.locate(
        segments=[_seg(1, 0, 3000, "钩子"), _seg(2, 900480, 3465694, "干货")],
        turns=[{"t_ms": 1000000}],
        duration_ms=3465694,
        roles_missing=["转折"],
    )
    for w in r["windows"]:
        assert w["duration_ms"] <= zw.MAX_WINDOW_MS
        assert w["fps"] >= 0.25


def test_verify_window_anchors_on_densest_sentences():
    sentences = [
        {"start_ms": 10000, "text": "一"},
        {"start_ms": 30000, "text": "这里开始连着一大段密集讲解内容"},
        {"start_ms": 31000, "text": "继续讲第二句很长的内容填充"},
        {"start_ms": 32000, "text": "第三句也不短"},
    ]
    r = zw.locate(
        segments=[_seg(1, 0, 3000, "钩子"), _seg(2, 9000, 60000, "干货")],
        sentences=sentences,
        duration_ms=60000,
        roles_missing=["高潮"],
    )
    verify = [w for w in r["windows"] if w["rule"] == "missing_verify"][0]
    assert verify["start_ms"] <= 31000 <= verify["end_ms"]


def test_merged_window_keeps_all_rule_labels():
    r = zw.locate(
        segments=[_seg(1, 0, 3000, "钩子"), _seg(2, 1000, 4000, "转折", emotion=9.0)],
        turns=[{"t_ms": 2500}],
        duration_ms=60000,
    )
    labels = r["windows"][0]["label"]
    assert "转折点" in labels and "+" in labels


def test_no_missing_signal_means_no_verify_window():
    r = zw.locate(
        segments=[_seg(1, 0, 3000, "钩子"), _seg(2, 3000, 40000, "推进")],
        duration_ms=60000,
        roles_missing=[],
    )
    assert not [w for w in r["windows"] if w["rule"] == "missing_verify"]


def test_overlapping_windows_merge_into_one():
    r = zw.locate(
        segments=[_seg(1, 0, 3000, "钩子"), _seg(2, 1000, 4000, "转折", emotion=9.0)],
        turns=[{"t_ms": 2500}],
        curve={"peak_position_ratio": 0.05, "duration_ms": 60000},
        duration_ms=60000,
    )
    assert r["window_count"] == 1
    only = r["windows"][0]
    assert only["end_ms"] >= 4000
    assert len(only["reasons"]) >= 2


def test_budget_caps_window_count_and_frames():
    segs = [_seg(1, 0, 3000, "钩子")]
    turns = [{"t_ms": 10000 + i * 8000} for i in range(10)]
    r = zw.locate(
        segments=segs, turns=turns, duration_ms=120000, max_windows=3, max_frames=12
    )
    assert r["window_count"] <= 3
    assert r["zoom_frames"] <= 12


def test_hook_wins_budget_when_frames_are_tight():
    segs = [_seg(1, 0, 3000, "钩子")]
    turns = [{"t_ms": 20000}]
    r = zw.locate(
        segments=segs, turns=turns, duration_ms=60000, max_windows=1, max_frames=40
    )
    assert r["window_count"] == 1 and r["windows"][0]["rule"] == "hook"


def test_windows_are_returned_in_time_order():
    r = zw.locate(
        segments=[_seg(1, 0, 3000, "钩子"), _seg(2, 50000, 58000, "高潮", emotion=9.2)],
        turns=[{"t_ms": 20000}],
        duration_ms=60000,
    )
    starts = [w["start_ms"] for w in r["windows"]]
    assert starts == sorted(starts)


def test_turn_points_cannot_starve_the_emotion_peak():
    """转折点再多也只占 3 个名额，情绪峰必须能进来。"""
    turns = [{"t_ms": 20000 + i * 6000, "intensity": 6.0} for i in range(10)]
    r = zw.locate(
        segments=[_seg(1, 0, 3000, "钩子")],
        turns=turns,
        curve={"peak_position_ratio": 0.6, "duration_ms": 200000},
        duration_ms=200000,
        max_windows=5,
    )
    rules = {w["rule"] for w in r["windows"]}
    assert "peak" in rules
    turn_only = [w for w in r["windows"] if w["rules"] == ["turn"]]
    assert len(turn_only) <= zw.QUOTA_PER_RULE


def test_stronger_turn_point_wins_within_quota():
    turns = [
        {"t_ms": 20000, "intensity": 3.0},
        {"t_ms": 60000, "intensity": 9.4},
        {"t_ms": 100000, "intensity": 5.0},
        {"t_ms": 140000, "intensity": 4.0},
    ]
    r = zw.locate(
        segments=[_seg(1, 0, 3000, "钩子")],
        turns=turns,
        duration_ms=200000,
        max_windows=2,
    )
    picked = [w for w in r["windows"] if w["rule"] == "turn"]
    assert picked  # 只剩 1 个名额时也应该给强度最高的那个
    assert all(50000 < w["start_ms"] < 70000 for w in picked)


def test_empty_input_returns_zero_windows_without_crash():
    r = zw.locate()
    assert r["windows"] == [] and r["window_count"] == 0
    assert r["saving_pct"] == 0.0


def test_saving_pct_compares_against_one_fps_baseline():
    r = zw.locate(segments=[_seg(1, 0, 3000, "钩子")], duration_ms=600000)
    assert r["baseline_frames"] == 600
    assert r["zoom_frames"] <= 40
    assert r["saving_pct"] > 90


def test_window_never_exceeds_duration():
    r = zw.locate(
        segments=[_seg(1, 0, 3000, "钩子"), _seg(2, 40000, 60000, "高潮", emotion=9.0)],
        duration_ms=60000,
    )
    for w in r["windows"]:
        assert 0 <= w["start_ms"] < w["end_ms"] <= 60000