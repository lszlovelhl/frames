"""播种幂等的回归测试。

真实故障：样本 input 整行进库，带着 ``created_at`` / ``updated_at``；应用每跑一次
就把 ``updated_at`` 刷成 now，于是 ``sample_id``（input 指纹）每次都不一样 ——
``seed`` 变成"每跑一次加 6 条副本"，基线从 1340 一路涨到 1352，谁也没发现。

修法：指纹只负责"内容去重"，样本的真实身份是 ``(表, 行 id)``，播种前先建索引。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]


def _script():
    # replay_baseline.py 模块级导入本机私有包 replay_guard，CI 没有它。
    # 这里只测播种去重逻辑，缺包就整份跳过。
    pytest.importorskip("replay_guard", reason="replay_guard 未安装（本机私有包），跳过播种回归")
    sys.path.insert(0, str(BACKEND / "scripts"))
    import replay_baseline as rb

    return rb


def _write_sample(root: Path, *, table: str, rid: str, updated_at: str) -> None:
    d = root / "row"
    d.mkdir(parents=True, exist_ok=True)
    payload = {
        "kind": "row",
        "sid": f"sid-{updated_at}",
        "meta": {"table": table, "label": rid},
        "input": {
            "row_type": table,
            "row": {"id": rid, "code": rid, "updated_at": updated_at, "created_at": "x"},
        },
        "expected": {"ok": True},
    }
    (d / f"{table}-{rid}-{updated_at}.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )


def test_同一行不同_updated_at_只算一条(tmp_path):
    rb = _script()
    _write_sample(tmp_path, table="lib_method", rid="aaa", updated_at="2026-12-04T10:00:00")
    _write_sample(tmp_path, table="lib_method", rid="aaa", updated_at="2026-12-05T10:00:00")
    keys = rb._seeded_keys(tmp_path)
    assert keys == {("lib_method", "aaa")}, "同一行的两份副本必须收敛成一个身份"


def test_不同行与不同表分别计数(tmp_path):
    rb = _script()
    _write_sample(tmp_path, table="lib_method", rid="aaa", updated_at="t1")
    _write_sample(tmp_path, table="lib_method", rid="bbb", updated_at="t1")
    _write_sample(tmp_path, table="script_sentence", rid="aaa", updated_at="t1")
    assert rb._seeded_keys(tmp_path) == {
        ("lib_method", "aaa"),
        ("lib_method", "bbb"),
        ("script_sentence", "aaa"),
    }


def test_坏样本不影响建索引(tmp_path):
    rb = _script()
    root = tmp_path / "row"
    root.mkdir(parents=True)
    (root / "broken.json").write_text("{not json", encoding="utf-8")
    _write_sample(tmp_path, table="lib_method", rid="aaa", updated_at="t1")
    assert rb._seeded_keys(tmp_path) == {("lib_method", "aaa")}
