"""check_prompt_drift.py 的退出码与输出关键字测试。

用 ``tmp_path`` + 标准库 ``sqlite3`` 构造最小 ``prompt_templates`` 表，
通过子进程断言脚本真实退出码与 stdout，不依赖真实业务库。
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from app.services.three_layer.prompts import TEMPLATES

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_prompt_drift.py"
CODE = "tl1_topline"


def _create_table(db: Path) -> None:
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE prompt_templates ("
        "code TEXT, content TEXT, version INTEGER, status TEXT)"
    )
    conn.commit()
    conn.close()


def _insert_row(
    db: Path, code: str, content: str, version: int = 1, status: str = "active"
) -> None:
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO prompt_templates (code, content, version, status) "
        "VALUES (?, ?, ?, ?)",
        (code, content, version, status),
    )
    conn.commit()
    conn.close()


def _run(*args: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *(str(a) for a in args)],
        capture_output=True,
        text=True,
    )


def test_all_active_rows_match_exits_zero(tmp_path):
    db = tmp_path / "match.db"
    _create_table(db)
    for code in sorted(TEMPLATES):
        _insert_row(db, code, TEMPLATES[code]["content"])

    result = _run(db)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("OK ") == len(TEMPLATES)


def test_single_code_match_prints_ok_with_version(tmp_path):
    db = tmp_path / "match.db"
    _create_table(db)
    _insert_row(db, CODE, TEMPLATES[CODE]["content"], version=3)

    result = _run(db, CODE)

    assert result.returncode == 0, result.stdout + result.stderr
    assert f"OK {CODE} v3" in result.stdout


def test_drift_exits_one_and_shows_both_fragments(tmp_path):
    db = tmp_path / "drift.db"
    _create_table(db)
    content = TEMPLATES[CODE]["content"]
    middle = len(content) // 2
    drifted = content[:middle] + "【漂移】" + content[middle + 2 :]
    _insert_row(db, CODE, drifted, version=2)

    result = _run(db, CODE)

    assert result.returncode == 1, result.stdout + result.stderr
    assert f"DRIFT {CODE} db=v2 code=changed" in result.stdout
    assert "  db  : 【漂移】" in result.stdout
    expected_code = content[middle : middle + 40].replace("\r", "\\r").replace("\n", "\\n")
    assert expected_code
    assert f"  code: {expected_code}" in result.stdout


def test_missing_active_row_exits_two(tmp_path):
    db = tmp_path / "missing.db"
    _create_table(db)
    _insert_row(db, CODE, "旧内容", version=1, status="archived")

    result = _run(db, CODE)

    assert result.returncode == 2, result.stdout + result.stderr
    assert f"MISSING {CODE} (no active row)" in result.stdout


def test_missing_db_file_exits_two(tmp_path):
    db = tmp_path / "no-such.db"

    result = _run(db, CODE)

    assert result.returncode == 2, result.stdout + result.stderr
    assert "ERROR" in result.stdout
    assert str(db) in result.stdout


def test_missing_table_exits_two(tmp_path):
    db = tmp_path / "empty.db"
    sqlite3.connect(db).close()

    result = _run(db, CODE)

    assert result.returncode == 2, result.stdout + result.stderr
    assert "ERROR" in result.stdout
    assert "prompt_templates" in result.stdout


@pytest.mark.skipif(
    os.name != "posix" or getattr(os, "geteuid", lambda: 0)() == 0,
    reason="用目录权限模拟只读库，需要非 root 的 POSIX 环境",
)
def test_cold_wal_db_falls_back_to_immutable(tmp_path):
    """真实库是 WAL 模式且无 -wal 边车，只读目录下应回退 immutable 打开。"""
    db_dir = tmp_path / "cold"
    db_dir.mkdir()
    db = db_dir / "wal.db"
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE prompt_templates ("
        "code TEXT, content TEXT, version INTEGER, status TEXT)"
    )
    conn.execute(
        "INSERT INTO prompt_templates (code, content, version, status) "
        "VALUES (?, ?, ?, ?)",
        (CODE, TEMPLATES[CODE]["content"], 1, "active"),
    )
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    conn.close()
    # 部分 Python/sqlite 组合在关闭后仍残留 0 字节 WAL/32KB SHM；
    # 清掉边车，模拟真实库“冷 WAL”（主库头仍是 WAL 模式）。
    wal = Path(f"{db}-wal")
    if wal.exists():
        assert wal.stat().st_size == 0
        wal.unlink()
    Path(f"{db}-shm").unlink(missing_ok=True)
    assert not wal.exists()

    db_dir.chmod(0o555)
    try:
        result = _run(db, CODE)
    finally:
        db_dir.chmod(0o755)

    assert result.returncode == 0, result.stdout + result.stderr
    assert f"OK {CODE} v1" in result.stdout
