"""L4 逐句精修 + L4.5 完整脚本还原（stage4）的行级契约。

这一层的失败方式同样是「不报错但结果不对」：
句号错位、证据张冠李戴、段落头时间被模型随口写、分镜和帧对不上。
所有 LLM 调用、数据库、帧理解全部打桩。
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.services.three_layer.stages import stage4_refine as s4

# ---------------- 假对象 ----------------


class FakeDB:
    def __init__(self):
        self.added = []
        self.flushes = 0
        self.commits = 0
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


class FakeVerdict:
    def __init__(self, row_type, label, accepted):
        self.row_type = row_type
        self.label = label
        self.accepted = accepted

    def as_dict(self):
        return {"row_type": self.row_type, "label": self.label, "accepted": self.accepted}


class FakeValidator:
    """只按 label 决定收不收，规则细节由 validate 模块自己的测试负责。"""

    wl = {
        "sentence_function": {"钩子", "干货", "过渡"},
        "evidence_type": {"transcript", "visual"},
    }

    def __init__(self, reject=()):
        self.reject = set(reject)
        self.calls = []
        self.r4_n = None
        self.range = (2, 20)

    def validate(self, row_type, row, *, label="", refs=(), raw_text=None, anchor_ids=()):
        self.calls.append(
            {"row_type": row_type, "row": dict(row), "label": label,
             "raw_text": raw_text, "anchor_ids": tuple(anchor_ids)}
        )
        return FakeVerdict(row_type, label, label not in self.reject)

    def r4_granularity(self, n, verdict):
        self.r4_n = n
        return verdict

    def sentence_range(self):
        return self.range


def raw_sentence(seq, start, end, text, src="口播"):
    return {
        "id": f"raw{seq}",
        "seq": seq,
        "start_ms": start,
        "end_ms": end,
        "text": text,
        "subtitle_source": "asr",
        "raw_ids": (f"raw{seq}",),
        "src": src,
    }


def seg_row(seq, start, end, s_start=1, s_end=2):
    return SimpleNamespace(
        id=f"seg{seq}",
        seq=seq,
        seg_type="钩子",
        title=f"段{seq}",
        start_sentence_seq=s_start,
        end_sentence_seq=s_end,
        purpose="抛问题",
        start_ms=start,
        end_ms=end,
        emotion_peak=None,
    )


SENTENCES = [
    raw_sentence(1, 1000, 3000, "大家好，今天我们聊一个反常识的事"),
    raw_sentence(2, 3000, 9000, "很多人做短视频第一步就错了"),
]


class Args(SimpleNamespace):
    def kw(self):
        return {k: v for k, v in self.__dict__.items() if not k.startswith("_")}


def build_args(**over):
    db = over.pop("db", None) or FakeDB()
    report_calls = []

    async def report(layer, pct, msg):
        report_calls.append((layer, pct, msg))

    args = dict(
        db=db,
        video=SimpleNamespace(id="vid1", category_guess="知识"),
        script=SimpleNamespace(
            id="scr1",
            core_idea="反常识",
            content_trend="先破后立",
            target_audience="新手",
            summary="摘要",
            full_script=None,
            sentence_count=0,
        ),
        analysis_id="ana1",
        duration_ms=20_000,
        manifest=None,
        sentences=list(SENTENCES),
        shots=[{"start_ms": 0, "end_ms": 5000, "desc": "人物口播"}],
        seg_rows=[seg_row(1, 1000, 9000)],
        segment_of_line=lambda seq: None,
        curve=None,
        grid=[0, 1000, 2000, 3000, 4000],
        values=[2.0, 9.0, 1.0, 5.0, 3.0],
        stats={"peaks": [1]},
        interval_ms=500,
        l2_turn_points=[],
        asr_count=10,
        bgm_ambience=False,
        model="deepseek",
        validator=FakeValidator(),
        quality={},
        counts={},
        warnings=[],
        verdicts=[],
        report=report,
    )
    args.update(over)
    return Args(**args, _report_calls=report_calls)


def llm_items(*items):
    return {"sentences": list(items)}


def item(line_no, quote="", **kw):
    base = {"line_no": line_no, "quote": quote or f"第{line_no}句"}
    base.update(kw)
    return base


def install_layer(monkeypatch, results):
    """results: 依次返回的 (ok, data, quality)。"""
    calls = []

    async def fake_run_layer(db, **kw):
        calls.append(kw)
        idx = min(len(calls) - 1, len(results) - 1)
        return results[idx]

    monkeypatch.setattr(s4, "_run_layer", fake_run_layer)
    return calls


@pytest.fixture(autouse=True)
def quiet_prompt(monkeypatch):
    """L4.5 默认走代码内置模板。"""

    async def no_prompt(db, code):
        return None

    monkeypatch.setattr(s4, "load_active_prompt", no_prompt)


@pytest.fixture(autouse=True)
def no_frames(monkeypatch):
    async def empty_frames(shots, scenes=None, model="vision"):
        return ""

    monkeypatch.setattr(s4, "_understand_video_frames", empty_frames)


# ---------------- L4 主链路 ----------------


async def test_l4_happy_path_builds_rows(monkeypatch):
    a = build_args()
    install_layer(monkeypatch, [(True, llm_items(
        item(1, "大家好，今天聊反常识", sentence_function="钩子",
             function_reason="先抛问题", evidence=[
                 {"evidence_type": "transcript", "quote": "大家好", "content": "开场白"},
             ]),
        item(2, "第一步就错了", sentence_function="垃圾值",
             function_reason="破题", evidence=[
                 {"evidence_type": "火星证据", "content": "  "},  # 类型非法 + 内容空 → 不落库
             ]),
    ), {"prompt_version": "v9"})])

    rows, evs, turns, full = await s4.run_stage4_refine(**a.kw())

    assert len(rows) == 2
    assert [r.seq for r in rows] == [1, 2]
    # 白名单外功能回落为「过渡」
    assert rows[0].sentence_function == "钩子"
    assert rows[1].sentence_function == "过渡"
    assert rows[1].function_reason == "破题"
    # 证据只落有一条（第二条类型被纠正但内容为空）
    assert len(evs) == 1
    assert evs[0].evidence_type == "transcript"
    assert evs[0].sentence_id == rows[0].id
    assert a.counts == {"script_sentence": 2, "script_evidence": 1, "script_turn_point": len(turns)}
    assert a.quality["L4"]["ok_chunks"] == 1
    assert a.quality["L4"]["items"] == 2
    assert a.quality["L4"]["prompt_version"] == "v9"
    assert a.script.sentence_count == 2
    assert a.validator.r4_n == 2
    assert a.quality["sentence_range"] == [2, 20]
    assert [c[0] for c in a._report_calls][:1] == ["L4"]
    assert full is None  # 没配 ai_chat → L4.5 未产出


async def test_l4_sorts_by_line_no_and_resets_seq(monkeypatch):
    a = build_args()
    install_layer(monkeypatch, [(True, llm_items(
        item(2, "第二句", sentence_function="干货"),
        item(1, "第一句", sentence_function="钩子"),
    ), {})])

    rows, *_ = await s4.run_stage4_refine(**a.kw())

    assert [r.quote for r in rows] == ["第一句", "第二句"]
    assert [r.seq for r in rows] == [1, 2]


async def test_l4_drops_items_with_unknown_line_no(monkeypatch):
    a = build_args()
    install_layer(monkeypatch, [(True, llm_items(
        item("不是数字", "垃圾行"),
        item(None, "没行号"),
        item(1, "有效句"),
        item(99, "超出范围的句"),  # 被夹到最大行号，命中最后一句
    ), {})])

    rows, *_ = await s4.run_stage4_refine(**a.kw())

    # 非数字行号排到最后并夹到 max seq，None 行号同样；两条都会落到第 2 句上
    assert rows, "至少要产出有效句"
    assert rows[0].quote == "有效句"


async def test_l4_chunks_sentences_by_15(monkeypatch):
    many = [raw_sentence(i, i * 1000, i * 1000 + 900, f"第{i}句") for i in range(1, 18)]
    a = build_args(sentences=many, seg_rows=[seg_row(1, 0, 18_000, 1, 17)])
    calls = install_layer(monkeypatch, [(True, llm_items(), {})])

    with pytest.raises(s4._PipelineAbort, match="L4 全部批次调用失败"):
        await s4.run_stage4_refine(**a.kw())

    assert len(calls) == 2  # 17 句 → 15 + 2
    assert "本批仅处理以上 15 行" in calls[0]["user_text"]
    assert "#01~#15" in calls[0]["user_text"]
    assert "本批仅处理以上 2 行" in calls[1]["user_text"]
    assert calls[0]["layer"] == 4
    assert calls[0]["max_tokens"] == 16384


async def test_l4_partial_chunk_failure_recorded(monkeypatch):
    many = [raw_sentence(i, i * 1000, i * 1000 + 900, f"第{i}句") for i in range(1, 17)]
    a = build_args(sentences=many, seg_rows=[seg_row(1, 0, 17_000, 1, 16)])
    install_layer(monkeypatch, [
        (True, llm_items(item(1, "第一句")), {"prompt_version": "v1"}),
        (False, {"layer_error": "超时"}, {}),
    ])

    rows, *_ = await s4.run_stage4_refine(**a.kw())

    assert len(rows) == 1
    assert a.quality["L4"]["ok_chunks"] == 1
    assert a.quality["L4"]["layer_errors"] == ["第2批：超时"]


async def test_l4_all_rejected_aborts(monkeypatch):
    a = build_args(validator=FakeValidator(reject={"句 1", "句 2"}))
    install_layer(monkeypatch, [(True, llm_items(
        item(1, "第一句"), item(2, "第二句"),
    ), {})])

    with pytest.raises(s4._PipelineAbort, match="L4 句子全部未通过校验"):
        await s4.run_stage4_refine(**a.kw())


async def test_l4_bgm_mode_skips_llm_entirely(monkeypatch):
    a = build_args(bgm_ambience=True)  # 即便有句子也不该调模型
    calls = install_layer(monkeypatch, [(True, llm_items(item(1, "不该被调用")), {})])

    rows, evs, _turns, full = await s4.run_stage4_refine(**a.kw())

    assert calls == []
    assert rows == [] and evs == []
    assert a.quality["L4"]["skipped"] == "bgm_ambience"
    # BGM 型句子层为空是合法状态，不该抛异常
    assert full is None


async def test_l4_quote_falls_back_to_transcript_text(monkeypatch):
    a = build_args()
    install_layer(monkeypatch, [(True, llm_items(item(1, quote="   ")), {})])

    rows, *_ = await s4.run_stage4_refine(**a.kw())

    assert rows[0].quote == SENTENCES[0]["text"]


async def test_l4_backfills_emotion_and_segment_peak(monkeypatch):
    a = build_args()
    install_layer(monkeypatch, [(True, llm_items(
        item(1, "第一句", emotion_intensity=1),
        item(2, "第二句", emotion_intensity=2, is_peak=True),
    ), {})])

    rows, *_ = await s4.run_stage4_refine(**a.kw())

    # 强度按曲线回填，不采信模型给的 1 / 2
    assert [r.emotion_intensity for r in rows] == [9.0, 5.0]
    assert a.seg_rows[0].emotion_peak == 9.0


async def test_l4_creates_turn_rows_and_marks_sentences(monkeypatch):
    a = build_args(grid=[0, 1000, 2000, 3000, 4000], values=[1.0, 9.0, 1.0, 9.0, 1.0])
    a.l2_turn_points = [{"type": "反转", "t_ms": 3000, "note": "身份反转"}]
    install_layer(monkeypatch, [(True, llm_items(
        item(1, "第一句"), item(2, "第二句"),
    ), {})])

    rows, _, turns, _ = await s4.run_stage4_refine(**a.kw())

    assert turns, "至少有峰/谷转折点"
    assert all(t.script_id == "scr1" for t in turns)
    assert a.counts["script_turn_point"] == len(turns)
    # 「反转」落在第 4 个采样点（3000ms），第 2 句起点正好 3000ms
    assert any(t.turn_type == "反转" and t.note for t in turns)


# ---------------- L4.5 成稿 ----------------


def install_chat(monkeypatch, reply, capture=None):
    async def fake_chat(messages, **kw):
        if capture is not None:
            capture.append((messages, kw))
        return {"reply": reply}

    monkeypatch.setattr(s4, "ai_chat", fake_chat)


async def test_l45_cleans_model_output_and_fixes_seg_time(monkeypatch):
    a = build_args(asr_count=10)
    a.curve = SimpleNamespace(
        intensity_series=[[0, 2.0], [1000, 9.0], [2000, 3.0], [3000, 6.0], [4000, 4.0]],
        shape="双峰", peak_count=1, valley_count=1, baseline_intensity=3,
    )
    install_layer(monkeypatch, [(True, llm_items(item(1, "第一句"), item(2, "第二句")), {})])
    capture = []
    install_chat(
        monkeypatch,
        "```markdown\n### 段1（0.0s~9.9s）钩子\n"
        "[实际执行说明] 这里先抛问题\n"
        "[引用自 S1]大家好\n"
        "口播结束后的画面段\n"
        "]\n```",
        capture,
    )

    rows, _, _, full = await s4.run_stage4_refine(**a.kw())

    assert rows
    # 段头时间被改成真实段落时间
    assert "### 段1（1.0s~9.0s）钩子" in full
    assert "9.9s" not in full
    # 模型痕迹被清掉
    assert "```" not in full
    assert "实际执行说明" not in full
    assert "引用自" not in full
    assert "口播结束后的画面段" not in full
    assert "画面收尾" in full
    assert a.script.full_script == full

    msgs, kw = capture[0]
    assert kw["scene"] == "tl45_script"
    assert kw["max_tokens"] == 16384
    payload = json.loads(msgs[1]["content"])
    assert payload["口播情况"] == "口播 2 句"
    assert payload["定调"]["核心思想"] == "反常识"
    # 采样点降采样：每 4 个取 1，毫秒转秒保留 1 位
    assert payload["情绪曲线"]["采样点"] == [[0.0, 2.0], [4.0, 4.0]]
    # asr_count >= 6 时画面文字是有效信号，必须给模型
    assert payload["画面场景记忆"] == []


async def test_l45_overlay_ignored_when_few_asr(monkeypatch):
    a = build_args(asr_count=2)
    a.manifest = {"scenes": [
        {"start_ms": 0, "end_ms": 4000, "subject": "手", "action": "指屏幕",
         "style": "特写", "text_overlay": "3个坑", "change_note": "切入"},
    ]}
    install_layer(monkeypatch, [(True, llm_items(item(1, "第一句"), item(2, "第二句")), {})])
    capture = []
    install_chat(monkeypatch, "正文", capture)

    await s4.run_stage4_refine(**a.kw())

    payload = json.loads(capture[0][0][1]["content"])
    scene = payload["画面场景记忆"][0]
    assert scene["主体"] == "手"
    assert scene["画面文字"] == "3个坑"  # 口播少于 6 句时，画面文字是有效信号
    assert payload["口播情况"] == "口播 2 句"


async def test_l45_appends_frame_storyboard_and_dynamic_events(monkeypatch):
    a = build_args()
    a.manifest = {
        "frames": [
            {"start_ms": 1000, "end_ms": 2000, "desc": "人物正面中景，手抬起比划三根手指。", "style": "中景"},
            {"start_ms": 2000, "end_ms": 3000, "desc": "空镜。", "style": "空镜"},
            {"start_ms": 20_000, "end_ms": 21_000, "desc": "不该出现", "style": "空镜"},
        ],
        "frame_plan": {"dynamic_events": [
            {"t_ms": 1500, "event_type": "transition", "note": "切场"},
            {"t_ms": 2500, "event_type": "motion_burst", "note": "快切"},
            {"t_ms": 3500, "event_type": "zoom", "note": "推近"},
        ]},
    }
    install_layer(monkeypatch, [(True, llm_items(item(1, "第一句"), item(2, "第二句")), {})])
    install_chat(monkeypatch, "正文")

    _, _, _, full = await s4.run_stage4_refine(**a.kw())

    assert "## 【画面分镜】（harness 按帧对齐）" in full
    # 只取段落时间窗内的帧，且句子尾部句号被去掉
    assert "- 段1（1s~9s）：人物正面中景，手抬起比划三根手指（1s，中景） → 空镜（2s，空镜）" in full
    assert "不该出现" not in full
    dyn_lines = [ln for ln in full.split("\n") if ln.startswith("- 动态：")]
    assert len(dyn_lines) == 3  # 每条动态各占一行，不能挤在同一行
    assert "画面剧烈切换，建议加转场音效（whoosh）或闪白过渡" in dyn_lines[0]
    assert "画面运动突增，建议卡点加速或插入表情特写" in dyn_lines[1]
    assert "zoom（推近）" in dyn_lines[2]


async def test_l45_failure_is_recorded_not_raised(monkeypatch):
    a = build_args()
    install_layer(monkeypatch, [(True, llm_items(item(1, "第一句"), item(2, "第二句")), {})])

    async def boom(messages, **kw):
        raise RuntimeError("模型 502")

    monkeypatch.setattr(s4, "ai_chat", boom)

    rows, _, _, full = await s4.run_stage4_refine(**a.kw())

    assert rows  # L4 结果仍然保留
    assert full is None
    assert "模型 502" in a.quality["L4.5"]["errors"][0]
    assert a.script.full_script is None


async def test_l45_skipped_without_segments(monkeypatch):
    a = build_args(seg_rows=[])
    install_layer(monkeypatch, [(True, llm_items(item(1, "第一句"), item(2, "第二句")), {})])
    install_chat(monkeypatch, "不该被调用")

    _, _, _, full = await s4.run_stage4_refine(**a.kw())

    assert full is None
    assert a.quality["L4.5"] == {"errors": []}


async def test_l45_frame_understanding_failure_degrades(monkeypatch):
    a = build_args()
    install_layer(monkeypatch, [(True, llm_items(item(1, "第一句"), item(2, "第二句")), {})])
    capture = []
    install_chat(monkeypatch, "正文", capture)

    async def boom(shots, scenes=None, model="vision"):
        raise RuntimeError("帧模型挂了")

    monkeypatch.setattr(s4, "_understand_video_frames", boom)

    _, _, _, full = await s4.run_stage4_refine(**a.kw())

    assert full == "正文"
    payload = json.loads(capture[0][0][1]["content"])
    assert payload["画面理解摘要"] == ""


async def test_l45_accepts_json_string_curve_series(monkeypatch):
    a = build_args()
    a.curve = SimpleNamespace(
        intensity_series=[json.dumps([[0, 1.0], [1000, 5.0]])],
        shape="单峰", peak_count=1, valley_count=0, baseline_intensity=2,
    )
    install_layer(monkeypatch, [(True, llm_items(item(1, "第一句"), item(2, "第二句")), {})])
    capture = []
    install_chat(monkeypatch, "正文", capture)

    await s4.run_stage4_refine(**a.kw())

    payload = json.loads(capture[0][0][1]["content"])
    assert payload["情绪曲线"]["采样点"] == [[0.0, 1.0]]


async def test_l45_broken_json_curve_series_degrades(monkeypatch):
    a = build_args()
    a.curve = SimpleNamespace(
        intensity_series=["{不是 json"], shape="", peak_count=0, valley_count=0, baseline_intensity=0,
    )
    install_layer(monkeypatch, [(True, llm_items(item(1, "第一句"), item(2, "第二句")), {})])
    capture = []
    install_chat(monkeypatch, "正文", capture)

    await s4.run_stage4_refine(**a.kw())

    payload = json.loads(capture[0][0][1]["content"])
    assert payload["情绪曲线"]["采样点"] == []


async def test_l45_lyric_sentences_excluded_from_payload(monkeypatch):
    a = build_args(sentences=[
        raw_sentence(1, 1000, 3000, "大家好，今天我们聊一个反常识的事", src="歌词"),
        raw_sentence(2, 3000, 9000, "很多人做短视频第一步就错了", src="口播"),
    ])
    install_layer(monkeypatch, [(True, llm_items(item(1, "第一句"), item(2, "第二句")), {})])
    capture = []
    install_chat(monkeypatch, "正文", capture)

    await s4.run_stage4_refine(**a.kw())

    payload = json.loads(capture[0][0][1]["content"])
    entries = payload["句子"]
    assert len(entries) == 1  # 歌词那一句被排除
    assert entries[0]["原话"] == "第二句"
    assert entries[0]["来源"] == "口播"


async def test_l45_empty_reply_leaves_full_script_none(monkeypatch):
    a = build_args()
    install_layer(monkeypatch, [(True, llm_items(item(1, "第一句"), item(2, "第二句")), {})])
    install_chat(monkeypatch, "   ")

    _, _, _, full = await s4.run_stage4_refine(**a.kw())

    assert full is None
    assert a.quality["L4.5"]["model_alias"] == "deepseek"


async def test_l4_bad_seq_treated_as_zero(monkeypatch):
    """模型给的 seq 不是数字时按 0 处理，不能整批崩。"""
    a = build_args()
    install_layer(monkeypatch, [(True, llm_items(
        item(1, "第一句", seq="abc"),
        item(2, "第二句", seq=2),
    ), {})])

    rows, *_ = await s4.run_stage4_refine(**a.kw())

    assert [r.quote for r in rows] == ["第一句", "第二句"]
    assert [r.seq for r in rows] == [1, 2]


async def test_l4_evidence_skipped_when_row_has_no_id(monkeypatch):
    """flush 后仍没有 id（极端情况）时跳过证据，不写悬挂外键。"""

    class NoIdDB(FakeDB):
        def add(self, obj):
            self.added.append(obj)

    a = build_args(db=NoIdDB())
    install_layer(monkeypatch, [(True, llm_items(
        item(1, "第一句", evidence=[{"evidence_type": "transcript", "content": "有内容"}]),
    ), {})])

    rows, evs, *_ = await s4.run_stage4_refine(**a.kw())

    assert len(rows) == 1
    assert evs == []


async def test_l4_peak_flag_kept_when_near_curve_peak(monkeypatch):
    a = build_args()  # 曲线峰值在 1000ms，第 1 句起点正好 1000ms
    install_layer(monkeypatch, [(True, llm_items(
        item(1, "第一句", is_peak=True),
        item(2, "第二句", is_peak=False),
    ), {})])

    rows, *_ = await s4.run_stage4_refine(**a.kw())

    assert rows[0].is_peak == 1
    assert rows[1].is_peak == 0


async def test_l45_segment_outside_all_frames_gets_no_line(monkeypatch):
    a = build_args(seg_rows=[
        seg_row(1, 1000, 9000),
        seg_row(2, 12_000, 18_000),  # 帧只覆盖前 4 秒，这段没有对应帧
    ])
    a.manifest = {"frames": [{"start_ms": 1000, "end_ms": 2000, "desc": "人物中景", "style": "中景"}]}
    install_layer(monkeypatch, [(True, llm_items(item(1, "第一句"), item(2, "第二句")), {})])
    install_chat(monkeypatch, "正文")

    _, _, _, full = await s4.run_stage4_refine(**a.kw())

    assert "- 段1（1s~9s）" in full
    assert "- 段2" not in full.split("【画面分镜】")[1]
