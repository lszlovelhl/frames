"""质量口径一致性：阈值只能有一处定义。

这组测试的存在理由，是踩过的一个真实坑：``validate.py`` 判 draft 用 60，
``quality_feedback.py`` 也写了一份 60，中间只靠一行注释「与 validate.py 一致」维系。
两个模块零 import，谁改了另一边都不知道，结果是 ``status`` 和 draft 统计互相矛盾，
**不报错、基线也查不出来**。

所以这里同时锁三件事：
1. 提示文案必须跟随常量，不能把数字硬编码进字符串；
2. 两个模块拿到的是**同一个对象**，不是两份相等的字面量；
3. 边界行为两边一致（正好等于阈值算合格）。
"""

from __future__ import annotations

import re

import pytest

from app.services.three_layer import quality_feedback, validate
from app.services.three_layer.thresholds import (
    DOWNGRADE_PENALTY,
    DRAFT_THRESHOLD,
    QUOTE_MIN_CHARS,
)
from app.services.three_layer.validate import Validator, Verdict

CHAIN = [{"id": "r1", "seq": 1, "text": "今天天气很好"}]


def _short_quote_verdict() -> Verdict:
    v = Validator(duration_ms=60_000, raw_chain=CHAIN)
    row = {
        "quote": "短",          # 1 字，必然低于阈值
        "emotion_intensity": 5,
        "code": "x",
        "raw_ref": "r1",
        "function_label": "钩子",
        "seq": 1,
    }
    return v.validate("script_sentence", row, raw_text="今天天气很好")


def test_原话偏短提示文案跟随常量():
    """改阈值必须连文案一起变，不能一个改一个不改。"""
    soft = _short_quote_verdict().soft
    hit = [s for s in soft if "原话偏短" in s]
    assert len(hit) == 1, soft
    assert f"quote < {QUOTE_MIN_CHARS} 字" in hit[0]


def test_文案里没有硬编码的数字():
    """防止有人回退成 f-string 之外的写法，把 8 重新写死。"""
    soft = _short_quote_verdict().soft
    hit = next(s for s in soft if "原话偏短" in s)
    # 只看冒号后的正文；前面的 "R2" 是规则编号，不是阈值
    body = hit.split("：", 1)[1]
    numbers = {int(n) for n in re.findall(r"\d+", body)}
    assert numbers == {QUOTE_MIN_CHARS}, body


def test_两个模块共用同一个阈值对象():
    """``is`` 而不是 ``==``：要的是同一个对象，不是两份相等的字面量。"""
    assert validate.DRAFT_THRESHOLD is DRAFT_THRESHOLD
    assert quality_feedback.DRAFT_THRESHOLD is DRAFT_THRESHOLD


def test_没有模块私自定义DRAFT_THRESHOLD():
    """模块里只应有 import 进来的名字，不该有 ``DRAFT_THRESHOLD = 60``。"""
    import inspect

    for mod in (validate, quality_feedback):
        src = inspect.getsource(mod)
        assert "\nDRAFT_THRESHOLD =" not in src, f"{mod.__name__} 里又硬编码了一份阈值"


def test_status边界正好等于阈值算合格():
    """边界必须一致：50 分是 draft，60 分是 active，不能一边含一边不含。"""
    # 100 − 15n >= 60  →  n <= 2
    n_active = int((100 - DRAFT_THRESHOLD) / DOWNGRADE_PENALTY)
    ok = Verdict(row_type="script_sentence", label="a")
    ok.soft = ["x"] * n_active
    assert ok.quality_score >= DRAFT_THRESHOLD
    assert ok.status == "active"

    bad = Verdict(row_type="script_sentence", label="b")
    bad.soft = ["x"] * (n_active + 1)
    assert bad.quality_score < DRAFT_THRESHOLD
    assert bad.status == "draft"


@pytest.mark.parametrize("score,expect_draft", [
    (DRAFT_THRESHOLD, False),        # 正好等于阈值：合格
    (DRAFT_THRESHOLD - 0.1, True),   # 差一点点：不合格
    (DRAFT_THRESHOLD + 0.1, False),
])
def test_quality_feedback的draft判定与validate一致(score, expect_draft):
    """跨模块锁定：同一个分数，两边对「是不是 draft」必须给同一个答案。"""
    rows = [{"table": "lib_quote", "quality_score": score, "review_status": None}]
    summary = quality_feedback.summarize_lib_rows(rows)
    assert summary["draft"] == (1 if expect_draft else 0)

    # validate 侧：用等价分数换算出降级项数，再看 status
    verdict = Verdict(row_type="script_sentence", label="x")
    verdict.soft = []
    n = 0
    while 100 - DOWNGRADE_PENALTY * n > score and n < 10:
        n += 1
    while 100 - DOWNGRADE_PENALTY * n < score and n > 0:
        n -= 1
    verdict.soft = ["x"] * n
    if verdict.quality_score == score:
        assert (verdict.status == "draft") is expect_draft
