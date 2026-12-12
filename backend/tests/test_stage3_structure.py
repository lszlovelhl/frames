"""L3 段落切分（stage3_structure）的行级契约。

这一层的失败方式都是「不报错但结构错」：段落按 start_ms 排序把叙事顺序打乱、
模型时间段自相矛盾、漏几句没人补、碎片段不合并、尾段丢了、seq 重编号撞唯一约束。
LLM、数据库、校验器全部打桩，句子与段落用真实结构。
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.services.three_layer.stages import stage3_structure as s3

SEG_TYPES = {"钩子", "铺垫", "冲突", "转折", "高潮", "干货", "CTA"}

# ---------------- 假对象 ----------------


class FakeDB:
    def __init__(self, delete_raises=False):
        self.added = []
        self.flushes = 0
        self.commits = 0
        self.deleted = []
        self.expunged = []
        self.delete_raises = delete_raises
        self._n = 0

    def add(self, obj):
        self._n += 1
        if getattr(obj, "id", None) is None:
            obj.id = f"row{self._n}"
        self.added.append(obj)

    async def flush(self):
        self.flushes += 1

    async def commit(self):
        self.commits += 1

    async def delete(self, obj):
        if self.delete_raises:
            raise RuntimeError("delete 失败")
        self.deleted.append(obj)

    def expunge(self, obj):
        self.expunged.append(obj)


class FakeVerdict:
    def __init__(self, label, accepted):
        self.label = label
        self.accepted = accepted

    def as_dict(self):
        return {"label": self.label, "accepted": self.accepted}


class FakeValidator:
    wl = {"seg_type": SEG_TYPES}

    def __init__(self, reject=()):
        self.reject = set(reject)
        self.calls = []

    def validate(self, row_type, row, *, label="", **kw):
        self.calls.append({"row_type": row_type, "row": dict(row), "label": label})
        return FakeVerdict(label, label not in self.reject)


def sentences(n=12, step=5000, dur=4000, pause_at=None):
    """默认 12 句、每句 5s 起 4s 长（句间 1s 间隔，不触发停顿切分）。"""
    out = []
    for i in range(1, n + 1):
        start = (i - 1) * step
        if pause_at and i >= pause_at:
            start += 3000
        out.append(
            {
                "seq": i,
                "start_ms": start,
                "end_ms": start + dur,
                "quote": f"这是第{i}句足够长的台词内容",
                "text": f"第{i}句",
                "emotion_intensity": 5.0 if i % 2 else 3.0,
            }
        )
    return out


def units_of(sents):
    return [{"start_ms": s["start_ms"], "end_ms": s["end_ms"]} for s in sents]


def seg(seq, f, t, **kw):
    base = {
        "seq": seq,
        "seg_type": "干货",
        "title": f"段{seq}",
        "line_from": f,
        "line_to": t,
        "purpose": "目" * 90,
        "summary": "概" * 60,
    }
    base.update(kw)
    return base


class Ctx:
    def __init__(self, **over):
        self.db = over.pop("db", None) or FakeDB()
        self.validator = over.pop("validator", None) or FakeValidator()
        self.warnings = over.pop("warnings", [])
        self.counts = over.pop("counts", {})
        self.quality = over.pop("quality", {})
        self.verdicts = over.pop("verdicts", [])
        self.reports = []
        self.layer_calls = []


async def run(ctx: Ctx, **over):
    sents = over.pop("sentences", None) or sentences()
    queue = over.pop("layer_results", None)
    sequence = over.pop("layer_sequence", None)
    db = ctx.db
    validator = ctx.validator

    async def report(layer, pct, msg):
        ctx.reports.append((layer, pct, msg))

    async def fake_layer(_db, **kw):
        ctx.layer_calls.append(kw)
        if sequence:
            return sequence[min(len(ctx.layer_calls), len(sequence)) - 1]
        return queue or (True, {"segments": [seg(1, 1, 4), seg(2, 5, 8), seg(3, 9, 12)]}, {})

    s3._run_layer = fake_layer  # type: ignore[assignment]
    kwargs = {
        "analysis_id": "a1",
        "duration_ms": 60000,
        "manifest": None,
        "data1": {"core_idea": "核心"},
        "transcript": "转写文本",
        "sentences": sents,
        "units": units_of(sents),
        "asr_count": len(sents),
        "bgm_ambience": False,
        "stats": {"baseline_intensity": 4.0},
        "curve": None,
        "model": "pro",
        "validator": validator,
        "quality": ctx.quality,
        "counts": ctx.counts,
        "warnings": ctx.warnings,
        "verdicts": ctx.verdicts,
        "report": report,
        "db": db,
        "video": SimpleNamespace(title="测试视频标题"),
        "script": SimpleNamespace(id="s1"),
    }
    kwargs.update(over)
    rows, of_line = await s3.run_stage3_structure(**kwargs)
    return rows, of_line


# ---------------- 纯函数：排序 + 时间重算 ----------------


def test_order_retime_按行号排序而不是按模型时间():
    rows = [
        SimpleNamespace(seq=1, start_sentence_seq=5, end_sentence_seq=8, start_ms=0, end_ms=4000),
        SimpleNamespace(seq=2, start_sentence_seq=1, end_sentence_seq=4, start_ms=0, end_ms=165000),
    ]
    sents = sentences()
    n = s3._order_and_retime_segments(rows, sents)
    assert [r.start_sentence_seq for r in rows] == [1, 5]
    # 两段都被模型时间覆盖成 0~165s，按口播句重算后各归各位
    assert (rows[0].start_ms, rows[0].end_ms) == (0, 19000)
    assert (rows[1].start_ms, rows[1].end_ms) == (20000, 39000)
    assert n == 2


def test_order_retime_纯画面段保留模型时间():
    rows = [SimpleNamespace(seq=1, start_sentence_seq=0, end_sentence_seq=0, start_ms=100, end_ms=900)]
    assert s3._order_and_retime_segments(rows, sentences()) == 0
    assert (rows[0].start_ms, rows[0].end_ms) == (100, 900)


def test_order_retime_时间段非法时不重算():
    rows = [SimpleNamespace(seq=1, start_sentence_seq=1, end_sentence_seq=2, start_ms=0, end_ms=0)]
    sents = [{"seq": 1, "start_ms": 5000, "end_ms": 5000}, {"seq": 2, "start_ms": 5000, "end_ms": 5000}]
    assert s3._order_and_retime_segments(rows, sents) == 0


def test_order_retime_跳过纯画面段标记():
    rows = [SimpleNamespace(seq=1, start_sentence_seq=10, end_sentence_seq=10, start_ms=45000, end_ms=49000)]
    setattr(rows[0], "_vision_only", True)
    sents = sentences()
    assert s3._order_and_retime_segments(rows, sents) == 0
    assert (rows[0].start_ms, rows[0].end_ms) == (45000, 49000)


def test_order_retime_时间已一致不算重算():
    rows = [SimpleNamespace(seq=1, start_sentence_seq=1, end_sentence_seq=4, start_ms=0, end_ms=19000)]
    assert s3._order_and_retime_segments(rows, sentences()) == 0


# ---------------- seq 两段式重编号 ----------------


async def test_renumber_先负值区再写正序():
    db = FakeDB()
    seen: list[list[int]] = []

    async def flush():
        seen.append([r.seq for r in rows])

    db.flush = flush
    rows = [SimpleNamespace(seq=1), SimpleNamespace(seq=2), SimpleNamespace(seq=3)]
    await s3._renumber_two_phase(db, rows)
    assert seen[0] == [-1001, -1002, -1003]  # 先整体挪到负值区，避开唯一约束瞬时冲突
    assert seen[1] == [1, 2, 3]
    assert [r.seq for r in rows] == [1, 2, 3]


# ---------------- 主干：模型分段直接落库 ----------------


async def test_正常分段落库且按行号锚定时间():
    ctx = Ctx()
    rows, of_line = await run(ctx)
    assert [r.start_sentence_seq for r in rows] == [1, 5, 9]
    assert [(r.start_ms, r.end_ms) for r in rows] == [(0, 19000), (20000, 39000), (40000, 59000)]
    assert ctx.counts["script_segment"] == 3
    assert ctx.quality["L3"] == {}
    assert ctx.db.commits >= 1
    assert of_line(6) is rows[1]
    assert of_line(999) is rows[-1]


async def test_段数不足触发自动重试并采用重试结果():
    ctx = Ctx()
    rows, _ = await run(
        ctx,
        layer_results=(True, {"segments": [seg(1, 1, 4)]}, {}),
        duration_ms=60000,
    )
    assert len(ctx.layer_calls) >= 1
    # 第二次调用带校验反馈
    assert any("校验反馈" in (c.get("user_text") or "") for c in ctx.layer_calls)
    assert ctx.quality.get("L3_retry", {}).get("retried") is True
    assert ctx.quality["L3_retry"]["first_count"] == 1


async def test_口播段过少触发细分重试():
    ctx = Ctx()
    # 第一次 3 段但只有 1 个口播段（其余是纯画面段），第一次调用返回 1 段触发段数重试
    # 第一次：段数够（3 段），但只有 1 段带口播行号 → 命中「口播段过少」
    first = (
        True,
        {
            "segments": [
                seg(1, 1, 12, seg_type="钩子"),
                seg(2, None, None, start_ms=59000, end_ms=59500),
                seg(3, None, None, start_ms=59500, end_ms=60000),
            ]
        },
        {},
    )
    second = (True, {"segments": [seg(1, 1, 4), seg(2, 5, 12)]}, {})
    rows, _ = await run(ctx, layer_sequence=[first, second], duration_ms=60000)
    assert "L3_retry2" in ctx.quality
    assert ctx.quality["L3_retry2"]["first_asr_seg_n"] == 1
    assert any("口播段过少" in m for _, _, m in ctx.reports)
    assert len(rows) >= 2


async def test_段数超上限只告警不截断():
    ctx = Ctx()
    many = [seg(i, 1, 2) for i in range(1, 16)]
    rows, _ = await run(ctx, layer_results=(True, {"segments": many}, {}), asr_count=0)
    assert any("超过上限" in w for w in ctx.warnings)


async def test_模型完全空返回时全片兜底为一段():
    ctx = Ctx()
    rows, _ = await run(ctx, layer_results=(True, {"segments": []}, {}), asr_count=0)
    assert len(rows) == 1
    assert rows[0].seg_type == "钩子"
    assert any("已按全片兜底" in w for w in ctx.warnings)


# ---------------- 分段质量：重建 / 修补 ----------------


async def test_行号全非法时按停顿确定性重建并补类型标题():
    ctx = Ctx()
    bad = [
        seg(1, "abc", "def"),
        seg(2, "abc", "def"),
        seg(3, "abc", "def"),
    ]
    sents = sentences(pause_at=3)  # 第 3 句前半段有 3s 停顿
    rows, _ = await run(ctx, layer_results=(True, {"segments": bad}, {}), sentences=sents, units=units_of(sents))
    assert len(rows) >= 2
    assert any("质量差" in w for w in ctx.warnings)
    assert any("兜底重建" in w for w in ctx.warnings)
    # 重建也必须给出合法类型和标题，不能全摊成「干货」
    assert all(r.seg_type in SEG_TYPES for r in rows)
    assert all(r.title for r in rows)
    assert rows[0].seg_type == "钩子"


async def test_漏覆盖几句走局部修补保留模型分段():
    ctx = Ctx()
    partial = [seg(1, 1, 4, seg_type="钩子"), seg(2, 8, 12, seg_type="CTA")]
    rows, _ = await run(ctx, layer_results=(True, {"segments": partial}, {}), asr_count=0)
    assert any("漏覆盖" in w for w in ctx.warnings)
    assert any("局部修补" in w for w in ctx.warnings)
    assert any("已按停顿补段（保留模型原有分段）" in w for w in ctx.warnings)
    # 5~7 句被补成一段，总段数变 3
    assert len(rows) == 3


async def test_段内跨长停顿走修补且不拆模型段():
    ctx = Ctx()
    sents = sentences(pause_at=3)
    segs = [seg(1, 1, 6), seg(2, 7, 12)]
    rows, _ = await run(ctx, layer_results=(True, {"segments": segs}, {}), sentences=sents, units=units_of(sents))
    assert any("跨越长停顿" in w for w in ctx.warnings)
    assert any("未拆分" in w for w in ctx.warnings)
    assert len(rows) == 2


# ---------------- L3b 段落扩写 ----------------


async def test_purpose_过短触发扩写并覆盖():
    ctx = Ctx()
    calls = []

    async def fake_json(messages, **kw):
        calls.append(kw)
        return [{"purpose": "扩" * 120, "summary": "扩" * 80}]

    s3.complete_json = fake_json  # type: ignore[assignment]
    short = [seg(1, 1, 4, purpose="短", summary="短"), seg(2, 5, 12)]
    rows, _ = await run(ctx, layer_results=(True, {"segments": short}, {}), asr_count=0)
    assert len(calls) == 1
    assert calls[0]["model"] == "flash"  # 扩容固定走免费档
    assert rows[0].purpose == "扩" * 120
    assert ctx.quality["L3b"]["expanded"] == 1


async def test_扩写返回更短不覆盖且失败计数():
    ctx = Ctx()

    async def fake_json(messages, **kw):
        raise RuntimeError("模型超时")

    s3.complete_json = fake_json  # type: ignore[assignment]
    short = [seg(1, 1, 12, purpose="短", summary="短")]
    rows, _ = await run(ctx, layer_results=(True, {"segments": short}, {}))
    assert ctx.quality["L3b"]["failed"] == 1
    assert rows[0].purpose == "短"
    assert not any("扩写" in w for w in ctx.warnings)  # 扩写失败只记日志，不污染 warning


# ---------------- 纯画面段 ----------------


async def test_纯画面段无口播锚点按时间落库并告警():
    ctx = Ctx()
    items = [
        seg(1, 1, 12),
        seg(2, None, None, start_ms=59000, end_ms=70000, seg_type="不存在的类型"),
    ]
    rows, _ = await run(ctx, layer_results=(True, {"segments": items}, {}), duration_ms=70000)
    assert len(rows) == 2
    assert rows[1].seg_type == "铺垫"  # 非法枚举回落
    assert (rows[1].start_ms, rows[1].end_ms) == (59000, 70000)
    assert any("纯画面段" in w for w in ctx.warnings)


async def test_纯画面段序号撞车自动顺延():
    ctx = Ctx()
    items = [
        seg(1, 1, 12),
        seg(1, None, None, start_ms=59000, end_ms=64000),  # 故意与上一段重号
        seg(1, None, None, start_ms=64000, end_ms=70000),
    ]
    rows, _ = await run(ctx, layer_results=(True, {"segments": items}, {}), duration_ms=70000)
    assert [r.seq for r in rows] == [1, 2, 3]


async def test_纯画面段结束时间不超过片长():
    ctx = Ctx()
    items = [seg(1, 1, 12), seg(2, None, None, start_ms=66000, end_ms=99999)]
    rows, _ = await run(ctx, layer_results=(True, {"segments": items}, {}), duration_ms=70000)
    assert rows[-1].end_ms == 70000


async def test_校验不收的段直接丢弃但留下裁决():
    ctx = Ctx(validator=FakeValidator())
    ctx.validator.reject = {"seg1:段1"}
    items = [seg(1, 1, 4), seg(2, 5, 12)]
    rows, _ = await run(ctx, layer_results=(True, {"segments": items}, {}), asr_count=0)
    assert len(rows) == 1
    assert len(ctx.verdicts) == 2
    assert ctx.verdicts[0]["accepted"] is False


# ---------------- 行号异常 / 重叠 ----------------


async def test_行号非法时由harness锚定到相邻句():
    ctx = Ctx()
    items = [seg(1, "abc", "abc", seg_type="钩子")]
    rows, _ = await run(ctx, layer_results=(True, {"segments": items}, {}), asr_count=0)
    assert rows
    assert any("行号非法" in w for w in ctx.warnings)
    assert rows[0].start_sentence_seq == 1


async def test_与上一段句子区间重叠时顺延到下一句():
    """重叠段前置句已被占了，harness 从上一段末句之后重新锚定，绝不产生重叠区间。"""
    ctx = Ctx()
    items = [seg(1, 1, 5), seg(2, 4, 12)]
    rows, _ = await run(ctx, layer_results=(True, {"segments": items}, {}))
    assert len(rows) == 2
    assert rows[1].start_sentence_seq == 6
    assert all(a.end_sentence_seq < b.start_sentence_seq for a, b in zip(rows, rows[1:]))


async def test_行号颠倒自动交换首末句():
    ctx = Ctx()
    items = [seg(1, 12, 1)]
    rows, _ = await run(ctx, layer_results=(True, {"segments": items}, {}))
    assert (rows[0].start_sentence_seq, rows[0].end_sentence_seq) == (1, 12)
    assert rows[0].start_ms < rows[0].end_ms


# ---------------- 兜底补尾段 / 碎片合并 ----------------


async def test_口播结束后自动补纯画面尾段():
    ctx = Ctx()
    sents = sentences(n=10)
    rows, _ = await run(
        ctx,
        layer_results=(True, {"segments": [seg(1, 1, 4), seg(2, 5, 10)]}, {}),
        sentences=sents,
        units=units_of(sents),
        duration_ms=60000,
    )
    assert len(rows) == 3
    assert rows[-1].end_ms == 60000
    assert rows[-1].seg_type == "干货"
    assert any("自动补纯画面段" in w for w in ctx.warnings)


async def test_尾段差不到3秒不补():
    ctx = Ctx()
    sents = sentences(n=10)
    rows, _ = await run(
        ctx,
        layer_results=(True, {"segments": [seg(1, 1, 4), seg(2, 5, 10)]}, {}),
        sentences=sents,
        units=units_of(sents),
        duration_ms=51000,
    )
    assert len(rows) == 2


async def test_单句碎片段并入上一段并从库删除():
    ctx = Ctx()
    sents = sentences(n=3)
    items = [seg(1, 1, 2), seg(2, 3, 3)]
    rows, _ = await run(
        ctx,
        layer_results=(True, {"segments": items}, {}),
        sentences=sents,
        units=units_of(sents),
        asr_count=0,
        duration_ms=14000,
    )
    assert len(rows) == 1
    assert rows[0].end_sentence_seq == 3
    assert ctx.db.deleted
    assert any("合并碎片段" in w for w in ctx.warnings)


async def test_碎片段删除失败退回_expunge():
    ctx = Ctx(db=FakeDB(delete_raises=True))
    sents = sentences(n=3)
    items = [seg(1, 1, 2), seg(2, 3, 3)]
    rows, _ = await run(
        ctx,
        layer_results=(True, {"segments": items}, {}),
        sentences=sents,
        units=units_of(sents),
        asr_count=0,
        duration_ms=14000,
    )
    assert len(rows) == 1
    assert ctx.db.expunged  # 避免 session 残留导致 commit 时 UNIQUE 冲突


async def test_碎片段有停顿间隙时不合并():
    ctx = Ctx()
    sents = sentences(n=3)
    sents[2]["start_ms"] += 5000  # 第 3 句与第 2 句之间拉开 >1.5s，不算碎片可并
    sents[2]["end_ms"] += 5000
    items = [seg(1, 1, 2), seg(2, 3, 3)]
    rows, _ = await run(
        ctx,
        layer_results=(True, {"segments": items}, {}),
        sentences=sents,
        units=units_of(sents),
        asr_count=0,
        duration_ms=19000,
    )
    assert len(rows) == 2


# ---------------- BGM / 氛围型 ----------------


async def test_bgm_型用画面场景分段不调模型():
    ctx = Ctx()
    manifest = {
        "duration_ms": 12000,
        "scenes": [
            {"start_ms": 0, "end_ms": 6000, "subject": "咖啡店门头", "action": "推门进入"},
            {"start_ms": 6000, "end_ms": 12000, "subject": "咖啡拉花", "action": "特写"},
        ],
    }
    rows, _ = await run(
        ctx,
        bgm_ambience=True,
        manifest=manifest,
        sentences=[],
        units=[],
        asr_count=0,
        duration_ms=12000,
    )
    assert ctx.layer_calls == []
    assert len(rows) == 2
    assert rows[-1].seg_type == "高潮"
    assert ctx.quality["L3"]["skipped"] == "bgm_ambience"
    assert any(p == 62 for _, p, _ in ctx.reports)


async def test_bgm_型无场景时用标题兜底一段():
    ctx = Ctx()
    rows, _ = await run(
        ctx, bgm_ambience=True, manifest={}, sentences=[], units=[], asr_count=0, duration_ms=8000
    )
    assert len(rows) == 1
    assert rows[0].start_ms == 0
    assert rows[0].end_ms == 8000


async def test_bgm_峰值按情绪曲线重算():
    ctx = Ctx()
    curve = SimpleNamespace(intensity_series=json.dumps([[0, 4.0], [12000, 8.0]]))
    manifest = {
        "duration_ms": 12000,
        "scenes": [
            {"start_ms": 0, "end_ms": 6000, "subject": "开场"},
            {"start_ms": 6000, "end_ms": 12000, "subject": "高潮"},
        ],
    }
    rows, _ = await run(
        ctx,
        bgm_ambience=True,
        manifest=manifest,
        curve=curve,
        sentences=[],
        units=[],
        asr_count=0,
        duration_ms=12000,
    )
    assert rows[0].emotion_peak == pytest.approx(3.4)
    assert rows[1].emotion_peak == pytest.approx(8.0)


async def test_bgm_曲线是坏_json时保持原值():
    ctx = Ctx()
    curve = SimpleNamespace(intensity_series="[坏掉的")
    manifest = {"duration_ms": 12000, "scenes": [{"start_ms": 0, "end_ms": 6000, "subject": "开场"}]}
    rows, _ = await run(
        ctx,
        bgm_ambience=True,
        manifest=manifest,
        curve=curve,
        sentences=[],
        units=[],
        asr_count=0,
        duration_ms=12000,
    )
    assert rows[0].emotion_peak == 4.0


async def test_bgm_曲线是历史整串塞第一项的写法也能解析():
    ctx = Ctx()
    curve = SimpleNamespace(intensity_series=[json.dumps([[0, 4.0], [12000, 8.0]])])
    manifest = {"duration_ms": 12000, "scenes": [{"start_ms": 0, "end_ms": 12000, "subject": "开场"}]}
    rows, _ = await run(
        ctx,
        bgm_ambience=True,
        manifest=manifest,
        curve=curve,
        sentences=[],
        units=[],
        asr_count=0,
        duration_ms=12000,
    )
    # 单段：两个采样点都落在段内 → base=6，唯一段系数 0.85
    assert rows[0].emotion_peak == pytest.approx(5.1)


async def test_bgm_曲线是整串_json_字符串时也能解析():
    ctx = Ctx()
    curve = SimpleNamespace(intensity_series=json.dumps([[0, 4.0], [12000, 8.0]]))
    manifest = {"duration_ms": 12000, "scenes": [{"start_ms": 0, "end_ms": 12000, "subject": "开场"}]}
    rows, _ = await run(
        ctx,
        bgm_ambience=True,
        manifest=manifest,
        curve=curve,
        sentences=[],
        units=[],
        asr_count=0,
        duration_ms=12000,
    )
    assert rows[0].emotion_peak == pytest.approx(5.1)


# ---------------- 收尾：全丢 / 下限告警 ----------------


async def test_全部段被拒后抛流水线中断():
    ctx = Ctx()
    ctx.validator.reject = {"seg1:段1", "seg2:段2", "seg3:段3"}
    with pytest.raises(s3._PipelineAbort):
        await run(ctx)


async def test_落库段数低于下限只告警():
    ctx = Ctx()
    items = [seg(1, 1, 4), seg(2, 5, 12)]
    await run(ctx, layer_results=(True, {"segments": items}, {}), asr_count=0)
    assert any("低于契约下限" in w for w in ctx.warnings)
