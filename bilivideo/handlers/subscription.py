"""Subscription-related command handlers."""

from __future__ import annotations

from collections import Counter
from collections.abc import AsyncIterator

from ..api.endpoints import (
    get_latest_videos,
    get_uploader_info,
    get_video_info,
    search_uploader_by_name,
)
from ..core.exceptions import BiliVideoError
from ..parsing.url_extractor import extract_bvid, extract_uid
from ..services import BiliVideoServices
from ._utils import parse_command_args, require_access
from .scheduled_push import retry_video_delivery

_SAVE_FAILED_MESSAGE = "❌ 订阅数据保存失败,请稍后重试"


@require_access
async def handle_subscribe(services: BiliVideoServices, event: object) -> AsyncIterator[object]:
    args = parse_command_args(getattr(event, "message_str", "") or "")
    if not args:
        yield event.plain_result(  # type: ignore[attr-defined]
            "❌ 请提供UP主UID、空间链接或昵称\n用法: /订阅 <UP主UID或昵称>"
        )
        return

    name = ""
    mid = extract_uid(args)
    if not mid:
        yield event.plain_result(f"🔍 正在搜索UP主: {args}...")  # type: ignore[attr-defined]
        uploader = await search_uploader_by_name(services.http_client, args)
        if uploader is None:
            yield event.plain_result(  # type: ignore[attr-defined]
                "❌ 无法识别UP主\n支持: 纯数字UID、空间链接、或UP主昵称"
            )
            return
        mid = uploader.mid
        name = uploader.name
        yield event.plain_result(f"✅ 找到UP主【{name}】(UID:{mid})")  # type: ignore[attr-defined]

    origin = getattr(event, "unified_msg_origin", "")
    count = await services.subscription_manager.get_subscription_count(origin)
    if count >= services.config.max_subscriptions:
        yield event.plain_result(f"❌ 已达到最大订阅数 ({services.config.max_subscriptions})")  # type: ignore[attr-defined]
        return

    if not name:
        info = await get_uploader_info(services.http_client, mid)
        if info is not None:
            name = info.name
        else:
            videos = await get_latest_videos(services.http_client, mid, count=1)
            if videos:
                try:
                    video_info = await get_video_info(services.http_client, videos[0].bvid)
                    if video_info.owner_name:
                        name = video_info.owner_name
                except BiliVideoError as exc:
                    services.logger.debug(f"owner name lookup failed for {mid}: {exc}")
            if not name:
                name = f"UP主_{mid}"

    try:
        added = await services.subscription_manager.add_subscription(origin, mid, name)
        if added:
            videos = await get_latest_videos(services.http_client, mid, count=1)
            if videos:
                await services.subscription_manager.update_last_video(origin, mid, videos[0].bvid)
    except OSError as exc:
        services.logger.error(f"subscribe save failed for {mid}: {exc}")
        yield event.plain_result(_SAVE_FAILED_MESSAGE)  # type: ignore[attr-defined]
        return
    if added:
        mode = "已开启自动推送" if services.config.enable_auto_push else "自动推送未启用"
        yield event.plain_result(  # type: ignore[attr-defined]
            f"✅ 已订阅 UP主【{name}】(UID:{mid}) 的新视频和动态。{mode}。"
        )
    else:
        yield event.plain_result(f"⚠️ 已经订阅了 UP主【{name}】(UID:{mid})")  # type: ignore[attr-defined]


