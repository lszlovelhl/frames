"""保真原料层（raw_*）落库：采集产物 → 事实表（《设计方案》第 4 章）。

只写事实，不做任何推断：转写逐句文本与毫秒区间、镜头序号与画面描述、音频物理量、
等间隔音频能量采样。写入前按 ``video_id`` 清理本片旧原料行（幂等重跑），不触碰任何既有旧表。
"""

from __future__ import annotations

import glob
import logging
import os
import re
import subprocess
from collections.abc import Sequence
from typing import Any

import numpy as np
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import models as M
from app.media import ffbin
from app.media.transcribe import parse_timestamped_text
from app.services.zh import has_traditional, to_simplified

logger = logging.getLogger(__name__)

ENERGY_INTERVAL_MS = 500
ENERGY_MAX_SAMPLES = 2400


# 常见ASR同音错字修正表（按优先级）
_ASR_FIXES = [
    (re.compile(r"国境作业"), "国庆作业"),
    (re.compile(r"国庆作业"), "国庆作业"),  # 已经对的不重复
    (re.compile(r"俐落讯截"), "[语音不清]"),
    (re.compile(r"快而不符端而不智"), "[语音不清]"),
    (re.compile(r"提前我的態度端正"), "体现我的态度端正"),
]


def _is_garbled(text: str) -> bool:
    """检测ASR乱码：句中是否出现大量不常见的生僻字组合，或语义明显不通。"""
    if not text or len(text) < 4:
        return False
    # 常见乱码特征：连续出现不常见的书面语（ASR把口语识别成文言文）
    garbled_markers = ["俐落", "讯截", "筆劃", "端而不智", "提前我的"]
    hits = sum(1 for m in garbled_markers if m in text)
    return hits >= 1


def _clean_text(text: Any) -> str:
    t = str(text or "").strip()
    if not t:
        return ""
    if has_traditional(t):
        t = to_simplified(t)
    # 应用常见错字修正
    for pattern, replacement in _ASR_FIXES:
        t = pattern.sub(replacement, t)
    # 乱码检测：标记为[语音不清]，不要让模型硬分析
    if _is_garbled(t):
        t = "[语音不清] " + t
    return t


