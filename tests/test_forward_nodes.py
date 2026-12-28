"""Forward-message node builders, exercised with stubbed AstrBot components."""

from __future__ import annotations

import pytest

from bilivideo.core.types import VideoInfo
from bilivideo.messaging import forward


class _Plain:
    def __init__(self, text: str) -> None:
        self.text = text


class _Image:
    def __init__(self, source: str | bytes) -> None:
        self.source = source

    @classmethod
    def fromURL(cls, url: str) -> _Image:  # noqa: N802 - mirrors AstrBot's API
        return cls(url)

    @classmethod
    def fromBytes(cls, image: bytes) -> _Image:  # noqa: N802 - mirrors AstrBot's API
        return cls(image)


class _Node:
    def __init__(self, content: list, name: str, uin: str) -> None:
        self.content = content
        self.name = name
        self.uin = uin


class _Nodes:
    def __init__(self, nodes: list) -> None:
        self.nodes = nodes


@pytest.fixture
def stub_components(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(forward, "Plain", _Plain)
    monkeypatch.setattr(forward, "Image", _Image)
    monkeypatch.setattr(forward, "Node", _Node)
    monkeypatch.setattr(forward, "Nodes", _Nodes)


def _info(bvid: str = "BV1test", title: str = "标题") -> VideoInfo:
    return VideoInfo(bvid=bvid, title=title, pic="https://img/x.jpg", owner_name="UP")


def test_private_summary_near_limit_uses_one_unlabelled_card() -> None:
    paragraph = "自然段🙂，保留资料和顺序。\r\n\r\n"
    markdown = paragraph * (7371 // len(paragraph.encode("utf-8")))
    markdown += "x" * (7371 - len(markdown.encode("utf-8")))
    nodes, = forward.plan_private_summary_pages(markdown)
    assert "".join(nodes) == f"📝 AI 视频总结\n\n{markdown}"
    assert all(node.endswith("\r\n\r\n") for node in nodes[:-1])
    assert all(len(node.encode("utf-8")) <= 1800 for node in nodes)


def test_private_summary_groups_sample_sized_paragraphs_into_five_nodes() -> None:
    sizes = [89, 442, 455, 408, 530, 527, 495, 485, 560, 676, 683, 517, 1480]
    paragraphs = [str(index % 10) * (size - 4) + "\r\n\r\n" for index, size in enumerate(sizes)]
    nodes, = forward.plan_private_summary_pages("".join(paragraphs))
    assert nodes == [
        "📝 AI 视频总结\n\n" + "".join(paragraphs[:4]),
        "".join(paragraphs[4:7]),
        "".join(paragraphs[7:10]),
        "".join(paragraphs[10:12]),
        paragraphs[12],
    ]


def test_private_summary_renders_formatting_without_losing_links_or_code() -> None:
    markdown = (
        "## 标题 #保留\r\n\r\n"
        "一段 **粗体**、*斜体*、`#cache` 和 [来源](https://example.test/notes)。\r\n\r\n"
        "- 第一项 \r\n"
        "- ![封面](https://example.test/cover.png)\r\n\r\n"
        "3. 第三项\r\n"
        "4. <https://example.test/>\r\n\r\n"
        "```shell\r\n# literal comment\r\n**literal**\r\n```\r\n"
    )
    assert forward.private_summary_plain_text(markdown) == (
        "标题 #保留\n\n"
        "一段 粗体、斜体、#cache 和 来源 (https://example.test/notes)。\n\n"
        "· 第一项\n"
        "· 封面 (https://example.test/cover.png)\n\n"
        "3. 第三项\n"
        "4. https://example.test/\n\n"
        "# literal comment\n**literal**"
    )


def test_private_summary_plain_display_stays_within_single_card_budget() -> None:
    sizes = [89, 442, 455, 408, 530, 527, 495, 485, 560, 676, 683, 517, 1504]
    sections = []
    for index, size in enumerate(sizes):
        source = f"## Section {index}\n" + "- short item\n" * (2 if index < 7 else 1)
        sections.append(source + "- " + "x" * (size - len(source) - 4) + "\n\n")
    markdown = "".join(sections)
    assert len(markdown.encode("utf-8")) == 7371
    plain = forward.private_summary_plain_text(markdown)
    nodes, = forward.plan_private_summary_pages(plain)
    text = "".join(nodes)
    assert len(nodes) == 5
    assert len(text.encode("utf-8")) <= 7400
    assert text.count("· ") == 33
    assert "## " not in text


def test_private_summary_breaks_oversized_paragraph_at_natural_boundaries() -> None:
    line = "前一行🙂" * 160 + "。\n"
    sentence = "下一句🙂" * 100 + "！”"
    indivisible = "完整句子🙂" * 145 + "。"
    markdown = line + sentence + sentence + indivisible
    nodes, = forward.plan_private_summary_pages(markdown)
    assert "".join(nodes) == f"📝 AI 视频总结\n\n{markdown}"
    assert nodes[1:] == [line, sentence, sentence, indivisible]
    assert len(indivisible.encode("utf-8")) > 1800


def test_private_summary_above_limit_uses_two_cards_without_losing_bytes() -> None:
    paragraph = "自然段🙂，保留资料和顺序。\n\n"
    markdown = paragraph * (8239 // len(paragraph.encode("utf-8")))
    markdown += "x" * (8239 - len(markdown.encode("utf-8")))
    pages = forward.plan_private_summary_pages(markdown)
    assert len(pages) == 2
    body = []
    for index, page in enumerate(pages, 1):
        label = f"第 {index} 部分\n\n"
        joined = "".join(page)
        assert joined.startswith(label)
        assert len(joined.encode("utf-8")) <= 7400
        assert all(len(node.encode("utf-8")) <= 1800 for node in page)
        body.append(joined.removeprefix(label))
    assert body[0].endswith("\n\n")
    assert "".join(body) == f"📝 AI 视频总结\n\n{markdown}"


def test_private_summary_keeps_indivisible_sentence_on_dedicated_card() -> None:
    sentence = "独立长句🙂" * 500 + "。\n"
    markdown = sentence + ("后续段落。\n\n" * 100)
    pages = forward.plan_private_summary_pages(markdown)
    assert pages[1] == ["第 2 部分\n\n", sentence]
    text = "".join(page[0].split("\n\n", 1)[1] + "".join(page[1:]) for page in pages)
    assert text == f"📝 AI 视频总结\n\n{markdown}"


def test_raises_without_astrbot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(forward, "Node", None)
    with pytest.raises(RuntimeError):
        forward.build_dynamic_forward_nodes("text", [b"image"], bot_name="b", bot_uin="42")
    with pytest.raises(RuntimeError):
        forward.build_video_forward_nodes(_info(), "text", bot_name="b", bot_uin="0")
    with pytest.raises(RuntimeError):
        forward.build_multi_video_forward_nodes(
            [_info()], "text", bot_name="b", bot_uin="0", header="h"
        )


def test_dynamic_forward_puts_card_and_link_before_images(stub_components: None) -> None:
    images = (b"first image", b"second image")
    text = "Name\n2026-11-27 10:00:00\n\nBody\nhttps://example.com/post"

    result = forward.build_dynamic_forward_nodes(
        [_Image.fromBytes(b"card"), _Plain(text)], images, bot_name="bot", bot_uin="42"
    )

    assert isinstance(result, _Nodes)
    assert len(result.nodes) == 3
    assert all(node.name == "bot" and node.uin == "42" for node in result.nodes)
    header, first, second = (node.content for node in result.nodes)
    assert len(first) == len(second) == 1
    assert header[0].source == b"card"
    assert isinstance(first[0], _Image) and first[0].source == images[0]
    assert isinstance(second[0], _Image) and second[0].source == images[1]
    assert isinstance(header[1], _Plain) and header[1].text == text


def test_single_video_with_header(stub_components: None) -> None:
    result = forward.build_video_forward_nodes(
        _info(), "总结内容", bot_name="bot", bot_uin="0", header="🔔 新视频!"
    )
    texts = [c.text for node in result.nodes for c in node.content if isinstance(c, _Plain)]
    assert texts[0] == "🔔 新视频!"
    assert any("📺 标题" in t for t in texts)
    assert any(t.startswith("📝 AI 视频总结") for t in texts)


def test_single_video_without_header_starts_with_cover(stub_components: None) -> None:
    result = forward.build_video_forward_nodes(_info(), "总结", bot_name="b", bot_uin="0")
    assert isinstance(result.nodes[0].content[0], _Image)


def test_multi_video_layout_and_labels(stub_components: None) -> None:
    infos = [_info("BV1", "甲"), _info("BV2", "乙")]
    rendered = [_Image("https://img/p1.png"), _Image("https://img/p2.png")]
    result = forward.build_multi_video_forward_nodes(
        infos, rendered, bot_name="b", bot_uin="0", header="📝 搜索结果总结(共 2 个视频)"
    )
    # header + 2 videos + 2 summary pages
    assert len(result.nodes) == 5
    assert result.nodes[0].content[0].text == "📝 搜索结果总结(共 2 个视频)"
    assert "📺 视频 1: 甲" in result.nodes[1].content[-1].text
    assert "📺 视频 2: 乙" in result.nodes[2].content[-1].text
    labels = [node.content[0].text for node in result.nodes[3:]]
    assert labels == ["📝 AI 综合总结", "📝 AI 综合总结(第 2 页)"]


def test_multi_video_string_summary_is_chunked_with_label(stub_components: None) -> None:
    result = forward.build_multi_video_forward_nodes(
        [_info()], "综合总结文本", bot_name="b", bot_uin="0", header="头"
    )
    summary = result.nodes[-1].content[0].text
    assert summary.startswith("📝 AI 综合总结\n\n综合总结文本")
