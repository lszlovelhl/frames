"""导出层阶段聚合规则单测：阶段类型、阶段主题、关键缺口。

这些规则决定「结构」表能不能读：类型要跟标题口径一致，
标题要优先用库段标题而不是首句原文。
"""

from app.routers.export import _group_stages, _stage_type


def _seg(seq, start, end, seg_type, title=""):
    return {
        "seq": seq,
        "start_ms": start,
        "end_ms": end,
        "seg_type": seg_type,
        "title": title,
    }


def _sent(start, quote, *, is_turn=False, is_hook=False, intensity=5.0):
    return {
        "start_ms": start,
        "quote": quote,
        "is_turn": is_turn,
        "is_hook": is_hook,
        "is_peak": False,
        "emotion_intensity": intensity,
        "sentence_function": "干货",
    }


def test_stage_type_follows_dominant_segment_vote():
    votes = [("转折", 14), ("CTA", 10)]
    # CTA 只占 4 成出头，但转折段句数更多，类型要跟着讲得最多的那类走
    assert _stage_type([], seg_votes=votes) == "转折"


def test_stage_type_keeps_hook_for_first_group():
    votes = [("钩子", 8), ("干货", 10)]
    assert _stage_type([], is_first=True, seg_votes=votes) == "钩子"


def test_stage_type_falls_back_when_votes_are_thin():
    votes = [("干货", 20), ("高潮", 2)]
    sents = [_sent(i * 1000, "这是一句普通的说明文字", intensity=4.0) for i in range(5)]
    assert _stage_type(sents, seg_votes=votes) == "干货"


def test_group_stage_title_prefers_segment_title():
    segments = [
        _seg(1, 0, 20000, "钩子", "高分高刷是数字游戏吗。"),
        _seg(2, 20000, 40000, "干货", "刷新率一年全面上探"),
    ]
    sentences = [
        _sent(0, "虽说今年机圈大涨价。", is_hook=True),
        _sent(10000, "先看第一件事。"),
        _sent(20000, "刷新率今年全线上探。"),
        _sent(30000, "亮度也涨了。"),
    ]
    stages = _group_stages(segments, sentences)
    assert stages, "阶段不应为空"
    first = stages[0]
    # 标题去掉句末标点，且不是首句原文
    assert first["title"] == "高分高刷是数字游戏吗"
    assert "虽说" not in first["title"]


def test_group_stage_falls_back_to_quote_without_title():
    segments = [_seg(1, 0, 20000, "干货", ""), _seg(2, 20000, 40000, "干货", "")]
    sentences = [_sent(0, "库里没有标题时保留首句原文。"), _sent(20000, "第二段内容。")]
    stages = _group_stages(segments, sentences)
    assert stages[0]["title"] == ""
    assert stages[0]["quote"].startswith("库里没有标题")


# ---------------------------------------------------------------- 摘要降级（自检 flagged）


def _sentence(start, quote, **kw):
    row = {"start_ms": start, "quote": quote, "emotion_intensity": 5.0}
    row.update(kw)
    return row


def test_review_flag_reads_flagged():
    from app.routers.export import _review_flag

    assert _review_flag('{"flag": "flagged", "issues": []}') == "flagged"
    assert _review_flag('{"flag": "pass"}') == "pass"
    assert _review_flag("不是 JSON") == ""
    assert _review_flag(None) == ""


def test_verifiable_points_only_keeps_quotes_with_numbers():
    from app.routers.export import _verifiable_points

    sents = [
        _sentence(0, "虽说今年机圈大涨价"),
        _sentence(5000, "iQOO 16 全屏激发最高 2700 尼特"),
        _sentence(9000, "这个问题的答案也在路上了"),
        _sentence(12000, "PWM 调光频率到了 2160Hz"),
    ]
    picks = _verifiable_points(sents, limit=5)
    quotes = [p["quote"] for p in picks]
    assert "iQOO 16 全屏激发最高 2700 尼特" in quotes
    assert "PWM 调光频率到了 2160Hz" in quotes
    # 没有数值的口播不进清单（只能对视频核对带数字的原句）
    assert all(any(ch.isdigit() for ch in q) for q in quotes)


def test_verifiable_points_skips_broken_quote():
    from app.routers.export import _verifiable_points

    sents = [
        _sentence(0, "亮度 2700 尼特 \ufffd\ufffd 三两好"),
        _sentence(5000, "亮度 2000 尼特上下"),
    ]
    picks = _verifiable_points(sents, limit=5)
    assert [p["quote"] for p in picks] == ["亮度 2000 尼特上下"]


def test_verifiable_points_spreads_over_whole_video():
    from app.routers.export import _verifiable_points

    sents = [_sentence(i * 10000, f"第 {i} 台机器亮度 {2000 + i} 尼特") for i in range(20)]
    picks = _verifiable_points(sents, limit=5)
    assert len(picks) == 5
    starts = [p["start_ms"] for p in picks]
    # 不能全挤在开头：最后一条要落在后 40% 的时间段
    assert starts[-1] >= sents[-4]["start_ms"]


def test_verifiable_points_empty_when_no_numbers():
    from app.routers.export import _verifiable_points

    assert _verifiable_points([_sentence(0, "我们来看一看这个屏幕")], limit=5) == []
