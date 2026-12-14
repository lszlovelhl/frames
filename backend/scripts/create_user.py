"""建一个本机账号（注册口子关掉之后，给测试者发账号用）。

用法：
    .venv/bin/python scripts/create_user.py <用户名> <密码> [显示名]
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from app.core.config import DATABASE_URL  # noqa: E402
from app.services import auth as auth_service  # noqa: E402


async def main(username: str, password: str, display_name: str) -> None:
    engine = create_async_engine(DATABASE_URL)
    Session = async_sessionmaker(engine, expire_on_commit=False)
    async with Session() as db:
        try:
            res = await auth_service.register(db, username, password, display_name)
            await db.commit()
            print({k: v for k, v in res.items() if k != "token"})
        except Exception as exc:  # 已存在等情况
            print({"ok": False, "error": str(exc)})
    await engine.dispose()


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print(__doc__)
        raise SystemExit(1)
    asyncio.run(
        main(sys.argv[1], sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else sys.argv[1])
    )
