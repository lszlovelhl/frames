"""L5 元素提炼（六类分库）+ L6 组合模板还原（stage5）的契约。

打桩范围：LLM 分库调用、R12/R15 定点修复调用、校验器。
真实保留：SQLite 落库与 upsert、槽位比例计算、code 合法性、相似度去重。

这里的坑集中在「库里悄悄脏」：同一 code 反复入库变成多行、槽位比例
不覆盖 [0,1]、组合模板挂到错的段落上。
"""
from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import models as M
from app.services.three_layer.stages import stage5_elements as s5

TABLES = [
    M.LibTopic.__table__,
    M.LibHook.__table__,
    M.LibCopywriting.__table__,
    M.LibQuote.__table__,
    M.LibMethod.__table__,
    M.LibCombo.__table__,
    M.LibComboSlot.__table__,
    M.RefElementSource.__table__,
]


@pytest.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: M.Base.metadata.create_all(c, tables=TABLES))
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        yield session
    await engine.dispose()


# ---------------- 假校验器 ----------------


class V:
    def __init__(self, accepted=True, soft=(), hard=(), status="active", quality_score=7.5):
        self.accepted = accepted
        self.soft = list(soft)
        self.hard = list(hard)
        self.status = status
        self.quality_score = quality_score

    def as_dict(self):
        return {"accepted": self.accepted, "soft": list(self.soft), "status": self.status}


class FakeValidator:
    wl = {
        "value_type": {"情绪", "认知", "工具"},
        "topic_type": {"痛点型", "好奇型"},
        "hook_type": {"结果前置", "悬念"},
        "hook_position": {"前3秒"},
        "rhetoric": {"排比"},
        "copy_type": {"口播"},
        "method_category": {"结构", "节奏"},
        "abstraction_level": {"段落级"},
        "shape": {"递进上升", "双峰"},
        "intent": {"情绪共鸣", "认知颠覆"},
    }

    def __init__(self):
        self.calls = []
        self.script: dict[str, list[V]] = {}
        self.r14 = []

    def will(self, label, *verdicts):
        self.script[label] = list(verdicts)

    def validate(self, table, row, *, label="", refs=(), raw_text=None, anchor_ids=()):
        self.calls.append({"table": table, "label": label, "row": dict(row), "refs": list(refs)})
        queue = self.script.get(label) or []
        if queue:
            return queue.pop(0)
        return V()

    def r14_combo(self, combo, slots, v):
        self.r14.append((dict(combo), list(slots)))
        if not slots:
            v.hard.append("R14 组合无槽位")


# ---------------- 数据构造 ----------------


def sentence_rows():
    return [
        SimpleNamespace(
            id=uuid.uuid4(), seq=1, quote="大家好", sentence_function="钩子",
            function_reason="抛问题", method_refs=["m1"], emotion_intensity=8.0,
        ),
        SimpleNamespace(
            id=uuid.uuid4(), seq=2, quote="第一步就错", sentence_function="干货",
            function_reason="给结论", method_refs=[], emotion_intensity=5.0,
        ),
    ]


def seg_rows():
    return [
        SimpleNamespace(
            id=uuid.uuid4(), seq=1, seg_type="钩子", title="开场", start_sentence_seq=1,
            end_sentence_seq=1, start_ms=0, end_ms=3000, emotion_peak=8.0,
        ),
        SimpleNamespace(
            id=uuid.uuid4(), seq=2, seg_type="干货", title="观点", start_sentence_seq=2,
            end_sentence_seq=2, start_ms=3000, end_ms=9000, emotion_peak=5.0,
        ),
    ]


