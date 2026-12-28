"""Subscription delivery with durable, bounded compensation and per-target receipts."""

from __future__ import annotations

import asyncio
import contextlib
import time
from dataclasses import asdict
from typing import Any

from ..api.endpoints import get_latest_videos, get_video_info
from ..core.exceptions import BiliVideoError
from ..core.types import LatestVideo, TranscriptResult, VideoInfo
from ..messaging.builders import format_video_info_block
from ..messaging.forward import (
    build_private_summary_parts,
    build_private_video_details,
    build_video_forward_nodes,
    plan_private_summary_pages,
    private_summary_plain_text,
)
from ..services import BiliVideoServices
from ..subscription.delivery import MAX_ATTEMPTS, DeliveryJob
from ..subscription.manager import Subscription
from ..transcription.bcut_provider import BCutStageError
from ._render_helper import render_note_components
from .dynamic_push import _is_onebot_target

try:
    from astrbot.api.event import MessageChain  # type: ignore[import]
    from astrbot.api.message_components import Plain  # type: ignore[import]
except Exception:  # pragma: no cover
    Plain = MessageChain = None  # type: ignore[assignment]


async def push_callback(
    services: BiliVideoServices,
    origin: str,
    sub: Subscription,
    *,
    force: bool = False,
) -> int:
    if services.astrbot_context is None or MessageChain is None or Plain is None:
        services.logger.error("subscription delivery unavailable")
        return 0
    # Manual checks and the scheduler share the lock AND the durable state.
    async with services.push_locks.acquire((origin, sub.mid)):
        fresh = await services.subscription_manager.get_subscription(origin, sub.mid)
        if fresh is None:
            return 0
        return await _push_if_new(services, origin, fresh, force=force)


async def retry_video_delivery(
    services: BiliVideoServices, origin: str, mid: str, bvid: str,
) -> DeliveryJob | None:
    """Retry only an existing video under the scheduler's delivery lock."""
    if services.astrbot_context is None or MessageChain is None or Plain is None:
        services.logger.error("subscription delivery unavailable")
        return None
    async with services.push_locks.acquire((origin, mid)):
        manager = services.subscription_manager
        sub = await manager.get_subscription(origin, mid)
        if sub is None:
            return None
        job = await manager.get_delivery_job(origin, mid, bvid)
        if job is None or job.status in {"completed", "cancelled"}:
            return job
        if job.basic_targets:
            await _push_basic(services, origin, sub, job, force=True)
        job = await manager.get_delivery_job(origin, mid, bvid)
        if job is not None and job.status not in {"completed", "cancelled"} and job.summary_targets:
            await _push_summary(services, origin, sub, job, force=True)
        return await manager.get_delivery_job(origin, mid, bvid)


async def _push_if_new(
    services: BiliVideoServices,
    origin: str,
    sub: Subscription,
    *,
    force: bool = False,
) -> int:
    manager = services.subscription_manager
    try:
        videos = await get_latest_videos(services.http_client, sub.mid, count=1)
    except BiliVideoError as exc:
        services.logger.warning(f"subscription discovery failed: {type(exc).__name__}")
        videos = []
    latest = videos[0] if videos else None
    if latest is not None:
        targets = await manager.get_push_origins() or [origin]
        await manager.discover_video(
            origin, sub.mid, latest, targets, auto_summary=services.config.auto_push_summary
        )
    jobs = [
        job for job in await manager.get_delivery_jobs(origin, sub.mid)
        if job.status not in {"completed", "cancelled"}
    ]
    completed = 0
    for job in jobs:
        # Removing a target can settle the job without another send.
        if not job.basic_targets and not job.summary_targets:
            if await _save_progress(services, origin, sub, job):
                completed += int(job.status == "completed")

    now = time.time()
    new_job = next((
        job for job in jobs if latest is not None and job.bvid == latest.bvid
        and job.attempts == 0 and job.basic_due(now, force=force)
    ), None)
    if new_job is not None:
        completed += await _push_basic(services, origin, sub, new_job, force=force)

    # Give a new video its first notification before doing bounded compensation.
    basic_job = min(
        (job for job in jobs if job is not new_job and job.basic_due(now, force=force)),
        key=lambda job: job.next_retry_at or now,
        default=None,
    )
    if basic_job is not None:
        completed += await _push_basic(services, origin, sub, basic_job, force=force)

    now = time.time()
    if new_job is not None and new_job.summary_due(now, force=force):
        completed += await _push_summary(services, origin, sub, new_job, force=force)

    # Keep a compensation slot even when every pass discovers a fresh video.
    now = time.time()
    summary_job = min(
        (job for job in jobs if job is not new_job and job.summary_due(now, force=force)),
        key=lambda job: job.summary_next_retry_at or now,
        default=None,
    )
    if summary_job is not None:
        completed += await _push_summary(services, origin, sub, summary_job, force=force)
    return completed


