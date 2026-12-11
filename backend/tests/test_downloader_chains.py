"""downloader 三条降级链的失败收口测试（全 monkeypatch，不联网）。

断言重点不是"能不能下载"，而是**失败时抛出什么、detail 里留下什么证据**
—— 这些证据会写进 ``job.evidence["collect_failure"]``，是队列层判断
"可重试 / 需人工介入"的唯一依据，坏在这里整条链路就静默了。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.media import downloader
from app.media.resilience import (
    AUTH_EXPIRED,
    CONTENT_UNAVAILABLE,
    STREAM_INTERRUPTED,
    ErrorVerdict,
    user_message_for,
)

# ---------- 替身 ----------


class FakeResponse:
    def __init__(self, status_code: int = 200, payload: dict | None = None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeYDL:
    """yt-dlp 替身：按 outtmpl 落一个文件，返回固定 info。"""

    produce = "media.part.mp4"
    info: dict = {"title": "标题", "uploader": "作者", "view_count": 123}
    last_opts: dict = {}

    def __init__(self, opts):
        FakeYDL.last_opts = opts

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def extract_info(self, url, download=True):
        if FakeYDL.produce:
            outtmpl = Path(FakeYDL.last_opts["outtmpl"])
            (outtmpl.parent / FakeYDL.produce).write_bytes(b"x" * 20000)
        return FakeYDL.info


def install_fake_retry(monkeypatch, attempts_used: int = 1):
    """把退避换成"只跑一次"，避免测试里真 sleep。"""

    async def _retry(factory, *, attempts=1, platform="", url="", label="", out=None, **kw):
        if out is not None:
            out["attempts"] = attempts_used
        return await factory()

    monkeypatch.setattr(downloader, "retry_with_backoff", _retry)


@pytest.fixture(autouse=True)
def quiet_env(monkeypatch):
    """默认无 cookie、无 ffmpeg 探测、产物校验通过，各用例按需覆盖。"""
    monkeypatch.setattr(downloader.cookies, "get_cookie_file_for", lambda p: None)
    monkeypatch.setattr(downloader.cookies, "mark_success", lambda p: None)
    monkeypatch.setattr(downloader.cookies, "mark_expired", lambda p, r="": None)
    monkeypatch.setattr(downloader.ffbin, "ffmpeg_location", lambda: None)
    monkeypatch.setattr(downloader, "_ffprobe_has_video", lambda p: True)
    install_fake_retry(monkeypatch)
    monkeypatch.setattr(downloader.yt_dlp, "YoutubeDL", FakeYDL)
    FakeYDL.produce = "media.part.mp4"
    FakeYDL.info = {"title": "标题", "uploader": "作者", "view_count": 123}


# ---------- 通用 yt-dlp 路线 ----------


async def test_generic_success_returns_meta(tmp_path: Path):
    out = await downloader._download_generic("https://youtu.be/x", tmp_path, "youtube")
    assert out["video_path"] == str(tmp_path / "media.mp4")
    assert (tmp_path / "media.mp4").exists()
    assert out["meta"]["title"] == "标题"
    assert out["meta"]["view_count"] == 123


async def test_generic_douyin_omits_ua_and_zero_view(tmp_path: Path):
    FakeYDL.info = {"title": "抖音", "creator": "创作者", "view_count": 0}
    out = await downloader._download_generic("https://v.douyin.com/x", tmp_path, "douyin")
    # douyin 注入自定义 UA 会被判风控，必须用 yt-dlp 默认 UA
    assert "User-Agent" not in FakeYDL.last_opts["http_headers"]
    # 播放量为 0 是平台不公开，不能写成"播放 0"
    assert out["meta"]["view_count"] is None
    assert out["meta"]["uploader"] == "创作者"


async def test_generic_non_douyin_sets_browser_ua(tmp_path: Path):
    await downloader._download_generic("https://youtu.be/x", tmp_path, "youtube")
    assert FakeYDL.last_opts["http_headers"]["User-Agent"] == downloader.BILI_UA


async def test_generic_no_file_raises_content_unavailable(tmp_path: Path):
    FakeYDL.produce = None
    with pytest.raises(downloader.DownloadBlocked) as ei:
        await downloader._download_generic("https://youtu.be/x", tmp_path, "youtube")
    assert ei.value.detail["category"] == CONTENT_UNAVAILABLE
    assert ei.value.detail["retryable"] is False
    assert "未找到媒体文件" in ei.value.detail["last_error"]


async def test_generic_bad_artifact_deletes_file_and_marks_retryable(tmp_path, monkeypatch):
    monkeypatch.setattr(downloader, "_ffprobe_has_video", lambda p: False)
    with pytest.raises(downloader.DownloadBlocked) as ei:
        await downloader._download_generic("https://youtu.be/x", tmp_path, "youtube")
    assert ei.value.detail["category"] == STREAM_INTERRUPTED
    assert ei.value.detail["retryable"] is True
    # 半截文件必须删掉，否则下次会被当成功产物
    assert not (tmp_path / "media.mp4").exists()


async def test_generic_non_mp4_is_transcoded(tmp_path, monkeypatch):
    FakeYDL.produce = "media.part.webm"

    def fake_run(cmd, **kw):
        Path(cmd[-1]).write_bytes(b"converted")

        class R:
            returncode = 0

        return R()

    monkeypatch.setattr(downloader.subprocess, "run", fake_run)
    out = await downloader._download_generic("https://youtu.be/x", tmp_path, "youtube")
    assert out["video_path"] == str(tmp_path / "media.mp4")
    assert (tmp_path / "media.mp4").read_bytes() == b"converted"
    assert not (tmp_path / "media.part.webm").exists()


async def test_generic_transcode_failure_is_blocked(tmp_path, monkeypatch):
    FakeYDL.produce = "media.part.webm"

    def boom(cmd, **kw):
        raise downloader.subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(downloader.subprocess, "run", boom)
    with pytest.raises(downloader.DownloadBlocked) as ei:
        await downloader._download_generic("https://youtu.be/x", tmp_path, "youtube")
    assert "last_error" in ei.value.detail


async def test_generic_auth_expired_marks_cookie(tmp_path, monkeypatch):
    marked = []
    monkeypatch.setattr(downloader.cookies, "mark_expired", lambda p, r="": marked.append(p))
    monkeypatch.setattr(
        downloader,
        "classify_exception",
        lambda exc, platform="": ErrorVerdict(
            False, AUTH_EXPIRED, user_message_for(AUTH_EXPIRED)
        ),
    )
    FakeYDL.info = RuntimeError("login required")

    def fail_info(url, download=True):
        raise RuntimeError("login required")

    monkeypatch.setattr(FakeYDL, "extract_info", lambda self, url, download=True: fail_info(url))
    with pytest.raises(downloader.DownloadBlocked) as ei:
        await downloader._download_generic("https://youtu.be/x", tmp_path, "youtube")
    assert marked == ["youtube"]
    assert ei.value.detail["category"] == AUTH_EXPIRED


async def test_generic_fresh_cookies_hint_does_not_expire_login(tmp_path, monkeypatch):
    """yt-dlp 的 'not necessarily logged in' 是反爬提示，不是登录失效，不能自锁。"""
    marked = []
    monkeypatch.setattr(downloader.cookies, "mark_expired", lambda p, r="": marked.append(p))
    monkeypatch.setattr(
        downloader,
        "classify_exception",
        lambda exc, platform="": ErrorVerdict(
            False, AUTH_EXPIRED, user_message_for(AUTH_EXPIRED)
        ),
    )
    msg = "Fresh cookies (not necessarily logged in) are needed"

    def fail_info(url, download=True):
        raise RuntimeError(msg)

    monkeypatch.setattr(FakeYDL, "extract_info", lambda self, url, download=True: fail_info(url))
    with pytest.raises(downloader.DownloadBlocked):
        await downloader._download_generic("https://v.douyin.com/x", tmp_path, "douyin")
    assert marked == []


# ---------- B 站降级链 ----------


class FakeScraper:
    def __init__(self, fail: bool = False, path_ok: bool = True):
        self.fail = fail
        self.path_ok = path_ok

    async def get_video_info(self, url):
        if self.fail:
            raise RuntimeError("API 403")
        return {"title": "B站标题", "view_count": 1000, "like_count": 10}

    async def download_video(self, url, work_dir):
        p = Path(work_dir) / "video.mp4"
        p.write_bytes(b"x" * 20000)
        return str(p)


def patch_scraper(monkeypatch, scraper):
    import app.media.bili_scraper as bili_scraper

    async def _get():
        return scraper

    monkeypatch.setattr(bili_scraper, "get_scraper", _get)


async def test_bilibili_api_path_success(tmp_path, monkeypatch):
    patch_scraper(monkeypatch, FakeScraper())
    out = await downloader._download_bilibili("https://b23.tv/x", tmp_path)
    assert out["meta"]["title"] == "B站标题"
    assert out["meta"]["stats_snapshot"]["view_count"] == 1000


async def test_bilibili_api_bad_artifact_falls_back(tmp_path, monkeypatch):
    patch_scraper(monkeypatch, FakeScraper())
    monkeypatch.setattr(downloader, "_ffprobe_has_video", lambda p: False)
    called = {}

    async def fake_ytdlp(url, work_dir, meta_title):
        called["hit"] = True
        return {"video_path": "fallback.mp4", "meta": {}}

    monkeypatch.setattr(downloader, "_download_ytdlp_bilibili", fake_ytdlp)
    out = await downloader._download_bilibili("https://b23.tv/x", tmp_path)
    assert called["hit"] is True
    assert out["video_path"] == "fallback.mp4"
    # 半截产物必须清掉，否则会被后续流程误判成功
    assert not list(tmp_path.glob("video.mp4*"))


async def test_bilibili_both_paths_fail_reports_chain(tmp_path, monkeypatch):
    marked = []
    monkeypatch.setattr(downloader.cookies, "mark_expired", lambda p, r="": marked.append(p))
    patch_scraper(monkeypatch, FakeScraper(fail=True))

    async def fake_ytdlp(url, work_dir, meta_title):
        raise RuntimeError("yt-dlp: login required")

    monkeypatch.setattr(downloader, "_download_ytdlp_bilibili", fake_ytdlp)
    monkeypatch.setattr(
        downloader,
        "classify_exception",
        lambda exc, platform="": ErrorVerdict(
            False, AUTH_EXPIRED, user_message_for(AUTH_EXPIRED)
        ),
    )
    with pytest.raises(downloader.DownloadBlocked) as ei:
        await downloader._download_bilibili("https://b23.tv/x", tmp_path)
    detail = ei.value.detail
    assert [c["source"] for c in detail["chain"]] == ["bili_api", "yt_dlp"]
    assert detail["category"] == AUTH_EXPIRED
    assert detail["attempts"] >= 2
    assert marked == ["bilibili"]


async def test_bilibili_api_failure_cleans_stale_files(tmp_path, monkeypatch):
    (tmp_path / "video.mp4").write_bytes(b"half")
    patch_scraper(monkeypatch, FakeScraper(fail=True))

    async def fake_ytdlp(url, work_dir, meta_title):
        return {"video_path": "ok.mp4", "meta": {}}

    monkeypatch.setattr(downloader, "_download_ytdlp_bilibili", fake_ytdlp)
    await downloader._download_bilibili("https://b23.tv/x", tmp_path)
    assert not (tmp_path / "video.mp4").exists()


# ---------- 视频号 ----------


def patch_wechat_cookie(monkeypatch, tmp_path, text="hy_token=abc\n", status="imported"):
    cookie_file = tmp_path / "wechat.cookies.txt"
    cookie_file.write_text(text, encoding="utf-8")
    monkeypatch.setattr(
        downloader.cookies,
        "get_status",
        lambda p: {"has_cookie": True, "status": status},
    )
    monkeypatch.setattr(downloader.cookies, "cookie_path", lambda p: cookie_file)


async def test_wechat_without_cookie_is_blocked(tmp_path, monkeypatch):
    monkeypatch.setattr(
        downloader.cookies, "get_status", lambda p: {"has_cookie": False, "status": "none"}
    )
    with pytest.raises(downloader.DownloadBlocked) as ei:
        await downloader._download_wechat("https://weixin.qq.com/sph/abc", tmp_path)
    assert ei.value.detail["category"] == AUTH_EXPIRED
    assert "登录态" in ei.value.detail["last_error"]


async def test_wechat_expired_cookie_is_blocked(tmp_path, monkeypatch):
    patch_wechat_cookie(monkeypatch, tmp_path, status="expired")
    with pytest.raises(downloader.DownloadBlocked) as ei:
        await downloader._download_wechat("https://weixin.qq.com/sph/abc", tmp_path)
    assert ei.value.detail["category"] == AUTH_EXPIRED


async def test_wechat_cookie_without_token_is_blocked(tmp_path, monkeypatch):
    patch_wechat_cookie(monkeypatch, tmp_path, text="other=1\n")
    with pytest.raises(downloader.DownloadBlocked) as ei:
        await downloader._download_wechat("https://weixin.qq.com/sph/abc", tmp_path)
    assert "hy_token" in ei.value.detail["last_error"]


async def test_wechat_parse_401_marks_expired(monkeypatch):
    marked = []
    monkeypatch.setattr(downloader.cookies, "mark_expired", lambda p, r="": marked.append(p))

    async def _retry(factory, **kw):
        return FakeResponse(401)

    monkeypatch.setattr(downloader, "retry_with_backoff", _retry)
    with pytest.raises(downloader._WechatError) as ei:
        await downloader._wechat_parse_share("cookie", "https://weixin.qq.com/sph/abc")
    assert ei.value.verdict.category == AUTH_EXPIRED
    assert marked == ["wechat"]


async def test_wechat_feed_err_code_is_content_unavailable(monkeypatch):
    async def _retry(factory, **kw):
        return FakeResponse(200, {"errCode": 1, "errMsg": "<b>内容已删除</b>"})

    monkeypatch.setattr(downloader, "retry_with_backoff", _retry)
    with pytest.raises(downloader._WechatError) as ei:
        await downloader._wechat_feed_info("eid", "token")
    assert ei.value.verdict.category == CONTENT_UNAVAILABLE
    assert "内容已删除" in str(ei.value)


async def test_wechat_feed_detail_type_blocks_playback(monkeypatch):
    async def _retry(factory, **kw):
        return FakeResponse(200, {"data": {"errMsg": {"title": "直播回放", "content": "已结束"}}})

    monkeypatch.setattr(downloader, "retry_with_backoff", _retry)
    with pytest.raises(downloader._WechatError) as ei:
        await downloader._wechat_feed_info("eid", "token")
    assert ei.value.verdict.category == CONTENT_UNAVAILABLE
    assert "直播回放" in str(ei.value)


async def test_wechat_feed_without_media_is_blocked(tmp_path, monkeypatch):
    patch_wechat_cookie(monkeypatch, tmp_path)

    async def fake_parse(cookie, url):
        return "eid", "token"

    async def fake_feed(eid, token):
        return {"data": {"object": {"description": "只有文案没有流"}}}

    monkeypatch.setattr(downloader, "_wechat_parse_share", fake_parse)
    monkeypatch.setattr(downloader, "_wechat_feed_info", fake_feed)
    with pytest.raises(downloader.DownloadBlocked) as ei:
        await downloader._download_wechat("https://weixin.qq.com/sph/abc", tmp_path)
    assert "未在视频号接口返回中找到视频流" in str(ei.value)
    assert ei.value.detail["category"] == CONTENT_UNAVAILABLE


async def test_wechat_falls_through_candidates(tmp_path, monkeypatch):
    patch_wechat_cookie(monkeypatch, tmp_path)

    async def fake_parse(cookie, url):
        return "eid", "token"

    async def fake_feed(eid, token):
        return {
            "mediaList": [
                {"mediaUrl": "https://cdn.example/a.m3u8", "spec": "720"},
                {"mediaUrl": "https://cdn.example/b.m3u8", "spec": "1080"},
            ],
            "object": {"description": "标题", "nickname": "作者"},
        }

    monkeypatch.setattr(downloader, "_wechat_parse_share", fake_parse)
    monkeypatch.setattr(downloader, "_wechat_feed_info", fake_feed)

    attempts = {"n": 0}

    def fake_run(cmd, **kw):
        attempts["n"] += 1
        ok = attempts["n"] >= 2
        if ok:
            Path(cmd[-1]).write_bytes(b"x" * 20000)

        class R:
            returncode = 0 if ok else 1

        return R()

    monkeypatch.setattr(downloader.subprocess, "run", fake_run)
    out = await downloader._download_wechat("https://weixin.qq.com/sph/abc123", tmp_path)
    assert out["video_path"].endswith("abc123.mp4")
    assert out["meta"]["title"] == "标题"
    # 第一个候选失败、第二个成功
    assert attempts["n"] == 2


async def test_wechat_all_candidates_fail_is_blocked(tmp_path, monkeypatch):
    patch_wechat_cookie(monkeypatch, tmp_path)

    async def fake_parse(cookie, url):
        return "eid", "token"

    async def fake_feed(eid, token):
        return {"mediaList": [{"mediaUrl": "https://cdn.example/a.m3u8", "spec": "720"}]}

    monkeypatch.setattr(downloader, "_wechat_parse_share", fake_parse)
    monkeypatch.setattr(downloader, "_wechat_feed_info", fake_feed)

    def fake_run(cmd, **kw):
        class R:
            returncode = 1

        return R()

    monkeypatch.setattr(downloader.subprocess, "run", fake_run)
    with pytest.raises(downloader.DownloadBlocked) as ei:
        await downloader._download_wechat("https://weixin.qq.com/sph/abc", tmp_path)
    assert ei.value.detail["retryable"] is False
    assert "视频号下载失败" in str(ei.value)
    assert not (tmp_path / "abc.mp4").exists()