def build(**over):
    segs = over.pop("seg_rows", None) or seg_rows()
    rows = over.pop("sentence_rows", None) or sentence_rows()
    report_calls = []

    async def report(layer, pct, msg):
        report_calls.append((layer, pct, msg))

    args = dict(
        db=None,
        video=SimpleNamespace(id=uuid.uuid4()),
        script=SimpleNamespace(
            id=uuid.uuid4(),
            core_idea="反常识",
            content_trend="先破后立",
            target_audience="新手",
            category="知识",
        ),
        analysis_id="ana1",
        duration_ms=9000,
        ctx={"platform": "bilibili"},
        sentences=[
            {"id": "raw1", "seq": 1, "text": "大家好", "start_ms": 0, "end_ms": 3000},
            {"id": "raw2", "seq": 2, "text": "第一步就错", "start_ms": 3000, "end_ms": 9000},
        ],
        sentence_rows=rows,
        seg_rows=segs,
        segment_of_line=lambda seq: segs[0] if seq else None,
        curve_grid=[0, 3000, 6000, 9000],
        curve_values=[2.0, 8.0, 5.0, 3.0],
        stats={"shape": "递进上升", "peak_position_ratio": 0.33, "series_max": 8.0, "baseline_intensity": 2.0},
        interval_ms=3000,
        model="deepseek",
        validator=FakeValidator(),
        quality={},
        counts={},
        warnings=[],
        verdicts=[],
        report=report,
    )
    args.update(over)
    return SimpleNamespace(**args, report_calls=report_calls)


async def call(a, db):
    return await s5.run_stage5_elements(
        db,
        a.video,
        a.script,
        analysis_id=a.analysis_id,
        duration_ms=a.duration_ms,
        ctx=a.ctx,
        sentences=a.sentences,
        sentence_rows=a.sentence_rows,
        seg_rows=a.seg_rows,
        segment_of_line=a.segment_of_line,
        curve_grid=a.curve_grid,
        curve_values=a.curve_values,
        stats=a.stats,
        interval_ms=a.interval_ms,
        model=a.model,
        validator=a.validator,
        quality=a.quality,
        counts=a.counts,
        warnings=a.warnings,
        verdicts=a.verdicts,
        report=a.report,
    )


def install_layer(monkeypatch, per_key=None, l6=None, fail_keys=()):
    """按 L5 的 array_key 返回不同数组；L6 单独给 combo/slots。"""
    per_key = per_key or {}
    calls = []

    async def fake(db, **kw):
        calls.append(kw)
        if kw.get("layer") == 6:
            ok, data, q = l6 or (True, {}, {})
            return ok, data, q
        key = list(kw["array_keys"])[0]
        if key in fail_keys:
            return False, {"layer_error": "超时"}, {}
        return True, {key: list(per_key.get(key) or [])}, {"prompt_version": "v5"}

    monkeypatch.setattr(s5, "_run_layer", fake)
    return calls


TOPIC = {
    "code": "topic.pain.abc",
    "name": "反常识选题",
    "source_line_no": 1,
    "topic_type": "瞎写",
    "value_type": "瞎写",
    "mechanism": "机制",
    "variants": [],
    "imagination": "想象",
}


# ---------------- R12 定点重试 ----------------


def install_complete_json(monkeypatch, payload=None, exc=None):
    calls = []

    async def fake(messages, **kw):
        calls.append((messages, kw))
        if exc:
            raise exc
        return payload, {}

    monkeypatch.setattr(s5, "complete_json", fake)
    return calls


async def test_retry_r12_accepts_valid_fields(monkeypatch):
    calls = install_complete_json(monkeypatch, {
        "imagination": "把这条口播搬到职场培训场景" + "，具体动作是先给结论再补一张对照表" * 2,
        "variants": [{"text": "改成面试场景"}, {"text": "改成带货场景"}, {"text": "改成课堂场景"}],
    })

    out = await s5._retry_r12_fields({"code": "aa.bb.cc", "name": "x", "ignored": 1}, ["R12 想象太短"], model="deepseek")

    assert set(out) == {"imagination", "variants"}
    assert len(out["variants"]) == 3
    msgs, kw = calls[0]
    assert kw["scene"] == "r12_retry"
    assert kw["array_keys"] == ["imagination", "variants"]
    assert "R12 想象太短" in msgs[1]["content"]
    # 只把白名单字段带给模型，别的字段不泄露
    assert "ignored" not in msgs[1]["content"]


async def test_retry_r12_returns_none_on_llm_error(monkeypatch):
    install_complete_json(monkeypatch, exc=RuntimeError("502"))
    assert await s5._retry_r12_fields({"code": "aa.bb.cc"}, ["R12"], model="deepseek") is None


async def test_retry_r12_returns_none_on_empty_payload(monkeypatch):
    install_complete_json(monkeypatch, {})
    assert await s5._retry_r12_fields({"code": "aa.bb.cc"}, ["R12"], model="deepseek") is None


