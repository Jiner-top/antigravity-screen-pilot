# Antigravity Screen Pilot

桌面操作可视化与控制 MCP 插件（PyQt6 全屏透明穿透 HUD + MCP Stdio Server）。

## 核心特性

- **实时可视化 HUD**：在主屏幕置顶渲染科技感准星、呼吸波纹、圆角目标高亮框、鼠标移动轨迹与防越界意图字幕气泡；完全鼠标穿透（`WindowTransparentForInput` + `WS_EX_TRANSPARENT`）且不抢占焦点。
- **空闲自动隐藏**：待命与空闲时顶部状态条自动淡出隐藏，仅在执行桌面操作或紧急停止期间显示。
- **高分屏 1:1 坐标对齐**：在任何第三方 GUI/键鼠库导入前设置 Windows Per-Monitor V2 DPI 感知，确保 `capture_screen` 坐标与 `visual_click` 在 125% / 150% / 200% 缩放下 1:1 对齐。
- **中英文智能输入**：纯 ASCII 文本逐字符输入；含中文或非 ASCII 字符时自动通过剪贴板 + `Ctrl+V` 粘贴，并在完成后恢复原剪贴板内容（提供 `force_paste=True` 应对中文输入法开启场景）。
- **精准急停锁**：仅在执行控制动作期间监听全局 `Esc`（并配合 `pyautogui.FAILSAFE` 左上角急停），避免空闲时在其他软件按 `Esc` 误触发；触发后仅用户按 `F8` 恢复。

## 暴露的 MCP 工具

1. `capture_screen(grid: bool = False)` — 截取主屏幕，返回物理分辨率信息与 JPEG 截图（可选叠加 100px 坐标网格）。
2. `visual_click(x, y, reason, click_type="left", box_w=0, box_h=0)` — 展示目标高亮与字幕，平滑移动 (`easeOutQuad`) 停顿 0.25s 后执行左键/双击/右键。
3. `visual_type(text, reason, press_enter=False, force_paste=False)` — 展示字幕并智能输入中英文。
4. `visual_hotkey(keys, reason)` — 展示快捷键提示并触发组合键。
5. `visual_scroll(clicks, reason, x=None, y=None)` — 展示滚动方向并滚动滚轮（正数向上、负数向下）。

## 安装与配置

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

参考 [mcp_config.example.json](mcp_config.example.json)，将路径替换为本机绝对路径后写入 `~/.gemini/config/mcp_config.json`。

## 本地验证与演示

```powershell
# 启动与 Qt 线程/DPI 自检（无真实键鼠操作）
.\.venv\Scripts\python.exe screen_pilot.py --selftest

# 视觉效果演示（dry-run，不实际点击）
.\.venv\Scripts\python.exe screen_pilot.py --demo

# MCP 协议端到端冒烟测试
.\.venv\Scripts\python.exe tests\mcp_smoke.py
```