def _private_targets(services: BiliVideoServices, targets: list[str]) -> set[str]:
    config = services.config
    if not (
        getattr(config, "paginate_private_video_summary", False)
        and config.enable_forward_message
        and not config.output_image
    ):
        return set()
    return {
        target for target in targets
        if target.partition(":")[2].startswith("FriendMessage:") and _is_onebot_target(services, target)
    }


async def _private_notice(
    services: BiliVideoServices, latest: LatestVideo, basic: list[Any],
) -> list[Any]:
    try:
        info = await get_video_info(services.http_client, latest.bvid)
        if info.bvid != latest.bvid or not info.title:
            raise ValueError("invalid video details")
        details = f"📺 {info.title}\n\n{format_video_info_block(info)}"
        return build_private_video_details(details, info.normalized_pic or latest.pic)
    except Exception as exc:
        services.logger.warning(f"subscription video details unavailable: {type(exc).__name__}")
        return basic


async def _push_basic(
    services: BiliVideoServices, origin: str, sub: Subscription, job: DeliveryJob, *, force: bool
) -> int:
    if not await _refresh_targets(services, origin, sub, job):
        return 0
    if not job.basic_targets:
        return int(job.status == "completed")
    job.begin_attempt(time.time(), force=force)
    if not await _save_progress(services, origin, sub, job):
        return 0
    latest = LatestVideo(**job.video)
    chain = _build_basic_chain(sub, latest)
    private = _private_targets(services, job.basic_targets) if job.auto_summary else set()
    notices = {}
    if private:
        notice = await _private_notice(services, latest, chain)
        notices = dict.fromkeys(private, notice)
    if not await _deliver(services, origin, sub, job, chain, summary=False, private_notices=notices):
        return 0
    if job.basic_targets:
        await _notify_failure(services, origin, sub, job, summary=False)
    return int(job.status == "completed")


_SUBTITLE_CHECKS = (300, 900)
_ASR_COOLDOWN = 1800


async def recover_subtitles(services: BiliVideoServices) -> float | None:
    """Called in the video scheduler's idle time. Never retry completed or withdrawn targets."""
    manager = services.subscription_manager
    pending = await manager.pending_subtitle_checks()
    wake_at = None
    for deadline, origin, mid, bvid in pending:
        if deadline > time.time():
            return min(deadline, wake_at) if wake_at is not None else deadline
        try:
            async with services.push_locks.acquire((origin, mid)):
                next_at = await _check_subtitles(services, origin, mid, bvid)
        except Exception as exc:
            services.logger.warning(f"subtitle check failed: {type(exc).__name__}")
            next_at = time.time() + 300
        if next_at is not None:
            wake_at = min(wake_at, next_at) if wake_at is not None else next_at
    return wake_at