async def test_retry_r12_rejects_short_imagination_and_duplicate_variants(monkeypatch):
    install_complete_json(monkeypatch, {
        "imagination": "太短",
        "variants": [{"text": "同一个方向"}, {"text": "同一个方向"}],
    })
    assert await s5._retry_r12_fields({"code": "aa.bb.cc"}, ["R12"], model="deepseek") is None


async def test_retry_r12_rejects_single_variant(monkeypatch):
    install_complete_json(monkeypatch, {"variants": [{"text": "只有一个方向"}]})
    assert await s5._retry_r12_fields({"code": "aa.bb.cc"}, ["R12"], model="deepseek") is None


async def test_r12_retry_skipped_without_r12_soft(monkeypatch):
    v = V(accepted=True, soft=["R3 时间不对"])
    called = install_complete_json(monkeypatch, {})

    accepted, out_v, values = await s5._r12_retry_and_validate(
        None, None, "ana", "deepseek", FakeValidator(), "lib_topic", "aa.bb.cc",
        {}, {"name": "x"}, v, [],
    )

    assert accepted is True and out_v is v and values == {"name": "x"}
    assert called == []


async def test_r12_retry_skipped_when_rejected(monkeypatch):
    v = V(accepted=False, soft=["R12 太短"], status="rejected")
    called = install_complete_json(monkeypatch, {})

    accepted, _, _ = await s5._r12_retry_and_validate(
        None, None, "ana", "deepseek", FakeValidator(), "lib_topic", "aa.bb.cc",
        {}, {}, v, [],
    )

    assert accepted is False
    assert called == []


async def test_r12_retry_success_flips_verdict(monkeypatch):
    install_complete_json(monkeypatch, {
        "imagination": "把这条内容迁移到职场培训" + "，先给结论再补对照表，最后留一个反例" * 2,
        "variants": [{"text": "面试场景版"}, {"text": "带货场景版"}],
    })
    validator = FakeValidator()
    validator.will("aa.bb.cc", V(accepted=True, soft=[]))

    v1 = V(accepted=False, soft=["R12 想象太短"])
    accepted, out_v, values = await s5._r12_retry_and_validate(
        None, None, "ana", "deepseek", validator, "lib_topic", "aa.bb.cc",
        {"code": "aa.bb.cc"}, {"name": "x"}, v1, [],
    )

    assert accepted is True and out_v.accepted is True
    assert "imagination" in values and len(values["variants"]) == 2


async def test_r12_retry_still_failing_keeps_original_verdict(monkeypatch):
    install_complete_json(monkeypatch, {
        "imagination": "把这条内容迁移到职场培训" + "，先给结论再补对照表，最后留一个反例" * 2,
        "variants": [{"text": "面试场景版"}, {"text": "带货场景版"}],
    })
    validator = FakeValidator()
    validator.will("aa.bb.cc", V(accepted=False, soft=["R12 还是短"]))

    v1 = V(accepted=False, soft=["R12 想象太短"])
    accepted, out_v, _ = await s5._r12_retry_and_validate(
        None, None, "ana", "deepseek", validator, "lib_topic", "aa.bb.cc",
        {"code": "aa.bb.cc"}, {"name": "x"}, v1, [],
    )

    assert accepted is False
    assert out_v is v1


# ---------------- R15 深度化 ----------------


DEEP_OK = {
    "mechanism": "当观众在前 3 秒听到与预期相反的结论时，会触发认知失调并停留求证，"
                 "注意力因此被强行拉回；该机制依赖结论足够具体且与人群痛点相关，"
                 "若结论本身模糊或与受众无关，则完全不成立。",
    "imagination": "把这套钩子迁移到职场培训开场：先用一句「加班越多产出越少」的反常识结论打断预期，"
                   "再补一张投入产出对照表，最后留一个反例让学员自查，学员留存和完播都会明显上升。",
    "variants": [
        {"text": "面试场景：先说结论再反问面试官，观察对方反应"},
        {"text": "带货场景：先拆错误用法再给正确步骤演示"},
    ],
}


async def test_deepen_accepts_valid_fields(monkeypatch):
    install_complete_json(monkeypatch, DEEP_OK)

    out = await s5._deepen_element({"code": "aa.bb.cc"}, ["R15 机制太浅"], {"目标人群": "新手"}, model="deepseek")

    assert set(out) == {"mechanism", "imagination", "variants"}


