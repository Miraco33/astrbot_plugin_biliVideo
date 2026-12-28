"""在隔离的本地 Chromium 页面中生成 QQ 消息卡片。"""

import asyncio
from html import escape

_LOCK = asyncio.Lock()
_TEMPLATE = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<style>
* {box-sizing:border-box}
body {margin:0;width:640px;background:white;color:#11273f;overflow-wrap:anywhere;
font:24px/1.5 "Segoe UI",Arial,"Microsoft YaHei","Noto Sans CJK SC",sans-serif}
header {display:flex;align-items:center;gap:14px;padding:18px 26px 32px;color:white;
background:linear-gradient(110deg,#10294c,#17467a 75%%,#205782);position:relative;overflow:hidden}
header:after {content:"";position:absolute;width:190px;height:190px;border:1px solid #ffffff24;
border-radius:50%%;right:-54px;bottom:-146px;box-shadow:0 0 0 17px #ffffff08,0 0 0 40px #ffffff07}
b {width:52px;height:52px;border-radius:50%%;background:#dcecff;color:#154575;
text-align:center;font-weight:600;line-height:52px;flex:none}
strong {flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-size:23px}
small,time {display:block;color:#d2e4ff;font-size:16px;font-weight:400}
main {position:relative;margin-top:-14px;border-radius:16px 16px 0 0;
padding:21px 27px 24px;background:white;white-space:pre-wrap}
</style><header><b>%s</b><strong>%s<small>%s</small></strong><time>%s</time></header>
<main dir="auto">%s</main></html>"""


async def render_card(author: str, body: str, date: str = "") -> bytes:
    """只渲染已转义的纯文本，限制同时运行的浏览器数和图片高度。"""
    from playwright.async_api import async_playwright

    fields = (author[:1], author, "哔哩哔哩 · 动态", date, body.strip() or "分享了图片")
    html = _TEMPLATE % tuple(escape(value) for value in fields)
    async with _LOCK, async_playwright() as driver:
        browser = await driver.chromium.launch(headless=True, timeout=10000)
        try:
            page = await browser.new_page(
                viewport={"width": 640, "height": 240}, device_scale_factor=1.5,
                offline=True, java_script_enabled=False,
            )
            await page.set_content(html)
            element = page.locator("body")
            bounds = await element.bounding_box()
            if not bounds or bounds["height"] > 8000:
                raise ValueError("卡片超出单图高度限制")
            return await element.screenshot(type="png", animations="disabled")
        finally:
            await browser.close()