@require_access
async def handle_unsubscribe(services: BiliVideoServices, event: object) -> AsyncIterator[object]:
    args = parse_command_args(getattr(event, "message_str", "") or "")
    if not args:
        yield event.plain_result(  # type: ignore[attr-defined]
            "❌ 请提供UP主UID、空间链接或昵称\n用法: /取消订阅 <UP主UID或昵称>"
        )
        return

    mid = extract_uid(args)
    if not mid:
        yield event.plain_result(f"🔍 正在搜索UP主: {args}...")  # type: ignore[attr-defined]
        uploader = await search_uploader_by_name(services.http_client, args)
        if uploader is None:
            yield event.plain_result(  # type: ignore[attr-defined]
                "❌ 无法识别UP主\n支持: 纯数字UID、空间链接、或UP主昵称"
            )
            return
        mid = uploader.mid

    origin = getattr(event, "unified_msg_origin", "")
    try:
        removed = await services.subscription_manager.remove_subscription(origin, mid)
    except OSError as exc:
        services.logger.error(f"unsubscribe save failed for {mid}: {exc}")
        yield event.plain_result(_SAVE_FAILED_MESSAGE)  # type: ignore[attr-defined]
        return
    if removed:
        yield event.plain_result(f"✅ 已取消订阅 (UID:{mid})")  # type: ignore[attr-defined]
    else:
        yield event.plain_result(f"⚠️ 未找到该订阅 (UID:{mid})")  # type: ignore[attr-defined]


@require_access
async def handle_list_subscriptions(
    services: BiliVideoServices, event: object
) -> AsyncIterator[object]:
    origin = getattr(event, "unified_msg_origin", "")
    subs = await services.subscription_manager.get_subscriptions(origin)
    if not subs:
        yield event.plain_result(  # type: ignore[attr-defined]
            "📋 当前没有订阅任何UP主\n使用 /订阅 <UID或昵称> 添加订阅"
        )
        return

    lines = ["📋 当前订阅列表:", "━━━━━━━━━━━━━━━━━━━"]
    for i, up in enumerate(subs, start=1):
        lines.append(f"  {i}. {up.name} (UID:{up.mid})")
    lines.append(f"\n共 {len(subs)} 个订阅")
    yield event.plain_result("\n".join(lines))  # type: ignore[attr-defined]


@require_access
async def handle_check_updates(
    services: BiliVideoServices, event: object
) -> AsyncIterator[object]:
    args = parse_command_args(getattr(event, "message_str", "") or "")
    if args and extract_bvid(args) != args:
        yield event.plain_result("请输入一个完整 BV 号。用法：/重试视频 <BV号>")  # type: ignore[attr-defined]
        return

    origin = getattr(event, "unified_msg_origin", "")
    manager = services.subscription_manager
    subs = await manager.get_subscriptions(origin)
    if not subs:
        yield event.plain_result("📋 当前会话没有订阅记录。")  # type: ignore[attr-defined]
        return

    if args:
        matches = [
            sub.mid for sub in subs if await manager.get_delivery_job(origin, sub.mid, args) is not None
        ]
        if len(matches) != 1:
            message = "当前会话未找到该视频的投递任务。" if not matches else "找到多个同名任务，未执行重试。"
            yield event.plain_result(message)  # type: ignore[attr-defined]
            return
        job = await retry_video_delivery(services, origin, matches[0], args)
        if job is None:
            message = f"暂时无法重试 {args}，请确认订阅和消息平台状态。"
        elif job.status == "completed":
            message = f"{args} 的投递任务已完成，没有待补发部分。"
        elif job.status == "cancelled":
            message = f"{args} 的投递任务已取消。"
        else:
            detail = job.summary_error_kind or job.error_kind
            message = f"{args} 仍有未确认投递。"
            if detail:
                message += f"错误类型：{detail}。"
        yield event.plain_result(message)  # type: ignore[attr-defined]
        return

    video: Counter[str] = Counter()
    dynamic: Counter[str] = Counter()
    for sub in subs:
        video.update(job.status for job in await manager.get_delivery_jobs(origin, sub.mid))
        dynamic.update(job.status for job in await manager.get_dynamic_jobs(origin, sub.mid))
    yield event.plain_result(  # type: ignore[attr-defined]
        f"📋 订阅队列状态（{len(subs)} 个 UP 主）\n"
        f"视频待投递 {video['pending'] + video['retry']} 个，自动重试耗尽 {video['exhausted']} 个。\n"
        f"动态待投递 {dynamic['pending'] + dynamic['retry']} 个，自动重试耗尽 {dynamic['exhausted']} 个。\n"
        "补发指定视频：/重试视频 <BV号>"
    )
