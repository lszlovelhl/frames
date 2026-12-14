"""采集账号（平台登录态）管理 API。

提供：
- GET    /api/platforms             全部平台登录态列表
- POST   /api/platforms/{platform}/cookies   保存/更新登录态（cookies.txt 文本）
- DELETE /api/platforms/{platform}/cookies   清除登录态
- POST   /api/platforms/{platform}/detect    立即检测登录态状态
- GET    /api/platforms/{platform}/login-url 平台登录地址（供前端跳转）
"""
import asyncio

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from app.media import account_profile, cookies

router = APIRouter(prefix="/api/platforms", tags=["platforms"])


class CookieBody(BaseModel):
    cookies_text: str


@router.get("")
async def list_platforms():
    return cookies.list_status()


@router.post("/{platform}/cookies")
async def save_platform_cookies(platform: str, body: CookieBody):
    try:
        saved = cookies.save_cookies(platform, body.cookies_text)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    # 导入粘贴的登录态同样要补昵称/头像，不然账号条还是一串"账号N"
    aid = saved.get("account_id")
    if aid:
        asyncio.create_task(account_profile.refresh_profile(platform, aid))
    return saved


@router.get("/{platform}/accounts")
async def list_platform_accounts(platform: str):
    """平台下的账号列表（多账号/轮替）。"""
    return cookies.list_accounts(platform)


@router.post("/{platform}/accounts")
async def create_platform_account(platform: str, body: dict | None = None):
    """新建空账号（随后扫码/手动登录写进去）。"""
    label = (body or {}).get("label")
    aid = cookies.create_account(platform, label)
    return {"ok": True, "account_id": aid, **cookies.list_accounts(platform)}


@router.post("/{platform}/accounts/{account_id}/activate")
async def activate_platform_account(platform: str, account_id: str):
    try:
        return {"ok": True, **cookies.activate_account(platform, account_id)}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.delete("/{platform}/accounts/{account_id}")
async def delete_platform_account(platform: str, account_id: str):
    return {"ok": True, **cookies.delete_account(platform, account_id)}


@router.post("/{platform}/accounts/{account_id}/refresh-profile")
async def refresh_platform_account_profile(platform: str, account_id: str):
    """抓昵称+头像写回账号表（登录成功会自动跑一次，这里给手动补抓用）。"""
    prof = await account_profile.refresh_profile(platform, account_id)
    return {"ok": True, "platform": platform, "account_id": account_id, **prof}


@router.get("/{platform}/accounts/{account_id}/avatar")
async def get_platform_account_avatar(platform: str, account_id: str):
    """账号头像（本地文件出图，避开平台外链防盗链）。"""
    path = account_profile.avatar_path(platform, account_id)
    if not path.exists():
        raise HTTPException(status_code=404, detail="还没有头像")
    return FileResponse(path, media_type=account_profile.avatar_media_type(path))


@router.post("/{platform}/strategy")
async def set_platform_strategy(platform: str, body: dict):
    """切换账号使用策略：rotate（轮替） / manual（固定当前账号）。"""
    try:
        return {"ok": True, **cookies.set_strategy(platform, body.get("strategy", "rotate"))}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{platform}/detect")
async def detect_platform(platform: str):
    # 真实验证cookie是否有效
    st = await cookies.verify_cookie(platform)
    # 根据状态返回不同的提示
    if st["status"] == "valid":
        hint = "登录态验证通过，现在可以正常抓取了。"
    else:
        hint = "登录态验证失败，请重新扫码登录。"
    return {
        **st,
        "detected_at": cookies._now(),
        "hint": hint,
    }


@router.delete("/{platform}/cookies")
async def clear_platform_cookies(platform: str):
    cookies.clear_cookies(platform)
    return {"ok": True, **cookies.get_status(platform)}


@router.get("/{platform}/login-url")
async def platform_login_url(platform: str):
    for p in cookies.PLATFORMS:
        if p["platform"] == platform:
            return {"platform": platform, "login_url": p["login_url"], "label": p["label"]}
    raise HTTPException(status_code=404, detail="平台不存在")
