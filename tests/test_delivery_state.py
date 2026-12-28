"""Offline compensation tests with synthetic videos and local temporary state."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from bilivideo.access.keyed_lock import KeyedLocks
from bilivideo.api.endpoints import LatestDynamic
from bilivideo.core.exceptions import DownloadError, NetworkError
from bilivideo.core.types import LatestVideo, VideoInfo
from bilivideo.handlers import dynamic_push
from bilivideo.handlers import scheduled_push as push
from bilivideo.handlers import subscription as commands
from bilivideo.messaging import forward
from bilivideo.messaging.builders import format_video_info_block
from bilivideo.subscription.delivery import MAX_ATTEMPTS
from bilivideo.subscription.manager import SubscriptionManager
from bilivideo.transcription.bcut_provider import BCutStageError

ORIGIN = "mock-origin"
MID = "mock-uploader"
VIDEO = LatestVideo(bvid="BV1mockvideo", title="Synthetic video")
INFO = VideoInfo(bvid=VIDEO.bvid, title=VIDEO.title)


@pytest.fixture
def services(tmp_path, monkeypatch):
    manager = SubscriptionManager(str(tmp_path))
    monkeypatch.setattr(push, "MessageChain", lambda **kwargs: kwargs)
    monkeypatch.setattr(push, "Plain", lambda value: value)
    monkeypatch.setattr(push, "get_latest_videos", AsyncMock(return_value=[VIDEO]))
    monkeypatch.setattr(push, "render_note_components", AsyncMock(return_value="summary"))
    return SimpleNamespace(
        subscription_manager=manager,
        astrbot_context=SimpleNamespace(send_message=AsyncMock(return_value=True)),
        push_locks=KeyedLocks(),
        http_client=object(),
        logger=MagicMock(),
        config=SimpleNamespace(auto_push_summary=True, enable_forward_message=False),
        orchestrator=SimpleNamespace(
            generate=AsyncMock(return_value=SimpleNamespace(markdown="summary", video_info=INFO))
        ),
    )


async def seed(services):
    manager = services.subscription_manager
    await manager.add_subscription(ORIGIN, MID, "Synthetic uploader")
    await manager.update_last_video(ORIGIN, MID, "BV1mockold")
    return await manager.get_subscription(ORIGIN, MID)


async def job_of(services):
    return (await services.subscription_manager.get_delivery_jobs(ORIGIN, MID))[0]


@pytest.mark.asyncio
async def test_private_summary_pages_resume_without_resending_details_or_other_target(
    services, tmp_path, monkeypatch,
):
    await seed(services)
    private = "onebot:FriendMessage:synthetic-user"
    group = "onebot:GroupMessage:synthetic-group"
    for target in (private, group):
        await services.subscription_manager.add_push_target(target)
    await services.subscription_manager.discover_video(
        ORIGIN, MID, VIDEO, [private, group], auto_summary=True,
    )
    config = services.config
    config.paginate_private_video_summary = True
    config.enable_forward_message = True
    config.output_image = False
    config.forward_bot_name = "Synthetic bot"
    config.forward_bot_uin = "0"
    config.private_summary_bot_uin = "123456"
    services.astrbot_context.get_platform_inst = lambda _: SimpleNamespace(
        meta=lambda: SimpleNamespace(name="aiocqhttp"),
    )
    info = VideoInfo(
        bvid=VIDEO.bvid, title=VIDEO.title, pic="https://example.test/cover.jpg",
        desc="Synthetic video description", owner_name="Synthetic uploader", view=1729, like=83,
    )
    monkeypatch.setattr(push, "get_video_info", AsyncMock(return_value=info))
    markdown = "## 开头\n\n" + "原始内容🙂\n\n" * 500 + "结尾"
    services.orchestrator.generate.return_value = SimpleNamespace(markdown=markdown, video_info=info)
    monkeypatch.setattr(forward, "Plain", lambda text: text)
    monkeypatch.setattr(forward, "Node", lambda **kwargs: kwargs)
    monkeypatch.setattr(forward, "Nodes", lambda **kwargs: kwargs)
    monkeypatch.setattr(forward, "Image", SimpleNamespace(fromURL=lambda url: ("image", url)))
    monkeypatch.setattr(push, "build_video_forward_nodes", lambda *_args, **_kwargs: "legacy-summary")

    calls = []
    fail_second = True

    async def send(target, message):
        part = message["chain"]
        calls.append((target, part))
        if target == private and isinstance(part[0], dict) and fail_second:
            text = part[0]["nodes"][0]["content"][0]
            if text.startswith("第 2 部分"):
                assert (await job_of(services)).summary_private_sent_parts[private] == 2
                return False
        return True

    services.astrbot_context.send_message.side_effect = send
    stored = await push.retry_video_delivery(services, ORIGIN, MID, VIDEO.bvid)
    assert stored.status == "retry"
    assert stored.summary_delivered == [group]
    assert stored.summary_private_sent_parts == {private: 2}
    pages = stored.summary_private_pages
    assert stored.markdown == markdown
    assert len(pages) == 2
    assert all(sum(len(text.encode("utf-8")) for text in page) <= 7400 for page in pages)
    assert all(len(text.encode("utf-8")) <= 1800 for page in pages for text in page)
    assert "".join(page[0].split("\n\n", 1)[1] + "".join(page[1:]) for page in pages) == (
        f"📝 AI 视频总结\n\n{markdown.removeprefix('## ')}"
    )
    details = f"📺 {info.title}\n\n{format_video_info_block(info)}"
    assert stored.summary_private_details == details
    private_parts = [part for target, part in calls if target == private]
    assert private_parts[0] == [("image", info.normalized_pic), details]
    assert private_parts[1][0]["nodes"][0]["content"] == [pages[0][0]]
    group_parts = [part for target, part in calls if target == group]
    assert "发布了新视频" in group_parts[0][0]
    assert (group, ["legacy-summary"]) in calls
    text_only, *_ = forward.build_private_summary_parts(pages, details, "", bot_name="", bot_uin="")
    assert text_only == [details]

    services.subscription_manager = SubscriptionManager(str(tmp_path))
    config.paginate_private_video_summary = False
    config.private_summary_bot_uin = "654321"
    calls.clear()
    fail_second = False
    stored = await push.retry_video_delivery(services, ORIGIN, MID, VIDEO.bvid)
    assert stored.status == "completed"
    assert await push.retry_video_delivery(services, ORIGIN, MID, VIDEO.bvid) == stored
    assert stored.summary_delivered == [group, private]
    assert stored.summary_private_sent_parts == {private: len(pages) + 1}
    assert [part[0]["nodes"][0]["content"][0] for target, part in calls if target == private] == [
        page[0] for page in pages[1:]
    ]
    assert all(node["uin"] == "123456" for _, part in calls for node in part[0]["nodes"])
    services.orchestrator.generate.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["none", "details", "generation", "delivery"])
async def test_private_subscription_sends_one_notice_before_summary(services, monkeypatch, failure):
    sub = await seed(services)
    private = "onebot:FriendMessage:synthetic-user"
    await services.subscription_manager.add_push_target(private)
    services.config = SimpleNamespace(
        auto_push_summary=True, paginate_private_video_summary=True,
        enable_forward_message=True, output_image=False, forward_bot_name="Bot", forward_bot_uin="0",
    )
    monkeypatch.setattr(push, "_is_onebot_target", lambda *_: True)
    monkeypatch.setattr(forward, "Plain", lambda text: text)
    monkeypatch.setattr(forward, "Node", lambda **kwargs: kwargs)
    monkeypatch.setattr(forward, "Nodes", lambda **kwargs: kwargs)
    monkeypatch.setattr(forward, "Image", SimpleNamespace(fromURL=lambda url: ("image", url)))
    info = VideoInfo(bvid=VIDEO.bvid, title=VIDEO.title, pic="//example.test/cover.jpg", view=2048)
    error = NetworkError("offline") if failure == "details" else None
    lookup = AsyncMock(return_value=info, side_effect=error)
    monkeypatch.setattr(push, "get_video_info", lookup)
    notice = (
        push._build_basic_chain(sub, VIDEO) if failure == "details"
        else [("image", info.normalized_pic), f"📺 {info.title}\n\n{format_video_info_block(info)}"]
    )
    sent = services.astrbot_context.send_message

    async def generate(_url):
        job = await job_of(services)
        assert job.delivered == [private]
        assert job.summary_private_sent_parts == {private: 1}
        assert sent.await_args_list[0].args == (private, {"chain": notice})
        if failure == "generation" and job.summary_attempts == 1:
            raise DownloadError("offline")
        return SimpleNamespace(markdown="My summary", video_info=info)

    services.orchestrator.generate.side_effect = generate
    if failure == "delivery":
        sent.side_effect = [False, True, True, True]
    await push.push_callback(services, ORIGIN, sub)
    if failure in {"generation", "delivery"}:
        job = await job_of(services)
        assert job.status == "retry"
        if failure == "delivery":
            assert not job.delivered and not job.summary_private_sent_parts
            services.orchestrator.generate.assert_not_awaited()
        await push.retry_video_delivery(services, ORIGIN, MID, VIDEO.bvid)
    job = await job_of(services)
    assert job.status == "completed"
    assert job.summary_private_sent_parts == {private: 2}
    assert job.summary_delivered == [private]
    messages = [call.args[1]["chain"] for call in sent.await_args_list]
    assert len(messages) == {"generation": 3, "delivery": 4}.get(failure, 2)
    assert messages.count(notice) == (2 if failure == "delivery" else 1)
    assert "My summary" in messages[-1][0]["nodes"][0]["content"][0]


def sent_messages(services):
    return [
        (call.args[0], "\n".join(call.args[1]["chain"]))
        for call in services.astrbot_context.send_message.await_args_list
    ]


@pytest.mark.asyncio
async def test_all_basic_notifications_are_confirmed_and_saved_before_summary(services):
    sub = await seed(services)
    targets = ["mock-target-a", "mock-target-b"]
    for target in targets:
        await services.subscription_manager.add_push_target(target)

    async def check_receipts(_url):
        job = await job_of(services)
        assert job.delivered == targets
        assert job.summary_delivered == []
        assert [target for target, _ in sent_messages(services)] == targets
        assert all("发布了新视频" in text and VIDEO.bvid in text for _, text in sent_messages(services))
        return SimpleNamespace(markdown="summary", video_info=INFO)

    services.orchestrator.generate.side_effect = check_receipts
    assert await push.push_callback(services, ORIGIN, sub) == 1
    assert (await job_of(services)).summary_delivered == targets
    assert all("的 AI 视频总结" in text for _, text in sent_messages(services)[2:])


@pytest.mark.asyncio
async def test_basic_only_when_auto_summary_is_disabled(services):
    sub = await seed(services)
    services.config.auto_push_summary = False

    assert await push.push_callback(services, ORIGIN, sub) == 1
    assert (await job_of(services)).delivered == [ORIGIN]
    assert len(sent_messages(services)) == 1
    assert "发布了新视频" in sent_messages(services)[0][1]
    services.orchestrator.generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_failure_notice_does_not_complete_then_retry_succeeds(services, monkeypatch):
    sub = await seed(services)
    services.orchestrator.generate.side_effect = [
        DownloadError("synthetic failure"),
        SimpleNamespace(markdown="summary", video_info=INFO),
    ]
    assert await push.push_callback(services, ORIGIN, sub) == 0
    failed = await job_of(services)
    assert failed.summary_status == "failed"
    assert failed.delivered == [ORIGIN]
    assert failed.summary_delivered == []
    assert failed.summary_notified == [ORIGIN]
    assert "视频总结生成失败" in sent_messages(services)[1][1]
    assert (await services.subscription_manager.get_subscription(ORIGIN, MID)).last_bvid == "BV1mockold"
    assert await push.push_callback(services, ORIGIN, sub) == 0
    assert services.orchestrator.generate.await_count == 1  # automatic backoff
    monkeypatch.setattr(push.time, "time", lambda: failed.summary_next_retry_at + 1)
    assert await push.push_callback(services, ORIGIN, sub) == 1
    assert (await job_of(services)).status == "completed"
    assert (await services.subscription_manager.get_subscription(ORIGIN, MID)).last_bvid == VIDEO.bvid
    assert len(sent_messages(services)) == 3
    assert "的 AI 视频总结" in sent_messages(services)[2][1]


@pytest.mark.asyncio
@pytest.mark.parametrize("send_result", [False, None, RuntimeError("synthetic send failure")])
async def test_no_throw_is_not_positive_receipt(services, send_result):
    sub = await seed(services)
    send = services.astrbot_context.send_message
    if isinstance(send_result, Exception):
        send.side_effect = send_result
    else:
        send.return_value = send_result
    assert await push.push_callback(services, ORIGIN, sub) == 0
    job = await job_of(services)
    assert job.delivered == []
    assert job.notified == []
    assert job.summary_status == "pending"
    assert job.error_kind == (type(send_result).__name__ if send.side_effect else "SendNotConfirmed")
    services.orchestrator.generate.assert_not_awaited()
    assert (await services.subscription_manager.get_subscription(ORIGIN, MID)).last_bvid == "BV1mockold"


@pytest.mark.asyncio
async def test_partial_delivery_survives_reload_without_regeneration(services, tmp_path):
    sub = await seed(services)
    manager = services.subscription_manager
    await manager.add_push_target("mock-target-a")
    await manager.add_push_target("mock-target-b")
    services.astrbot_context.send_message.side_effect = [True, False, True, True]
    assert await push.push_callback(services, ORIGIN, sub) == 0
    partial = await job_of(services)
    assert partial.delivered == ["mock-target-a"]
    assert partial.summary_delivered == ["mock-target-a"]
    assert "新视频通知投递未确认" in sent_messages(services)[2][1]
    manager.close()
    services.subscription_manager = SubscriptionManager(str(tmp_path))
    services.astrbot_context.send_message.reset_mock(side_effect=True)
    services.astrbot_context.send_message.return_value = True
    assert await push.push_callback(services, ORIGIN, sub, force=True) == 1
    assert services.orchestrator.generate.await_count == 1
    calls = sent_messages(services)
    assert [target for target, _ in calls] == ["mock-target-b", "mock-target-b"]
    assert "发布了新视频" in calls[0][1]
    assert "的 AI 视频总结" in calls[1][1]
    assert (await job_of(services)).notified == ["mock-target-b"]


@pytest.mark.asyncio
async def test_partial_summary_send_retries_only_unconfirmed_target_after_reload(services, tmp_path):
    sub = await seed(services)
    manager = services.subscription_manager
    targets = ["mock-target-a", "mock-target-b"]
    for target in targets:
        await manager.add_push_target(target)
    send = services.astrbot_context.send_message
    send.side_effect = [True, True, True, False, True]

    assert await push.push_callback(services, ORIGIN, sub) == 0
    partial = await job_of(services)
    assert partial.delivered == targets
    assert partial.summary_delivered == ["mock-target-a"]
    assert partial.summary_notified == ["mock-target-b"]
    assert partial.summary_error_kind == "SendNotConfirmed"
    assert "视频总结投递未确认" in sent_messages(services)[4][1]

    manager.close()
    services.subscription_manager = SubscriptionManager(str(tmp_path))
    send.reset_mock(side_effect=True)
    assert await push.push_callback(services, ORIGIN, sub, force=True) == 1
    assert (await job_of(services)).summary_delivered == targets
    assert services.orchestrator.generate.await_count == 1
    assert [target for target, _ in sent_messages(services)] == ["mock-target-b"]
    assert "的 AI 视频总结" in sent_messages(services)[0][1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            BCutStageError("query_result", "precondition_failed", http_status=412),
            "BCutStageError stage=query_result category=precondition_failed http_status=412",
        ),
        (
            BCutStageError("create_task", "api_error", api_code=-509),
            "BCutStageError stage=create_task category=api_error api_code=-509",
        ),
        (
            BCutStageError("query_result", "task_failed"),
            "BCutStageError stage=query_result category=task_failed",
        ),
        (DownloadError("private detail"), "DownloadError"),
    ],
)
async def test_summary_failure_logs_only_safe_fields(services, error, expected):
    sub = await seed(services)
    error.args = ("private detail",)
    services.orchestrator.generate.side_effect = error
    await push.push_callback(services, ORIGIN, sub)
    services.logger.warning.assert_any_call(f"subscription summary generation failed: {expected}")
    assert (await job_of(services)).summary_error_kind == type(error).__name__


async def _defer_412(services, monkeypatch):
    sub = await seed(services)
    services.scheduler = SimpleNamespace(is_running=lambda: True)
    services.pipeline = SimpleNamespace(fetch_subtitles=AsyncMock(return_value=None))
    services.config.subtitle_langs = ("zh",)
    clock = [10000.0]
    monkeypatch.setattr(push, "time", SimpleNamespace(time=lambda: clock[0]))
    services.orchestrator.generate.side_effect = BCutStageError(
        "query_result", "precondition_failed", http_status=412
    )
    await push.push_callback(services, ORIGIN, sub)
    assert len(sent_messages(services)) == 1
    assert await push.recover_subtitles(services) == 10300
    services.pipeline.fetch_subtitles.assert_not_awaited()
    return clock


@pytest.mark.asyncio
async def test_late_subtitles_survive_reload_without_duplicate_send(services, monkeypatch, tmp_path):
    clock = await _defer_412(services, monkeypatch)
    services.subscription_manager = SubscriptionManager(str(tmp_path))
    clock[0] += 300
    assert await push.recover_subtitles(services) == 10900
    assert (await job_of(services)).summary_attempts == 1
    transcript = SimpleNamespace(has_content=True, segments=["synthetic"])
    services.pipeline.fetch_subtitles.return_value = transcript
    services.orchestrator.generate.side_effect = None
    clock[0] += 600
    await asyncio.gather(push.recover_subtitles(services), push.recover_subtitles(services))
    services.orchestrator.generate.assert_awaited_with(
        f"https://www.bilibili.com/video/{VIDEO.bvid}", subtitles=transcript
    )
    assert await push.recover_subtitles(services) is None
    job = await push.retry_video_delivery(services, ORIGIN, MID, VIDEO.bvid)
    assert job.status == "completed" and job.summary_attempts == 2
    assert job.summary_delivered == [ORIGIN] and not job.summary_notified
    assert len(sent_messages(services)) == 2
    assert services.orchestrator.generate.await_count == 2
    assert push.get_latest_videos.await_count == 1


@pytest.mark.asyncio
async def test_412_without_subtitles_retries_after_cooldown_and_reports(services, monkeypatch):
    clock = await _defer_412(services, monkeypatch)
    clock[0] += 300
    assert await push.recover_subtitles(services) == 10900
    clock[0] += 600
    assert await push.recover_subtitles(services) == 11800
    assert services.orchestrator.generate.await_count == 1
    assert services.pipeline.fetch_subtitles.await_count == 2
    clock[0] += 900
    assert await push.recover_subtitles(services) is None
    job = await job_of(services)
    assert job.summary_attempts == 2 and not job.subtitle_check_at
    assert job.status == "retry" and job.summary_notified == [ORIGIN]
    assert "生成失败" in sent_messages(services)[-1][1]
    assert await push.recover_subtitles(services) is None


@pytest.mark.asyncio
async def test_412_manual_retry_clears_wait(services, monkeypatch):
    clock = await _defer_412(services, monkeypatch)
    services.orchestrator.generate.side_effect = None
    job = await push.retry_video_delivery(services, ORIGIN, MID, VIDEO.bvid)
    assert job.status == "completed" and not job.subtitle_check_at
    clock[0] += 901
    assert await push.recover_subtitles(services) is None
    services.pipeline.fetch_subtitles.assert_not_awaited()
    assert len(sent_messages(services)) == 2


@pytest.mark.asyncio
async def test_412_unsubscribe_before_probe(services, monkeypatch):
    clock = await _defer_412(services, monkeypatch)
    await services.subscription_manager.remove_subscription(ORIGIN, MID)
    clock[0] += 301
    assert await push.recover_subtitles(services) is None
    services.pipeline.fetch_subtitles.assert_not_awaited()
    assert len(sent_messages(services)) == 1


@pytest.mark.asyncio
async def test_existing_job_retries_when_discovery_fails(services, monkeypatch):
    sub = await seed(services)
    services.orchestrator.generate.side_effect = DownloadError("synthetic")
    await push.push_callback(services, ORIGIN, sub)
    services.orchestrator.generate.side_effect = None
    monkeypatch.setattr(push, "get_latest_videos", AsyncMock(side_effect=NetworkError()))
    assert await push.push_callback(services, ORIGIN, sub, force=True) == 1


@pytest.mark.asyncio
async def test_budget_survives_reload_and_notice_is_sent_once(services, tmp_path):
    sub = await seed(services)
    services.orchestrator.generate.side_effect = DownloadError("synthetic")
    await push.push_callback(services, ORIGIN, sub)
    for _ in range(MAX_ATTEMPTS - 1):
        job = await job_of(services)
        job.summary_next_retry_at = 0
        await services.subscription_manager.save_delivery_job(ORIGIN, MID, job)
        await push.push_callback(services, ORIGIN, sub)
    assert (await job_of(services)).status == "exhausted"
    assert services.astrbot_context.send_message.await_count == 2
    services.subscription_manager.close()
    services.subscription_manager = SubscriptionManager(str(tmp_path))
    await push.push_callback(services, ORIGIN, sub)
    assert services.orchestrator.generate.await_count == MAX_ATTEMPTS
    services.orchestrator.generate.side_effect = None
    assert await push.push_callback(services, ORIGIN, sub, force=True) == 1
    assert (await job_of(services)).summary_attempts == 1


@pytest.mark.asyncio
async def test_concurrent_manual_and_scheduled_share_state(services):
    sub = await seed(services)
    results = await asyncio.gather(
        push.push_callback(services, ORIGIN, sub),
        push.push_callback(services, ORIGIN, sub, force=True),
    )
    assert sum(results) == 1
    assert services.orchestrator.generate.await_count == 1
    assert services.astrbot_context.send_message.await_count == 2


@pytest.mark.asyncio
async def test_legacy_store_migrates_without_losing_fields(services, tmp_path):
    legacy = {
        "subscriptions": {
            ORIGIN: {"up_list": [{"mid": MID, "name": "Synthetic", "last_bvid": "BV1mockold", "extra": 7}]}
        },
        "push_targets": [{"origin": "mock-target", "label": "Synthetic"}],
        "unrelated": {"keep": True},
    }
    services.subscription_manager.close()
    target = tmp_path / "subscriptions.json"
    target.write_text(json.dumps(legacy), encoding="utf-8")
    services.subscription_manager = SubscriptionManager(str(tmp_path))
    sub = await services.subscription_manager.get_subscription(ORIGIN, MID)
    assert sub.last_seen_bvid == "BV1mockold"
    await push.push_callback(services, ORIGIN, sub)
    persisted = json.loads(target.read_text(encoding="utf-8"))
    assert persisted["unrelated"] == legacy["unrelated"]
    assert persisted["push_targets"] == legacy["push_targets"]
    assert persisted["subscriptions"][ORIGIN]["up_list"][0]["extra"] == 7
    assert persisted["delivery_jobs"][ORIGIN][MID][VIDEO.bvid]["status"] == "completed"


def load_legacy_job(services, tmp_path, job):
    target = tmp_path / "subscriptions.json"
    services.subscription_manager.close()
    persisted = json.loads(target.read_text(encoding="utf-8"))
    persisted["subscriptions"][ORIGIN]["up_list"][0]["last_seen_bvid"] = VIDEO.bvid
    job.update(bvid=VIDEO.bvid, video={"bvid": VIDEO.bvid, "title": VIDEO.title}, targets=[ORIGIN])
    persisted["delivery_jobs"] = {ORIGIN: {MID: {VIDEO.bvid: job}}}
    target.write_text(json.dumps(persisted), encoding="utf-8")
    services.subscription_manager = SubscriptionManager(str(tmp_path))


@pytest.mark.asyncio
async def test_completed_legacy_combined_message_covers_both_receipts(services, tmp_path):
    sub = await seed(services)
    load_legacy_job(
        services, tmp_path, {"status": "completed", "delivered": [ORIGIN], "summary_status": "ready"}
    )

    assert await push.push_callback(services, ORIGIN, sub, force=True) == 0
    job = await job_of(services)
    assert job.delivered == job.summary_delivered == [ORIGIN]
    services.astrbot_context.send_message.assert_not_awaited()
    services.orchestrator.generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_legacy_exhausted_summary_allows_fresh_basic_delivery(services, tmp_path):
    sub = await seed(services)
    load_legacy_job(services, tmp_path, {
        "status": "exhausted",
        "attempts": MAX_ATTEMPTS,
        "next_retry_at": 12345,
        "summary_status": "failed",
        "error_kind": "DownloadError",
        "notified": [ORIGIN],
    })

    assert await push.push_callback(services, ORIGIN, sub) == 0
    job = await job_of(services)
    assert job.delivered == [ORIGIN]
    assert job.summary_delivered == []
    assert job.summary_attempts == MAX_ATTEMPTS
    assert job.summary_next_retry_at == 12345
    assert job.status == "exhausted"
    assert job.attempts == 1
    assert len(sent_messages(services)) == 1
    assert "发布了新视频" in sent_messages(services)[0][1]
    services.orchestrator.generate.assert_not_awaited()

    assert await push.push_callback(services, ORIGIN, sub, force=True) == 1
    assert len(sent_messages(services)) == 2
    assert "的 AI 视频总结" in sent_messages(services)[1][1]


@pytest.mark.asyncio
async def test_manual_video_retry_leaves_other_jobs_and_discovery_cursors_alone(
    services, tmp_path, monkeypatch,
):
    await seed(services)
    manager = services.subscription_manager
    older = LatestVideo(bvid="BV1OlderTest", title="Synthetic older video")
    for latest in (older, VIDEO):
        await manager.discover_video(ORIGIN, MID, latest, [ORIGIN], auto_summary=True)
        job = await manager.get_delivery_job(ORIGIN, MID, latest.bvid)
        job.record_basic_delivery(ORIGIN)
        job.summary_status = "failed"
        job.summary_attempts = MAX_ATTEMPTS
        job.summary_error_kind = "DownloadError"
        assert await manager.save_delivery_job(ORIGIN, MID, job)
    old_job = await manager.get_delivery_job(ORIGIN, MID, older.bvid)

    post = LatestDynamic(
        dynamic_id="queued", text="Synthetic dynamic", url="https://example.test/post",
        pubdate=int(time.time()) + 1, kind="DYNAMIC_TYPE_WORD",
    )
    await manager.discover_dynamics(ORIGIN, MID, [post], [ORIGIN])
    dynamic_jobs = await manager.get_dynamic_jobs(ORIGIN, MID)
    cursor = await manager.get_subscription(ORIGIN, MID)
    def stored_subscription():
        data = json.loads((tmp_path / "subscriptions.json").read_text(encoding="utf-8"))
        return data["subscriptions"][ORIGIN]["up_list"][0]

    before = stored_subscription()
    assert len(dynamic_jobs) == 1
    find_dynamics = AsyncMock()
    monkeypatch.setattr(dynamic_push, "get_latest_dynamics", find_dynamics)

    async def command(text):
        event = SimpleNamespace(
            unified_msg_origin=ORIGIN, message_str=text, plain_result=lambda value: value,
        )
        return [reply async for reply in commands.handle_check_updates.__wrapped__(services, event)][-1]

    send = services.astrbot_context.send_message
    assert "自动重试耗尽 2 个" in await command("/检查更新")
    assert "动态待投递 1 个" in await command("/检查更新")
    assert "未找到" in await command("/重试视频 BV1NotQueued")
    assert "完整 BV 号" in await command(f"/检查更新 {VIDEO.bvid} extra")
    assert await manager.get_subscription(ORIGIN, MID) == cursor
    send.assert_not_awaited()

    assert "已完成" in await command(f"/重试视频 {VIDEO.bvid}")
    assert "已完成" in await command(f"/检查更新 {VIDEO.bvid}")
    send.assert_awaited_once()
    assert "AI 视频总结" in send.await_args.args[1]["chain"][0]
    services.orchestrator.generate.assert_awaited_once_with(f"https://www.bilibili.com/video/{VIDEO.bvid}")
    push.get_latest_videos.assert_not_awaited()
    find_dynamics.assert_not_awaited()
    assert await manager.get_delivery_job(ORIGIN, MID, older.bvid) == old_job
    assert await manager.get_dynamic_jobs(ORIGIN, MID) == dynamic_jobs
    latest = await manager.get_subscription(ORIGIN, MID)
    assert latest.last_seen_bvid == cursor.last_seen_bvid
    assert stored_subscription()["last_dynamic_at"] == before["last_dynamic_at"]
    assert stored_subscription()["last_dynamic_ids"] == before["last_dynamic_ids"]
    assert latest.last_bvid == VIDEO.bvid


@pytest.mark.asyncio
async def test_first_sighting_still_only_sets_baseline(services):
    await services.subscription_manager.add_subscription(ORIGIN, MID, "Synthetic")
    sub = await services.subscription_manager.get_subscription(ORIGIN, MID)
    assert await push.push_callback(services, ORIGIN, sub) == 0
    assert await services.subscription_manager.get_delivery_jobs(ORIGIN, MID) == []
    services.orchestrator.generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancellation_keeps_budget_and_recovers_after_reload(services, tmp_path):
    sub = await seed(services)
    started = asyncio.Event()

    async def wait_forever(url):
        started.set()
        await asyncio.Future()

    services.orchestrator.generate.side_effect = wait_forever
    task = asyncio.create_task(push.push_callback(services, ORIGIN, sub))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    cancelled = await job_of(services)
    assert cancelled.delivered == [ORIGIN]
    assert cancelled.summary_attempts == 1
    services.subscription_manager.close()
    services.subscription_manager = SubscriptionManager(str(tmp_path))
    services.orchestrator.generate.side_effect = None
    assert await push.push_callback(services, ORIGIN, sub, force=True) == 1


@pytest.mark.asyncio
async def test_newer_discovery_does_not_discard_failed_job(services, monkeypatch):
    sub = await seed(services)
    services.orchestrator.generate.side_effect = DownloadError("synthetic")
    await push.push_callback(services, ORIGIN, sub)
    old_job = await job_of(services)
    monkeypatch.setattr(push.time, "time", lambda: old_job.summary_next_retry_at + 1)
    newer = LatestVideo(bvid="BV1mocknewer", title="New synthetic")
    monkeypatch.setattr(push, "get_latest_videos", AsyncMock(return_value=[newer]))

    async def check_newer_notice(url):
        new_notice = sent_messages(services)[2][1]
        assert newer.bvid in new_notice and "发布了新视频" in new_notice
        info = VideoInfo(bvid=newer.bvid, title=newer.title) if url.endswith(newer.bvid) else INFO
        return SimpleNamespace(markdown="summary", video_info=info)

    services.orchestrator.generate.side_effect = check_newer_notice
    assert await push.push_callback(services, ORIGIN, sub) == 2
    generated = services.orchestrator.generate.await_args_list
    assert generated[1].args[0].endswith(newer.bvid)
    assert generated[2].args[0].endswith(VIDEO.bvid)
    jobs = await services.subscription_manager.get_delivery_jobs(ORIGIN, MID)
    assert [job.bvid for job in jobs] == [VIDEO.bvid, newer.bvid]
    assert all(job.status == "completed" for job in jobs)
    assert all(job.delivered == job.summary_delivered == [ORIGIN] for job in jobs)
    # The older retry cannot move the completion cursor backwards.
    assert (await services.subscription_manager.get_subscription(ORIGIN, MID)).last_bvid == newer.bvid


@pytest.mark.asyncio
async def test_last_attempt_cancellation_is_exhausted_after_reload(services, tmp_path):
    sub = await seed(services)
    services.orchestrator.generate.side_effect = DownloadError("synthetic")
    await push.push_callback(services, ORIGIN, sub)
    job = await job_of(services)
    job.summary_attempts = MAX_ATTEMPTS - 1
    await services.subscription_manager.save_delivery_job(ORIGIN, MID, job)
    started = asyncio.Event()

    async def block(url):
        started.set()
        await asyncio.Future()

    services.orchestrator.generate.side_effect = block
    task = asyncio.create_task(push.push_callback(services, ORIGIN, sub, force=True))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    services.subscription_manager.close()
    services.subscription_manager = SubscriptionManager(str(tmp_path))
    assert (await job_of(services)).status == "exhausted"
    services.orchestrator.generate.reset_mock(side_effect=True)
    await push.push_callback(services, ORIGIN, sub)
    services.orchestrator.generate.assert_not_awaited()
    assert await push.push_callback(services, ORIGIN, sub, force=True) == 1


@pytest.mark.asyncio
async def test_removed_target_is_withdrawn_from_partial_delivery(services):
    sub = await seed(services)
    manager = services.subscription_manager
    await manager.add_push_target("mock-target-a")
    await manager.add_push_target("mock-target-b")
    services.astrbot_context.send_message.side_effect = [True, False, True, True]
    await push.push_callback(services, ORIGIN, sub)
    await manager.remove_push_target("mock-target-b")
    services.astrbot_context.send_message.reset_mock(side_effect=True)
    services.astrbot_context.send_message.return_value = True
    assert await push.push_callback(services, ORIGIN, sub, force=True) == 1
    services.astrbot_context.send_message.assert_not_awaited()
    assert (await job_of(services)).withdrawn == ["mock-target-b"]


@pytest.mark.asyncio
async def test_removing_all_targets_cancels_without_redirecting_to_origin(services):
    sub = await seed(services)
    manager = services.subscription_manager
    await manager.add_push_target("mock-target")
    services.orchestrator.generate.side_effect = DownloadError("synthetic")
    await push.push_callback(services, ORIGIN, sub)
    await manager.remove_push_target("mock-target")
    services.astrbot_context.send_message.reset_mock()
    assert await push.push_callback(services, ORIGIN, sub, force=True) == 0
    services.astrbot_context.send_message.assert_not_awaited()
    job = await job_of(services)
    assert job.status == "cancelled"
    assert job.withdrawn == ["mock-target"]
    assert (await manager.get_subscription(ORIGIN, MID)).last_bvid == "BV1mockold"


@pytest.mark.asyncio
async def test_unsubscribe_during_generation_prevents_delivery(services):
    sub = await seed(services)

    async def generate_then_unsubscribe(url):
        await services.subscription_manager.remove_subscription(ORIGIN, MID)
        return SimpleNamespace(markdown="summary", video_info=INFO)

    services.orchestrator.generate.side_effect = generate_then_unsubscribe
    assert await push.push_callback(services, ORIGIN, sub) == 0
    assert len(sent_messages(services)) == 1
    assert "发布了新视频" in sent_messages(services)[0][1]
    assert await services.subscription_manager.get_delivery_jobs(ORIGIN, MID) == []


@pytest.mark.asyncio
async def test_target_removed_during_generation_receives_no_summary_or_notice(services):
    sub = await seed(services)
    manager = services.subscription_manager
    await manager.add_push_target("mock-target")

    async def generate_then_remove(url):
        await manager.remove_push_target("mock-target")
        return SimpleNamespace(markdown="summary", video_info=INFO)

    services.orchestrator.generate.side_effect = generate_then_remove
    assert await push.push_callback(services, ORIGIN, sub) == 0
    assert len(sent_messages(services)) == 1
    assert "发布了新视频" in sent_messages(services)[0][1]
    assert (await job_of(services)).status == "cancelled"


@pytest.mark.asyncio
async def test_explicit_origin_target_removal_is_not_revived_by_fallback(services):
    sub = await seed(services)
    manager = services.subscription_manager
    await manager.add_push_target(ORIGIN)
    services.orchestrator.generate.side_effect = DownloadError("synthetic")
    await push.push_callback(services, ORIGIN, sub)
    await manager.remove_push_target(ORIGIN)
    await manager.add_push_target(ORIGIN)  # A new registration cannot revive old jobs.
    services.astrbot_context.send_message.reset_mock()
    assert await push.push_callback(services, ORIGIN, sub, force=True) == 0
    services.astrbot_context.send_message.assert_not_awaited()
    assert (await job_of(services)).status == "cancelled"


@pytest.mark.asyncio
async def test_old_snapshot_cannot_overwrite_target_revocation(services):
    sub = await seed(services)
    manager = services.subscription_manager
    await manager.add_push_target(ORIGIN)

    async def generate_then_revoke(url):
        await manager.remove_push_target(ORIGIN)
        return SimpleNamespace(markdown="summary", video_info=INFO)

    services.orchestrator.generate.side_effect = generate_then_revoke
    assert await push.push_callback(services, ORIGIN, sub) == 0
    assert len(sent_messages(services)) == 1
    assert "发布了新视频" in sent_messages(services)[0][1]
    assert (await job_of(services)).withdrawn == [ORIGIN]
    assert (await job_of(services)).status == "cancelled"


@pytest.mark.asyncio
async def test_resubscribe_during_generation_does_not_revive_deleted_job(services):
    sub = await seed(services)
    manager = services.subscription_manager

    async def generate_then_resubscribe(url):
        await manager.remove_subscription(ORIGIN, MID)
        await manager.add_subscription(ORIGIN, MID, "Synthetic")
        return SimpleNamespace(markdown="summary", video_info=INFO)

    services.orchestrator.generate.side_effect = generate_then_resubscribe
    assert await push.push_callback(services, ORIGIN, sub) == 0
    assert len(sent_messages(services)) == 1
    assert "发布了新视频" in sent_messages(services)[0][1]
    assert await manager.get_delivery_jobs(ORIGIN, MID) == []
