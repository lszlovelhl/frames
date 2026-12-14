"""采集账号（平台登录态）管理 API。

提供：
- GET    /api/platforms             全部平台登录态列表
- POST   /api/platforms/{platform}/cookies   保存/更新登录态（cookies.txt 文本）
- DELETE /api/platforms/{platform}/cookies   清除登录态
- POST   /api/platforms/{platform}/detect    立即检测登录态状态
- GET    /api/platforms/{platform}/login-url 平台登录地址（供前端跳转）
"""
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.media import cookies

router = APIRouter(prefix="/api/platforms", tags=["platforms"])


class CookieBody(BaseModel):
    cookies_text: str


@router.get("")
async def list_platforms():
    return cookies.list_status()


@router.post("/{platform}/cookies")
async def save_platform_cookies(platform: str, body: CookieBody):
    try:
        return cookies.save_cookies(platform, body.cookies_text)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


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
