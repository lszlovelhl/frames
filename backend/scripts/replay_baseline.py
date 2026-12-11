#!/usr/bin/env python3
"""三层校验回放基线 CLI。

用法::

    python3 scripts/replay_baseline.py seed            # 从真实库播种样本
    python3 scripts/replay_baseline.py status          # 看样本规模
    python3 scripts/replay_baseline.py check           # 回放比对（有漂移则退出码 1）
    python3 scripts/replay_baseline.py check -v        # 打印逐条差异
    python3 scripts/replay_baseline.py freeze          # 确认新行为，刷新基线
    python3 scripts/replay_baseline.py show <sid>      # 看单条样本
    python3 scripts/replay_baseline.py contract-audit  # 看契约还漏了哪些差异路径

## 典型工作流

改 `validate.py` 或 `quality_gate.py` 里的任何阈值 / 规则之后::

    1) python3 scripts/replay_baseline.py check
    2) 读报告：语义翻转（status 翻、闸门翻）必须逐条确认；程度变化可批量接受
    3) 确认新行为是对的 → python3 scripts/replay_baseline.py freeze
    4) 再跑一次 check，应当全绿

分级口径写在 **`backend/replay.contract.yaml`**，改口径改配置，不改代码。

回放机制由通用包 **replay_guard** 提供（`~/Projects/replay_guard`）。
必须用本仓 venv 跑（系统 python3 缺 sqlalchemy）::

    cd ~/Projects/frames/backend && .venv/bin/python scripts/replay_baseline.py check
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from replay_guard import record, replayable  # noqa: E402
from replay_guard.cli import main as guard_main  # noqa: E402

from app.services.three_layer import validate  # noqa: E402

DEFAULT_DB = BACKEND / "data" / "frames.db"
STORE = BACKEND / ".replay"
CONTRACT = BACKEND / "replay.contract.yaml"


# ------------------------------------------------------------------ 待回放的业务调用


def _run_gate(input_obj: dict) -> dict:
    """整片闸门判定。纯函数，无副作用。"""
    from app.services.three_layer import quality_gate

    return quality_gate.evaluate_quality_gate(dict(input_obj or {}))


def _run_row(input_obj: dict) -> dict:
    """行级校验：用录制时冻结的上下文重建 Validator 再判一次。"""
    from app.services.three_layer.validate import Validator

    ctx = input_obj.get("validator") or {}
    validator = Validator(
        duration_ms=int(ctx.get("duration_ms") or 0),
        raw_by_seq={int(k): v for k, v in (ctx.get("raw_by_seq") or {}).items()},
        raw_by_id=dict(ctx.get("raw_by_id") or {}),
        raw_chain=list(ctx.get("raw_chain") or []),
        shot_descs=list(ctx.get("shot_descs") or []),
        whitelists={k: set(v) for k, v in (ctx.get("whitelists") or {}).items()},
    )
    v = validator.validate(
        str(input_obj.get("row_type") or ""),
        dict(input_obj.get("row") or {}),
        label=str(input_obj.get("label") or ""),
        refs=list(input_obj.get("refs") or []),
        raw_text=input_obj.get("raw_text"),
        anchor_ids=list(input_obj.get("anchor_ids") or []),
    )
    return v.as_dict()


# 只注册回放通道：row 样本由下面的 seed 从真实库播种，
# gate 样本由 pipeline 里的旁路录制，都不走装饰器自动积累。
# rebuild：这两个函数的入参本身就是整片 payload，回放时原样喂回去即可
replayable("gate", capture=False, store=STORE, rebuild=lambda inp: ((inp,), {}))(_run_gate)
replayable("row", capture=False, store=STORE, rebuild=lambda inp: ((inp,), {}))(_run_row)


# ------------------------------------------------------------------ 播种


def _rows(conn: sqlite3.Connection, table: str, where: str = "", limit: int | None = None) -> list[dict]:
    sql = f"SELECT * FROM {table}"
    if where:
        sql += f" WHERE {where}"
    if limit:
        sql += f" LIMIT {limit}"
    cur = conn.execute(sql)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def _json_field(value):
    """库里部分列存的是 JSON 字符串，还原成结构；失败就原样返回。"""
    if not isinstance(value, str):
        return value
    s = value.strip()
    if not s or s[0] not in "[{":
        return value
    try:
        return json.loads(s)
    except Exception:  # noqa: BLE001
        return value


def _seeded_keys(store: Path) -> set[tuple[str, str]]:
    """已播种过的 ``(表, 行 id)`` 集合。

    为什么不能只靠 ``record()`` 的 input 指纹做幂等：样本 input 整行进库，
    里面带着 ``created_at`` / ``updated_at`` 这两个账本列；应用每跑一次就会把
    ``updated_at`` 刷成当前时间，同一行算出来的 sid 立刻变了——播种于是**不幂等**，
    每跑一次测试就往基线里塞 6 条同一行的副本（真实踩过：1340 → 1346 → 1352）。
    表 + 行 id 才是这条样本的真实身份，用它去重。
    """
    keys: set[tuple[str, str]] = set()
    row_dir = store / "row"
    if not row_dir.is_dir():
        return keys
    for p in row_dir.glob("*.json"):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 坏样本交给 check 去报，这里只管去重
            continue
        meta = d.get("meta") or {}
        row = (d.get("input") or {}).get("row") or {}
        rid = row.get("id") or row.get("code")
        table = meta.get("table")
        if table and rid:
            keys.add((str(table), str(rid)))
    return keys


def seed(db_path: Path, limit_scripts: int | None = None, verbose: bool = True) -> dict:
    """把真实库里的行 + 真实原料链喂给 Validator，逐条录成样本。

    只录 ``row`` 样本。``gate`` 样本不在这里伪造——整片 payload 的每个字段
    都要复现 pipeline 的组装逻辑，靠推断重建会得到一份"看起来像真的"的假基线，
    那比没有基线更危险。``gate`` 样本交给 pipeline 里的 ``capture`` 旁路自然积累。
    """
    if not db_path.is_file():
        raise SystemExit(f"数据库不存在：{db_path}")

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    stats = {"sentences": 0, "segments": 0, "scripts": 0, "lib": 0, "skipped": 0, "dedup": 0}
    seeded = _seeded_keys(STORE)

    def _already(table: str, row: dict) -> bool:
        rid = row.get("id") or row.get("code")
        return bool(rid) and (table, str(rid)) in seeded

    # 全库白名单（与 pipeline 的 validate.load_whitelists 同源）
    tags = [(r["code"], r["dimension"]) for r in _rows(conn, "lib_tag")]
    whitelists = validate.load_whitelists(tags)
    wl_json = {k: sorted(v) for k, v in whitelists.items()}

    scripts = _rows(conn, "script_script")
    if limit_scripts:
        scripts = scripts[:limit_scripts]

    for sc in scripts:
        video_id = sc.get("video_id")
        raw_sentences = _rows(conn, "raw_transcript_sentence", f"video_id = '{video_id}'")
        raw_sentences.sort(key=lambda r: int(r.get("seq") or 0))
        if not raw_sentences:
            stats["skipped"] += 1
            continue

        shots = _rows(conn, "raw_shot", f"video_id = '{video_id}'")
        shots.sort(key=lambda r: int(r.get("seq") or 0))
        shot_descs = [str(s.get("desc") or "") for s in shots]
        duration_ms = int(sc.get("duration_ms") or 0) or max(
            (int(r.get("end_ms") or 0) for r in raw_sentences), default=0
        )

        # 与 pipeline 一致：raw_by_seq / raw_by_id 装的是"句子"，raw_chain 才来自原始句
        line_map = {int(r["seq"]): r for r in raw_sentences}
        raw_by_id = {str(r["id"]): r for r in raw_sentences}
        raw_chain = [
            {"id": str(r["id"]), "seq": int(r["seq"]), "text": str(r["text"])} for r in raw_sentences
        ]
        raw_text_by_id = {str(r["id"]): str(r["text"]) for r in raw_sentences}
        seq_by_id = {str(r["id"]): int(r["seq"]) for r in raw_sentences}

        validator_ctx = {
            "duration_ms": duration_ms,
            "raw_by_seq": {str(k): v for k, v in line_map.items()},
            "raw_by_id": raw_by_id,
            "raw_chain": raw_chain,
            "shot_descs": shot_descs,
            "whitelists": wl_json,
        }

        # ---- 句级：script_sentence ----
        for row in _rows(conn, "script_sentence", f"script_id = '{sc['id']}'"):
            if _already("script_sentence", row):
                stats["dedup"] += 1
                continue
            raw_id = str(row.get("raw_sentence_id") or "")
            raw_text = raw_text_by_id.get(raw_id)
            label = f"句 {seq_by_id.get(raw_id, row.get('seq'))}"
            payload = {
                "row_type": "script_sentence",
                "row": {
                    **row,
                    "subtitle_source": "asr",
                    "quote": row.get("quote") or "",
                },
                "label": label,
                "raw_text": raw_text,
                "anchor_ids": [raw_id] if raw_id else [],
                "validator": validator_ctx,
            }
            out = _run_row(payload)
            record(
                "row",
                payload,
                out,
                meta={
                    "label": label,
                    "script_id": sc["id"],
                    "video_id": video_id,
                    "table": "script_sentence",
                    "source": "seed:frames.db",
                },
                store=STORE,
            )
            stats["sentences"] += 1

        # ---- 段级：script_segment ----
        for row in _rows(conn, "script_segment", f"script_id = '{sc['id']}'"):
            if _already("script_segment", row):
                stats["dedup"] += 1
                continue
            label = f"段 {row.get('seq')}"
            payload = {
                "row_type": "script_segment",
                "row": row,
                "label": label,
                "validator": validator_ctx,
            }
            out = _run_row(payload)
            record(
                "row",
                payload,
                out,
                meta={
                    "label": label,
                    "script_id": sc["id"],
                    "video_id": video_id,
                    "table": "script_segment",
                    "source": "seed:frames.db",
                },
                store=STORE,
            )
            stats["segments"] += 1

        stats["scripts"] += 1

    # ---- 元素库：lib_hook / lib_method（全库，与具体视频无关）----
    for table in ("lib_hook", "lib_method"):
        for row in _rows(conn, table):
            if _already(table, row):
                stats["dedup"] += 1
                continue
            payload = {
                "row_type": table,
                "row": {**row, "variants": _json_field(row.get("variants")),
                        "imagination": _json_field(row.get("imagination"))},
                "label": str(row.get("code") or row.get("name") or ""),
                "validator": {
                    "duration_ms": 0,
                    "raw_by_seq": {}, "raw_by_id": {}, "raw_chain": [],
                    "shot_descs": [], "whitelists": wl_json,
                },
            }
            out = _run_row(payload)
            record(
                "row",
                payload,
                out,
                meta={"label": str(row.get("code") or ""), "table": table, "source": "seed:frames.db"},
                store=STORE,
            )
            stats["lib"] += 1

    conn.close()

    if verbose:
        print(f"播种完成：句 {stats['sentences']} 条、段 {stats['segments']} 条、"
              f"元素 {stats['lib']} 条（覆盖 {stats['scripts']} 个拆解成品）")
        if stats["skipped"]:
            print(f"跳过 {stats['skipped']} 个无原料句的 script")
    return stats




# ------------------------------------------------------------------ 入口


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "seed":
        limit = None
        rest = argv[1:]
        if rest and rest[0].isdigit():
            limit = int(rest[0])
        seed(DEFAULT_DB, limit_scripts=limit)
        argv = ["status"]
    # 固定样本目录与契约，避免在不同 cwd 下跑到别处
    argv = ["--store", str(STORE), "--contract", str(CONTRACT), *argv]
    return guard_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
