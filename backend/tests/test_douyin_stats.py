"""douyin_stats：分享页解析 / aweme_id 解析 / 补充源降级 / 重试收敛。

抖音这条链路的失败方式是"静默返回 None"：
上层只能看到一句"抖音公开数据抓取失败"，分不清是链接解析错、
分享页结构变了、还是被风控。所以这里逐层断言：

- cookie 文件怎么读成 header（格式错就当没有，不能抛）；
- aweme_id 从长链短链怎么来；
- ``_ROUTER_DATA`` / ``RENDER_DATA`` 两种内嵌格式都要认；
- 作者/热评属于补充源，失败只进 warnings，不影响主结果；
- 统计里**永远不能出现 view_count**（抖音不公开播放量）。
"""
from __future__ import annotations

import json
import urllib.parse

import pytest

from app.media import douyin_stats as ds


class FakeProc:
    def __init__(self, stdout: str = "", returncode: int = 0):
        self.stdout = stdout
        self.returncode = returncode


def _router_html(item: dict) -> str:
    payload = {"loaderData": {"video_(id)/page": {"videoInfoRes": {"item_list": [item]}}}}
    return (
        "<html><script>window._ROUTER_DATA = "
        + json.dumps(payload, ensure_ascii=False)
        + " </script></html>"
    )


# ---------- cookie 文件 ----------


def test_cookie_header_empty_for_missing_file():
    assert ds.cookie_header(None) == ""
    assert ds.cookie_header("/tmp/definitely-not-here.txt") == ""


def test_cookie_header_parses_netscape_lines(tmp_path):
    f = tmp_path / "c.txt"
    f.write_text(
        "# Netscape HTTP Cookie File\n"
        "\n"
        ".douyin.com\tTRUE\t/\tFALSE\t0\tttwid\tabc\n"
        ".douyin.com\tTRUE\t/\tFALSE\t0\ts_v_web_id\txyz\n"
        "broken-line\n",
        encoding="utf-8",
    )
    assert ds.cookie_header(str(f)) == "ttwid=abc; s_v_web_id=xyz"


# ---------- aweme_id 解析 ----------


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://www.douyin.com/video/7300000000000000001", "7300000000000000001"),
        ("https://www.douyin.com/note/7300000000000000002", "7300000000000000002"),
        ("https://www.douyin.com/slides/7300000000000000003", "7300000000000000003"),
        ("https://www.iesdouyin.com/share/video/7300000000000000004/?x=1", "7300000000000000004"),
        ("https://www.douyin.com/?aweme_id=7300000000000000005", "7300000000000000005"),
    ],
)
def test_resolve_aweme_id_from_long_urls(url, expected):
    assert ds.resolve_aweme_id(url) == expected


def test_resolve_aweme_id_expands_short_link(monkeypatch):
    monkeypatch.setattr(
        ds.subprocess,
        "run",
        lambda *a, **kw: FakeProc("https://www.douyin.com/video/7300000000000000009"),
    )
    assert ds.resolve_aweme_id("https://v.douyin.com/abcDEF/") == "7300000000000000009"


def test_resolve_aweme_id_short_link_without_id_returns_none(monkeypatch):
    monkeypatch.setattr(ds.subprocess, "run", lambda *a, **kw: FakeProc(""))
    assert ds.resolve_aweme_id("https://v.douyin.com/abcDEF/") is None


def test_resolve_aweme_id_short_link_subprocess_error_returns_none(monkeypatch):
    def boom(*a, **kw):
        raise OSError("no curl")

    monkeypatch.setattr(ds.subprocess, "run", boom)
    assert ds.resolve_aweme_id("https://v.douyin.com/abcDEF/") is None


def test_resolve_aweme_id_unrelated_url_returns_none():
    assert ds.resolve_aweme_id("https://www.bilibili.com/video/BV1xx") is None


# ---------- 底层 HTTP（走 curl 子进程） ----------


def test_share_page_too_short_raises(monkeypatch):
    monkeypatch.setattr(ds.subprocess, "run", lambda *a, **kw: FakeProc("<html>"))
    with pytest.raises(RuntimeError):
        ds._http_get_share("123", "")


def test_share_page_passes_cookie_header(monkeypatch):
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        return FakeProc("<html>" + "x" * 3000)

    monkeypatch.setattr(ds.subprocess, "run", fake_run)
    assert len(ds._http_get_share("123", "ttwid=abc")) > 2000
    assert any("Cookie: ttwid=abc" in part for part in seen["cmd"])


