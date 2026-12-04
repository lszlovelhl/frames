#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""提示词漂移只读检查。

逐 code 比对代码内置 ``TEMPLATES`` 与数据库 ``prompt_templates`` 的 active 行，
输出漂移清单；数据库以 ``mode=ro`` 只读打开，本脚本不写库。

WAL 模式库在缺少 ``-wal`` 边车、且所在目录不可写（无法生成 ``-shm``）时，
``mode=ro`` 会打不开；此时回退 ``mode=ro&immutable=1``。存在 ``-wal`` 时
不回退，避免跳过未合并的 WAL 读到旧内容。

用法：
    PYTHONPATH=backend python backend/scripts/check_prompt_drift.py <db_path> [code ...]

退出码：0=全部一致；1=存在漂移；2=库/表缺失、code 未知或无 active 行。
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.services.three_layer.prompts import TEMPLATES  # noqa: E402

FRAGMENT_CHARS = 40

SELECT_ACTIVE = (
    "SELECT content, version FROM prompt_templates "
    "WHERE code = ? AND status = 'active' "
    "ORDER BY version DESC LIMIT 1"
)

# 打开后立刻读一次 schema，让 WAL 库缺少 -shm 的读错误在建连阶段暴露。
PROBE_SCHEMA = "SELECT count(*) FROM sqlite_master"


def _connect_readonly(db_path: Path) -> tuple[sqlite3.Connection | None, str | None]:
    """只读打开数据库；冷 WAL 库（无 -wal 边车）回退 immutable=1。"""
    db_file = db_path.resolve()
    conn: sqlite3.Connection | None = None
    first_error = ""
    try:
        conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
        conn.execute(PROBE_SCHEMA).fetchone()
        return conn, None
    except sqlite3.Error as exc:
        first_error = str(exc)
        if conn is not None:
            conn.close()
            conn = None

    if not Path(f"{db_file}-wal").exists():
        try:
            conn = sqlite3.connect(f"file:{db_file}?mode=ro&immutable=1", uri=True)
            conn.execute(PROBE_SCHEMA).fetchone()
            return conn, None
        except sqlite3.Error:
            if conn is not None:
                conn.close()

    return None, first_error


def _fragment(text: str, start: int) -> str:
    """从首个差异字符起截取片段，换行转义为字面量 \\n。"""
    snippet = text[start : start + FRAGMENT_CHARS]
    return snippet.replace("\r", "\\r").replace("\n", "\\n")


def _first_diff(db_content: str, code_content: str) -> tuple[str, str]:
    """返回 (db 片段, code 片段)，均从首个不同字符开始。"""
    limit = min(len(db_content), len(code_content))
    index = 0
    while index < limit and db_content[index] == code_content[index]:
        index += 1
    return _fragment(db_content, index), _fragment(code_content, index)


def _resolve_codes(raw_codes: list[str]) -> list[str]:
    """无参数时比对全部 code；指定时按入参顺序去重。"""
    if not raw_codes:
        return sorted(TEMPLATES)
    codes: list[str] = []
    for code in raw_codes:
        if code not in codes:
            codes.append(code)
    return codes


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print("ERROR 缺少 db_path（用法：check_prompt_drift.py <db_path> [code ...]）")
        return 2

    db_path = Path(args[0]).expanduser()
    codes = _resolve_codes(args[1:])

    if not db_path.is_file():
        print(f"ERROR 数据库文件不存在：{db_path}")
        return 2

    conn, open_error = _connect_readonly(db_path)
    if conn is None:
        print(f"ERROR 无法只读打开数据库 {db_path}：{open_error}")
        return 2

    exit_code = 0
    try:
        for code in codes:
            if code not in TEMPLATES:
                print(f"ERROR 未知 code：{code}")
                exit_code = 2
                continue

            try:
                row = conn.execute(SELECT_ACTIVE, (code,)).fetchone()
            except sqlite3.Error as exc:
                print(f"ERROR 查询 {code} 失败：{exc}")
                return 2

            if row is None:
                print(f"MISSING {code} (no active row)")
                exit_code = 2
                continue

            db_content = row[0] or ""
            version = row[1]
            code_content = TEMPLATES[code]["content"]
            if db_content == code_content:
                print(f"OK {code} v{version}")
                continue

            db_snippet, code_snippet = _first_diff(db_content, code_content)
            print(f"DRIFT {code} db=v{version} code=changed")
            print(f"  db  : {db_snippet}")
            print(f"  code: {code_snippet}")
            if exit_code < 1:
                exit_code = 1
    finally:
        conn.close()

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
