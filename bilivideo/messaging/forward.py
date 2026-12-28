"""Builders for AstrBot forward-message nodes."""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from typing import TYPE_CHECKING, Any

from ..core.types import VideoInfo
from .builders import format_video_info_block
from .chunker import split_text_for_messages

if TYPE_CHECKING:
    from markdown_it.token import Token

# Lazy AstrBot imports so the module is import-safe in tests.
try:
    from astrbot.api.message_components import Image, Node, Nodes, Plain  # type: ignore[import]
except Exception:  # pragma: no cover - test env stubs
    Plain = Image = Node = Nodes = None  # type: ignore[assignment]


def _header_node(text: str, *, bot_name: str, bot_uin: str) -> Any:
    return Node(content=[Plain(text)], name=bot_name, uin=bot_uin)


PRIVATE_SUMMARY_CARD_BYTES = 7400
PRIVATE_SUMMARY_NODE_BYTES = 1800
_PARAGRAPH_END = re.compile(r"\r?\n(?:[ \t]*\r?\n)+")
_SENTENCE_END = re.compile(
    r"""(?:[。！？]+[」』）】”’"']*|[.!?]+[)"'”’\]]*(?=\s|$))[ \t\r\n]*"""
)


def _inline_plain_text(tokens: Sequence[Token]) -> str:
    parts: list[str] = []
    link_start = 0
    link_url = ""
    for token in tokens:
        if token.type in {"text", "code_inline"}:
            parts.append(token.content)
        elif token.type in {"softbreak", "hardbreak"}:
            parts.append("\n")
        elif token.type == "link_open":
            link_start = len(parts)
            link_url = str(token.attrGet("href") or "")
        elif token.type == "link_close" and link_url:
            if "".join(parts[link_start:]) != link_url:
                parts.append(f" ({link_url})")
            link_url = ""
        elif token.type == "image":
            alt = _inline_plain_text(token.children or [])
            url = token.attrGet("src")
            parts.append(f"{alt} ({url})" if alt and url else alt or str(url or ""))
    return "".join(parts)


def private_summary_plain_text(markdown: str) -> str:
    """Render the scheduled QQ copy while leaving the saved Markdown alone."""
    from markdown_it import MarkdownIt

    blocks: list[str] = []
    list_numbers: list[int | None] = []
    item_prefix = ""
    quote_depth = 0
    previous_end = 0
    for token in MarkdownIt("commonmark", {"html": False}).parse(markdown):
        if token.type == "bullet_list_open":
            list_numbers.append(None)
        elif token.type == "ordered_list_open":
            list_numbers.append(int(token.attrGet("start") or 1))
        elif token.type in {"bullet_list_close", "ordered_list_close"}:
            list_numbers.pop()
        elif token.type == "list_item_open":
            number = list_numbers[-1]
            item_prefix = "· " if number is None else f"{number}. "
            if number is not None:
                list_numbers[-1] = number + 1
        elif token.type == "blockquote_open":
            quote_depth += 1
        elif token.type == "blockquote_close":
            quote_depth -= 1
        elif token.type in {"inline", "fence", "code_block", "hr"}:
            if token.type == "inline":
                content = _inline_plain_text(token.children or [])
            elif token.type == "hr":
                content = "───"
            else:
                content = token.content.removesuffix("\n")
            if token.map is not None:
                start, end = token.map
                if blocks:
                    blocks.append("\n\n" if start > previous_end else "\n")
                previous_end = end
            indent = "  " * (quote_depth + max(0, len(list_numbers) - 1))
            blocks.append(indent + item_prefix + content)
            item_prefix = ""
    return "".join(blocks)


def _split_at_boundaries(text: str, boundary: re.Pattern[str]) -> Iterator[str]:
    start = 0
    for match in boundary.finditer(text):
        yield text[start:match.end()]
        start = match.end()
    if start < len(text):
        yield text[start:]


def _private_summary_units(text: str, node_bytes: int) -> Iterator[str]:
    for paragraph in _split_at_boundaries(text, _PARAGRAPH_END):
        if len(paragraph.encode("utf-8")) <= node_bytes:
            yield paragraph
            continue
        for line in paragraph.splitlines(keepends=True):
            if len(line.encode("utf-8")) <= node_bytes:
                yield line
            else:
                yield from _split_at_boundaries(line, _SENTENCE_END)


def plan_private_summary_pages(markdown: str) -> list[list[str]]:
    """Prefer one card and keep each indivisible source passage intact."""
    text = f"📝 AI 视频总结\n\n{markdown}"
    single_card = len(text.encode("utf-8")) <= PRIVATE_SUMMARY_CARD_BYTES
    node_bytes = PRIVATE_SUMMARY_NODE_BYTES
    nodes: list[str] = []
    node = ""
    for unit in _private_summary_units(text, node_bytes):
        if node and len((node + unit).encode("utf-8")) > node_bytes:
            nodes.append(node)
            node = ""
        node += unit
    if node:
        nodes.append(node)

    if single_card:
        return [nodes]

    pages: list[list[str]] = []
    index = 0
    while index < len(nodes):
        label = f"第 {len(pages) + 1} 部分\n\n"
        remaining = PRIVATE_SUMMARY_CARD_BYTES - len(label.encode("utf-8"))
        page: list[str] = []
        while index < len(nodes):
            node = nodes[index]
            size = len(node.encode("utf-8"))
            if page and (size > remaining or size > node_bytes):
                break
            page.append(node)
            index += 1
            remaining -= size
            if size > node_bytes:
                # Keep an indivisible long sentence on its own card.
                break
        if len((label + page[0]).encode("utf-8")) <= node_bytes:
            page[0] = label + page[0]
        else:
            page.insert(0, label)
        pages.append(page)
    return pages