def test_json_get_rejects_empty(monkeypatch):
    monkeypatch.setattr(ds.subprocess, "run", lambda *a, **kw: FakeProc("  "))
    with pytest.raises(RuntimeError):
        ds._http_get_json("https://x", "")


def test_json_get_rejects_non_json(monkeypatch):
    monkeypatch.setattr(ds.subprocess, "run", lambda *a, **kw: FakeProc("<html>"))
    with pytest.raises(RuntimeError):
        ds._http_get_json("https://x", "")


def test_json_get_rejects_non_dict(monkeypatch):
    monkeypatch.setattr(ds.subprocess, "run", lambda *a, **kw: FakeProc("[1,2]"))
    with pytest.raises(RuntimeError):
        ds._http_get_json("https://x", "")


# ---------- 头像 / 作者 / 热评 ----------


def test_pick_avatar_prefers_medium():
    user = {
        "avatar_thumb": {"url_list": ["https://thumb.jpg"]},
        "avatar_medium": {"url_list": ["https://medium.jpg"]},
    }
    assert ds._pick_avatar(user) == "https://medium.jpg"


def test_pick_avatar_handles_missing_and_bad_input():
    assert ds._pick_avatar(None) is None
    assert ds._pick_avatar({}) is None
    assert ds._pick_avatar({"avatar_medium": {"url_list": []}}) is None


def test_author_info_maps_platform_followers(monkeypatch):
    payload = {
        "user_info": {
            "nickname": "作者",
            "sec_uid": "SEC1",
            "mplatform_followers_count": "1.2万",
            "total_favorited": 500,
            "avatar_thumb": {"url_list": ["https://a.jpg"]},
        }
    }
    monkeypatch.setattr(ds, "_http_get_json", lambda url, c: payload)
    out = ds._fetch_author_info("SEC1", "")
    assert out["name"] == "作者"
    assert out["uid"] == "SEC1"
    # 非数字粉丝数（"1.2万"）不能崩，原值保留由上层决定怎么展示
    assert out["fans"] == "1.2万"
    assert out["likes"] == 500
    assert out["avatar"] == "https://a.jpg"


def test_author_info_falls_back_to_follower_count(monkeypatch):
    payload = {"user_info": {"sec_uid": "SEC2", "follower_count": 33}}
    monkeypatch.setattr(ds, "_http_get_json", lambda url, c: payload)
    assert ds._fetch_author_info("SEC2", "")["fans"] == 33


def test_author_info_requires_string_sec_uid(monkeypatch):
    monkeypatch.setattr(ds, "_http_get_json", lambda url, c: {"user_info": {"sec_uid": 123}})
    assert ds._fetch_author_info("123", "") is None


def test_author_info_returns_none_on_error(monkeypatch):
    def boom(url, c):
        raise RuntimeError("风控")

    monkeypatch.setattr(ds, "_http_get_json", boom)
    assert ds._fetch_author_info("SEC", "") is None


def test_comments_dedupes_repeated_cid(monkeypatch):
    payload = {
        "comments": [
            {"cid": "1", "text": "a", "digg_count": 5, "user": {"nickname": "甲"}},
            {"cid": "1", "text": "a", "digg_count": 5, "user": {"nickname": "甲"}},
            {"cid": "2", "text": "b", "reply_comment_total": 3, "user": {"uid": "u2"}},
            "not-a-dict",
            {"cid": ""},
        ]
    }
    monkeypatch.setattr(ds, "_http_get_json", lambda url, c: payload)
    out = ds._fetch_comments("730", "")
    assert [c["comment_id"] for c in out] == ["1", "2"]
    assert out[0]["user_name"] == "甲"
    assert out[1]["reply_count"] == 3
    assert out[1]["user_id"] == "u2"


def test_comments_returns_none_when_not_a_list(monkeypatch):
    monkeypatch.setattr(ds, "_http_get_json", lambda url, c: {"comments": {}})
    assert ds._fetch_comments("730", "") is None


def test_comments_return_none_on_error(monkeypatch):
    def boom(url, c):
        raise RuntimeError("x")

    monkeypatch.setattr(ds, "_http_get_json", boom)
    assert ds._fetch_comments("730", "") is None


# ---------- 分享页解析 ----------


def test_parse_router_data_finds_nested_item():
    html = _router_html({"desc": "标题", "statistics": {"digg_count": 3}})
    item = ds._parse_router_data(html)
    assert item["desc"] == "标题"


