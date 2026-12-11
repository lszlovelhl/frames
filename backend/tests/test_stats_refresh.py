"""stats_refresh：基准固化 / 脏快照清洗 / diff 口径 / 热评保留策略。

这一层的 bug 不会抛异常，只会让页面上的数字悄悄不对：

- 抖音不公开播放量，旧快照里写过的 ``view_count=0`` 是假数据。
  如果不清洗，diff 会算出「播放量从 0 涨到 0」甚至负数；
- 抖音分享页没有热评，采集器返回 ``comments=None``。
  这时若按 bilibili 的策略"先删后插"，会把已有热评删光；
- 基准只应固化一次，反复覆盖会让"变化量"永远回到 0。

所以这里断言的都是**口径**，不是流程能否跑通。
"""
from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import models as M
from app.services import stats_refresh


@pytest.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite://")
    tables = [M.Video.__table__, M.VideoStat.__table__, M.VideoComment.__table__]
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: M.Base.metadata.create_all(c, tables=tables))
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        yield session
    await engine.dispose()


async def make_video(db, **kw) -> M.Video:
    params = {
        "platform": "bilibili",
        "url": "https://www.bilibili.com/video/BV1xx411c7mD",
        "title": "未命名视频",
    }
    params.update(kw)
    video = M.Video(**params)
    db.add(video)
    await db.commit()
    return video


def _bili_data(**kw) -> dict:
    data = {
        "title": "B站标题",
        "bvid": "BV1xx411c7mD",
        "publish_ts": 1_700_000_000,
        "stats": {
            "view_count": 1000,
            "like_count": 100,
            "collect_count": 20,
            "share_count": 5,
            "comment_count": 30,
            "danmaku_count": 7,
            "coin_count": 9,
        },
        "author": {"name": "UP主", "avatar": "https://a.jpg", "uid": "u1", "fans": 500, "likes": 900},
        "comments": [
            {"comment_id": "r1", "user_name": "甲", "content": "一", "like_count": 3},
            {"comment_id": "r2", "user_name": "乙", "content": "二", "like_count": 8},
        ],
        "warnings": [],
    }
    data.update(kw)
    return data


# ---------- 数值与时间小工具 ----------


def test_num_tolerates_bad_values():
    assert stats_refresh._num({"a": 3}, "a") == 3
    assert stats_refresh._num({"a": "12"}, "a") == 12
    assert stats_refresh._num({"a": None}, "a") == 0
    assert stats_refresh._num({"a": "abc"}, "a") == 0
    assert stats_refresh._num({}, "a") == 0


def test_dirty_douyin_baseline_only_when_zero_present():
    assert stats_refresh._dirty_douyin_baseline({"view_count": 0, "like_count": 3}) is True
    # 没有这个键 ≠ 脏数据：抖音本来就不写 view_count
    assert stats_refresh._dirty_douyin_baseline({"like_count": 3}) is False
    assert stats_refresh._dirty_douyin_baseline({"view_count": 12}) is False


def test_as_utc_attaches_utc_to_naive():
    naive = datetime(2026, 1, 1, 12, 0, 0)
    assert stats_refresh._as_utc(naive) == naive.replace(tzinfo=UTC)
    aware = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    assert stats_refresh._as_utc(aware) == aware
    assert stats_refresh._as_utc(None) is None


# ---------- 视图口径 ----------


async def test_view_without_latest_has_empty_diff(db):
    video = await make_video(db, stats_snapshot={"view_count": 100})
    view = await stats_refresh.build_stats_view(video, db=db)
    assert view["baseline"] == {"view_count": 100}
    assert view["latest"] == {}
    # 从未刷新成功时 diff 必须为空，不能把基准减成负数
    assert view["diff"] == {}
    assert view["warnings"] == []


async def test_view_diff_only_counts_known_keys(db):
    video = await make_video(db, stats_snapshot={"view_count": 100, "like_count": 10})
    view = await stats_refresh.build_stats_view(
        video, latest={"view_count": 130, "like_count": 11, "unknown_metric": 5}
    )
    assert view["diff"] == {"view_count": 30, "like_count": 1}


async def test_view_douyin_has_no_view_count_diff(db):
    video = await make_video(db, platform="douyin", stats_snapshot={"like_count": 10})
    view = await stats_refresh.build_stats_view(
        video, latest={"like_count": 15, "comment_count": 2}
    )
    assert "view_count" not in view["diff"]
    assert view["diff"]["like_count"] == 5


