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
