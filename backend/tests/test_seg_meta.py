"""段落元信息推导的回归测试（纯规则，不调模型）。"""

from app.services.three_layer.seg_meta import (
    derive_seg_meta,
    make_title,
    patch_missing_segments,
)


def _sent(seq, quote, **kw):
    base = {"seq": seq, "quote": quote, "sentence_function": "干货"}
    base.update(kw)
    return base


def test_make_title_strips_filler_and_punctuation():
    assert make_title("所以其实我造出了漫威电影里的飞行滑板。") == "我造出了漫威电影里的飞行滑板"
    assert make_title("  「等一下，好像有几台发动机没启动」 ") == "等一下，好像有几台发动机没启动"


def test_make_title_rejects_too_short():
    assert make_title("嗯") is None
    assert make_title(None) is None


def test_first_segment_with_hook_is_hook():
    seg_type, title = derive_seg_meta(
        [_sent(1, "为了在现实世界体验超级英雄的装备", is_hook=True)],
        is_first=True,
        is_last=False,
    )
    assert seg_type == "钩子"
    assert title == "为了在现实世界体验超级英雄的装备"  # 20 字以内整句保留


def test_last_segment_with_cta_is_cta():
    seg_type, _ = derive_seg_meta(
        [_sent(108, "各位观众朋友在评论区告诉我你的狂想", sentence_function="CTA")],
        is_first=False,
        is_last=True,
    )
    assert seg_type == "CTA"


def test_last_segment_without_cta_never_falls_back_to_ganghuo():
    seg_type, _ = derive_seg_meta(
        [_sent(108, "两个月前这个飞行滑板还只是一个狂想曲")],
        is_first=False,
        is_last=True,
    )
    assert seg_type == "高潮"


def test_turn_marker_wins_over_ganghuo():
    seg_type, _ = derive_seg_meta(
        [
            _sent(9, "最吸引我的不是蛛丝发射器而是这个", is_turn=True),
            _sent(10, "二代零膜的飞行滑板确实有点意思"),
            _sent(11, "它是我觉得最实用的几个科幻装备之一", is_turn=True),
        ],
        is_first=False,
        is_last=False,
    )
    assert seg_type == "转折"


def test_single_sentence_segment_is_not_labelled_turn():
    """碎段（1 句）上判转折是噪声，宁可给干货。"""
    seg_type, _ = derive_seg_meta(
        [_sent(9, "最吸引我的不是蛛丝发射器而是这个", is_turn=True)],
        is_first=False,
        is_last=False,
    )
    assert seg_type == "干货"


def test_high_intensity_segment_is_climax():
    seg_type, _ = derive_seg_meta(
        [
            _sent(50, "能把三个我推上天的暴力机器", emotion_intensity=9.0),
            _sent(51, "它的推力相当于三台家用轿车的总和", emotion_intensity=8.8),
            _sent(52, "所以我得先把它固定在地面上", emotion_intensity=9.2),
        ],
        is_first=False,
        is_last=False,
        global_intensities=[3.0, 4.0, 5.0, 6.0, 9.0],
    )
    assert seg_type == "高潮"


def test_empty_segment_does_not_crash():
    seg_type, title = derive_seg_meta([], is_first=True, is_last=False)
    assert seg_type == "钩子"
    assert title is None


def test_patch_missing_segments_keeps_model_segments_and_inserts_gap():
    sentences = [_sent(i, f"第{i}句话的内容在这里") for i in range(1, 7)]
    model_segs = [
        {"seq": 1, "seg_type": "钩子", "title": "开场", "line_from": 1, "line_to": 2},
        {"seq": 2, "seg_type": "高潮", "title": "起飞", "line_from": 5, "line_to": 6},
    ]
    covered = {1, 2, 5, 6}
    uncovered = [s for s in sentences if s["seq"] not in covered]

    out, inserted = patch_missing_segments(model_segs, sentences, uncovered)

    assert inserted == 1
    assert [s["line_from"] for s in out] == [1, 3, 5]
    # 模型原有段必须原样保留，不能被兜底覆盖成「干货」
    assert out[0]["seg_type"] == "钩子" and out[0]["title"] == "开场"
    assert out[2]["seg_type"] == "高潮" and out[2]["title"] == "起飞"
    assert [s["seq"] for s in out] == [1, 2, 3]


def test_patch_missing_segments_merges_adjacent_missing_runs():
    sentences = [_sent(i, f"第{i}句话的内容在这里") for i in range(1, 8)]
    model_segs = [{"seq": 1, "seg_type": "钩子", "title": "开场", "line_from": 1, "line_to": 2}]
    uncovered = [sentences[3], sentences[4], sentences[5]]  # seq 4/5/6 连续

    out, inserted = patch_missing_segments(model_segs, sentences, uncovered)

    assert inserted == 1
    assert out[1]["line_from"] == 4 and out[1]["line_to"] == 6
