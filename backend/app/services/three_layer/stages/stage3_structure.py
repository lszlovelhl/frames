"""Stage 3: L3 结构拆解与段落切分。
负责段落功能切分、时间轴分段校验、口播停顿兜底、段落扩写与 ScriptSegment 持久化。
"""
from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app import models as M
from app.services.llm_json import complete_json
from app.services.three_layer import validate
from app.services.three_layer.prompts import LAYER_ARRAY_KEYS
from app.services.three_layer.seg_meta import derive_seg_meta, patch_missing_segments
from app.services.three_layer.stages.common import (
    L3_SEGMENT_MAX,
    L3_SEGMENT_MIN,
    Progress,
    _clamp_intensity,
    _line_to_sentence,
    _next_sentence_after,
    _PipelineAbort,
    _run_layer,
)

logger = logging.getLogger(__name__)



def _order_and_retime_segments(seg_rows: list[Any], sentences: list[dict[str, Any]]) -> int:
    """按口播行号排序 + 用口播句重算段时间；返回被重算的段数（只改内存对象，纯函数）。

    为什么不能只按 start_ms 排：真机复现该片 10 句 ASR 被切成 6 段时模型给出的时间轴
    互相 overlap（干货段 0~165.9s 覆盖全片），纯按时间排会把「钩子→干货→冲突→转折→高潮」
    打乱成「钩子→钩子→干货→冲突…」。行号是 ground truth，行号相同（纯画面段）再退回 start_ms。

    为什么段时间要以口播行为准：稀疏转写上模型常给出自相矛盾的段（段4 start_ms=0 却排在
    段5 之后）。有口播句覆盖的段落用首句 start_ms / 末句 end_ms 重算，保证时间轴随 seq 单调；
    纯画面段（无句子覆盖）保留模型值。
    """
    seg_rows.sort(
        key=lambda r: (
            int(r.start_sentence_seq or 0),
            int(r.start_ms or 0),
        )
    )

    sent_by_seq = {int(s.get("seq") or 0): s for s in sentences}
    retimed = 0
    for row in seg_rows:
        # 纯画面段没有口播句覆盖，start/end_sentence_seq 只是复用上一段的结束序号
        # 占位（列非空约束）。按句子重算会把它压成那一句的时间，画面段的时间轴就没了。
        if getattr(row, "_vision_only", False):
            continue
        lo = int(row.start_sentence_seq or 0)
        hi = int(row.end_sentence_seq or 0)
        members = [sent_by_seq[q] for q in range(lo, hi + 1) if q in sent_by_seq]
        if not members:
            continue
        start = min(int(m.get("start_ms") or 0) for m in members)
        end = max(int(m.get("end_ms") or 0) for m in members)
        if end <= start:
            continue
        if (row.start_ms, row.end_ms) != (start, end):
            row.start_ms, row.end_ms = start, end
            retimed += 1
    return retimed


async def _renumber_two_phase(db: AsyncSession, seg_rows: list[Any]) -> None:
    """两段式重编号 seq，避免 (script_id, seq) 唯一约束瞬时冲突。

    ORM 是逐条 UPDATE 的：直接把 seq 1..N 写回去，中途必然出现「目标值已被另一条占着」
    的瞬时重复，真机复现过 L3 patch 补段后整条流水线 IntegrityError 崩。
    先统一挪到负值区（不可能与正序值冲突）flush 一次，再写正序 flush 一次。
    """
    for i, row in enumerate(seg_rows, start=1):
        row.seq = -(i + 1000)
    await db.flush()
    for i, row in enumerate(seg_rows, start=1):
        row.seq = i
    await db.flush()


