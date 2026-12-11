"""Offline tests for the opt-in Bilibili login expiry alert."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bilivideo import services as composition
from bilivideo.core.config import PluginConfig

PLATFORM_ID = "test-private"
USER_ID = 123456
TARGET = f"{PLATFORM_ID}:FriendMessage:{USER_ID}"


@pytest.fixture
def build_services(tmp_path, monkeypatch):
    monkeypatch.setattr(
        composition, "RenderChain",
        lambda **_kwargs: SimpleNamespace(available_backends=()),
    )

    def build(target=TARGET):
        action = AsyncMock(return_value={"message_id": 1729})
        platform = SimpleNamespace(
            meta=lambda: SimpleNamespace(id=PLATFORM_ID, name="aiocqhttp"),
            bot=SimpleNamespace(call_action=action),
        )
        context = SimpleNamespace(get_platform_inst=Mock(return_value=platform))
        services = composition.BiliVideoServices(
            config=PluginConfig.from_mapping({"general": {"login_alert_target": target}}),
            data_dir=str(tmp_path), astrbot_context=context,
        )
        nav = AsyncMock(return_value={"code": -101})
        monkeypatch.setattr(services.http_client, "request_json", nav)
        return services, nav, action

    return build


@pytest.mark.asyncio
async def test_login_alert_retries_missing_receipt_dedupes_across_reload_and_rearms(build_services):
    services, nav, action = build_services()
    assert services.update_cookies({"SESSDATA": "test-cookie"})
    action.side_effect = [None, {"message_id": 1729}]
    try:
        await services._check_login_alert(PLATFORM_ID, 123456)
        assert not await services._login_alert_state.read()
        await services._check_login_alert(PLATFORM_ID, 123456)
        await services._check_login_alert(PLATFORM_ID, 123456)
        assert action.await_count == 2
        assert await services._login_alert_state.read() == {"sent": True}
        name, = action.await_args.args
        assert name == "send_private_msg"
        assert action.await_args.kwargs["user_id"] == 123456
        assert "/B站登录" in action.await_args.kwargs["message"][0]["data"]["text"]
        assert nav.await_count == 3
    finally:
        await services.shutdown()

    reloaded, nav, action = build_services()
    try:
        await reloaded._check_login_alert(PLATFORM_ID, 123456)
        nav.return_value = {"code": -352}
        await reloaded._check_login_alert(PLATFORM_ID, 123456)
        action.assert_not_awaited()
        nav.return_value = {"code": 0, "data": {"isLogin": True}}
        await reloaded._check_login_alert(PLATFORM_ID, 123456)
        nav.return_value = {"code": 0, "data": {"isLogin": False}}
        await reloaded._check_login_alert(PLATFORM_ID, 123456)
        action.assert_awaited_once()
        assert reloaded.update_cookies(None)
        nav.reset_mock()
        await reloaded._check_login_alert(PLATFORM_ID, 123456)
        nav.assert_not_awaited()
        action.assert_awaited_once()
    finally:
        await reloaded.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target", ["", f"{PLATFORM_ID}:GroupMessage:{USER_ID}", TARGET + ":extra", "x:FriendMessage:１２３"],
)
async def test_login_alert_disabled_without_valid_private_target(build_services, target):
    services, nav, action = build_services(target)
    try:
        services.start_login_alert()
        assert services._login_alert_task is None
        nav.assert_not_awaited()
        action.assert_not_awaited()
    finally:
        await services.shutdown()


@pytest.mark.asyncio
async def test_login_alert_requires_matching_onebot_instance(build_services):
    services, _, action = build_services()
    assert services.update_cookies({"SESSDATA": "test-cookie"})
    lookup = services.astrbot_context.get_platform_inst
    platform = lookup.return_value
    try:
        lookup.return_value = None
        await services._check_login_alert(PLATFORM_ID, 123456)
        platform.meta = lambda: SimpleNamespace(id="different-platform", name="aiocqhttp")
        lookup.return_value = platform
        await services._check_login_alert(PLATFORM_ID, 123456)
        platform.meta = lambda: SimpleNamespace(id=PLATFORM_ID, name="telegram")
        await services._check_login_alert(PLATFORM_ID, 123456)
        action.assert_not_awaited()
        assert not await services._login_alert_state.read()
    finally:
        await services.shutdown()


@pytest.mark.asyncio
async def test_login_alert_worker_stops_when_plugin_unloads(build_services, monkeypatch):
    services, nav, action = build_services()
    assert services.update_cookies({"SESSDATA": "test-cookie"})
    entered = asyncio.Event()
    request_cancelled = asyncio.Event()

    async def stall(*_args, **_kwargs):
        try:
            entered.set()
            await asyncio.Event().wait()
        finally:
            request_cancelled.set()

    nav.side_effect = stall
    monkeypatch.setattr(composition, "BILIBILI_LOGIN_ALERT_STARTUP_DELAY", 0)
    services.start_login_alert()
    task = services._login_alert_task
    services.start_login_alert()
    assert services._login_alert_task is task
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
    finally:
        await services.shutdown()
    assert request_cancelled.is_set()
    assert task.cancelled()
    action.assert_not_awaited()