async def test_deepen_drops_shallow_mechanism(monkeypatch):
    payload = dict(DEEP_OK, mechanism="激发好奇心，吸引注意力。")
    install_complete_json(monkeypatch, payload)

    out = await s5._deepen_element({"code": "aa.bb.cc"}, ["R15"], {}, model="deepseek")

    assert "mechanism" not in out
    assert set(out) == {"imagination", "variants"}


async def test_deepen_drops_shallow_variants(monkeypatch):
    payload = dict(DEEP_OK, variants=[{"text": "太短"}, {"text": "还是太短"}])
    install_complete_json(monkeypatch, payload)

    out = await s5._deepen_element({"code": "aa.bb.cc"}, ["R15"], {}, model="deepseek")

    assert "variants" not in out


async def test_deepen_returns_none_on_error(monkeypatch):
    install_complete_json(monkeypatch, exc=RuntimeError("timeout"))
    assert await s5._deepen_element({"code": "aa.bb.cc"}, ["R15"], {}, model="deepseek") is None


# ---------------- L5 主链路 ----------------


async def test_l5_writes_topic_and_attaches_source(monkeypatch, db):
    a = build()
    install_layer(monkeypatch, per_key={"topics": [dict(TOPIC)]})

    lib_counts, combo, slots = await call(a, db)

    assert lib_counts["lib_topic"] == 1
    row = (await db.execute(select(M.LibTopic))).scalar_one()
    assert row.code == "topic.pain.abc"
    # 非法枚举回落默认值
    assert row.topic_type == "痛点型"
    assert row.value_type == "情绪"
    assert row.review_status == "accepted"
    assert row.quality_score == 7.5
    assert str(row.source_video_id) == str(a.video.id)

    ref = (await db.execute(select(M.RefElementSource))).scalar_one()
    assert ref.element_table == "lib_topic"
    assert ref.element_id == row.id
    assert ref.quote == "大家好"
    assert ref.source_platform == "bilibili"
    assert ref.source_sentence_id == a.sentence_rows[0].id

    # 没给 L6 数据 → 只留警告
    assert combo is None and slots == []
    assert "L6 未返回可用组合模板" in a.warnings[0]
    assert a.quality["L5"]["arrays"] == {
        "topics": 1, "hooks": 0, "copywriting": 0, "quotes": 0, "methods": 0,
    }
    assert a.counts["lib_hook"] == 0


async def test_l5_skips_invalid_code_and_unresolvable_source(monkeypatch, db):
    a = build()
    install_layer(monkeypatch, per_key={"topics": [
        dict(TOPIC, code="BAD CODE"),
        dict(TOPIC, code="topic.pain.bcd", source_line_no=None),
        dict(TOPIC, code="topic.pain.cde"),
    ]})

    await call(a, db)

    rows = (await db.execute(select(M.LibTopic))).scalars().all()
    assert [r.code for r in rows] == ["topic.pain.cde"]


async def test_l5_rejected_item_goes_to_verdicts_only(monkeypatch, db):
    a = build()
    a.validator.will("topic.pain.abc", V(accepted=False, soft=["R1 缺字段"]))
    install_layer(monkeypatch, per_key={"topics": [dict(TOPIC)]})

    lib_counts, _, _ = await call(a, db)

    assert lib_counts["lib_topic"] == 0
    assert (await db.execute(select(M.LibTopic))).scalars().all() == []
    assert any(item["accepted"] is False for item in a.verdicts)


async def test_l5_upsert_is_idempotent_per_video(monkeypatch, db):
    """同一个 code 第二次入库必须更新，不能变成两行。"""
    install_layer(monkeypatch, per_key={"topics": [dict(TOPIC)]})

    a1 = build()
    await call(a1, db)
    a2 = build()
    await call(a2, db)

    total = (await db.execute(select(func.count()).select_from(M.LibTopic))).scalar_one()
    assert total == 1