async def _check_subtitles(
    services: BiliVideoServices, origin: str, mid: str, bvid: str,
) -> float | None:
    manager = services.subscription_manager
    sub = await manager.get_subscription(origin, mid)
    job = await manager.get_delivery_job(origin, mid, bvid)
    if not sub or not job or job.status != "retry" or not job.subtitle_check_at:
        return None
    now = time.time()
    if job.subtitle_check_at > now:
        return job.subtitle_check_at
    if not await _refresh_targets(services, origin, sub, job) or not job.summary_targets:
        return None
    if job.summary_due(now):
        await _push_summary(services, origin, sub, job, force=False)
        return None

    # Save the next wake-up before I/O. A reload must not repeat an in-flight probe.
    started = job.summary_next_retry_at - _ASR_COOLDOWN
    job.subtitle_check_at = next(
        (started + offset for offset in _SUBTITLE_CHECKS if started + offset > now),
        job.summary_next_retry_at,
    )
    if not await _save_progress(services, origin, sub, job):
        return None
    subtitles = await services.pipeline.fetch_subtitles(
        f"https://www.bilibili.com/video/{bvid}", services.config.subtitle_langs
    )
    if not subtitles or not subtitles.has_content:
        services.logger.info("platform subtitles not ready; keeping scheduled retry")
        return job.subtitle_check_at
    services.logger.info(f"late subtitles available ({len(subtitles.segments)} segments)")
    await _push_summary(services, origin, sub, job, force=False, subtitles=subtitles)
    return None


async def _push_summary(
    services: BiliVideoServices, origin: str, sub: Subscription, job: DeliveryJob, *,
    force: bool, subtitles: TranscriptResult | None = None,
) -> int:
    if not await _refresh_targets(services, origin, sub, job):
        return 0
    if not job.summary_targets:
        return int(job.status == "completed")
    job.begin_summary_attempt(time.time(), force=force)
    if not await _save_progress(services, origin, sub, job):
        return 0
    if not job.summary_targets:
        return int(job.status == "completed")

    if job.summary_status != "ready":
        try:
            url = f"https://www.bilibili.com/video/{job.bvid}"
            if subtitles is None:
                note = await services.orchestrator.generate(url)
            else:
                note = await services.orchestrator.generate(url, subtitles=subtitles)
            if not note.markdown.strip():
                raise ValueError("empty summary")
            video_info = asdict(note.video_info)
            video_info.pop("raw", None)
        except Exception as exc:
            job.summary_status = "failed"
            job.summary_error_kind = type(exc).__name__
            detail = job.summary_error_kind
            if isinstance(exc, BCutStageError):
                # Only internal labels and validated codes, never the response or exception text.
                detail += f" stage={exc.stage} category={exc.category}"
                if exc.http_status is not None:
                    detail += f" http_status={exc.http_status}"
                if exc.api_code is not None:
                    detail += f" api_code={exc.api_code}"
            services.logger.warning(f"subscription summary generation failed: {detail}")
            if (
                isinstance(exc, BCutStageError) and exc.http_status == 412
                and not force and job.summary_attempts == 1
                and getattr(services, "scheduler", None) and services.scheduler.is_running()
            ):
                now = time.time()
                job.subtitle_check_at = now + _SUBTITLE_CHECKS[0]
                job.summary_next_retry_at = now + _ASR_COOLDOWN
                if await _save_progress(services, origin, sub, job):
                    services.logger.info("BCut HTTP 412; waiting for platform subtitles before retry")
                return int(job.status == "completed")
            if await _save_progress(services, origin, sub, job):
                await _notify_failure(services, origin, sub, job, summary=True)
            return int(job.status == "completed")

        job.markdown = note.markdown
        job.video_info = video_info
        job.summary_status = "ready"
        if not await _save_progress(services, origin, sub, job):
            return 0
        if not job.summary_targets:
            return int(job.status == "completed")

    try:
        paged_targets = {
            target for target in job.summary_targets if target in job.summary_private_sent_parts
        }
        config = services.config
        if job.video_info:
            paged_targets.update(_private_targets(services, job.summary_targets))
        if paged_targets:
            if not job.summary_private_pages:
                info = VideoInfo(**job.video_info)
                job.summary_private_pages = plan_private_summary_pages(
                    private_summary_plain_text(job.markdown),
                )
                job.summary_private_details = f"📺 {info.title}\n\n{format_video_info_block(info)}"
                job.summary_private_cover = info.normalized_pic
                private_uin = getattr(config, "private_summary_bot_uin", "") or config.forward_bot_uin
                job.summary_private_author = [config.forward_bot_name, private_uin]
            for target in paged_targets:
                job.summary_private_sent_parts.setdefault(target, 0)
            if not await _save_progress(services, origin, sub, job):
                return 0
        chain = (
            await _build_summary_chain(services, job)
            if any(target not in paged_targets for target in job.summary_targets)
            else []
        )
        parts = []
        if paged_targets:
            name, uin = job.summary_private_author
            parts = build_private_summary_parts(
                job.summary_private_pages, job.summary_private_details, job.summary_private_cover,
                bot_name=name, bot_uin=uin,
            )
    except Exception as exc:
        job.summary_error_kind = type(exc).__name__
        services.logger.warning(f"subscription summary rendering failed: {type(exc).__name__}")
        if await _save_progress(services, origin, sub, job):
            await _notify_failure(services, origin, sub, job, summary=True)
        return int(job.status == "completed")

    if not await _deliver(services, origin, sub, job, chain, summary=True, summary_parts=parts):
        return 0
    if job.summary_targets:
        await _notify_failure(services, origin, sub, job, summary=True)
    return int(job.status == "completed")