async def run_stage3_structure(
    db: AsyncSession,
    video: M.Video,
    script: M.ScriptScript,
    *,
    analysis_id: str,
    duration_ms: int,
    manifest: dict[str, Any] | None,
    data1: dict[str, Any],
    transcript: str,
    sentences: list[dict[str, Any]],
    units: list[dict[str, Any]],
    asr_count: int,
    bgm_ambience: bool,
    stats: dict[str, Any],
    curve: M.ScriptEmotionCurve | None,
    model: str,
    validator: validate.Validator,
    quality: dict[str, Any],
    counts: dict[str, int],
    warnings: list[str],
    verdicts: list[dict[str, Any]],
    report: Progress,
) -> tuple[list[M.ScriptSegment], Callable[[int], M.ScriptSegment | None]]:
    """执行 L3 段落切分、时间轴单调校验并写入 ScriptSegment。

    返回: (seg_rows, segment_of_line)
    """
    await report("L3", 64, "三层链路 · L3 段落切分…")
    seg_hints: list[int] = []
    dur_ms = int((manifest or {}).get("duration_ms") or 0) or duration_ms
    if asr_count >= 6:
        for a, b in zip(units, units[1:]):
            gap = (b.get("start_ms") or 0) - (a.get("end_ms") or 0)
            if gap > 1500:
                seg_hints.append(int(round(int(b["start_ms"]) / 1000)))
        last_end = max((int(u.get("end_ms") or 0) for u in units), default=0)
        if dur_ms > 0 and last_end < dur_ms * 0.9 and (dur_ms - last_end) >= 5000:
            seg_hints.append(int(round(last_end / 1000)))
    else:
        for sc in ((manifest or {}).get("scenes") or []):
            st = int(sc.get("start_ms") or 0) / 1000
            if st > 1.0:
                seg_hints.append(int(round(st)))
    seg_hints = sorted(set(seg_hints))[:4]
    hint_text = ""
    if seg_hints:
        hint_text = (
            f"\n\n【harness 分段参考】口播停顿与口播结束点"
            f"在以下秒点附近（叙事阶段转换的强信号，非强制）："
            f"{'、'.join(f'{p}s' for p in seg_hints)}。"
            f"这些点附近若确有叙事/话题转换（如口播话题转变、口播结束后转为画面演示），"
            f"应作为段落边界；若口播连续无转折，仍可 1 段。"
        )

    l3_user = (
        "【L1 结论】\n"
        + json.dumps(
            {
                k: data1.get(k)
                for k in ("core_idea", "content_trend", "target_audience", "hook_type", "narrative_order")
            },
            ensure_ascii=False,
        )
        + f"\n\n【#03 逐句转写（含毫秒，行号即 line_no）】\n{transcript}\n\n片长：{duration_ms}ms"
        + hint_text
    )

    if bgm_ambience:
        _scenes = (manifest or {}).get("scenes") or []
        if not _scenes:
            _scenes = [
                {
                    "start_ms": 0,
                    "end_ms": dur_ms,
                    "subject": str(video.title or "")[:12],
                    "action": "",
                    "change_note": "",
                }
            ]
        segments_json = [
            {
                "seq": i,
                "seg_type": "高潮" if i == len(_scenes) else "铺垫",
                "title": (f"{sc.get('subject') or ''}{sc.get('action') or ''}")[:28],
                "start_ms": int(sc.get("start_ms") or 0),
                "end_ms": int(sc.get("end_ms") or dur_ms),
                "purpose": f"画面场景 {i}/{len(_scenes)}（{sc.get('change_note') or '画面延续'}）",
                "summary": f"画面场景 {i}：{sc.get('subject') or ''}{sc.get('action') or ''}",
                "emotion_level": stats.get("baseline_intensity") or 0,
            }
            for i, sc in enumerate(_scenes, start=1)
        ]
        ok3, data3, q3 = True, {"segments": segments_json}, {
            "items": len(segments_json),
            "skipped": "bgm_ambience",
            "prompt_version": 1,
        }
        quality["L3"] = q3
        await report("L3", 62, f"三层链路 · L3 画面场景分段（BGM/氛围型，{len(segments_json)} 段）…")
    else:
        ok3, data3, q3 = await _run_layer(
            db,
            video=video,
            analysis_id=analysis_id,
            layer=3,
            user_text=l3_user,
            model=model,
            array_keys=LAYER_ARRAY_KEYS[3],
            max_tokens=16384,
        )
        quality["L3"] = q3
        segments_json = (data3.get("segments") or []) if ok3 else []

    target_seg_n = max(2, min(5, round(duration_ms / 20000)))
    if not bgm_ambience and len(segments_json) < target_seg_n:
        retry_hint = (
            f"\n\n【校验反馈】上次返回 {len(segments_json)} 段，本片 {duration_ms / 1000:.0f}s"
            f"按颗粒度应拆 {target_seg_n}~{L3_SEGMENT_MAX} 个功能段"
            f"（{duration_ms / 1000:.0f}s 视频至少 {target_seg_n} 段）。"
            f"请重新切分：段落必须按行号边界（#nn）切分，段数 {target_seg_n}~{L3_SEGMENT_MAX}，"
            f"覆盖全片、首尾相接、不重叠；**宁可多分真实话题阶段，不要糊成大段**。"
        )
        await report("L3", 66, f"三层链路 · L3 段数不足（{len(segments_json)}<{target_seg_n}），自动重试…")
        ok3b, data3b, q3b = await _run_layer(
            db,
            video=video,
            analysis_id=analysis_id,
            layer=3,
            user_text=l3_user + retry_hint,
            model=model,
            array_keys=LAYER_ARRAY_KEYS[3],
            max_tokens=16384,
        )
        quality["L3_retry"] = {**q3b, "first_count": len(segments_json), "retried": True}
        if ok3b:
            segments_json = data3b.get("segments") or []
            quality["L3"] = q3b
            if len(segments_json) >= target_seg_n:
                await report("L3", 67, f"三层链路 · L3 重试达标（{len(segments_json)} 段）…")

    asr_seg_n = sum(
        1
        for s in segments_json
        if (s.get("line_from") is not None and s.get("line_from") != "")
        or (s.get("line_to") is not None and s.get("line_to") != "")
    )
    if not bgm_ambience and asr_count >= 6 and 0 < asr_seg_n < 2:
        retry_hint2 = (
            f"\n\n【校验反馈】口播句充足（{asr_count} 句），但口播段只有 {asr_seg_n} 个。"
            f"请按叙事阶段把口播内容切成 ≥2 个口播段（如：开场引入→冲突/话题展开→收尾/转折），"
            f"每段必须覆盖真实的口播行号区间（#nn），画面段另算、不占用口播段数。"
        )
        await report("L3", 66, f"三层链路 · L3 口播段过少（{asr_seg_n}<2），细分重试…")
        ok3c, data3c, q3c = await _run_layer(
            db,
            video=video,
            analysis_id=analysis_id,
            layer=3,
            user_text=l3_user + retry_hint2,
            model=model,
            array_keys=LAYER_ARRAY_KEYS[3],
            max_tokens=16384,
        )
        quality["L3_retry2"] = {**q3c, "first_asr_seg_n": asr_seg_n, "retried": True}
        if ok3c:
            segments_json = data3c.get("segments") or []
            quality["L3"] = q3c

    if len(segments_json) > L3_SEGMENT_MAX:
        warnings.append(f"L3 段数 {len(segments_json)} 超过上限 {L3_SEGMENT_MAX}（保留全部段落，未截断）")
    if not segments_json:
        segments_json = [
            {
                "seq": 1,
                "seg_type": "钩子",
                "title": (video.title or "全片")[:12],
                "line_from": 1,
                "line_to": max(1, len(sentences)),
                "purpose": "模型未返回段落，按全片兜底为一个段落",
                "summary": "全片口播",
                "hook_point": True,
                "payoff_point": True,
                "emotion_level": stats.get("baseline_intensity") or 0,
            }
        ]
        warnings.append("L3 未返回可用段落（重试后仍为空），已按全片兜底")

    # --- 模型分段质量检测 + harness 停顿兜底 ---
    _ordered = [
        x
        for x in segments_json
        if (x.get("line_from") is not None and x.get("line_from") != "")
        or (x.get("line_to") is not None and x.get("line_to") != "")
    ]
    _covered_seq: set[int] = set()
    _valid, _cur = 0, 0
    for _x in _ordered:
        try:
            _f = int(str(_x.get("line_from") or "").strip())
        except (TypeError, ValueError):
            _f = None
        if _f is not None and _f > _cur:
            _valid += 1
            _cur = _f
        try:
            _t = int(str(_x.get("line_to") or "").strip())
        except (TypeError, ValueError):
            _t = None
        if _f is not None and _t is not None and _f <= _t:
            _covered_seq.update(range(_f, _t + 1))
    _uncovered = [x for x in sentences if int(x["seq"]) not in _covered_seq]

    def _seg_has_pause(_fr: int, _to: int) -> bool:
        _prev = None
        for _s in sentences:
            if int(_s["seq"]) < _fr or int(_s["seq"]) > _to:
                continue
            if _prev is not None and int(_s["start_ms"]) - _prev >= 1500:
                return True
            _prev = int(_s["end_ms"])
        return False

    _pause_inside = False
    for _x in _ordered:
        try:
            _fr = int(str(_x.get("line_from") or "").strip())
            _to = int(str(_x.get("line_to") or "").strip())
        except (TypeError, ValueError):
            continue
        if _fr and _to and _fr <= _to and _seg_has_pause(_fr, _to):
            _pause_inside = True
            break

    # 模型段「完全不可用」才整体重建；只是漏几句、或某段跨了长停顿，就地修补。
    # 原先把这两种情况一起丢给兜底重建，等于把模型给的类型和标题全扔掉，
    # 结果库里每段都变成「干货」，下游报告讲不出结构。
    _model_broken = (len(_ordered) >= 3 and _valid < 2) or not _ordered
    _need_patch = bool(_uncovered) or _pause_inside
    if bgm_ambience:
        # 画面场景分段（BGM/氛围型）本来就没有口播行锚点：它的 segments_json 里
        # line_from/line_to 全为空是设计如此，不是「模型分段不可用」。
        # 以前这里没排除，场景段会被当成「无行号」整体重建；而 BGM 型句子层已置空，
        # 重建结果为空 → L3 全部丢弃 → 整片退化为单段，画面结构全没了。
        _model_broken = False
        _need_patch = False

    _global_int = [
        float(s["emotion_intensity"])
        for s in sentences
        if s.get("emotion_intensity") not in (None, "")
    ]

    def _seg_type_and_title(_members: list[dict[str, Any]]) -> tuple[str, str]:
        _type, _title = derive_seg_meta(
            _members,
            is_first=False,
            is_last=False,
            turn_ms=(),
            global_intensities=_global_int,
        )
        return _type, _title or ""

    if _model_broken:
        if _uncovered:
            warnings.append(
                f"L3 模型分段漏覆盖口播句 {[int(x['seq']) for x in _uncovered]}，harness 按口播停顿确定性兜底重建"
            )
        elif _pause_inside:
            warnings.append("L3 模型分段颗粒度过粗（某段内部跨越长停顿），harness 按口播停顿确定性兜底重建")
        if len(_ordered) >= 3 and _valid < 2:
            warnings.append(
                f"L3 模型分段质量差（{len(_ordered)} 段仅 {_valid} 段行号有效），harness 按口播停顿确定性兜底重建"
            )
        _segs: list[dict[str, Any]] = []
        _cur_s: dict[str, Any] | None = None
        _prev_end = None
        for _s in sentences:
            if _cur_s is None:
                _cur_s = {"first": _s, "last": _s}
            else:
                _gap = int(_s["start_ms"]) - (_prev_end or 0)
                if _gap >= 1500:
                    _segs.append(_cur_s)
                    _cur_s = {"first": _s, "last": _s}
                else:
                    _cur_s["last"] = _s
            _prev_end = int(_s["end_ms"])
        if _cur_s:
            _segs.append(_cur_s)

        # 兜底重建也必须给出类型和标题，否则下游报告只能摊成一张无结构的表。
        segments_json = []
        for i, _g in enumerate(_segs, start=1):
            _members = [
                s for s in sentences
                if int(_g["first"]["seq"]) <= int(s["seq"]) <= int(_g["last"]["seq"])
            ]
            _type, _title = derive_seg_meta(
                _members,
                is_first=(i == 1),
                is_last=(i == len(_segs)),
                turn_ms=(),
                global_intensities=_global_int,
                start_ms=int(_g["first"]["start_ms"]),
                end_ms=int(_g["last"]["end_ms"]),
            )
            segments_json.append(
                {
                    "seq": i,
                    "seg_type": _type,
                    "title": _title or "",
                    "line_from": int(_g["first"]["seq"]),
                    "line_to": int(_g["last"]["seq"]),
                    "purpose": "",
                    "summary": f"口播句 {_g['first']['seq']}~{_g['last']['seq']}",
                    "emotion_level": stats.get("baseline_intensity") or 0,
                }
            )
        warnings.append(f"L3 harness 兜底重建 {len(segments_json)} 个口播段（按停顿）")
    elif _need_patch:
        # 保住模型段，只把漏掉的连续句子补成新段，插回时间轴。
        if _uncovered:
            warnings.append(
                f"L3 模型分段漏覆盖口播句 {[int(x['seq']) for x in _uncovered]}，已按停顿补段（保留模型原有分段）"
            )
        if _pause_inside:
            warnings.append("L3 某段内部跨越长停顿（保留模型分段，未拆分）")

        segments_json, _inserted = patch_missing_segments(
            segments_json, sentences, _uncovered, _global_int
        )
        if _inserted:
            warnings.append(f"L3 局部修补：补入 {_inserted} 个遗漏段")

    # --- L3b：段落内容扩写（轻量文案补全，固定免费档 flash，不走 pro） ---
    # 画面场景段的 purpose/summary 是确定性生成的（场景序 + 主体 + 动作），
    # 没有台词可依据，交给模型只会凭空编场景，所以 BGM/氛围型直接跳过扩写。
    await report("L3", 65, "三层链路 · L3b 段落内容扩写…")
    l3b_quality = {"expanded": 0, "failed": 0}
    quality["L3b"] = l3b_quality
    for _seg in ([] if bgm_ambience else segments_json):
        try:
            _p = str(_seg.get("purpose") or "")
            _s = str(_seg.get("summary") or "")
            if len(_p) < 80 or len(_s) < 50:
                _f = _seg.get("line_from")
                _t = _seg.get("line_to")
                _lines = []
                if _f and _t:
                    for _sent in sentences:
                        if int(_sent["seq"]) >= int(_f) and int(_sent["seq"]) <= int(_t):
                            _lines.append(f"#{_sent['seq']}: {_sent.get('quote', _sent.get('text', ''))}")
                _lines_txt = "\n".join(_lines) if _lines else "（无口播台词，纯画面段）"

                _expand_prompt = (
                    "你是短视频编导。下面是一段视频的段落切分结果。请严格根据这段台词，写出 purpose 和 summary。\n\n"
                    f"【这段的台词】\n{_lines_txt}\n\n"
                    "铁律：\n"
                    "1. purpose 里必须出现台词中的具体关键词，禁止凭空生成无关场景；\n"
                    "2. purpose ≥80字：写清承担什么具体动作、为什么放在这个位置；\n"
                    "3. summary ≥50字：陈述具体事实与关键台词。\n\n"
                    "请输出 JSON：{\"purpose\": \"...\", \"summary\": \"...\"}"
                )
                _resp = await complete_json(
                    [{"role": "user", "content": _expand_prompt}],
                    array_keys=["purpose", "summary"],
                    model="flash",
                    temperature=0.3,
                    max_tokens=1024,
                    timeout=120,
                    scene="three_layer_l3b",
                    ref_type="analysis",
                    ref_id=str(analysis_id),
                    max_rounds=2,
                )
                if _resp and _resp[0]:
                    _expanded = _resp[0]
                    if _expanded.get("purpose") and len(str(_expanded["purpose"])) > len(_p):
                        _seg["purpose"] = str(_expanded["purpose"])[:4000]
                    if _expanded.get("summary") and len(str(_expanded["summary"])) > len(_s):
                        _seg["summary"] = str(_expanded["summary"])[:4000]
                    l3b_quality["expanded"] += 1
        except Exception as _exc:
            l3b_quality["failed"] += 1
            logger.warning("L3b 段落扩写失败（段 %s）：%s", _seg.get("seq"), _exc)

    seg_rows: list[M.ScriptSegment] = []
    _prev_last: dict[str, Any] | None = None
    for item in segments_json:
        has_lines = item.get("line_from") is not None or item.get("line_to") is not None
        if not has_lines:
            st_ms = int(item.get("start_ms") or (seg_rows[-1].end_ms if seg_rows else 0))
            en_ms = int(item.get("end_ms") or dur_ms)
            st_ms = max(st_ms, seg_rows[-1].end_ms if seg_rows else 0)
            en_ms = max(en_ms, st_ms + 500)
            if dur_ms:
                en_ms = min(en_ms, dur_ms)
            prev_seq = seg_rows[-1].end_sentence_seq if seg_rows else 0
            seg_type = str(item.get("seg_type") or "").strip()
            if seg_type not in validator.wl.get("seg_type", set()):
                seg_type = "铺垫"
            _existing_seqs = {s.seq for s in seg_rows}
            _new_seq = int(item.get("seq") or 0)
            while _new_seq in _existing_seqs:
                _new_seq += 1
            row = M.ScriptSegment(
                script_id=script.id,
                seq=_new_seq,
                seg_type=seg_type,
                title=(str(item.get("title") or "")[:128] or None),
                start_ms=st_ms,
                end_ms=en_ms,
                start_sentence_seq=prev_seq,
                end_sentence_seq=prev_seq,
                purpose=str(item.get("purpose") or "")[:4000] or "（缺失）",
                summary=str(item.get("summary") or "")[:4000] or "（缺失）",
                hook_point=1 if item.get("hook_point") else 0,
                payoff_point=1 if item.get("payoff_point") else 0,
                emotion_peak=_clamp_intensity(item.get("emotion_level")),
            )
            # 标记为纯画面段：段序与时间来自画面/时间锚点，不参与按口播句重算。
            setattr(row, "_vision_only", True)
            v = validator.validate(
                "script_segment",
                {
                    **item,
                    "start_ms": st_ms,
                    "end_ms": en_ms,
                    "seg_type": seg_type,
                    "start_sentence_seq": prev_seq,
                    "end_sentence_seq": prev_seq,
                },
                label=f"seg{row.seq}:{row.title or ''}",
            )
            verdicts.append(v.as_dict())
            if not v.accepted:
                continue
            db.add(row)
            seg_rows.append(row)
            warnings.append(
                f"L3 段{item.get('seq')} 为纯画面段（无口播锚点，{st_ms}ms~{en_ms}ms，时间锚定保留）"
            )
            continue

        s_first = _line_to_sentence(sentences, item.get("line_from"))
        s_last = _line_to_sentence(sentences, item.get("line_to"))
        _bad_from = item.get("line_from") is not None and s_first is None
        _bad_to = item.get("line_to") is not None and s_last is None
        if s_first is None:
            s_first = _next_sentence_after(sentences, _prev_last) or _prev_last
            if s_first is None:
                continue
        if s_last is None:
            s_last = _next_sentence_after(sentences, s_first) or sentences[-1]
        if int(s_first["seq"]) > int(s_last["seq"]):
            s_first, s_last = s_last, s_first
        if _prev_last is not None and int(s_first["seq"]) <= int(_prev_last["seq"]):
            s_first = _next_sentence_after(sentences, _prev_last) or _prev_last
            if int(s_last["seq"]) <= int(s_first["seq"]):
                s_last = _next_sentence_after(sentences, s_first) or sentences[-1]
        if seg_rows and int(s_first["seq"]) <= int(seg_rows[-1].end_sentence_seq):
            warnings.append(
                f"L3 段{item.get('seq')} 与段{seg_rows[-1].seq} 句子区间重叠（{s_first['seq']}≤{seg_rows[-1].end_sentence_seq}），harness 已合并跳过"
            )
            continue
        if _bad_from or _bad_to:
            warnings.append(
                f"L3 段{item.get('seq')} 模型行号非法，已由 harness 锚定到句 {s_first['seq']}~{s_last['seq']}"
            )
        start_ms, end_ms, _ = validate.correct_time(
            s_first["start_ms"], s_last["end_ms"], (int(s_first["start_ms"]), int(s_last["end_ms"]))
        )
        seg_type = str(item.get("seg_type") or "").strip()
        if seg_type not in validator.wl.get("seg_type", set()):
            seg_type = "铺垫"
        _existing_seqs = {s.seq for s in seg_rows}
        _new_seq = int(item.get("seq") or 0)
        while _new_seq in _existing_seqs:
            _new_seq += 1
        row = M.ScriptSegment(
            script_id=script.id,
            seq=_new_seq,
            seg_type=seg_type,
            title=(str(item.get("title") or "")[:128] or None),
            start_ms=start_ms,
            end_ms=end_ms,
            start_sentence_seq=int(s_first["seq"]),
            end_sentence_seq=int(s_last["seq"]),
            purpose=str(item.get("purpose") or "")[:4000] or "（缺失）",
            summary=str(item.get("summary") or "")[:4000] or "（缺失）",
            hook_point=1 if item.get("hook_point") else 0,
            payoff_point=1 if item.get("payoff_point") else 0,
            emotion_peak=_clamp_intensity(item.get("emotion_level")),
        )
        v = validator.validate(
            "script_segment",
            {
                **item,
                "start_ms": start_ms,
                "end_ms": end_ms,
                "seg_type": seg_type,
                "start_sentence_seq": int(s_first["seq"]),
                "end_sentence_seq": int(s_last["seq"]),
            },
            label=f"seg{row.seq}:{row.title or ''}",
        )
        verdicts.append(v.as_dict())
        if not v.accepted:
            continue
        db.add(row)
        seg_rows.append(row)
        _prev_last = s_last

    # --- harness 兜底补段：口播充足时，尾部无口播画面段补齐 ---
    if asr_count >= 6 and seg_rows:
        last = seg_rows[-1]
        last_asr_end = max((int(u.get("end_ms") or 0) for u in units), default=0)
        if last.end_ms < dur_ms - 2000 and last_asr_end >= last.end_ms - 500:
            st = max(last.end_ms, last_asr_end)
            en = dur_ms
            if en - st >= 3000:
                _existing_seqs = {s.seq for s in seg_rows}
                _new_seq = 1
                while _new_seq in _existing_seqs:
                    _new_seq += 1
                row = M.ScriptSegment(
                    script_id=script.id,
                    seq=_new_seq,
                    seg_type="干货",
                    title=None,
                    start_ms=st,
                    end_ms=en,
                    start_sentence_seq=last.end_sentence_seq,
                    end_sentence_seq=last.end_sentence_seq,
                    purpose="口播结束后的画面段（画面演示/技巧展示/收尾），完整覆盖全片不丢尾",
                    summary="口播结束后的纯画面段（无口播，画面演示/收尾）",
                    hook_point=0,
                    payoff_point=0,
                    emotion_peak=last.emotion_peak,
                )
                setattr(row, "_vision_only", True)  # 纯画面段，不参与按口播句重算
                db.add(row)
                seg_rows.append(row)
                warnings.append(
                    f"L3 harness 自动补纯画面段（{st}ms~{en}ms，口播结束后的画面段）"
                )

    # --- 碎片合并 ---
    if len(seg_rows) > 1:
        _i = 1
        while _i < len(seg_rows):
            _prev = seg_rows[_i - 1]
            _cur = seg_rows[_i]
            _n_cur = _cur.end_sentence_seq - _cur.start_sentence_seq + 1
            _cur_dur = _cur.end_ms - _cur.start_ms
            _contiguous = _cur.start_sentence_seq == _prev.end_sentence_seq + 1
            _gap = 10**9
            if _contiguous:
                _pl = next((s for s in sentences if int(s.get("seq") or 0) == _prev.end_sentence_seq), None)
                _cf = next((s for s in sentences if int(s.get("seq") or 0) == _cur.start_sentence_seq), None)
                if _pl is not None and _cf is not None:
                    _gap = int(_cf.get("start_ms") or 0) - int(_pl.get("end_ms") or 0)
            if _contiguous and _n_cur <= 1 and _cur_dur < 10000 and _gap < 1500:
                warnings.append(
                    f"L3 harness 合并碎片段：段{_cur.seq}（{_cur.start_ms/1000:.0f}s~{_cur.end_ms/1000:.0f}s）并入段{_prev.seq}"
                )
                _prev.end_ms = max(_prev.end_ms, _cur.end_ms)
                _prev.end_sentence_seq = max(_prev.end_sentence_seq, _cur.end_sentence_seq)
                seg_rows.pop(_i)
                try:
                    await db.delete(_cur)
                except Exception:
                    # 兜底：delete 失败就 expunge，避免 session 残留导致 commit 时 UNIQUE 冲突
                    db.expunge(_cur)
            else:
                _i += 1
        for _n, _s in enumerate(seg_rows, start=1):
            _s.seq = _n

    # --- BGM/氛围型 harness 峰值修复 ---
    if bgm_ambience and curve is not None and curve.intensity_series:
        _pts = curve.intensity_series
        # 历史数据里这个 JSON 列有两种存法：正常的 [[t,v],...]，和「整串被塞进数组第一项」。
        # 以前只处理后者，遇到整串 JSON 会把 "[" 当元素去解析失败，峰值修复静默变成空转。
        if isinstance(_pts, str):
            try:
                _pts = json.loads(_pts)
            except Exception:
                _pts = []
        elif _pts and isinstance(_pts[0], str):
            try:
                _pts = json.loads(_pts[0])
            except Exception:
                _pts = []
        _n = len(seg_rows)
        for _i, _s in enumerate(seg_rows):
            _vals = [float(v) for (t, v) in _pts if _s.start_ms <= t <= _s.end_ms]
            if _vals:
                _base = sum(_vals) / len(_vals)
                _mult = 0.85 + (0.15 * _i / max(_n - 1, 1))
                _s.emotion_peak = round(min(_base * _mult, 10.0), 1)

    await _renumber_two_phase(db, seg_rows)
    counts["script_segment"] = len(seg_rows)
    await db.commit()

    if not seg_rows:
        raise _PipelineAbort("L3 段落全部未通过校验")
    if len(seg_rows) < L3_SEGMENT_MIN:
        warnings.append(f"L3 落库段数 {len(seg_rows)} 低于契约下限 {L3_SEGMENT_MIN}")

    # 防御：排序 + 段时间重算 + 再编号（细节见 _order_and_retime_segments docstring）
    retimed = _order_and_retime_segments(seg_rows, sentences)
    if retimed:
        warnings.append(f"L3 时间段按口播句重算 {retimed} 段（模型时间轴与行号不一致）")
    await _renumber_two_phase(db, seg_rows)
    await db.commit()

    def segment_of_line(seq: int) -> M.ScriptSegment | None:
        for seg in seg_rows:
            if seg.start_sentence_seq <= seq <= seg.end_sentence_seq:
                return seg
        return seg_rows[-1] if seg_rows else None

    return seg_rows, segment_of_line