async def test_l5_partial_failure_recorded(monkeypatch, db):
    a = build()
    install_layer(monkeypatch, per_key={"topics": [dict(TOPIC)]}, fail_keys={"hooks"})

    await call(a, db)

    assert a.quality["L5"]["errors"] == ["钩子库：超时"]
    # 失败的分库不记数量
    assert a.quality["L5"]["arrays"] == {
        "topics": 1, "copywriting": 0, "quotes": 0, "methods": 0,
    }


async def test_l5_all_empty_still_commits_counts(monkeypatch, db):
    a = build()
    install_layer(monkeypatch)

    lib_counts, _, _ = await call(a, db)

    # 一个元素都没产出时 lib_counts 为空，但 counts 里六个键必须补 0
    assert lib_counts == {}
    for key in ("lib_topic", "lib_hook", "lib_copywriting", "lib_quote", "lib_method", "lib_combo", "lib_combo_slot"):
        assert a.counts[key] == 0


async def test_l5_r15_deepen_applied_on_accepted_item(monkeypatch, db):
    a = build()
    a.validator.will("topic.pain.abc", V(accepted=True, soft=["R15 机制太浅"]))
    install_complete_json(monkeypatch, DEEP_OK)
    install_layer(monkeypatch, per_key={"topics": [dict(TOPIC)]})

    await call(a, db)

    row = (await db.execute(select(M.LibTopic))).scalar_one()
    assert row.mechanism.startswith("当观众在前 3 秒")
    assert len(row.variants) == 2


async def test_l5_r12_retry_applied_before_write(monkeypatch, db):
    a = build()
    a.validator.will("topic.pain.abc", V(accepted=True, soft=["R12 想象太短"]), V(accepted=True))
    install_complete_json(monkeypatch, {
        "imagination": "迁移到职场培训场景" + "，先给结论再补对照表，最后留一个反例" * 2,
        "variants": [{"text": "面试场景版"}, {"text": "带货场景版"}],
    })
    install_layer(monkeypatch, per_key={"topics": [dict(TOPIC)]})

    await call(a, db)

    row = (await db.execute(select(M.LibTopic))).scalar_one()
    assert row.imagination.startswith("迁移到职场培训场景")
    assert len(row.variants) == 2


# ---------------- L6 组合模板 ----------------


COMBO = {
    "combo": {
        "code": "combo.hook.payoff",
        "name": "钩子-干货组合",
        "intent": "瞎写",
        "emotion_shape": "瞎写",
        "sequence_desc": "先抛问题再给结论",
        "core_idea_alignment": "反常识",
        "mechanism": "机制",
    },
    "emotion_curve": [[0.33, 8.0], [1.0, 5.0]],
    "slots": [
        {"segment_seq": 1, "slot_role": "固定", "method_code": "method.aaa.bbb",
         "expected_function": "抛问题", "position_ratio_start": 0.0},
        {"segment_seq": 2, "slot_role": "乱写", "method_code": "method.aaa.ccc",
         "expected_function": "给结论", "position_ratio_start": 0.1},
    ],
}


async def test_l6_builds_combo_and_contiguous_slots(monkeypatch, db):
    a = build()
    install_layer(monkeypatch, per_key={"topics": [dict(TOPIC)]}, l6=(True, COMBO, {"prompt_version": "v6"}))

    _, combo, slots = await call(a, db)

    assert combo is not None
    assert a.counts["lib_combo"] == 1
    assert a.counts["lib_combo_slot"] == 2
    assert a.quality["L6"]["prompt_version"] == "v6"

    # 槽位比例首尾相接、覆盖 [0,1]
    assert slots[0].position_ratio_start == 0.0
    assert slots[0].position_ratio_end == round(3000 / 9000, 4)
    assert slots[-1].position_ratio_end == 1.0
    assert abs(sum(s.duration_ratio for s in slots) - 1.0) < 1e-6
    assert [s.slot_role for s in slots] == ["固定", "可替换"]  # 非法角色回落
    # 枚举非法 → 回落 stats/默认
    assert combo.emotion_shape == "递进上升"
    assert combo.intent == "情绪共鸣"
    assert a.validator.r14, "R14 必须被调用"


async def test_l6_slot_uses_model_curve_when_length_matches(monkeypatch, db):
    a = build()
    install_layer(monkeypatch, per_key={}, l6=(True, COMBO, {}))

    _, combo, _ = await call(a, db)

    assert combo.emotion_curve == [[0.33, 8.0], [1.0, 5.0]]