async def _deliver(
    services: BiliVideoServices,
    origin: str,
    sub: Subscription,
    job: DeliveryJob,
    chain: list[Any],
    *,
    summary: bool,
    summary_parts: list[list[Any]] | None = None,
    private_notices: dict[str, list[Any]] | None = None,
) -> bool:
    targets = job.summary_targets if summary else job.basic_targets
    stage = "summary" if summary else "basic video"
    for target in targets:
        if not await _refresh_targets(services, origin, sub, job):
            return False
        if target in job.withdrawn:
            continue
        if summary_parts and target in job.summary_private_sent_parts:
            if not await _deliver_summary_parts(services, origin, sub, job, target, parts=summary_parts):
                return False
            continue
        notice = private_notices.get(target) if private_notices else None
        error = await _send_message(services, target, notice or chain, stage)
        if error:
            if summary:
                job.summary_error_kind = error
            else:
                job.error_kind = error
            continue
        if summary:
            job.summary_delivered.append(target)
        else:
            job.record_basic_delivery(target)
            if notice is not None:
                # Part zero is the video notice. Persist both receipts in one write.
                job.summary_private_sent_parts[target] = 1
        # Persist each receipt before the next send or expensive summary work.
        if not await _save_progress(services, origin, sub, job):
            return False
        services.logger.info(f"subscription {stage} delivery confirmed")
    return await _save_progress(services, origin, sub, job)


async def _deliver_summary_parts(
    services: BiliVideoServices,
    origin: str,
    sub: Subscription,
    job: DeliveryJob,
    target: str,
    *,
    parts: list[list[Any]],
) -> bool:
    for index in range(job.summary_private_sent_parts[target], len(parts)):
        if not await _refresh_targets(services, origin, sub, job):
            return False
        if target in job.withdrawn:
            return True
        error = await _send_message(services, target, parts[index], "summary part")
        if error:
            job.summary_error_kind = error
            return True
        job.summary_private_sent_parts[target] = index + 1
        if index + 1 == len(parts):
            job.summary_delivered.append(target)
        if not await _save_progress(services, origin, sub, job):
            return False
        services.logger.info("subscription summary part delivery confirmed")
        if index + 1 < len(parts):
            await asyncio.sleep(1.6)
    return True


