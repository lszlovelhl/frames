"""回看窗口定位离线体检：只读真实库，零模型调用。

用法：
    cd backend && .venv/bin/python scripts/zoom_report.py              # 全库汇总
    cd backend && .venv/bin/python scripts/zoom_report.py --limit 20   # 只看前 20 条
    cd backend && .venv/bin/python scripts/zoom_report.py --video 0821 # 单条明细

回答三个问题：
1. 规则挑出来的窗口，一条片子平均几个、覆盖多少时长；
2. 对比"整片 1fps"能省多少帧（成本口径）；
3. 各条规则各贡献多少窗口（哪条规则在干活，哪条是摆设）。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select  # noqa: E402

from app import models as M  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.services import structure_roles, zoom_windows  # noqa: E402


async def _load(db, script: M.ScriptScript) -> dict:
    segs = (
        await db.execute(
            select(M.ScriptSegment)
            .where(M.ScriptSegment.script_id == script.id)
            .order_by(M.ScriptSegment.seq)
        )
    ).scalars().all()
    turns = (
        await db.execute(
            select(M.ScriptTurnPoint)
            .where(M.ScriptTurnPoint.script_id == script.id)
            .order_by(M.ScriptTurnPoint.t_ms)
        )
    ).scalars().all()
    curve = (
        await db.execute(
            select(M.ScriptEmotionCurve).where(
                M.ScriptEmotionCurve.script_id == script.id
            )
        )
    ).scalar_one_or_none()
    shots = (
        await db.execute(
            select(M.RawShot)
            .where(M.RawShot.video_id == script.video_id)
            .order_by(M.RawShot.seq)
        )
    ).scalars().all()
    sentences = (
        await db.execute(
            select(M.RawTranscriptSentence)
            .where(M.RawTranscriptSentence.video_id == script.video_id)
            .order_by(M.RawTranscriptSentence.seq)
        )
    ).scalars().all()
    return {
        "segments": segs,
        "turns": turns,
        "curve": curve,
        "shots": shots,
        "sentences": sentences,
    }


def _fmt_windows(result: dict) -> str:
    lines = []
    for w in result["windows"]:
        start, end = w["start_ms"] / 1000, w["end_ms"] / 1000
        lines.append(
            f"    {w['label']:<5} {start:>7.1f}s~{end:<7.1f}s "
            f"{w['frames']}帧 {w['fps']:.1f}fps  ← {' / '.join(w['reasons'])[:38]}"
        )
    return "\n".join(lines)


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="只看前 N 条")
    ap.add_argument("--video", default="", help="单条视频 id 前缀")
    args = ap.parse_args()

    async with SessionLocal() as db:
        stmt = select(M.ScriptScript).order_by(M.ScriptScript.created_at)
        if args.video:
            stmt = select(M.ScriptScript).where(
                M.ScriptScript.video_id.like(f"{args.video}%")
            )
        scripts = (await db.execute(stmt)).scalars().all()
        if args.limit:
            scripts = scripts[: args.limit]
        if not scripts:
            print("库里没有可体检的脚本（先跑几条拆解）")
            return 1

        rows: list[dict] = []
        rule_counter: Counter[str] = Counter()
        totals = Counter()
        for script in scripts:
            data = await _load(db, script)
            roles = structure_roles.build_roles(data["segments"])
            summary = structure_roles.summarize(roles)
            result = zoom_windows.locate(
                segments=data["segments"],
                turns=data["turns"],
                curve=data["curve"],
                shots=data["shots"],
                sentences=data["sentences"],
                duration_ms=script.duration_ms,
                roles_missing=summary["missing"],
            )
            for w in result["windows"]:
                rule_counter[w["label"]] += 1
            totals["windows"] += result["window_count"]
            totals["zoom_frames"] += result["zoom_frames"]
            totals["baseline_frames"] += result["baseline_frames"]
            totals["videos"] += 1
            rows.append({"script": script, "summary": summary, "result": result})

        if args.video:
            for row in rows:
                s, r = row["script"], row["result"]
                print(f"\n[{s.video_id}] {s.title or '(无标题)'}")
                print(
                    f"  段数 {r['signals']['segments']} · 转折点 "
                    f"{r['signals']['turns']} · 情绪曲线 {'有' if r['signals']['curve'] else '无'}"
                    f" · 已有镜头 {r['signals']['shots']} · 缺项 {row['summary']['missing'] or '无'}"
                )
                print(_fmt_windows(r))
                print(
                    f"  → {r['window_count']} 窗 / {r['coverage_pct']}% 时长 / "
                    f"{r['zoom_frames']} 帧 vs 整片 1fps {r['baseline_frames']} 帧 "
                    f"(省 {r['saving_pct']}%) · 最低 {r['min_fps']}fps"
                )
            return 0

        print(f"体检 {totals['videos']} 条 · 库内脚本共 {len(scripts)} 条\n")
        print("规则贡献：", " · ".join(f"{k} {v}" for k, v in rule_counter.most_common()))
        avg_win = totals["windows"] / max(totals["videos"], 1)
        avg_zoom = totals["zoom_frames"] / max(totals["videos"], 1)
        avg_base = totals["baseline_frames"] / max(totals["videos"], 1)
        saving = (
            (1 - totals["zoom_frames"] / totals["baseline_frames"]) * 100
            if totals["baseline_frames"]
            else 0
        )
        print(
            f"平均每条 {avg_win:.1f} 个窗口 / {avg_zoom:.0f} 帧，"
            f"整片 1fps 要 {avg_base:.0f} 帧 → 省 {saving:.1f}% 视觉调用"
        )

        empty = [r for r in rows if not r["result"]["windows"]]
        no_turn = [r for r in rows if r["result"]["signals"]["turns"] == 0]
        no_shot = [r for r in rows if r["result"]["signals"]["shots"] == 0]
        print(
            f"信号缺口：无窗口 {len(empty)} 条 · 无转折点 {len(no_turn)} 条 · 无镜头表 {len(no_shot)} 条"
        )

        for row in sorted(rows, key=lambda r: -r["result"]["saving_pct"])[:3]:
            s, r = row["script"], row["result"]
            print(f"\n省得最多：{s.title or s.video_id[:8]}  省 {r['saving_pct']}%")
            print(_fmt_windows(r))
        return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))