async def test_l6_slot_curve_falls_back_to_emotion_grid(monkeypatch, db):
    combo = json.loads(json.dumps(COMBO))
    combo.pop("emotion_curve")
    a = build()
    install_layer(monkeypatch, per_key={}, l6=(True, combo, {}))

    _, out_combo, _ = await call(a, db)

    # 用段落结束时间在曲线上取点：3000ms → 8.0，9000ms → 3.0
    assert out_combo.emotion_curve == [[round(3000 / 9000, 4), 8.0], [1.0, 3.0]]


async def test_l6_unknown_segment_seq_falls_back_by_index(monkeypatch, db):
    combo = json.loads(json.dumps(COMBO))
    combo["slots"][1]["segment_seq"] = 99
    a = build()
    install_layer(monkeypatch, per_key={}, l6=(True, combo, {}))

    _, _, slots = await call(a, db)

    assert slots[1].position_ratio_end == 1.0


async def test_l6_rejected_combo_not_written(monkeypatch, db):
    a = build()
    a.validator.will("combo.hook.payoff", V(accepted=False, hard=["R14 槽位有缝隙"]))
    install_layer(monkeypatch, per_key={}, l6=(True, COMBO, {}))

    _, combo, _ = await call(a, db)

    assert combo is None
    assert (await db.execute(select(M.LibCombo))).scalars().all() == []
    assert a.counts["lib_combo"] == 0
    assert a.counts["lib_combo_slot"] == 0


async def test_l6_auto_code_when_model_code_invalid(monkeypatch, db):
    combo = json.loads(json.dumps(COMBO))
    combo["combo"]["code"] = "不是 code"
    a = build()
    install_layer(monkeypatch, per_key={}, l6=(True, combo, {}))

    _, out_combo, _ = await call(a, db)

    assert out_combo.code == f"combo.auto.{a.script.id.hex[:6]}"


async def test_l6_replaces_previous_slots_on_rerun(monkeypatch, db):
    install_layer(monkeypatch, per_key={}, l6=(True, COMBO, {}))
    a1 = build()
    _, combo1, _ = await call(a1, db)

    a2 = build(video=a1.video)  # 同一个视频重跑
    await call(a2, db)

    total = (await db.execute(select(func.count()).select_from(M.LibComboSlot))).scalar_one()
    assert total == 2  # 重跑只保留最新一轮槽位
    assert (await db.execute(select(func.count()).select_from(M.LibCombo))).scalar_one() == 1
    assert combo1 is not None


async def test_deepen_returns_none_on_empty_payload(monkeypatch):
    install_complete_json(monkeypatch, {})
    assert await s5._deepen_element({"code": "aa.bb.cc"}, ["R15"], {}, model="deepseek") is None


async def test_l5_keeps_original_values_when_deepen_fix_empty(monkeypatch, db):
    """R15 提了问题但模型没给出可用修复 → 原值落库，不能写空。"""
    a = build()
    a.validator.will("topic.pain.abc", V(accepted=True, soft=["R15 机制太浅"]))
    install_complete_json(monkeypatch, {})
    install_layer(monkeypatch, per_key={"topics": [dict(TOPIC)]})

    await call(a, db)

    row = (await db.execute(select(M.LibTopic))).scalar_one()
    assert row.mechanism == "机制"


async def test_l5_keeps_original_values_when_deepen_still_shallow(monkeypatch, db):
    a = build()
    a.validator.will("topic.pain.abc", V(accepted=True, soft=["R15 机制太浅"]), V(accepted=False, soft=["R15 还是浅"]))
    install_complete_json(monkeypatch, DEEP_OK)
    install_layer(monkeypatch, per_key={"topics": [dict(TOPIC)]})

    await call(a, db)

    row = (await db.execute(select(M.LibTopic))).scalar_one()
    assert row.mechanism == "机制"
    assert row.variants == []