def _overlay_sentences_from_frames(frames: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """从画面字幕（text_overlay）提取叙事性字幕句（source='ocr' 落原料层）。

    过滤时间戳（"20:56"）、模型描述性噪音（"电子屏幕上显示…"≤20 字）、超短/超长项；
    去重，时间用帧起止。
    """
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for f in frames:
        ov = _clean_text(f.get("text_overlay"))
        if not ov or ov in seen:
            continue
        if re.fullmatch(r"\d{1,2}[:：]\d{2}", ov):
            continue  # 时间戳
        if "显示" in ov and len(ov) <= 20:
            continue  # 模型描述性字幕（"电子屏幕上显示有时间"）
        if len(ov) < 2 or len(ov) > 80:
            continue
        seen.add(ov)
        out.append(
            {
                "start_ms": int(f.get("start_ms") or f.get("time_ms") or 0),
                "end_ms": int(f.get("end_ms") or f.get("time_ms") or 0) + 500,
                "text": ov,
            }
        )
    return out


def _sentences_from_manifest(manifest: dict[str, Any], duration_ms: int) -> list[dict[str, Any]]:
    """优先用 ASR 分段（含起止秒）；退化时按行长度比例铺满片长。"""
    tr = manifest.get("transcript") or {}
    raw_segments: list[dict[str, Any]] = []
    for seg in tr.get("segments") or []:
        text = _clean_text(seg.get("text"))
        if not text:
            continue
        start = int(round(float(seg.get("start") or 0) * 1000))
        end = int(round(float(seg.get("end") or 0) * 1000))
        raw_segments.append({"start_ms": max(0, start), "end_ms": max(start, end), "text": text})

    if not raw_segments:
        for item in parse_timestamped_text(str(tr.get("text") or "")):
            text = _clean_text(item.get("text"))
            if not text:
                continue
            start = int(round(float(item.get("start") or 0) * (1000 if float(item.get("start") or 0) < 1000 else 1)))
            end = int(round(float(item.get("end") or 0) * (1000 if float(item.get("end") or 0) < 1000 else 1)))
            raw_segments.append({"start_ms": max(0, start), "end_ms": max(start, end), "text": text})

    if not raw_segments:
        plain = _clean_text(tr.get("text"))
        lines = [ln.strip() for ln in plain.splitlines() if ln.strip()]
        if lines:
            total_chars = sum(len(ln) for ln in lines) or 1
            cursor = 0
            for ln in lines:
                span = int(duration_ms * len(ln) / total_chars)
                raw_segments.append(
                    {"start_ms": cursor, "end_ms": min(duration_ms, cursor + span), "text": ln}
                )
                cursor += span

    out: list[dict[str, Any]] = []
    for i, seg in enumerate(sorted(raw_segments, key=lambda x: x["start_ms"]), start=1):
        start = max(0, int(seg["start_ms"]))
        end = int(seg["end_ms"])
        if end <= start:
            end = start + 200
        out.append({"seq": i, "start_ms": start, "end_ms": end, "text": seg["text"]})
    return out


def _decode_mono16k(path: str, *, duration_ms: int | None = None) -> np.ndarray | None:
    """用 ffmpeg 直接管道解码为 16k 单声道 float32，避免落任何临时文件。"""
    if not path or not os.path.exists(path):
        return None
    cmd = [
        ffbin.ffmpeg_bin(), "-v", "error", "-i", path,
        "-ac", "1", "-ar", "16000", "-f", "f32le", "-",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, check=True)
    except Exception:  # noqa: BLE001
        logger.warning("音频解码失败：%s", path, exc_info=True)
        return None
    audio = np.frombuffer(proc.stdout, dtype=np.float32)
    if audio.size == 0:
        return None
    max_len = int(16000 * (ENERGY_MAX_SAMPLES * ENERGY_INTERVAL_MS / 1000))
    if audio.size > max_len:
        audio = audio[:max_len]
    return audio


def energy_samples(audio: np.ndarray, *, interval_ms: int = ENERGY_INTERVAL_MS) -> list[dict[str, Any]]:
    """等间隔 RMS 能量（归一化 0~1），能量低的静音段也保留原始形态。"""
    sr = 16000
    win = int(sr * interval_ms / 1000)
    if win <= 0:
        return []
    n = audio.size // win
    if n <= 0:
        return []
    frames = audio[: n * win].reshape(n, win)
    rms = np.sqrt(np.mean(np.square(frames.astype(np.float64)), axis=1))
    peak = float(np.percentile(rms, 95)) or float(rms.max()) or 1.0
    norm = np.clip(rms / peak, 0.0, 1.0)
    return [
        {"seq": i + 1, "t_ms": i * interval_ms, "energy": round(float(v), 4)}
        for i, v in enumerate(norm)
    ]


def find_audio_file(manifest: dict[str, Any]) -> str | None:
    work_dir = str(manifest.get("work_dir") or "")
    for pattern in ("*.wav", "audio_16k.wav", "audio_track.m4a", "audio_track.*"):
        hits = sorted(glob.glob(os.path.join(work_dir, pattern)))
        for hit in hits:
            if hit.lower().endswith((".wav", ".m4a", ".mp3", ".aac")):
                return hit
    video_path = str(manifest.get("video_path") or "")
    return video_path if video_path and os.path.exists(video_path) else None


async def persist_raw_layer(
    db: AsyncSession, video: M.Video, manifest: dict[str, Any]
) -> dict[str, Any]:
    """把采集清单写入 raw_* 五表，返回后续层需要的原料上下文。"""
    duration_ms = int(manifest.get("duration_ms") or manifest.get("effective_duration_ms") or video.duration_ms or 0)
    platform = str(manifest.get("platform") or video.platform or "unknown")
    meta = manifest.get("meta") or {}
    work_dir = str(manifest.get("work_dir") or "")
    video_path = str(manifest.get("video_path") or "")
    tr = manifest.get("transcript") or {}
    audio = manifest.get("audio") or {}
    bgm = manifest.get("bgm") or {}

    src_mode = str(meta.get("subtitle_mode") or meta.get("transcript_source") or "")
    subtitle_source = "ocr" if src_mode == "ocr_only" else "asr"

    # 幂等：先清本片原料行
    for model in (M.RawTranscriptSentence, M.RawShot, M.RawAudioEnergySample, M.RawDynamicEvent, M.RawScene):
        await db.execute(delete(model).where(model.video_id == video.id))

    row_manifest = (
        await db.execute(select(M.RawMediaManifest).where(M.RawMediaManifest.video_id == video.id))
    ).scalar_one_or_none()
    if row_manifest is None:
        row_manifest = M.RawMediaManifest(video_id=video.id, platform=platform, work_dir=work_dir, duration_ms=duration_ms, subtitle_source=subtitle_source)
        db.add(row_manifest)
    row_manifest.platform = platform
    row_manifest.work_dir = work_dir
    row_manifest.video_path = video_path or None
    row_manifest.duration_ms = duration_ms
    row_manifest.subtitle_source = subtitle_source
    row_manifest.asr_model = (str(tr.get("model")) or None) if tr.get("model") else None
    row_manifest.asr_pipeline_version = str(meta.get("pipeline_version") or "")[:16] or None
    row_manifest.warnings = list(manifest.get("warnings") or [])

    sentences = _sentences_from_manifest(manifest, duration_ms)
    # 画面字幕并入原料层（source='ocr'）：纯 BGM/无口播视频（ASR 全是歌词）时，
    # 画面字幕才是真实叙事。seq 延续 ASR 之后，全链路（L3 分段/L4 逐句/L4.5 成稿）一致。
    overlay = _overlay_sentences_from_frames(manifest.get("frames") or [])
    if overlay:
        base = max((int(s["seq"]) for s in sentences), default=0)
        for i, ov in enumerate(overlay, start=1):
            sentences.append(
                {
                    "seq": base + i,
                    "start_ms": ov["start_ms"],
                    "end_ms": ov["end_ms"],
                    "text": ov["text"],
                    "source": "ocr",
                }
            )
    raw_sentences: list[M.RawTranscriptSentence] = []
    # 落库就按时间顺序编 seq：转写入库顺序不是时间顺序时会污染所有按 seq 读原始句的地方
    # （真机：某片 10 句里 12 个 start_ms 逆序对，同一 start_ms=0 出现两次）。
    for i, item in enumerate(
        sorted(
            sentences,
            key=lambda x: (int(x.get("start_ms") or 0), int(x.get("seq") or 0)),
        ),
        start=1,
    ):
        row = M.RawTranscriptSentence(
            video_id=video.id,
            seq=i,
            start_ms=int(item["start_ms"]),
            end_ms=int(item["end_ms"]),
            text=str(item["text"]),
            source=str(item.get("source") or subtitle_source),
            proofread=1 if tr.get("proofread") else 0,
            confidence=None,
        )
        db.add(row)
        raw_sentences.append(row)

    raw_shots: list[M.RawShot] = []
    frames = sorted(
        (f for f in (manifest.get("frames") or []) if _clean_text(f.get("desc"))),
        key=lambda f: int(f.get("start_ms") or f.get("time_ms") or 0),
    )
    for idx, frame in enumerate(frames, start=1):
        desc = _clean_text(frame.get("desc"))
        kind = str(frame.get("kind") or "frame")
        if kind not in ("anchor", "key", "frame"):
            kind = "frame"
        row = M.RawShot(
            video_id=video.id,
            # 采集侧 seq 存在 0 基且可能重复，落库时按开始时间重排为连续序号
            seq=idx,
            kind=kind,
            start_ms=int(frame.get("start_ms") or frame.get("time_ms") or 0),
            end_ms=int(frame.get("end_ms") or frame.get("time_ms") or 0),
            desc=desc,
            path=str(frame.get("path") or "") or None,
            text_overlay=_clean_text(frame.get("text_overlay")) or None,
            style=str(frame.get("style") or "")[:32] or None,
        )
        db.add(row)
        raw_shots.append(row)

    profile = (
        await db.execute(select(M.RawAudioProfile).where(M.RawAudioProfile.video_id == video.id))
    ).scalar_one_or_none()
    if profile is None:
        profile = M.RawAudioProfile(video_id=video.id)
        db.add(profile)
    profile.bpm = int(audio.get("bpm")) if audio.get("bpm") else None
    profile.mean_volume_db = float(audio["mean_volume_db"]) if audio.get("mean_volume_db") is not None else None
    profile.has_bgm = 1 if audio.get("has_bgm") or bgm.get("ok") else 0
    profile.bgm_note = (str(bgm.get("method") or bgm.get("note") or "") or None) if (bgm or audio) else None

    energy_rows: list[dict[str, Any]] = []
    audio_file = find_audio_file(manifest)
    audio_arr = _decode_mono16k(audio_file, duration_ms=duration_ms) if audio_file else None
    if audio_arr is not None:
        energy_rows = energy_samples(audio_arr)
        for item in energy_rows:
            db.add(
                M.RawAudioEnergySample(
                    video_id=video.id,
                    seq=int(item["seq"]),
                    t_ms=int(item["t_ms"]),
                    energy=float(item["energy"]),
                )
            )

    # 画面动态事件轨：抽帧时的 1fps 帧差序列 → 转场点/运动爆发段（harness 推导）
    dyn_events = ((manifest.get("frame_plan") or {}).get("dynamic_events")) or []
    for item in dyn_events:
        db.add(
            M.RawDynamicEvent(
                video_id=video.id,
                seq=int(item.get("seq") or 0),
                event_type=str(item.get("event_type") or ""),
                t_ms=int(item.get("t_ms") or 0),
                duration_ms=int(item.get("duration_ms") or 0),
                intensity=float(item.get("intensity") or 0),
                note=str(item.get("note") or "")[:200] or None,
            )
        )

    # 场景记忆：模型把全部逐帧简报合并成的场景时间轴（完整视频记忆的场景层）
    scenes = manifest.get("scenes") or []
    for idx, sc in enumerate(scenes, start=1):
        db.add(
            M.RawScene(
                video_id=video.id,
                seq=idx,
                start_ms=int(sc.get("start_ms") or 0),
                end_ms=int(sc.get("end_ms") or 0),
                subject=str(sc.get("subject") or "")[:80],
                action=str(sc.get("action") or "")[:80],
                style=str(sc.get("style") or "")[:32] or None,
                text_overlay=str(sc.get("text_overlay") or "")[:120] or None,
                change_note=str(sc.get("change_note") or "")[:120] or None,
            )
        )

    await db.flush()
    # 与 load_raw_context 保持一致：行号必须等于时间顺序，否则 L3/L4 的时间轴会自相矛盾
    # （真机：ASR 落库顺序里同一片有 12 个 start_ms 逆序对）。落库记录的 seq 保持原值，
    # 只在这里重排并重编返回的 seq，避免影响已写入的 raw_sentence_id 关联。
    raw_sentences = sorted(raw_sentences, key=lambda r: (int(r.start_ms or 0), int(r.seq or 0)))
    return {
        "duration_ms": duration_ms,
        "platform": platform,
        "sentences": [
            {"id": r.id, "seq": i + 1, "start_ms": r.start_ms, "end_ms": r.end_ms, "text": r.text, "source": r.source}
            for i, r in enumerate(raw_sentences)
        ],
        "shots": [
            {"id": r.id, "seq": r.seq, "start_ms": r.start_ms, "end_ms": r.end_ms, "desc": r.desc}
            for r in raw_shots
        ],
        "energy": energy_rows,
        "has_bgm": bool(profile.has_bgm),
        "bpm": profile.bpm,
    }

async def load_raw_context(db: AsyncSession, video_id) -> dict[str, Any]:
    """从 raw_* 读回原料上下文（重跑/续跑时不必重新采集）。"""
    sentences = (
        await db.execute(
            select(M.RawTranscriptSentence)
            .where(M.RawTranscriptSentence.video_id == video_id)
            .order_by(M.RawTranscriptSentence.seq)
        )
    ).scalars().all()
    # ASR 落库顺序不一定等于时间顺序（真机：某片 10 句里有 12 个 start_ms 逆序对，
    # 直接按 seq 喂给模型会让 L3/L4 的「行号」与时间轴脱钩，最终段落时间自相矛盾）。
    # 这里统一按 start_ms 重排并按重排后位置重编 in-memory seq，保证「行号=时间顺序」；
    # id 不动，raw_sentence_id 仍然指向原始记录。
    sentences = sorted(sentences, key=lambda r: (int(r.start_ms or 0), int(r.seq or 0)))
    shots = (
        await db.execute(
            select(M.RawShot).where(M.RawShot.video_id == video_id).order_by(M.RawShot.seq)
        )
    ).scalars().all()
    energy = (
        await db.execute(
            select(M.RawAudioEnergySample)
            .where(M.RawAudioEnergySample.video_id == video_id)
            .order_by(M.RawAudioEnergySample.seq)
        )
    ).scalars().all()
    manifest = (
        await db.execute(select(M.RawMediaManifest).where(M.RawMediaManifest.video_id == video_id))
    ).scalar_one_or_none()
    profile = (
        await db.execute(select(M.RawAudioProfile).where(M.RawAudioProfile.video_id == video_id))
    ).scalar_one_or_none()
    duration_ms = int(
        (manifest.duration_ms if manifest else 0)
        or (sentences[-1].end_ms if sentences else 0)
        or 0
    )
    return {
        "duration_ms": duration_ms,
        "platform": (manifest.platform if manifest else None) or "unknown",
        "sentences": [
            {"id": r.id, "seq": i + 1, "start_ms": r.start_ms, "end_ms": r.end_ms, "text": r.text, "source": r.source}
            for i, r in enumerate(sentences)
        ],
        "shots": [
            {"id": r.id, "seq": r.seq, "start_ms": r.start_ms, "end_ms": r.end_ms, "desc": r.desc}
            for r in shots
        ],
        "energy": [{"seq": r.seq, "t_ms": r.t_ms, "energy": r.energy} for r in energy],
        "has_bgm": bool(profile.has_bgm) if profile else False,
        "bpm": profile.bpm if profile else None,
    }