async def _send_message(
    services: BiliVideoServices, target: str, chain: list[Any], stage: str
) -> str:
    try:
        result = await services.astrbot_context.send_message(target, MessageChain(chain=chain))
    except Exception as exc:
        error = type(exc).__name__
    else:
        if result is True:
            return ""
        error = "SendNotConfirmed"
    services.logger.warning(f"subscription {stage} send failed: {error}")
    return error


async def _refresh_targets(
    services: BiliVideoServices, origin: str, sub: Subscription, job: DeliveryJob
) -> bool:
    manager = services.subscription_manager
    if await manager.get_subscription(origin, sub.mid) is None:
        return False
    current = await manager.get_push_origins() or [origin]
    for target in job.targets:
        if target not in current and target not in job.withdrawn:
            job.withdrawn.append(target)
    return await _save_progress(services, origin, sub, job)


async def _save_progress(
    services: BiliVideoServices, origin: str, sub: Subscription, job: DeliveryJob
) -> bool:
    job.update_status()
    saved = await services.subscription_manager.save_delivery_job(origin, sub.mid, job)
    return saved and job.status != "cancelled"


async def _notify_failure(
    services: BiliVideoServices, origin: str, sub: Subscription, job: DeliveryJob, *, summary: bool
) -> None:
    if summary:
        targets, notified, attempts = job.summary_targets, job.summary_notified, job.summary_attempts
        failure = "视频总结投递未确认" if job.summary_status == "ready" else "视频总结生成失败"
    else:
        targets, notified, attempts = job.basic_targets, job.notified, job.attempts
        failure = "新视频通知投递未确认"
    state = (
        "自动重试次数已用完。" if attempts >= MAX_ATTEMPTS else "任务已保留，将自动重试。"
    )
    title = job.video.get("title", job.bvid)
    chain = [Plain(f"⚠️ 《{title}》{failure}。{state}可在订阅会话发送 /重试视频 {job.bvid}。")]
    for target in targets:
        if not await _refresh_targets(services, origin, sub, job):
            return
        if target in notified or target in job.withdrawn:
            continue
        if await _send_message(services, target, chain, "failure notice"):
            continue
        notified.append(target)
        if not await _save_progress(services, origin, sub, job):
            return


# ──────────────────────────── helpers ──────────────────────────────


def _build_basic_chain(sub: Subscription, latest: LatestVideo) -> list[Any]:
    push_header = f"🔔 UP主【{sub.name}】发布了新视频!\n"
    lines = [push_header + f"📺 {latest.title}"]
    if latest.description:
        desc = latest.description if len(latest.description) <= 100 else latest.description[:100] + "..."
        lines.append(f"📝 简介: {desc}")
    if latest.pubdate:
        with contextlib.suppress(ValueError, OSError, OverflowError):
            lines.append(f"📅 发布: {time.strftime('%Y-%m-%d %H:%M', time.localtime(latest.pubdate))}")
    lines.append(f"🔗 https://www.bilibili.com/video/{latest.bvid}")
    return [Plain("\n".join(lines))]


async def _build_summary_chain(services: BiliVideoServices, job: DeliveryJob) -> list[Any]:
    config = services.config
    # Persisted text avoids another ASR/model call after partial delivery.
    info = VideoInfo(**job.video_info) if job.video_info else None
    rendered = await render_note_components(services, job.markdown)

    if config.enable_forward_message and info is not None:
        try:
            forward = build_video_forward_nodes(
                info,
                rendered,
                bot_name=config.forward_bot_name,
                bot_uin=config.forward_bot_uin,
            )
            return [forward]
        except Exception as exc:
            services.logger.warning(f"forward fallback: {type(exc).__name__}")

    heading = f"📝 《{job.video.get('title', job.bvid)}》的 AI 视频总结"
    if isinstance(rendered, list):
        return [Plain(heading), *rendered]
    return [Plain(f"{heading}\n\n{rendered}")]
