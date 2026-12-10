"""话术爆款元素标签回归。"""

from app.services import viral_elements as ve


def test_template_placeholder_is_not_a_number_anchor():
    r = ve.tag_row({"name": "制造认知冲突", "sentence_pattern": "通过[提出一个不同的观点]制造冲突"})
    assert "数字锚点" not in r["elements"]


def test_timecode_in_mechanism_is_stripped():
    r = ve.tag_row({"name": "过渡", "mechanism": "在 43820ms → 49820ms 处过渡"})
    assert "数字锚点" not in r["elements"]


def test_arabic_and_chinese_numbers_are_anchors():
    assert "数字锚点" in ve.tag_row({"example_text": "三个动作，效率翻 2 倍"})["elements"]
    assert "数字锚点" in ve.tag_row({"example_text": "五个坑我踩了三年"})["elements"]


def test_filler_yi_ge_is_not_anchor():
    assert "数字锚点" not in ve.tag_row({"example_text": "我有一点想法，一个建议"})["elements"]


def test_elements_keep_fixed_order_and_hits():
    r = ve.tag_row({"example_text": "不是贵，而是 300 块的它更值，评论区领表"})
    assert r["elements"] == [e for e in ve.ELEMENTS if e in r["elements"]]
    assert "对比反差" in r["elements"] and "行动指令" in r["elements"]
    assert r["hits"]["行动指令"]


def test_summarize_reports_gaps_and_bare():
    rows = [
        {"example_text": "为什么要换机？"},
        {"example_text": "参数全在这"},
        {"example_text": "随便说说"},
    ] * 4
    s = ve.summarize(rows)
    assert s["total"] == 12
    assert "价格利益" in s["gaps"]
    # 「随便说说」一条标签都没有
    assert s["bare"] == 4


def test_hook_check_flags_weak_front_three_seconds():
    rows = [
        {"id": "a", "name": "总结呼吁", "position": "前3秒", "sentence_pattern": "呼吁大家做点什么"},
        {"id": "b", "name": "数字开场", "position": "前3秒", "sentence_pattern": "300 块和 3000 块的差别"},
        {"id": "c", "name": "片中过渡", "position": "片中", "sentence_pattern": "随便"},
    ]
    r = ve.hook_check(rows)
    assert r["checked"] == 2
    assert r["weak"] == 1
    assert r["items"][0]["id"] == "a"