def build_private_video_details(details: str, cover: str) -> list[Any]:
    chain = [Image.fromURL(cover)] if cover else []
    chain.append(Plain(details))
    return chain


def build_private_summary_parts(
    pages: list[list[str]], details: str, cover: str, *, bot_name: str, bot_uin: str,
) -> list[list[Any]]:
    parts = [build_private_video_details(details, cover)]
    parts.extend(
        [Nodes(nodes=[_header_node(text, bot_name=bot_name, bot_uin=bot_uin) for text in page])]
        for page in pages
    )
    return parts


def _summary_nodes(
    rendered: Sequence[Any] | str,
    *,
    bot_name: str,
    bot_uin: str,
    summary_label: str,
) -> list[Any]:
    """Split summary content into labelled nodes.

    `rendered` may be a sequence of `Image` components (image mode) or a raw
    Markdown string (text mode); both are split sensibly so platforms with
    a 2000-char per-message ceiling don't truncate.
    """

    nodes: list[Any] = []
    if isinstance(rendered, str):
        for idx, chunk in enumerate(split_text_for_messages(rendered)):
            label = summary_label if idx == 0 else f"{summary_label}(第 {idx + 1} 部分)"
            nodes.append(Node(content=[Plain(f"{label}\n\n{chunk}")], name=bot_name, uin=bot_uin))
        return nodes

    image_idx = 0
    for comp in rendered:
        if Plain is not None and isinstance(comp, Plain):
            label = "⚠️ 渲染失败说明 / 文本兜底"
        else:
            image_idx += 1
            label = summary_label if image_idx == 1 else f"{summary_label}(第 {image_idx} 页)"
        nodes.append(Node(content=[Plain(label), comp], name=bot_name, uin=bot_uin))
    return nodes


def build_dynamic_forward_nodes(
    header: list[Any],
    images: Sequence[bytes],
    *,
    bot_name: str,
    bot_uin: str,
) -> Any:
    """Put the card and link in the first node, then one node per original image."""
    if Node is None:
        raise RuntimeError("AstrBot message components are unavailable")

    nodes = [Node(content=header, name=bot_name, uin=bot_uin)]
    nodes.extend(Node(content=[Image.fromBytes(image)], name=bot_name, uin=bot_uin) for image in images)
    return Nodes(nodes=nodes)


def build_video_forward_nodes(
    info: VideoInfo,
    rendered: Sequence[Any] | str,
    *,
    bot_name: str,
    bot_uin: str,
    summary_label: str = "📝 AI 视频总结",
    header: str | None = None,
) -> Any:
    """Pack `[header?, cover+title, info, summary]` into a `Nodes` payload."""

    if Node is None:  # tests / imports without AstrBot installed
        raise RuntimeError("AstrBot message components are unavailable")

    nodes: list[Any] = []
    if header:
        nodes.append(_header_node(header, bot_name=bot_name, bot_uin=bot_uin))

    cover_content: list[Any] = []
    if info.normalized_pic:
        cover_content.append(Image.fromURL(info.normalized_pic))
    cover_content.append(Plain(f"📺 {info.title}"))
    nodes.append(Node(content=cover_content, name=bot_name, uin=bot_uin))

    nodes.append(
        Node(
            content=[Plain(format_video_info_block(info))],
            name=bot_name,
            uin=bot_uin,
        )
    )

    nodes.extend(_summary_nodes(rendered, bot_name=bot_name, bot_uin=bot_uin, summary_label=summary_label))
    return Nodes(nodes=nodes)


def build_multi_video_forward_nodes(
    infos: Sequence[VideoInfo],
    rendered: Sequence[Any] | str,
    *,
    bot_name: str,
    bot_uin: str,
    header: str,
    summary_label: str = "📝 AI 综合总结",
) -> Any:
    """Pack `[header, per-video cover+info…, summary]` into a `Nodes` payload."""

    if Node is None:  # tests / imports without AstrBot installed
        raise RuntimeError("AstrBot message components are unavailable")

    nodes: list[Any] = [_header_node(header, bot_name=bot_name, bot_uin=bot_uin)]
    for i, info in enumerate(infos, start=1):
        parts: list[Any] = []
        if info.normalized_pic:
            parts.append(Image.fromURL(info.normalized_pic))
        parts.append(
            Plain(
                f"📺 视频 {i}: {info.title}\n"
                f"👤 UP主: {info.owner_name}\n"
                f"🔗 {info.url}"
            )
        )
        nodes.append(Node(content=parts, name=bot_name, uin=bot_uin))

    nodes.extend(_summary_nodes(rendered, bot_name=bot_name, bot_uin=bot_uin, summary_label=summary_label))
    return Nodes(nodes=nodes)