def test_parse_router_data_supports_render_data():
    payload = {"a": {"b": [{"item_list": [{"desc": "RENDER"}]}]}}
    encoded = urllib.parse.quote(json.dumps(payload))
    html = f"<html><script>RENDER_DATA = '{encoded}'</script></html>"
    assert ds._parse_router_data(html)["desc"] == "RENDER"


def test_parse_router_data_returns_none_without_blob():
    assert ds._parse_router_data("<html>nothing</html>") is None


def test_parse_router_data_returns_none_on_broken_json():
    html = "<html><script>window._ROUTER_DATA = {broken} </script></html>"
    assert ds._parse_router_data(html) is None


# ---------- 主入口 ----------


ITEM = {
    "desc": "抖音标题",
    "create_time": 1_700_000_000,
    "statistics": {
        "digg_count": 50,
        "comment_count": 4,
        "collect_count": 6,
        "share_count": 2,
        "play_count": 0,  # 抖音恒为 0，绝不能进 stats
    },
    "author": {"nickname": "作者", "sec_uid": "SEC", "short_id": "s1"},
}


async def test_fetch_video_public_success_with_supplements(monkeypatch):
    monkeypatch.setattr(ds, "resolve_aweme_id", lambda url, cookies="": "730")
    monkeypatch.setattr(ds, "_http_get_share", lambda aid, c: _router_html(ITEM))
    monkeypatch.setattr(
        ds,
        "_fetch_author_info",
        lambda sec, c: {"name": "主页名", "avatar": "https://h.jpg", "uid": "SEC", "fans": 88, "likes": 99},
    )
    monkeypatch.setattr(ds, "_fetch_comments", lambda aid, c, count=20: [{"comment_id": "c1"}])

    out = await ds.fetch_video_public("https://www.douyin.com/video/730")
    assert out["title"] == "抖音标题"
    assert out["stats"] == {
        "like_count": 50,
        "comment_count": 4,
        "collect_count": 6,
        "share_count": 2,
    }
    assert "view_count" not in out["stats"]
    assert out["author"]["name"] == "主页名"
    assert out["author"]["fans"] == 88
    assert out["comments"] == [{"comment_id": "c1"}]
    assert out["warnings"] == []


async def test_fetch_video_public_supplement_failures_become_warnings(monkeypatch):
    monkeypatch.setattr(ds, "resolve_aweme_id", lambda url, cookies="": "730")
    monkeypatch.setattr(ds, "_http_get_share", lambda aid, c: _router_html(ITEM))
    monkeypatch.setattr(ds, "_fetch_author_info", lambda sec, c: None)
    monkeypatch.setattr(ds, "_fetch_comments", lambda aid, c, count=20: None)

    out = await ds.fetch_video_public("https://www.douyin.com/video/730")
    # 补充源失败不阻塞主链路，但要留 visible 的 warnings
    assert len(out["warnings"]) == 2
    assert out["stats"]["like_count"] == 50
    assert out["author"]["name"] == "作者"


async def test_fetch_video_public_returns_none_without_aweme_id(monkeypatch):
    monkeypatch.setattr(ds, "resolve_aweme_id", lambda url, cookies="": None)
    assert await ds.fetch_video_public("https://example.com/x") is None


async def test_fetch_video_public_retries_then_gives_up(monkeypatch):
    monkeypatch.setattr(ds, "resolve_aweme_id", lambda url, cookies="": "730")
    monkeypatch.setattr(ds.time, "sleep", lambda s: None)
    calls = {"n": 0}

    def flaky(aid, c):
        calls["n"] += 1
        raise RuntimeError("风控")

    monkeypatch.setattr(ds, "_http_get_share", flaky)
    assert await ds.fetch_video_public("https://www.douyin.com/video/730") is None
    assert calls["n"] == ds.MAX_ATTEMPTS


async def test_fetch_video_public_succeeds_after_transient_failure(monkeypatch):
    monkeypatch.setattr(ds, "resolve_aweme_id", lambda url, cookies="": "730")
    monkeypatch.setattr(ds.time, "sleep", lambda s: None)
    monkeypatch.setattr(ds, "_fetch_author_info", lambda sec, c: None)
    monkeypatch.setattr(ds, "_fetch_comments", lambda aid, c, count=20: [])
    calls = {"n": 0}

    def flaky(aid, c):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("瞬时风控")
        return _router_html(ITEM)

    monkeypatch.setattr(ds, "_http_get_share", flaky)
    out = await ds.fetch_video_public("https://www.douyin.com/video/730")
    assert out is not None
    assert calls["n"] == 2
