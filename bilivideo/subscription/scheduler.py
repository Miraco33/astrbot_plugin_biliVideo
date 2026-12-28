"""Periodic check loop for subscription updates.

Improvements over the previous single-tick loop:
  * Per-iteration jitter so several plugin instances don't sync up.
  * Errors in one UP don't abort the rest of the cycle.
  * The loop is fully cancellable on plugin termination.
"""

from __future__ import annotations

import asyncio
import contextlib
import random
import time
from collections.abc import Awaitable, Callable

from ..core.logging import get_logger
from .manager import Subscription, SubscriptionManager

logger = get_logger("BiliVideo/Scheduler")

CheckCallback = Callable[[str, Subscription], Awaitable[int | bool | None]]


class CheckScheduler:
    """Wraps an asyncio task that polls the subscription manager."""

    def __init__(
        self,
        manager: SubscriptionManager,
        callback: CheckCallback,
        *,
        interval_seconds: int,
        source: str = "video",
        startup_delay: float = 10.0,
        per_request_pause: float = 2.0,
        recover: Callable[[], Awaitable[float | None]] | None = None,
    ) -> None:
        self._recover = recover
        self._manager = manager
        self._callback = callback
        self._interval = interval_seconds
        self._source = source
        self._startup_delay = startup_delay
        self._per_request_pause = per_request_pause
        self._task: asyncio.Task[None] | None = None
        self._running = False

    def is_running(self) -> bool:
        return self._running and self._task is not None and not self._task.done()

    def start(self) -> None:
        if self.is_running():
            return
        self._running = True
        self._task = asyncio.get_running_loop().create_task(self._run())

    async def stop(self) -> None:
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        self._task = None

    async def trigger_once(self) -> int:
        """Run a single check pass synchronously, returning confirmed delivery count.

        Callback return values are intentionally permissive for old call sites:
        `True` counts as 1, integers are summed, and `None`/`False` count as 0.
        """

        return await self._scan_all()

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------
    async def _run(self) -> None:
        try:
            await asyncio.sleep(self._startup_delay)
        except asyncio.CancelledError:
            return

        while self._running:
            try:
                await self._scan_all()
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.error(f"{self._source} scheduler iteration failed: {type(exc).__name__}")
            jitter = random.uniform(0, max(1.0, self._interval * 0.05))
            try:
                await self._wait_for_scan(self._interval + jitter)
            except asyncio.CancelledError:
                return

    async def _wait_for_scan(self, delay: float) -> None:
        """Run due recovery work without advancing or resetting the discovery clock."""
        until = time.monotonic() + delay
        while self._running and self._recover is not None:
            try:
                next_check = await self._recover()
            except Exception as exc:
                logger.warning(f"subtitle recovery failed: {type(exc).__name__}")
                break
            remaining = until - time.monotonic()
            if next_check is None or remaining <= 0:
                break
            await asyncio.sleep(min(remaining, max(1.0, next_check - time.time())))
            if time.monotonic() >= until:
                return
        await asyncio.sleep(max(0.0, until - time.monotonic()))

    async def _scan_all(self) -> int:
        all_subs = await self._manager.all_subscriptions()
        if not all_subs:
            return 0

        total = sum(len(v) for v in all_subs.values())
        logger.info(
            f"running scheduled {self._source} check across {len(all_subs)} sessions ({total} subs)"
        )

        triggered = 0
        for origin, ups in all_subs.items():
            for up in ups:
                try:
                    pushed = await self._callback(origin, up)
                    if isinstance(pushed, bool):
                        triggered += int(pushed)
                    elif isinstance(pushed, int):
                        triggered += max(0, pushed)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning(f"{self._source} subscription check failed: {type(exc).__name__}")
                # tiny pause to avoid hammering Bilibili
                await asyncio.sleep(self._per_request_pause)
        return triggered
