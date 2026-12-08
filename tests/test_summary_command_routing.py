"""Regression tests for OneBot summary commands and quoted chat archives."""

from __future__ import annotations

import ast
import json
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from bilivideo.core.config import PluginConfig
from bilivideo.handlers import auto_detect, summary

VIDEO_URL = "https://www.bilibili.com/video/BV1xx411c7mD"
ARCHIVE_ID = "synthetic-archive"


def quoted_card(kind: str) -> SimpleNamespace:
    if kind == "json":
        data = json.dumps({"app": "com.tencent.multimsg", "meta": {"detail": {"resid": ARCHIVE_ID}}})
        card = SimpleNamespace(type=kind, data=data)
    else:
        card = SimpleNamespace(type=kind, id=ARCHIVE_ID)
    return SimpleNamespace(type="reply", chain=[card])


def event_with_archive(
    text: str, kind: str = "forward", *, call_action: AsyncMock | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        message_str=text,
        message_obj=SimpleNamespace(
            raw_message=None,
            message=[
                quoted_card(kind), SimpleNamespace(type="at", data={"qq": "1234"}),
                SimpleNamespace(type="plain", text=text),
            ],
        ),
        bot=SimpleNamespace(call_action=call_action or AsyncMock()),
        get_platform_name=lambda: "aiocqhttp",
        plain_result=lambda item: item,
    )


@pytest.fixture
def services(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    async def inflight(_key, invoke):
        return await invoke()

    async def render_response(*_args, **_kwargs):
        yield "summary ready"

    monkeypatch.setattr(summary, "render_note_components", AsyncMock(return_value="synthetic summary"))
    monkeypatch.setattr(summary, "yield_note_response", render_response)
    return SimpleNamespace(
        config=PluginConfig.from_mapping({}),
        enable_miniapp_detect=True,
        cooldown=SimpleNamespace(remaining=lambda _key: 0, punch=lambda _key: None),
        orchestrator=SimpleNamespace(
            generate=AsyncMock(return_value=SimpleNamespace(markdown="synthetic", video_info=object())),
        ),
        inflight=SimpleNamespace(run=inflight),
        logger=MagicMock(),
    )


@pytest.mark.asyncio
async def test_summary_alias_claims_event_before_delegating() -> None:
    # Exercise the actual decorated method without loading AstrBot's runtime.
    source = Path(__file__).resolve().parents[1] / "main.py"
    owner = next(
        node for node in ast.parse(source.read_text(encoding="utf-8")).body
        if isinstance(node, ast.ClassDef) and node.name == "BiliVideoPlugin"
    )
    method = next(
        node for node in owner.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "cmd_summary"
    )
    claimed: list[bool] = []

    def command(name, *, alias):
        assert name == "总结"
        assert "总结一下" in alias
        return lambda handler: handler

    async def handle_summary(_services, _event):
        assert claimed == [True]
        yield "delegated"

    namespace = {
        "AsyncIterator": AsyncIterator,
        "AstrMessageEvent": object,
        "filter": SimpleNamespace(command=command),
        "handlers": SimpleNamespace(handle_summary=handle_summary),
    }
    exec(compile(ast.Module(body=[method], type_ignores=[]), str(source), "exec"), namespace)
    event = SimpleNamespace(should_call_llm=claimed.append)
    results = [
        result async for result in namespace["cmd_summary"](SimpleNamespace(_services=object()), event)
    ]
    assert results == ["delegated"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["forward", "json"])
async def test_summary_reads_bilibili_url_from_quoted_archive(
    services: SimpleNamespace, kind: str,
) -> None:
    action = AsyncMock(return_value={"messages": [{"content": [
        {"type": "text", "data": {"text": f"视频链接 {VIDEO_URL}"}},
    ]}]})
    event = event_with_archive("/总结一下", kind, call_action=action)
    results = [part async for part in summary.handle_summary(services, event)]
    assert results[-1] == "summary ready"
    action.assert_awaited_once_with("get_forward_msg", id=ARCHIVE_ID)
    services.orchestrator.generate.assert_awaited_once_with(VIDEO_URL)


@pytest.mark.asyncio
async def test_summary_handles_unsupported_archive_api(services: SimpleNamespace) -> None:
    action = AsyncMock(side_effect=RuntimeError("unsupported action"))
    event = event_with_archive("/总结一下", call_action=action)
    results = [part async for part in summary.handle_summary(services, event)]
    assert len(results) == 1
    assert "视频链接" in results[0]
    action.assert_awaited_once_with("get_forward_msg", id=ARCHIVE_ID)
    services.orchestrator.generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_summary_archive_ignores_non_bili_urls_and_nontext_segments(
    services: SimpleNamespace,
) -> None:
    action = AsyncMock(return_value={"messages": [{"content": [
        {"type": "text", "data": {"text": "https://example.test/video/BV1xx411c7mD"}},
        {"type": "image", "data": {"url": VIDEO_URL}},
    ]}]})
    event = event_with_archive("/总结一下", call_action=action)
    results = [part async for part in summary.handle_summary(services, event)]
    assert len(results) == 1
    assert "视频链接" in results[0]
    action.assert_awaited_once_with("get_forward_msg", id=ARCHIVE_ID)
    services.orchestrator.generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_summary_with_explicit_link_never_reads_archive(services: SimpleNamespace) -> None:
    event = event_with_archive(f"/总结 {VIDEO_URL}")
    results = [part async for part in summary.handle_summary(services, event)]
    assert results[-1] == "summary ready"
    event.bot.call_action.assert_not_awaited()
    services.orchestrator.generate.assert_awaited_once_with(VIDEO_URL)


@pytest.mark.asyncio
async def test_auto_detection_skips_slash_command_after_mention(
    services: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve = AsyncMock(return_value=None)
    monkeypatch.setattr(auto_detect, "_resolve_bvid", resolve)
    event = event_with_archive(f"/总结一下 {VIDEO_URL}")
    assert [part async for part in auto_detect.handle_auto_detect(services, event)] == []
    resolve.assert_not_awaited()