async def test_l5_all_libraries_skip_bad_code_and_missing_source(monkeypatch, db):
    a = build()
    install_layer(monkeypatch, per_key={
        "hooks": [{"code": "BAD", "source_line_no": 1},
                  {"code": "hook.result.abc", "source_line_no": None}],
        "copywriting": [{"code": "BAD", "source_line_no": 1},
                        {"code": "copy.talk.abc", "source_line_no": None}],
        "quotes": [{"code": "BAD", "source_line_no": 1},
                   {"code": "quote.pain.abc", "source_line_no": None}],
        "methods": [{"code": "BAD", "source_line_no": 1},
                    {"code": "method.struct.abc", "source_line_no": None}],
    })

    lib_counts, _, _ = await call(a, db)

    assert lib_counts == {
        "lib_topic": 0, "lib_hook": 0, "lib_copywriting": 0, "lib_quote": 0, "lib_method": 0,
    }
    for table in (M.LibHook, M.LibCopywriting, M.LibQuote, M.LibMethod):
        assert (await db.execute(select(table))).scalars().all() == []


async def test_l5_rejected_items_in_every_library_only_go_to_verdicts(monkeypatch, db):
    a = build()
    for code in ("hook.result.abc", "copy.talk.abc", "quote.pain.abc", "method.struct.abc"):
        a.validator.will(code, V(accepted=False, soft=["R1 缺字段"]))
    install_layer(monkeypatch, per_key={
        "hooks": [{"code": "hook.result.abc", "source_line_no": 1}],
        "copywriting": [{"code": "copy.talk.abc", "source_line_no": 1}],
        "quotes": [{"code": "quote.pain.abc", "source_line_no": 1}],
        "methods": [{"code": "method.struct.abc", "source_line_no": 1}],
    })

    lib_counts, _, _ = await call(a, db)

    assert all(v == 0 for v in lib_counts.values())
    assert len([x for x in a.verdicts if x["accepted"] is False]) == 4
    for table in (M.LibHook, M.LibCopywriting, M.LibQuote, M.LibMethod):
        assert (await db.execute(select(table))).scalars().all() == []


async def test_r12_retry_keeps_values_when_fix_none(monkeypatch):
    install_complete_json(monkeypatch, {})
    v1 = V(accepted=True, soft=["R12 想象太短"])

    accepted, out_v, values = await s5._r12_retry_and_validate(
        None, None, "ana", "deepseek", FakeValidator(), "lib_topic", "aa.bb.cc",
        {"code": "aa.bb.cc"}, {"name": "x"}, v1, [],
    )

    assert accepted is True and out_v is v1
    assert values == {"name": "x"}


async def test_l5_writes_all_five_libraries_with_enum_fallback(monkeypatch, db):
    a = build()
    install_layer(monkeypatch, per_key={
        "topics": [dict(TOPIC)],
        "hooks": [{
            "code": "hook.result.first", "name": "结果前置", "source_line_no": 1,
            "hook_type": "瞎写", "position": "结尾",
        }],
        "copywriting": [{
            "code": "copy.talk.abc", "name": "口播句", "source_line_no": 1,
            "copy_type": "瞎写", "rhetoric": "瞎写",
        }],
        "quotes": [{
            "code": "quote.pain.abc", "text": "你以为的稳定其实最不稳定", "source_line_no": 1,
        }],
        "methods": [{
            "code": "method.struct.abc", "name": "先破后立", "source_line_no": 1,
            "category": "瞎写", "abstraction_level": "瞎写",
        }],
    })

    lib_counts, _, _ = await call(a, db)

    assert lib_counts == {
        "lib_topic": 1, "lib_hook": 1, "lib_copywriting": 1, "lib_quote": 1, "lib_method": 1,
    }
    hook = (await db.execute(select(M.LibHook))).scalar_one()
    assert hook.hook_type == "结果前置"
    assert hook.position == "前3秒"
    copy = (await db.execute(select(M.LibCopywriting))).scalar_one()
    assert copy.copy_type == "口播"
    assert copy.rhetoric == ""
    quote = (await db.execute(select(M.LibQuote))).scalar_one()
    assert quote.text == "你以为的稳定其实最不稳定"
    method = (await db.execute(select(M.LibMethod))).scalar_one()
    assert method.category == "结构"
    assert method.abstraction_level == "段落级"
    assert method.is_emergent == 0
    # 五个库各一条溯源，且都指向第 1 句
    refs = (await db.execute(select(M.RefElementSource).where(M.RefElementSource.element_table == "lib_hook"))).scalars().all()
    assert len(refs) == 1
    assert refs[0].source_sentence_id == a.sentence_rows[0].id