async def test_view_restores_latest_from_history_filtering_fake_zero(db):
    video = await make_video(db, platform="douyin", stats_snapshot={"like_count": 10})
    db.add(
        M.VideoStat(
            video_id=video.id,
            play_count=0,  # 抖音占位，不是真播放
            like_count=88,
            collect_count=0,
            comment_count=4,
        )
    )
    await db.commit()
    view = await stats_refresh.build_stats_view(video, db=db)
    assert view["latest"]["like_count"] == 88
    # play_count=0 且基准里没有 view_count → 不展示假 0
    assert "view_count" not in view["latest"]


async def test_view_comments_sorted_by_like_desc(db):
    video = await make_video(db)
    for cid, likes in (("a", 1), ("b", 9), ("c", 5)):
        db.add(M.VideoComment(video_id=video.id, comment_id=cid, content=cid, like_count=likes))
    await db.commit()
    view = await stats_refresh.build_stats_view(video, db=db)
    assert [c["comment_id"] for c in view["comments"]] == ["b", "c", "a"]


async def test_view_author_block_passes_through(db):
    video = await make_video(db, author_name="作者", author_fans=10, author_likes=20)
    view = await stats_refresh.build_stats_view(video)
    assert view["author"] == {
        "name": "作者",
        "avatar": None,
        "fans": 10,
        "likes": 20,
    }


# ---------- 历史时序 ----------


async def test_history_points_phase_and_dimensions(db):
    now = datetime.now(UTC)
    video = await make_video(
        db,
        stats_snapshot={"view_count": 100, "like_count": 10},
        stats_baseline_at=now - timedelta(hours=1),
        stats_updated_at=now,
    )
    db.add(
        M.VideoStat(
            video_id=video.id, fetched_at=now - timedelta(hours=1),
            play_count=100, like_count=10,
        )
    )
    db.add(
        M.VideoStat(
            video_id=video.id, fetched_at=now, play_count=160, like_count=30,
        )
    )
    await db.commit()

    hist = await stats_refresh.build_stats_history(video, db)
    assert hist["series_keys"] == ["view_count", "like_count"]
    assert [p["phase"] for p in hist["points"]] == ["baseline", "latest"]
    assert hist["points"][1]["view_count"] == 160
    assert hist["latest"] == {"view_count": 160, "like_count": 30}


async def test_history_douyin_dirty_baseline_drops_view_dimension(db):
    video = await make_video(
        db, platform="douyin", stats_snapshot={"view_count": 0, "like_count": 4}
    )
    db.add(M.VideoStat(video_id=video.id, play_count=0, like_count=4))
    await db.commit()

    hist = await stats_refresh.build_stats_history(video, db)
    assert "view_count" not in hist["baseline"]
    assert "view_count" not in hist["series_keys"]
    # 维度不支持时点位给 null，而不是 0
    assert hist["points"][0]["view_count"] is None


async def test_history_bilibili_includes_coin_count(db):
    video = await make_video(db, stats_snapshot={"view_count": 1, "coin_count": 3})
    db.add(M.VideoStat(video_id=video.id, play_count=5, extra={"coin_count": 7}))
    await db.commit()

    hist = await stats_refresh.build_stats_history(video, db)
    assert "coin_count" in hist["series_keys"]
    assert hist["points"][0]["coin_count"] == 7
    assert hist["latest"]["coin_count"] == 7


async def test_history_without_rows_returns_empty_points(db):
    video = await make_video(db, stats_snapshot={"view_count": 1})
    hist = await stats_refresh.build_stats_history(video, db)
    assert hist["points"] == []
    assert hist["latest"] == {}
    assert hist["series_keys"] == ["view_count"]


# ---------- 刷新：bilibili ----------


async def test_refresh_unknown_platform_returns_none(db):
    video = await make_video(db, platform="xiaohongshu")
    assert await stats_refresh.refresh_video_public(video, db) is None


