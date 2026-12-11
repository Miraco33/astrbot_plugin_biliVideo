"""Composition root for the plugin.

`BiliVideoServices` wires every component together and exposes a single
object that the AstrBot Star class can poke without knowing about the
underlying details.
"""

from __future__ import annotations

import asyncio
import contextlib
from enum import Enum
from pathlib import Path

from .access.cooldown import CooldownTracker
from .access.inflight import InflightDeduper
from .access.keyed_lock import KeyedLocks
from .api.client import BilibiliHTTPClient
from .auth.cookies import CookieJar
from .auth.qrlogin import QRLoginService
from .auth.youtube_cookies import YouTubeCookieStore
from .core.config import PluginConfig
from .core.constants import ENDPOINT_NAV
from .core.exceptions import BiliVideoError
from .core.logging import get_logger
from .core.runtime_state import RuntimeState
from .downloader.ytdlp_downloader import YtDlpDownloader
from .llm.provider import DisabledLLMProvider, LLMProvider, build_provider
from .render.chain import RenderChain
from .search import SearchService
from .subscription.manager import SubscriptionManager
from .subscription.scheduler import CheckScheduler
from .subscription.store import JsonStore
from .summarize.orchestrator import SummaryOrchestrator
from .transcription.astrbot_provider import AstrBotSTTFallback
from .transcription.bcut_provider import BCutTranscriber
from .transcription.pipeline import TranscriptPipeline

BILIBILI_SESSION_CHECK_TIMEOUT = 5
BILIBILI_LOGIN_ALERT_STARTUP_DELAY = 15
BILIBILI_LOGIN_ALERT_INTERVAL = 3600


class BilibiliSessionStatus(Enum):
    MISSING = "missing"
    VALID = "valid"
    EXPIRED = "expired"
    UNVERIFIED = "unverified"


