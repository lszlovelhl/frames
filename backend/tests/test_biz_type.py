"""选题商业五分型规则回归。"""

from app.services import biz_type


def test_monetize_beats_traffic_when_price_signals_present():
    r = biz_type.classify(name="这款锅只要 199，链接在小黄车", angle="到手价对比")
    assert r["biz_type"] == "变现型"
    assert r["confidence"] > 0.5


def test_case_type_from_student_result():
    r = biz_type.classify(name="学员三个月涨粉十万的真实故事", angle="案例复盘")
    assert r["biz_type"] == "案例型"


def test_persona_from_founder_self_disclosure():
    r = biz_type.classify(name="我辞职创业第三年，说句实话", angle="我的经历")
    assert r["biz_type"] == "人设型"


def test_cognition_from_method_words():
    r = biz_type.classify(name="为什么你的完播率低：底层逻辑讲透", value_type="实用")
    assert r["biz_type"] == "认知型"


def test_traffic_from_hot_event_words():
    r = biz_type.classify(name="这事太离谱了，评论区吵起来", value_type="娱乐")
    assert r["biz_type"] == "流量型"


def test_empty_falls_back_to_cognition_and_needs_review():
    r = biz_type.classify(name="随手拍的一段")
    assert r["biz_type"] == "认知型"
    assert r["needs_review"] is True
    assert r["confidence"] == 0.0


def test_close_scores_flag_review_and_keep_secondary():
    r = biz_type.classify(name="为什么客户会流失")
    assert r["secondary"] in biz_type.BIZ_TYPES
    assert r["needs_review"] is True


def test_repeated_word_does_not_double_count_forever():
    twice = biz_type.classify(name="优惠优惠")
    many = biz_type.classify(name="优惠 " * 10)
    assert twice["scores"] == many["scores"]


def test_classify_row_accepts_mapping():
    r = biz_type.classify_row({"name": "团购套餐上线", "angle": "价格", "value_type": "实用"})
    assert r["biz_type"] == "变现型"


def test_distribution_covers_five_types():
    d = biz_type.distribution(["流量型", "流量型", "认知型", None])
    assert d == {"流量型": 2, "变现型": 0, "人设型": 0, "认知型": 1, "案例型": 0}


def test_first_person_title_marks_persona_even_with_emotion_value():
    r = biz_type.classify(name="一个人做产品，我最怕别人夸我", value_type="情绪")
    assert r["biz_type"] == "人设型"
    assert any("第一人称" in h for h in r["hits"]["人设型"])


def test_emotion_value_alone_does_not_force_traffic():
    r = biz_type.classify(name="拆机前我必须做的三件蠢事", value_type="情绪")
    assert r["biz_type"] == "人设型"


def test_case_comparison_title_beats_practical_prior():
    r = biz_type.classify(name="同一台机器，两种剪法，完播率差了一倍", value_type="实用")
    assert r["biz_type"] == "案例型"


def test_method_word_alone_does_not_make_case():
    r = biz_type.classify(name="关灯刷手机，谁在偷偷伤你的眼", angle="实测频闪", value_type="实用")
    assert r["biz_type"] == "认知型"