async def test_bilibili_baseline_fixed_once(db, monkeypatch):
    video = await make_video(db)
    monkeypatch.setattr(stats_refresh, "_fetch_bili", _as_async(_bili_data()))
    monkeypatch.setattr(stats_refresh.cookies, "get_cookie_file_for", lambda p: None)

    view = await stats_refresh._refresh_bilibili(video, db)
    assert view is not None
    assert video.stats_snapshot["view_count"] == 1000
    first_baseline_at = video.stats_baseline_at
    assert first_baseline_at is not None
    # 标题与 bvid 被回填
    assert video.title == "B站标题"
    assert video.platform_video_id == "BV1xx411c7mD"

    # 第二次抓取：基准不能再被覆盖，否则 diff 永远归零
    monkeypatch.setattr(
        stats_refresh,
        "_fetch_bili",
        _as_async(_bili_data(stats={"view_count": 1300, "like_count": 120})),
    )
    view2 = await stats_refresh._refresh_bilibili(video, db)
    assert video.stats_snapshot["view_count"] == 1000
    assert video.stats_baseline_at == first_baseline_at
    assert view2["diff"]["view_count"] == 300


async def test_bilibili_without_bvid_returns_none(db, monkeypatch):
    video = await make_video(db, platform="bilibili", url="https://example.com/nothing")
    called = {"n": 0}

    async def fake(*a, **kw):
        called["n"] += 1
        return _bili_data()

    monkeypatch.setattr(stats_refresh, "_fetch_bili", fake)
    assert await stats_refresh._refresh_bilibili(video, db) is None
    assert called["n"] == 0


async def test_bilibili_fetch_error_returns_none(db, monkeypatch):
    video = await make_video(db)

    async def boom(*a, **kw):
        raise RuntimeError("风控")

    monkeypatch.setattr(stats_refresh, "_fetch_bili", boom)
    monkeypatch.setattr(stats_refresh.cookies, "get_cookie_file_for", lambda p: None)
    assert await stats_refresh._refresh_bilibili(video, db) is None


async def test_bilibili_persists_stat_row_and_replaces_comments(db, monkeypatch):
    video = await make_video(db)
    db.add(M.VideoComment(video_id=video.id, comment_id="old", content="旧评论"))
    await db.commit()

    monkeypatch.setattr(stats_refresh, "_fetch_bili", _as_async(_bili_data()))
    monkeypatch.setattr(stats_refresh.cookies, "get_cookie_file_for", lambda p: None)
    await stats_refresh._refresh_bilibili(video, db)

    rows = (await db.execute(select(M.VideoStat))).scalars().all()
    assert len(rows) == 1
    assert rows[0].play_count == 1000
    assert rows[0].extra == {"coin_count": 9}

    comments = (await db.execute(select(M.VideoComment))).scalars().all()
    assert {c.comment_id for c in comments} == {"r1", "r2"}


# ---------- 刷新：douyin ----------


def _douyin_data(**kw) -> dict:
    data = {
        "title": "抖音标题",
        "publish_ts": 1_700_000_100,
        "stats": {"like_count": 50, "comment_count": 4, "collect_count": 6, "share_count": 2},
        "author": {"name": "抖音作者", "avatar": "https://d.jpg", "uid": "sec1", "fans": 88, "likes": 99},
        "comments": None,
        "warnings": ["抖音热评抓取失败（保留既有热评）"],
    }
    data.update(kw)
    return data


async def test_douyin_author_is_force_aligned(db, monkeypatch):
    video = await make_video(
        db, platform="douyin", title="抖音标题", author_name="旧昵称", author_id="old_uid"
    )
    monkeypatch.setattr(stats_refresh, "_fetch_douyin", _as_async(_douyin_data()))
    monkeypatch.setattr(stats_refresh.cookies, "get_cookie_file_for", lambda p: None)
    await stats_refresh._refresh_douyin(video, db)
    # 抖音元数据以采集器为准，不能沿用"非空不覆盖"
    assert video.author_name == "抖音作者"
    assert video.author_id == "sec1"
    assert video.author_fans == 88
    assert video.author_likes == 99


async def test_douyin_cleans_dirty_view_count_baseline(db, monkeypatch):
    video = await make_video(
        db,
        platform="douyin",
        stats_snapshot={"view_count": 0, "like_count": 10},
        stats_baseline_at=datetime.now(UTC),
    )
    monkeypatch.setattr(stats_refresh, "_fetch_douyin", _as_async(_douyin_data()))
    monkeypatch.setattr(stats_refresh.cookies, "get_cookie_file_for", lambda p: None)
    await stats_refresh._refresh_douyin(video, db)
    assert "view_count" not in video.stats_snapshot
    assert video.stats_snapshot["like_count"] == 10


