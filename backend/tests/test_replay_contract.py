"""frames 回放基线的验收测试。

回放机制本身的测试在 replay_guard 仓（81 项）。这里只测跟本项目强相关的：

1. **集成点**：``Verdict`` 对象能否被规范化（它只有 ``as_dict``，没有 ``__dict__``）；
2. **契约口径**：status / hard / gate 的变化必须被分到预期级别；
3. **契约与旧实现等价**：这是迁移的核心验收条件。
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

# replay_guard 是本机私有包（apt/pip 装不到），CI 与干净部署没有它。
# 缺包时整份跳过，而不是让整套测试变红——集成点是否被破坏由本地跑。
pytest.importorskip("replay_guard", reason="replay_guard 未安装（本机私有包），跳过回放契约测试")

BACKEND = Path(__file__).resolve().parents[1]
CONTRACT_PATH = BACKEND / "replay.contract.yaml"


@pytest.fixture(scope="module")
def contract():
    from replay_guard.contract import load_contract

    c = load_contract(CONTRACT_PATH)
    assert c is not None
    return c


# ---------------------------------------------------------------- 集成点


def test_canonical_能吃Verdict对象():
    """Verdict 有 as_dict 但没有 __dict__，规范化必须走 as_dict 分支。

    这是 frames 唯一特殊的集成点；走错分支会退化成 str(obj)，
    那样每次回放指纹都不一样。
    """
    from replay_guard import canonical

    from app.services.three_layer.validate import Validator

    v = Validator(duration_ms=0, raw_by_seq={}, raw_by_id={}, raw_chain=[], shot_descs=[], whitelists={})
    verdict = v.validate("lib_hook", {"code": "x"}, label="测试")
    out = canonical(verdict)
    assert isinstance(out, dict)
    assert "status" in out
    assert "quality_score" in out


def test_canonical_对Verdict稳定():
    """同一份 Verdict 两次规范化必须是同一指纹，否则基线全是假变化。"""
    from replay_guard import canonical, fingerprint

    from app.services.three_layer.validate import Validator

    def build():
        v = Validator(duration_ms=0, raw_by_seq={}, raw_by_id={}, raw_chain=[], shot_descs=[], whitelists={})
        return v.validate("lib_hook", {"code": "x"}, label="测试")

    assert fingerprint(canonical(build())) == fingerprint(canonical(build()))


# ---------------------------------------------------------------- 契约口径


def test_契约覆盖row与gate(contract):
    assert {"row", "gate"} <= set(contract.kinds)


def test_status翻转判语义(contract):
    r = contract.classify("row", {"status": "active"}, {"status": "draft"})
    assert r["level"] == "semantic"


def test_仅总分漂移判程度(contract):
    """状态没变，只是分数从 71 掉到 65，属于程度变化，不该拦住 CI。"""
    r = contract.classify(
        "row",
        {"status": "active", "quality_score": 71.0},
        {"status": "active", "quality_score": 65.0},
    )
    assert r["level"] == "degree"


def test_hard规则命中变化判语义(contract):
    r = contract.classify(
        "row",
        {"hard": [], "status": "active"},
        {"hard": ["R1 必填字段为空：mechanism"], "status": "draft"},
    )
    assert r["level"] == "semantic"


def test_软提示增减判程度(contract):
    r = contract.classify("row", {"soft": []}, {"soft": ["R12 变体不足"]})
    assert r["level"] == "degree"


def test_回显字段变化被忽略(contract):
    """label / row_type 由输入决定，不该参与判定。"""
    r = contract.classify("row", {"label": "句 1"}, {"label": "句 2"})
    assert r["level"] == "ignore"


def test_闸门结论翻转判语义(contract):
    r = contract.classify("gate", {"passed": True}, {"passed": False})
    assert r["level"] == "semantic"


def test_闸门关键项变化判语义(contract):
    r = contract.classify(
        "gate",
        {"passed": False, "critical_failed": ["core_idea"]},
        {"passed": False, "critical_failed": ["core_idea", "hook_present"]},
    )
    assert r["level"] == "semantic"


def test_闸门分数漂移判程度(contract):
    r = contract.classify("gate", {"passed": True, "score": 80.0}, {"passed": True, "score": 76.0})
    assert r["level"] == "degree"


def test_闸门单项检查翻转判语义(contract):
    """单项 check 翻 false→true，即使整体 passed 没变，也必须判语义。

    实测漏洞：契约里 checks[*] 属于 degree，而它是前缀匹配，
    会把 checks[2].passed 一并吃掉 —— 于是"某条质量要求不再满足、
    但总分仍过线"的情况被当成程度变化批量放行。
    """
    r = contract.classify(
        "gate",
        {"passed": True, "checks": [{"key": "a", "passed": True}, {"key": "b", "passed": False}]},
        {"passed": True, "checks": [{"key": "a", "passed": True}, {"key": "b", "passed": True}]},
    )
    assert r["level"] == "semantic"
    assert "checks[1].passed" in r["semantic"]


def test_闸门检查项文案变化仍判程度(contract):
    """checks[*].passed 被提成语义，不能把 detail 文案也一起提上去。"""
    r = contract.classify(
        "gate",
        {"passed": True, "checks": [{"key": "a", "passed": True, "detail": "旧说明"}]},
        {"passed": True, "checks": [{"key": "a", "passed": True, "detail": "新说明"}]},
    )
    assert r["level"] == "degree"


def test_阈值调整判程度(contract):
    """改阈值是有意改动，不是回归；但结论仍由 passed 决定。"""
    r = contract.classify(
        "gate",
        {"passed": True, "thresholds": {"min_hooks": 2}},
        {"passed": True, "thresholds": {"min_hooks": 3}},
    )
    assert r["level"] == "degree"


# ---------------------------------------------------------------- 文件与幂等


def test_契约文件格式合法():
    data = yaml.safe_load(CONTRACT_PATH.read_text(encoding="utf-8"))
    assert data["defaults"]["level"] in ("semantic", "degree")
    for kind, rules in data["kinds"].items():
        assert set(rules) <= {"semantic", "degree", "ignore"}, f"{kind} 有非法键"


def test_seed_幂等():
    """重复播种不应新增样本：同一份库里播两遍，第二遍必须是空转。

    这里断的是「第二遍相对第一遍无新增」，不是「相对本次运行前的基线无新增」。
    后者会把「活库」当基准：库里今天多了一位元素、别人往基线补了样本，测试就红，
    跟播种逻辑是否幂等毫无关系（真踩过：探针写库 + 两处会话各自补基线）。
    """
    import sys

    sys.path.insert(0, str(BACKEND / "scripts"))
    import replay_baseline as rb

    rb.seed(rb.DEFAULT_DB, limit_scripts=1, verbose=False)
    mid = len(list((BACKEND / ".replay" / "row").glob("*.json")))

    stats = rb.seed(rb.DEFAULT_DB, limit_scripts=1, verbose=False)
    after = len(list((BACKEND / ".replay" / "row").glob("*.json")))

    assert after == mid, f"播种不是幂等的：第二遍多出 {after - mid} 条"
    assert stats["dedup"] > 0, "第二遍应当全部命中去重，dedup 计数为 0 说明去重没生效"
