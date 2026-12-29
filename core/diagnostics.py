"""Read-only service checks with fixed, credential-free output."""
import asyncio
from time import time


def describe_login(payload: object) -> str:
    if payload is None:
        return "API 请求失败，登录状态未知"
    if not isinstance(payload, dict) or payload.get("code", 200) != 200:
        return "API 响应异常，登录状态未知"
    data = payload.get("data", payload)
    if not isinstance(data, dict) or data.get("code") != 200:
        return "API 响应异常，登录状态未知"
    profile = data.get("profile")
    account = data.get("account")
    if "profile" in data and profile is None and account is None:
        return "API 正常，未登录或 Cookie 已失效"
    if not isinstance(profile, dict):
        return "API 正常，登录状态未知"
    uid = profile.get("userId")
    if type(uid) is not int or uid <= 0:
        return "API 正常，登录状态未知"
    vip = profile.get("vipType")
    label = "会员状态未知"
    if type(vip) is int and vip >= 0:
        label = "会员标记有效" if vip else "无会员标记"
    return f"API 正常，已登录，{label}"


async def login_status(music) -> str:
    if music.configuration_error:
        return music.configuration_error
    try:
        data = await asyncio.wait_for(music._get_json(
            music._api_url("login/status"), params={"timestamp": int(time() * 1000)},
            use_auth=True,
        ), 6)
        return describe_login(data)
    except Exception:
        return "API 请求失败，登录状态未知"


async def _probe(awaitable, timeout: int = 5) -> dict:
    try:
        data = await asyncio.wait_for(awaitable, timeout)
        if (isinstance(data, dict) and data.get("retcode", 0) == 0
                and data.get("status", "ok") == "ok"):
            body = data.get("data", data)
            if isinstance(body, dict):
                return body
    except Exception:
        pass
    return {}


async def diagnose(signer, event, onebot: bool) -> str:
    sample = "https://example.com/"
    checks = [_probe(signer.sign(
        title="音乐诊断", desc="Test", url=sample, audio=sample + "test.mp3",
        image=sample + "cover.jpg",
    ), 14)]
    if onebot:
        call = event.bot.api.call_action
        checks.append(_probe(call("can_send_record")))
        if event.get_group_id() and not event.is_private_chat():
            checks.append(_probe(call("get_group_file_system_info",
                                      group_id=event.get_group_id())))
    card, *results = await asyncio.gather(*checks)
    lines = ["卡片签名 " + ("正常" if card.get("view") == "music" else "测试失败")]
    if not onebot:
        lines.append("当前平台不适用 OneBot 检查")
    else:
        allowed = results[0].get("yes")
        lines.append("语音能力 " + ("支持" if allowed is True else
                                    "不支持" if allowed is False else "未知"))
        if len(results) > 1:
            free = results[1].get("free_space")
            lines.append(f"群文件剩余 {free // 1048576} MiB"
                         if type(free) is int and free >= 0 else "群文件容量未知")
        lines.append("未实发，上传权限及实际送达需另行验证")
    return "\n".join(lines)
