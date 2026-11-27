"""End-to-end MCP stdio smoke test for Antigravity Screen Pilot."""

from __future__ import annotations

import base64
import io
import os
from pathlib import Path

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
PYTHON_EXE = ROOT / ".venv" / "Scripts" / "python.exe"
SERVER_SCRIPT = ROOT / "screen_pilot.py"

EXPECTED_TOOLS = {
    "capture_screen",
    "visual_click",
    "visual_type",
    "visual_hotkey",
    "visual_scroll",
}


async def run_smoke() -> None:
    env = {
        **os.environ,
        "SCREEN_PILOT_DRY_RUN": "1",
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
    }
    params = StdioServerParameters(
        command=str(PYTHON_EXE),
        args=[str(SERVER_SCRIPT)],
        env=env,
    )

    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            init_res = await session.initialize()
            assert init_res.server_info.name == "antigravity-screen-pilot", init_res

            tools_res = await session.list_tools()
            tool_names = {t.name for t in tools_res.tools}
            assert tool_names == EXPECTED_TOOLS, f"Unexpected tools: {tool_names}"
            for t in tools_res.tools:
                assert t.description and len(t.description.strip()) > 10, t.name

            cap = await session.call_tool("capture_screen", {"grid": True})
            assert not cap.is_error, cap
            assert len(cap.content) == 2, f"Expected 2 content blocks, got {len(cap.content)}"
            text_block, img_block = cap.content
            assert text_block.type == "text" and "主屏幕真实分辨率" in text_block.text
            assert img_block.type == "image" and img_block.mime_type == "image/jpeg"
            raw_img = base64.b64decode(img_block.data)
            assert len(raw_img) > 5000, f"JPEG too small: {len(raw_img)}"
            with Image.open(io.BytesIO(raw_img)) as im:
                assert im.width >= 640 and im.height >= 480

            click_res = await session.call_tool(
                "visual_click",
                {
                    "x": 300,
                    "y": 300,
                    "reason": "烟雾测试点击",
                    "click_type": "left",
                    "box_w": 180,
                    "box_h": 44,
                },
            )
            assert not click_res.is_error and "[DRY-RUN] OK" in click_res.content[0].text

            type_res = await session.call_tool(
                "visual_type",
                {"text": "你好 Antigravity", "reason": "烟雾测试中文输入", "press_enter": True},
            )
            assert not type_res.is_error and "clipboard+Ctrl+V" in type_res.content[0].text

            hotkey_res = await session.call_tool(
                "visual_hotkey",
                {"keys": ["ctrl", "c"], "reason": "烟雾测试快捷键"},
            )
            assert not hotkey_res.is_error and "[DRY-RUN] OK" in hotkey_res.content[0].text

            scroll_res = await session.call_tool(
                "visual_scroll",
                {"clicks": -3, "reason": "烟雾测试向下滚动"},
            )
            assert not scroll_res.is_error and "[DRY-RUN] OK" in scroll_res.content[0].text

    print("ALL PASSED")


if __name__ == "__main__":
    anyio.run(run_smoke)