class BiliVideoServices:
    """All plugin-level singletons assembled in one place.

    Construction is intentionally synchronous so the Star class can build
    services in `__init__` and tests can mount everything without an event
    loop.
    """

    def __init__(
        self,
        *,
        config: PluginConfig,
        data_dir: str,
        astrbot_context: object | None = None,
    ) -> None:
        self.logger = get_logger("BiliVideo", debug_enabled=config.debug_mode)
        self.config = config
        self.data_dir = data_dir
        self.astrbot_context = astrbot_context
        Path(data_dir).mkdir(parents=True, exist_ok=True)
        Path(data_dir, "images").mkdir(parents=True, exist_ok=True)
        self.runtime_state = RuntimeState(data_dir)
        self._login_alert_state = JsonStore(Path(data_dir) / "login_alert_state.json", default={})
        self._login_alert_task: asyncio.Task[None] | None = None
        self._login_alert_received = False

        # Auth + cookies
        self.cookies = CookieJar(data_dir)
        self.qrlogin = QRLoginService()

        # Networking
        self.http_client = BilibiliHTTPClient(self.cookies.get())

        # Download / transcription
        # YouTube cookies (experimental): captured in-chat via /YT登录 and saved
        # by the bot, so VPS users never touch the filesystem. The downloader
        # reads this jar for YouTube URLs.
        self.youtube_cookies = YouTubeCookieStore(data_dir)
        self.youtube_cookies_file = self.youtube_cookies.path
        self.downloader = YtDlpDownloader(
            data_dir=str(Path(data_dir) / "audio"),
            cookies=self.cookies.get(),
            youtube_cookies_file=self.youtube_cookies_file,
        )
        self.transcriber = BCutTranscriber(timeout_seconds=config.asr_timeout_seconds)
        fallback = (
            AstrBotSTTFallback(astrbot_context, config.fallback_asr_provider_id)
            if astrbot_context is not None and config.fallback_asr_provider_id else None
        )
        self.pipeline = TranscriptPipeline(
            self.downloader, self.transcriber,
            download_timeout_seconds=config.download_timeout_seconds,
            asr_timeout_seconds=config.asr_timeout_seconds,
            max_audio_duration_minutes=config.max_audio_duration_minutes,
            max_audio_size_mb=config.max_audio_size_mb,
            fallback=fallback,
        )

        # LLM (runtime model override takes precedence over the config default)
        initial_provider_id = (
            self.runtime_state.get_str("llm_provider_id") or config.llm_provider_id
        )
        self.llm: LLMProvider = build_provider(
            config, astrbot_context=astrbot_context, provider_id=initial_provider_id
        )
        if isinstance(self.llm, DisabledLLMProvider):
            self.logger.warning(
                "openai_compatible credentials missing; LLM disabled but plugin startup continues"
            )

        # Summary + render
        self.orchestrator = SummaryOrchestrator(
            config=config,
            llm=self.llm,
            pipeline=self.pipeline,
            http_client=self.http_client,
        )
        self.renderer = RenderChain(
            output_dir=str(Path(data_dir) / "images"),
            image_width=config.image_width,
        )
        self.logger.info(
            f"render backends available: {', '.join(self.renderer.available_backends) or '(none)'}"
        )

        # Search service for AI tools
        self.search_service = SearchService(
            data_dir=data_dir,
            http_client=self.http_client,
            pipeline=self.pipeline,
        )

        # Subscription / scheduler (callback wired later by Star)
        self.subscription_manager = SubscriptionManager(data_dir)
        self.scheduler: CheckScheduler | None = None
        self.dynamic_scheduler: CheckScheduler | None = None

        # Anti-spam
        self.cooldown = CooldownTracker(window_seconds=config.user_cooldown_seconds)
        self.inflight: InflightDeduper[str, object] = InflightDeduper()
        # Serializes check-and-push per (origin, mid) so manual /检查更新 and
        # the scheduled loop can't push the same video twice.
        self.push_locks = KeyedLocks()
        self.dynamic_push_locks = KeyedLocks()
        self.dynamic_discovery_lock = asyncio.Lock()
        # None represents a Bilibili risk-control response shared by all UPs.
        self.dynamic_discovery_backoff: dict[str | None, tuple[int, float]] = {}

        # Run-time mutable flags
        runtime_detect = self.runtime_state.get_bool("enable_miniapp_detect")
        self.enable_miniapp_detect = (
            runtime_detect if runtime_detect is not None else config.enable_miniapp_detect
        )

        # Track in-flight long jobs (e.g. AI search download)
        self._download_task: asyncio.Task | None = None

    # ------------------------------------------------------------------
    # cookie/login helpers used by handlers
    # ------------------------------------------------------------------
    def update_cookies(self, cookies: dict[str, str] | None) -> bool:
        if cookies is None:
            if not self.cookies.clear():
                return False
        elif not self.cookies.save(cookies):
            return False
        active = self.cookies.get()
        self.http_client.update_cookies(active)
        self.downloader.update_cookies(active)
        return True

    def is_logged_in(self) -> bool:
        """Return whether local credentials are present."""
        return self.cookies.is_logged_in()

    async def check_bilibili_session(self) -> BilibiliSessionStatus:
        if not self.is_logged_in():
            return BilibiliSessionStatus.MISSING

        checked_cookies = self.http_client.cookies
        try:
            payload = await asyncio.wait_for(
                self.http_client.request_json("GET", ENDPOINT_NAV, expect_code_zero=False),
                timeout=BILIBILI_SESSION_CHECK_TIMEOUT,
            )
        except (BiliVideoError, asyncio.TimeoutError, UnicodeDecodeError):
            payload = None

        # Login or logout may replace the credentials while nav is in flight.
        if not self.is_logged_in():
            return BilibiliSessionStatus.MISSING
        if checked_cookies is not self.http_client.cookies or not isinstance(payload, dict):
            return BilibiliSessionStatus.UNVERIFIED

        code = payload.get("code")
        if type(code) is not int:
            return BilibiliSessionStatus.UNVERIFIED
        data = payload.get("data")
        if code == -101:
            return BilibiliSessionStatus.EXPIRED
        if code == 0 and isinstance(data, dict):
            if data.get("isLogin") is True:
                return BilibiliSessionStatus.VALID
            if data.get("isLogin") is False:
                return BilibiliSessionStatus.EXPIRED
        return BilibiliSessionStatus.UNVERIFIED

    def start_login_alert(self) -> None:
        target = self.config.login_alert_target
        if not target or self._login_alert_task is not None:
            return
        parts = target.split(":")
        if (
            len(parts) != 3 or parts[1] != "FriendMessage" or not all(parts)
            or any(char.isspace() for char in target) or not parts[2].isascii() or not parts[2].isdigit()
            or len(parts[2]) > 20 or not int(parts[2])
        ):
            self.logger.warning("Bilibili login alert disabled: expected a private QQ OneBot target")
            return
        self._login_alert_task = asyncio.create_task(self._run_login_alert(parts[0], int(parts[2])))
        self.logger.info("Bilibili login alert watcher started")

    async def _run_login_alert(self, platform_id: str, user_id: int) -> None:
        await asyncio.sleep(BILIBILI_LOGIN_ALERT_STARTUP_DELAY)
        first_check = True
        while True:
            try:
                await self._check_login_alert(platform_id, user_id, report_status=first_check)
            except Exception as exc:
                self.logger.warning(f"Bilibili login alert check failed: {type(exc).__name__}")
            first_check = False
            await asyncio.sleep(BILIBILI_LOGIN_ALERT_INTERVAL)

    async def _check_login_alert(
        self, platform_id: str, user_id: int, *, report_status: bool = False,
    ) -> None:
        checked_cookies = self.http_client.cookies
        status = await self.check_bilibili_session()
        if report_status:
            self.logger.info(f"Bilibili login alert initial check: {status.value}")
        if status not in {BilibiliSessionStatus.VALID, BilibiliSessionStatus.EXPIRED}:
            return
        sent = (await self._login_alert_state.read()).get("sent") is True
        if checked_cookies is not self.http_client.cookies or not self.is_logged_in():
            return
        if status is BilibiliSessionStatus.VALID:
            self._login_alert_received = False
            if sent:
                await self._login_alert_state.mutate(lambda state: state.update(sent=False))
            return
        if sent:
            return
        if not self._login_alert_received:
            lookup = getattr(self.astrbot_context, "get_platform_inst", None)
            platform = lookup(platform_id) if callable(lookup) else None
            meta = platform.meta() if platform is not None else None
            call_action = getattr(getattr(platform, "bot", None), "call_action", None)
            if (
                meta is None or meta.id != platform_id or meta.name != "aiocqhttp"
                or not callable(call_action)
            ):
                self.logger.warning("Bilibili login alert pending: private QQ platform unavailable")
                return
            # Context.send_message only acknowledges platform selection. Keep the OneBot receipt.
            text = "B站登录已失效，请在本私聊发送 /B站登录 重新扫码。"
            receipt = await call_action(
                "send_private_msg", user_id=user_id,
                message=[{"type": "text", "data": {"text": text}}],
            )
            message_id = receipt.get("message_id") if isinstance(receipt, dict) else None
            if type(message_id) not in {int, str} or message_id in {0, "", "0"}:
                self.logger.warning("Bilibili login alert pending: delivery not confirmed")
                return
            # If the disk write fails, retry saving the receipt before sending again.
            self._login_alert_received = True
        await self._login_alert_state.mutate(lambda state: state.update(sent=True))
        self.logger.info("Bilibili login expiry alert confirmed")

    # ------------------------------------------------------------------
    # download task helpers
    # ------------------------------------------------------------------
    def replace_download_task(self, task: asyncio.Task) -> None:
        if self._download_task and not self._download_task.done():
            self._download_task.cancel()
        self._download_task = task

    @property
    def download_task(self) -> asyncio.Task | None:
        return self._download_task

    async def shutdown(self) -> None:
        from .tools.registry import cancel_search_tasks

        if self._login_alert_task is not None:
            self._login_alert_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._login_alert_task
        self._login_alert_state.close()
        search_tasks = cancel_search_tasks(self)
        if search_tasks:
            await asyncio.gather(*search_tasks, return_exceptions=True)
        schedulers = [scheduler for scheduler in (self.scheduler, self.dynamic_scheduler) if scheduler]
        if schedulers:
            await asyncio.gather(*(scheduler.stop() for scheduler in schedulers))
        if self._download_task and not self._download_task.done():
            self._download_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._download_task
        # Refuse further writes from any still-running handler of THIS (now
        # old) instance, so a stale full-snapshot dump can't clobber data the
        # replacement instance writes after a hot-reload.
        self.subscription_manager.close()
        await self.http_client.close()