async def test_douyin_without_baseline_rebuilds_from_real_stats(db, monkeypatch):
    video = await make_video(db, platform="douyin", stats_snapshot={"view_count": 0})
    monkeypatch.setattr(stats_refresh, "_fetch_douyin", _as_async(_douyin_data()))
    monkeypatch.setattr(stats_refresh.cookies, "get_cookie_file_for", lambda p: None)
    view = await stats_refresh._refresh_douyin(video, db)
    assert video.stats_baseline_at is not None
    assert video.stats_snapshot == _douyin_data()["stats"]
    # 基准与最新一致 → 首次刷新 diff 全 0，而不是拿旧脏数据算出暴涨
    assert set(view["diff"].values()) == {0}


async def test_douyin_keeps_existing_comments_when_source_has_none(db, monkeypatch):
    video = await make_video(db, platform="douyin")
    db.add(M.VideoComment(video_id=video.id, comment_id="keep", content="保留"))
    await db.commit()

    monkeypatch.setattr(stats_refresh, "_fetch_douyin", _as_async(_douyin_data()))
    monkeypatch.setattr(stats_refresh.cookies, "get_cookie_file_for", lambda p: None)
    await stats_refresh._refresh_douyin(video, db)

    comments = (await db.execute(select(M.VideoComment))).scalars().all()
    assert [c.comment_id for c in comments] == ["keep"]


async def test_douyin_fetch_error_returns_none(db, monkeypatch):
    video = await make_video(db, platform="douyin")

    async def boom(*a, **kw):
        raise RuntimeError("风控")

    monkeypatch.setattr(stats_refresh, "_fetch_douyin", boom)
    monkeypatch.setattr(stats_refresh.cookies, "get_cookie_file_for", lambda p: None)
    assert await stats_refresh._refresh_douyin(video, db) is None


# ---------- 落库细节 ----------


async def test_persist_ignores_invalid_publish_ts(db):
    video = await make_video(db)
    await stats_refresh._persist_refresh(
        video,
        db,
        {"publish_ts": "not-a-number"},
        {"like_count": 1},
        {},
        datetime.now(UTC),
    )
    assert video.publish_time is None


async def test_persist_sets_fan_and_like_counts(db):
    video = await make_video(db, platform="bilibili")
    await stats_refresh._persist_refresh(
        video,
        db,
        {"stats": {}},
        {"like_count": 1},
        {"fans": 11, "likes": 22},
        datetime.now(UTC),
    )
    assert video.author_fans == 11
    assert video.author_likes == 22


def _as_async(payload):
    async def _inner(*a, **kw):
        return payload

    return _inner


# ---------- 分派与空数据 ----------


async def test_refresh_dispatch_bilibili(db, monkeypatch):
    video = await make_video(db)

    async def fake(v, d):
        return {"platform": "bilibili"}

    monkeypatch.setattr(stats_refresh, "_refresh_bilibili", fake)
    assert await stats_refresh.refresh_video_public(video, db) == {"platform": "bilibili"}


async def test_refresh_dispatch_douyin(db, monkeypatch):
    video = await make_video(db, platform="douyin")

    async def fake(v, d):
        return {"platform": "douyin"}

    monkeypatch.setattr(stats_refresh, "_refresh_douyin", fake)
    assert await stats_refresh.refresh_video_public(video, db) == {"platform": "douyin"}


async def test_bilibili_fetch_none_returns_none(db, monkeypatch):
    video = await make_video(db)
    monkeypatch.setattr(stats_refresh, "_fetch_bili", _as_async(None))
    monkeypatch.setattr(stats_refresh.cookies, "get_cookie_file_for", lambda p: None)
    assert await stats_refresh._refresh_bilibili(video, db) is None


async def test_douyin_fetch_none_returns_none(db, monkeypatch):
    video = await make_video(db, platform="douyin")
    monkeypatch.setattr(stats_refresh, "_fetch_douyin", _as_async(None))
    monkeypatch.setattr(stats_refresh.cookies, "get_cookie_file_for", lambda p: None)
    assert await stats_refresh._refresh_douyin(video, db) is None
