"""Antigravity Screen Pilot — Desktop visualization HUD and MCP control server.

Runs a PyQt6 transparent, click-through HUD overlay on the main thread and an
MCP stdio server (``MCPServer``) on a background daemon thread, bridged via
queued ``pyqtSignal`` calls.
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import ctypes.wintypes as wintypes
import io
import logging
import math
import os
import signal
import sys
import threading
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# 1. Process-level DPI awareness MUST run BEFORE importing pyautogui / PyQt6
# ---------------------------------------------------------------------------

def _enable_dpi_awareness() -> str:
    """Enable Per-Monitor V2 DPI awareness on Windows before GUI/input imports."""
    if sys.platform != "win32":
        return "non-windows"

    user32 = ctypes.windll.user32
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return "per_monitor_v2"
    except Exception:
        pass

    try:
        shcore = ctypes.windll.shcore
        # PROCESS_PER_MONITOR_DPI_AWARE = 2
        if shcore.SetProcessDpiAwareness(2) == 0:
            return "per_monitor_v1"
    except Exception:
        pass

    try:
        if user32.SetProcessDPIAware():
            return "system_aware"
    except Exception:
        pass

    return "unaware"


DPI_MODE = _enable_dpi_awareness()
os.environ.setdefault("QT_LOGGING_RULES", "qt.qpa.window=false")

# ---------------------------------------------------------------------------
# 2. Logging (strictly stderr + file; NEVER write to stdout in MCP stdio mode)
# ---------------------------------------------------------------------------

APP_DIR = Path(__file__).resolve().parent
LOG_PATH = APP_DIR / "screen_pilot.log"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(threadName)s: %(message)s",
    handlers=[
        logging.StreamHandler(sys.stderr),
        logging.FileHandler(LOG_PATH, encoding="utf-8"),
    ],
)
log = logging.getLogger("screen_pilot")

# ---------------------------------------------------------------------------
# 3. Third-party imports (safe after DPI awareness is configured)
# ---------------------------------------------------------------------------

import anyio
import mss
import pyautogui
import pyperclip
from mcp.server.mcpserver import MCPServer
from mcp.types import ImageContent, TextContent
from PIL import Image as PILImage
from PIL import ImageDraw, ImageFont, ImageGrab
from pynput import keyboard
from PyQt6.QtCore import (
    QBuffer,
    QElapsedTimer,
    QIODevice,
    QObject,
    QPointF,
    QRectF,
    Qt,
    QTimer,
    pyqtSignal,
    pyqtSlot,
    qInstallMessageHandler,
)
from PyQt6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
)
from PyQt6.QtWidgets import QApplication, QWidget

pyautogui.FAILSAFE = True
pyautogui.PAUSE = 0.03


# ---------------------------------------------------------------------------
# 4. Win32 helpers for cursor coordinates, DPI verification, and window flags
# ---------------------------------------------------------------------------

if sys.platform == "win32":
    _user32 = ctypes.windll.user32
    _shcore = getattr(ctypes.windll, "shcore", None)

    _LONG_PTR = ctypes.c_ssize_t
    _GWL_EXSTYLE = -20
    _WS_EX_TRANSPARENT = 0x00000020
    _WS_EX_TOOLWINDOW = 0x00000080
    _WS_EX_LAYERED = 0x00080000
    _WS_EX_NOACTIVATE = 0x08000000
    _HWND_TOPMOST = ctypes.c_void_p(-1)
    _SWP_NOSIZE = 0x0001
    _SWP_NOMOVE = 0x0002
    _SWP_NOACTIVATE = 0x0010
    _WDA_EXCLUDEFROMCAPTURE = 0x00000011

    _user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    _user32.GetCursorPos.restype = wintypes.BOOL

    _user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.GetWindowLongPtrW.restype = _LONG_PTR
    _user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, _LONG_PTR]
    _user32.SetWindowLongPtrW.restype = _LONG_PTR

    _user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint,
    ]
    _user32.SetWindowPos.restype = wintypes.BOOL

    _user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
    _user32.SetWindowDisplayAffinity.restype = wintypes.BOOL


def get_cursor_pos() -> tuple[int, int]:
    """Return physical cursor coordinates (x, y)."""
    if sys.platform == "win32":
        pt = wintypes.POINT()
        if _user32.GetCursorPos(ctypes.byref(pt)):
            return int(pt.x), int(pt.y)
    pos = pyautogui.position()
    return int(pos.x), int(pos.y)


def get_process_dpi_awareness() -> int:
    """Return Windows PROCESS_DPI_AWARENESS value (2 = Per-Monitor) or -1."""
    if sys.platform != "win32" or _shcore is None:
        return -1
    try:
        awareness = ctypes.c_int()
        _shcore.GetProcessDpiAwareness.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_int)]
        _shcore.GetProcessDpiAwareness.restype = ctypes.c_long
        if _shcore.GetProcessDpiAwareness(None, ctypes.byref(awareness)) == 0:
            return int(awareness.value)
    except Exception:
        pass
    return -1


# ---------------------------------------------------------------------------
# 5. Thread-safe Pilot State & Emergency Stop Latch (Esc / FailSafe -> F8)
# ---------------------------------------------------------------------------

NORMAL_STATUS_TEXT = "Screen Pilot 运行中 | 鼠标甩至左上角或按 Esc 强制停止"
HALTED_STATUS_TEXT = "⛔ Screen Pilot 已紧急停止 | 按 F8 恢复运行"


class PilotStopped(Exception):
    """Raised when an operation is aborted or blocked due to emergency stop."""


class PilotState:
    """Shared synchronization, emergency-stop latch, and dry-run state."""

    def __init__(self, bridge: HudBridge, dry_run: bool = False) -> None:
        self.bridge = bridge
        self.dry_run = dry_run
        self.action_lock = threading.Lock()
        self.stop_event = threading.Event()
        self._state_lock = threading.Lock()
        self.halted = False
        self.halt_reason = ""
        self.self_esc_until = 0.0
        self._busy_count = 0

    def is_halted(self) -> bool:
        with self._state_lock:
            return self.halted

    def is_busy(self) -> bool:
        with self._state_lock:
            return self._busy_count > 0

    @contextmanager
    def track_busy(self):
        """Mark Screen Pilot as actively executing a desktop action."""
        with self._state_lock:
            self._busy_count += 1
        try:
            yield
        finally:
            with self._state_lock:
                self._busy_count = max(0, self._busy_count - 1)

    def trigger_stop(self, reason: str) -> None:
        """Latch emergency stop and update HUD status bar."""
        with self._state_lock:
            already = self.halted
            self.halted = True
            self.halt_reason = reason
            self.stop_event.set()
        if not already:
            log.warning("Emergency stop triggered: %s", reason)
        self.bridge.sig_trail.emit(False)
        self.bridge.sig_status.emit(True, HALTED_STATUS_TEXT)
        cx, cy = get_cursor_pos()
        self.bridge.sig_caption_only.emit(cx, cy, f"⛔ 已紧急停止：{reason}（按 F8 恢复）")
        self.bridge.sig_fade_out.emit(2200)

    def resume(self) -> None:
        """Clear emergency stop latch when the user physically presses F8."""
        with self._state_lock:
            if not self.halted:
                return
            self.halted = False
            self.halt_reason = ""
            self.stop_event.clear()
        log.info("Emergency stop cleared by F8")
        self.bridge.sig_status.emit(False, NORMAL_STATUS_TEXT)
        cx, cy = get_cursor_pos()
        self.bridge.sig_caption_only.emit(cx, cy, "✅ Screen Pilot 已恢复运行")
        self.bridge.sig_fade_out.emit(1200)

    def check_stop(self) -> None:
        """Raise PilotStopped if currently halted."""
        if self.is_halted() or self.stop_event.is_set():
            raise PilotStopped(
                "STOPPED: 用户已触发紧急停止（Esc 或左上角 FailSafe）。"
                "请先向用户确认后再继续，用户按 F8 后即可恢复。"
            )

    def interruptible_sleep(self, seconds: float) -> None:
        """Sleep in short slices while checking for emergency stop."""
        deadline = time.monotonic() + max(0.0, seconds)
        while True:
            self.check_stop()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.02, remaining))


class KeyGuard:
    """Global keyboard listener for Esc (emergency stop) and F8 (resume)."""

    def __init__(self, state: PilotState) -> None:
        self.state = state
        self._listener: keyboard.Listener | None = None

    def start(self) -> None:
        if self._listener is not None:
            return
        self._listener = keyboard.Listener(on_press=self._on_press)
        self._listener.daemon = True
        self._listener.start()
        log.info("Global KeyGuard started (Esc=stop, F8=resume)")

    def stop(self) -> None:
        if self._listener is not None:
            try:
                self._listener.stop()
            except Exception:
                pass
            self._listener = None

    def _on_press(self, key: keyboard.Key | keyboard.KeyCode | None) -> None:
        try:
            if key == keyboard.Key.esc:
                if self.state.is_busy() and time.monotonic() > self.state.self_esc_until:
                    self.state.trigger_stop("按下 Esc 键")
            elif key == keyboard.Key.f8:
                self.state.resume()
        except Exception as exc:
            log.debug("KeyGuard error: %s", exc)


# ---------------------------------------------------------------------------
# 6. Thread-safe Signal Bridge & PyQt6 Transparent Click-Through HUD
# ---------------------------------------------------------------------------

class HudBridge(QObject):
    """Qt signal hub connecting worker threads to VisualOverlay on main thread."""

    sig_target = pyqtSignal(int, int, int, int, str, str)
    sig_click_burst = pyqtSignal(int, int, str)
    sig_caption_only = pyqtSignal(int, int, str)
    sig_trail = pyqtSignal(bool)
    sig_virtual_cursor = pyqtSignal(int, int)
    sig_fade_out = pyqtSignal(int)
    sig_status = pyqtSignal(bool, str)
    sig_hide_for_capture = pyqtSignal(bool)
    sig_grab_screen = pyqtSignal(object)
    sig_quit = pyqtSignal()


@dataclass
class _BurstEffect:
    x: float
    y: float
    mode: str
    started_ms: int


class VisualOverlay(QWidget):
    """Fullscreen, topmost, click-through HUD overlay rendered on the primary screen."""

    def __init__(self, bridge: HudBridge) -> None:
        super().__init__()
        self.bridge = bridge
        self.excluded_from_capture = False

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        self._sync_primary_geometry()

        # Visual state
        self._clock = QElapsedTimer()
        self._clock.start()

        self._halted = False
        self._status_text = NORMAL_STATUS_TEXT
        self._status_opacity = 0.0
        self._capture_hidden = False

        self._has_target = False
        self._target_phys_x = 0
        self._target_phys_y = 0
        self._box_phys_w = 0
        self._box_phys_h = 0
        self._mode = "left"

        self._caption_text = ""
        self._caption_phys_x = 0
        self._caption_phys_y = 0
        self._caption_opacity = 0.0
        self._fading_out = False

        self._trail_active = False
        self._trail_points: deque[tuple[float, float, int]] = deque(maxlen=40)
        self._bursts: list[_BurstEffect] = []

        self._fade_delay_timer = QTimer(self)
        self._fade_delay_timer.setSingleShot(True)
        self._fade_delay_timer.timeout.connect(self._begin_fade)

        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(16)
        self._anim_timer.timeout.connect(self._on_tick)

        # Wire queued signals from worker threads
        q_conn = Qt.ConnectionType.QueuedConnection
        bridge.sig_target.connect(self.on_target, q_conn)
        bridge.sig_click_burst.connect(self.on_click_burst, q_conn)
        bridge.sig_caption_only.connect(self.on_caption_only, q_conn)
        bridge.sig_trail.connect(self.on_trail, q_conn)
        bridge.sig_virtual_cursor.connect(self.on_virtual_cursor, q_conn)
        bridge.sig_fade_out.connect(self.on_fade_out, q_conn)
        bridge.sig_status.connect(self.on_status, q_conn)
        bridge.sig_hide_for_capture.connect(self.on_hide_for_capture, q_conn)
        bridge.sig_grab_screen.connect(self.on_grab_screen, q_conn)
        bridge.sig_quit.connect(self.on_quit, q_conn)

    def _sync_primary_geometry(self) -> None:
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return
        geo = screen.geometry()
        # Subtract 1px height to avoid Windows DWM exclusive fullscreen promotion.
        self.setGeometry(geo.x(), geo.y(), geo.width(), max(1, geo.height() - 1))

    def apply_win32_hardening(self) -> None:
        """Enforce click-through, non-activating, topmost, and capture-exclusion flags."""
        if sys.platform != "win32":
            return
        hwnd = int(self.winId())
        try:
            ex_style = _user32.GetWindowLongPtrW(hwnd, _GWL_EXSTYLE)
            ex_style |= (
                _WS_EX_LAYERED
                | _WS_EX_TRANSPARENT
                | _WS_EX_NOACTIVATE
                | _WS_EX_TOOLWINDOW
            )
            _user32.SetWindowLongPtrW(hwnd, _GWL_EXSTYLE, ex_style)
            _user32.SetWindowPos(
                hwnd,
                _HWND_TOPMOST,
                0,
                0,
                0,
                0,
                _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE,
            )
            if sys.getwindowsversion().build >= 19041:
                ok = bool(_user32.SetWindowDisplayAffinity(hwnd, _WDA_EXCLUDEFROMCAPTURE))
                self.excluded_from_capture = ok
                log.info("Win32 WDA_EXCLUDEFROMCAPTURE=%s", ok)
        except Exception as exc:
            log.warning("Win32 HUD hardening partial failure: %s", exc)

    def _raise_topmost(self) -> None:
        if sys.platform != "win32":
            return
        try:
            hwnd = int(self.winId())
            _user32.SetWindowPos(
                hwnd,
                _HWND_TOPMOST,
                0,
                0,
                0,
                0,
                _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE,
            )
        except Exception:
            pass

    def _dpr(self) -> float:
        screen = self.screen() or QGuiApplication.primaryScreen()
        if screen is None:
            return 1.0
        dpr = float(screen.devicePixelRatio())
        return dpr if dpr > 0.0 else 1.0

    def _to_local(self, phys_x: int, phys_y: int) -> QPointF:
        dpr = self._dpr()
        return QPointF(phys_x / dpr, phys_y / dpr)

    def _ensure_animating(self) -> None:
        if not self._anim_timer.isActive():
            self._anim_timer.start()

    @pyqtSlot(int, int, int, int, str, str)
    def on_target(
        self, x: int, y: int, box_w: int, box_h: int, caption: str, mode: str
    ) -> None:
        self._raise_topmost()
        self._fade_delay_timer.stop()
        self._fading_out = False
        self._has_target = True
        self._target_phys_x = x
        self._target_phys_y = y
        self._box_phys_w = max(0, box_w)
        self._box_phys_h = max(0, box_h)
        self._mode = mode
        self._caption_text = caption
        self._caption_phys_x = x
        self._caption_phys_y = y
        self._caption_opacity = 1.0
        self._status_opacity = 1.0
        self._ensure_animating()
        self.update()

    @pyqtSlot(int, int, str)
    def on_click_burst(self, x: int, y: int, mode: str) -> None:
        pt = self._to_local(x, y)
        now = int(self._clock.elapsed())
        self._bursts.append(_BurstEffect(pt.x(), pt.y(), mode, now))
        self._ensure_animating()
        self.update()

    @pyqtSlot(int, int, str)
    def on_caption_only(self, x: int, y: int, caption: str) -> None:
        self._raise_topmost()
        self._fade_delay_timer.stop()
        self._fading_out = False
        self._has_target = False
        self._mode = "point"
        self._caption_text = caption
        self._caption_phys_x = x
        self._caption_phys_y = y
        self._caption_opacity = 1.0
        self._status_opacity = 1.0
        self._ensure_animating()
        self.update()

    @pyqtSlot(bool)
    def on_trail(self, active: bool) -> None:
        self._trail_active = active
        if active:
            self._status_opacity = 1.0
            cx, cy = get_cursor_pos()
            pt = self._to_local(cx, cy)
            self._trail_points.append((pt.x(), pt.y(), int(self._clock.elapsed())))
            self._ensure_animating()
        self.update()

    @pyqtSlot(int, int)
    def on_virtual_cursor(self, x: int, y: int) -> None:
        pt = self._to_local(x, y)
        self._trail_points.append((pt.x(), pt.y(), int(self._clock.elapsed())))
        self._ensure_animating()
        self.update()

    @pyqtSlot(int)
    def on_fade_out(self, delay_ms: int) -> None:
        self._fade_delay_timer.start(max(0, delay_ms))

    @pyqtSlot(bool, str)
    def on_status(self, halted: bool, text: str) -> None:
        self._halted = halted
        self._status_text = text
        if halted:
            self._status_opacity = 1.0
            self._ensure_animating()
        self.update()

    @pyqtSlot(bool)
    def on_hide_for_capture(self, hidden: bool) -> None:
        self._capture_hidden = hidden
        self.repaint()

    @pyqtSlot(object)
    def on_grab_screen(self, holder: dict[str, Any]) -> None:
        """Fallback primary-screen capture on the Qt main thread."""
        try:
            screen = self.screen() or QGuiApplication.primaryScreen()
            if screen is None:
                holder["error"] = RuntimeError("No primary QScreen available")
            else:
                pixmap = screen.grabWindow(0)
                buf = QBuffer()
                buf.open(QIODevice.OpenModeFlag.WriteOnly)
                pixmap.save(buf, "PNG")
                holder["png_bytes"] = bytes(buf.data())
                buf.close()
        except Exception as exc:
            holder["error"] = exc
        finally:
            holder["event"].set()

    @pyqtSlot()
    def on_quit(self) -> None:
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def _begin_fade(self) -> None:
        self._fading_out = True
        self._ensure_animating()

    def _on_tick(self) -> None:
        now = int(self._clock.elapsed())
        if self._trail_active:
            cx, cy = get_cursor_pos()
            pt = self._to_local(cx, cy)
            if not self._trail_points or (
                abs(self._trail_points[-1][0] - pt.x()) > 1.0
                or abs(self._trail_points[-1][1] - pt.y()) > 1.0
            ):
                self._trail_points.append((pt.x(), pt.y(), now))

        while self._trail_points and (now - self._trail_points[0][2]) > 480:
            self._trail_points.popleft()

        self._bursts = [b for b in self._bursts if (now - b.started_ms) <= 650]

        if self._fading_out:
            self._caption_opacity = max(0.0, self._caption_opacity - 0.06)
            if not self._halted:
                self._status_opacity = max(0.0, self._status_opacity - 0.06)
            if self._caption_opacity <= 0.0 and (self._halted or self._status_opacity <= 0.0):
                self._fading_out = False
                self._has_target = False
                self._caption_text = ""

        has_activity = (
            self._has_target
            or self._caption_opacity > 0.0
            or (not self._halted and self._status_opacity > 0.0)
            or self._trail_active
            or bool(self._trail_points)
            or bool(self._bursts)
        )
        if not has_activity:
            self._anim_timer.stop()
        self.update()

    def _accent_color(self) -> QColor:
        if self._halted:
            return QColor(239, 68, 68)
        if self._mode == "right":
            return QColor(255, 179, 0)
        if self._mode in ("scroll_up", "scroll_down"):
            return QColor(56, 189, 248)
        return QColor(0, 229, 255)

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        if self._capture_hidden:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        self.render_hud(painter)
        painter.end()

    def render_hud(self, painter: QPainter) -> None:
        """Render all HUD layers onto ``painter`` (reused by paintEvent & preview)."""
        now = int(self._clock.elapsed())
        accent = self._accent_color()

        self._draw_trail(painter, now, accent)
        if self._has_target and self._caption_opacity > 0.01:
            self._draw_target(painter, now, accent, self._caption_opacity)
        self._draw_bursts(painter, now)
        if self._caption_text and self._caption_opacity > 0.01:
            self._draw_caption_bubble(painter, accent, self._caption_opacity)
        if self._halted or self._status_opacity > 0.01:
            self._draw_status_capsule(painter)

    def _draw_trail(self, painter: QPainter, now: int, accent: QColor) -> None:
        pts = list(self._trail_points)
        if len(pts) < 2:
            return
        for i in range(1, len(pts)):
            x0, y0, _ = pts[i - 1]
            x1, y1, t1 = pts[i]
            age = max(0.0, min(1.0, (now - t1) / 480.0))
            frac = i / len(pts)
            alpha = int(200 * (1.0 - age) * frac)
            if alpha <= 2:
                continue
            color = QColor(accent.red(), accent.green(), accent.blue(), alpha)
            pen = QPen(color, 1.5 + 4.5 * frac, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.drawLine(QPointF(x0, y0), QPointF(x1, y1))

    def _draw_target(
        self, painter: QPainter, now: int, accent: QColor, opacity: float
    ) -> None:
        pt = self._to_local(self._target_phys_x, self._target_phys_y)
        lx, ly = pt.x(), pt.y()
        dpr = self._dpr()

        painter.save()
        painter.setOpacity(opacity)

        # Highlight bounding box if dimensions were provided
        if self._box_phys_w > 0 and self._box_phys_h > 0:
            bw = self._box_phys_w / dpr
            bh = self._box_phys_h / dpr
            rect = QRectF(lx - bw / 2.0, ly - bh / 2.0, bw, bh)
            fill = QColor(accent.red(), accent.green(), accent.blue(), 34)
            painter.setBrush(fill)
            painter.setPen(QPen(QColor(accent.red(), accent.green(), accent.blue(), 220), 2.0))
            painter.drawRoundedRect(rect, 8.0, 8.0)

            # Corner tech L-brackets
            corner = min(14.0, bw * 0.25, bh * 0.25)
            bracket_pen = QPen(QColor(255, 255, 255, 230), 2.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
            painter.setPen(bracket_pen)
            l, t, r, b = rect.left(), rect.top(), rect.right(), rect.bottom()
            for (cx, cy, dx, dy) in (
                (l, t, 1, 1),
                (r, t, -1, 1),
                (l, b, 1, -1),
                (r, b, -1, -1),
            ):
                painter.drawLine(QPointF(cx, cy), QPointF(cx + dx * corner, cy))
                painter.drawLine(QPointF(cx, cy), QPointF(cx, cy + dy * corner))

        # Expanding breathing ripples (3 staggered rings)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        for ring_idx in range(3):
            phase = ((now + ring_idx * 450) % 1350) / 1350.0
            radius = 10.0 + phase * 40.0
            alpha = int(210 * (1.0 - phase) ** 1.4)
            ring_color = QColor(accent.red(), accent.green(), accent.blue(), alpha)
            painter.setPen(QPen(ring_color, 2.0))
            painter.drawEllipse(QPointF(lx, ly), radius, radius)

        # Rotating outer tech arc ring
        angle_offset = (now * 0.08) % 360.0
        ring_rect = QRectF(lx - 18.0, ly - 18.0, 36.0, 36.0)
        painter.setPen(QPen(QColor(accent.red(), accent.green(), accent.blue(), 230), 2.2))
        for seg in range(4):
            start_angle = int((angle_offset + seg * 90.0) * 16)
            painter.drawArc(ring_rect, start_angle, 52 * 16)

        # Crosshair ticks & center dot
        painter.setPen(QPen(QColor(255, 255, 255, 235), 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            painter.drawLine(
                QPointF(lx + dx * 6.0, ly + dy * 6.0),
                QPointF(lx + dx * 13.0, ly + dy * 13.0),
            )
        painter.setBrush(accent)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(QPointF(lx, ly), 3.6, 3.6)

        # Scroll chevrons when scrolling
        if self._mode in ("scroll_up", "scroll_down"):
            direction = -1.0 if self._mode == "scroll_up" else 1.0
            bob = math.sin(now * 0.008) * 4.0 * direction
            painter.setPen(QPen(QColor(255, 255, 255, 235), 2.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            for k in (-1, 0, 1):
                cy = ly + k * 9.0 + bob
                painter.drawLine(QPointF(lx - 8.0, cy - 4.0 * direction), QPointF(lx, cy + 4.0 * direction))
                painter.drawLine(QPointF(lx + 8.0, cy - 4.0 * direction), QPointF(lx, cy + 4.0 * direction))

        painter.restore()

    def _draw_bursts(self, painter: QPainter, now: int) -> None:
        for burst in self._bursts:
            progress = min(1.0, max(0.0, (now - burst.started_ms) / 650.0))
            color = QColor(255, 179, 0) if burst.mode == "right" else QColor(0, 229, 255)
            rings = 2 if burst.mode == "double" else 1
            painter.save()
            painter.setBrush(Qt.BrushStyle.NoBrush)
            for idx in range(rings):
                p = max(0.0, progress - idx * 0.16)
                if p <= 0.0:
                    continue
                radius = 8.0 + p * 56.0
                alpha = int(245 * (1.0 - p))
                painter.setPen(QPen(QColor(color.red(), color.green(), color.blue(), alpha), 3.0))
                painter.drawEllipse(QPointF(burst.x, burst.y), radius, radius)
            painter.restore()

    def _draw_caption_bubble(
        self, painter: QPainter, accent: QColor, opacity: float
    ) -> None:
        pt = self._to_local(self._caption_phys_x, self._caption_phys_y)
        lx, ly = pt.x(), pt.y()
        dpr = self._dpr()

        font = QFont("Microsoft YaHei UI", 10, QFont.Weight.DemiBold)
        fm = QFontMetrics(font)
        max_text_w = min(460, max(200, self.width() - 80))
        text_rect = fm.boundingRect(
            0, 0, max_text_w, 200, Qt.TextFlag.TextWordWrap, self._caption_text
        )
        pad_x, pad_y = 14, 9
        bw = float(text_rect.width() + pad_x * 2 + 6)
        bh = float(text_rect.height() + pad_y * 2)

        off_x = (self._box_phys_w / dpr / 2.0 + 16.0) if (self._has_target and self._box_phys_w > 0) else 24.0
        off_y = (self._box_phys_h / dpr / 2.0 + 14.0) if (self._has_target and self._box_phys_h > 0) else 24.0

        bx = lx + off_x
        by = ly + off_y
        if bx + bw > self.width() - 14:
            bx = lx - off_x - bw
        if by + bh > self.height() - 14:
            by = ly - off_y - bh

        bx = max(12.0, min(bx, float(self.width()) - bw - 12.0))
        by = max(54.0, min(by, float(self.height()) - bh - 12.0))

        card = QRectF(bx, by, bw, bh)
        painter.save()
        painter.setOpacity(opacity)

        # Shadow + dark translucent card
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0, 95))
        painter.drawRoundedRect(card.translated(0, 3), 10.0, 10.0)

        painter.setBrush(QColor(15, 23, 42, 232))
        painter.setPen(QPen(QColor(accent.red(), accent.green(), accent.blue(), 190), 1.5))
        painter.drawRoundedRect(card, 10.0, 10.0)

        # Left accent bar
        bar = QRectF(bx + 1.5, by + 6.0, 4.0, bh - 12.0)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(accent)
        painter.drawRoundedRect(bar, 2.0, 2.0)

        painter.setFont(font)
        painter.setPen(QColor(248, 250, 252))
        painter.drawText(
            QRectF(bx + pad_x + 4, by + pad_y, bw - pad_x * 2 - 4, bh - pad_y * 2),
            Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextWordWrap,
            self._caption_text,
        )
        painter.restore()

    def _draw_status_capsule(self, painter: QPainter) -> None:
        font = QFont("Microsoft YaHei UI", 9, QFont.Weight.Medium)
        fm = QFontMetrics(font)
        tw = fm.horizontalAdvance(self._status_text)
        th = fm.height()

        pill_w = float(tw + 44)
        pill_h = float(th + 14)
        px = (self.width() - pill_w) / 2.0
        py = 10.0
        rect = QRectF(px, py, pill_w, pill_h)

        painter.save()
        painter.setOpacity(1.0 if self._halted else self._status_opacity)
        if self._halted:
            bg = QColor(69, 10, 10, 232)
            border = QColor(239, 68, 68, 230)
            dot = QColor(248, 113, 113)
        else:
            bg = QColor(15, 23, 42, 208)
            border = QColor(56, 189, 248, 150)
            dot = QColor(52, 211, 153)

        painter.setBrush(bg)
        painter.setPen(QPen(border, 1.3))
        painter.drawRoundedRect(rect, pill_h / 2.0, pill_h / 2.0)

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(dot)
        painter.drawEllipse(QPointF(px + 16.0, py + pill_h / 2.0), 4.5, 4.5)

        painter.setFont(font)
        painter.setPen(QColor(241, 245, 249))
        painter.drawText(
            QRectF(px + 26.0, py, pill_w - 34.0, pill_h),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            self._status_text,
        )
        painter.restore()

    def save_showcase_preview(self, output_path: Path) -> None:
        """Render the current HUD onto a dark backdrop PNG for verification/walkthrough."""
        w, h = max(1280, self.width()), max(720, self.height())
        img = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(QColor(18, 24, 38))
        p = QPainter(img)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        # Subtle grid background for showcase contrast
        p.setPen(QPen(QColor(255, 255, 255, 14), 1.0))
        for gx in range(0, w, 80):
            p.drawLine(gx, 0, gx, h)
        for gy in range(0, h, 80):
            p.drawLine(0, gy, w, gy)
        self.render_hud(p)
        p.end()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        img.save(str(output_path), "PNG")


# ---------------------------------------------------------------------------
# 7. Screen Actions (Capture, Click, Type, Hotkey, Scroll)
# ---------------------------------------------------------------------------

_KEY_ALIASES: dict[str, str] = {
    "control": "ctrl",
    "lctrl": "ctrlleft",
    "rctrl": "ctrlright",
    "escape": "esc",
    "return": "enter",
    "cmd": "win",
    "command": "win",
    "super": "win",
    "meta": "win",
    "windows": "win",
    "option": "alt",
    "pageup": "pgup",
    "pagedown": "pgdn",
    "page_up": "pgup",
    "page_down": "pgdn",
    "del": "delete",
    "spacebar": "space",
    " ": "space",
}


class ScreenPilotExecutor:
    """Synchronous desktop automation routines guarded by PilotState."""

    def __init__(self, state: PilotState, overlay: VisualOverlay) -> None:
        self.state = state
        self.overlay = overlay
        self.bridge = state.bridge

    @staticmethod
    def _primary_monitor(sct: mss.mss) -> dict[str, int]:
        for mon in sct.monitors[1:]:
            if mon.get("left") == 0 and mon.get("top") == 0:
                return mon
        return sct.monitors[1]

    @staticmethod
    def _screen_size() -> tuple[int, int]:
        w, h = pyautogui.size()
        return int(w), int(h)

    def _validate_xy(self, x: int, y: int) -> tuple[int, int, int, int]:
        sw, sh = self._screen_size()
        if x < 0 or x >= sw or y < 0 or y >= sh:
            raise ValueError(
                f"坐标 ({x}, {y}) 超出主屏幕范围 (有效范围: x=0..{sw - 1}, y=0..{sh - 1})。"
            )
        # Avoid unintentional FailSafe trigger at exact (0, 0)
        safe_x = 2 if (x == 0 and y == 0) else x
        safe_y = 2 if (x == 0 and y == 0) else y
        return safe_x, safe_y, sw, sh

    def _smooth_move(self, tx: int, ty: int) -> None:
        sx, sy = get_cursor_pos()
        dist = math.hypot(tx - sx, ty - sy)
        duration = min(0.55, max(0.22, dist / 2400.0))
        steps = max(12, int(duration * 80))
        step_dt = duration / steps

        for i in range(1, steps + 1):
            self.state.check_stop()
            t = pyautogui.easeOutQuad(i / steps)
            nx = int(round(sx + (tx - sx) * t))
            ny = int(round(sy + (ty - sy) * t))
            if self.state.dry_run:
                self.bridge.sig_virtual_cursor.emit(nx, ny)
            else:
                pyautogui.moveTo(nx, ny, _pause=False)
            time.sleep(step_dt)

    @staticmethod
    def _draw_coord_grid(img: PILImage.Image, orig_w: int, orig_h: int) -> PILImage.Image:
        """Overlay a translucent coordinate grid labeled in 1:1 physical pixels."""
        base = img.convert("RGBA")
        overlay_img = PILImage.new("RGBA", base.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay_img)
        font = ImageFont.load_default()

        iw, ih = base.size
        sx = iw / orig_w
        sy = ih / orig_h

        for x in range(0, orig_w, 100):
            px = int(round(x * sx))
            major = x % 500 == 0
            color = (0, 229, 255, 115) if major else (0, 229, 255, 50)
            draw.line([(px, 0), (px, ih)], fill=color, width=2 if major else 1)
            if x > 0 and x % 200 == 0:
                label = str(x)
                draw.rectangle([px + 2, 2, px + 36, 16], fill=(15, 23, 42, 195))
                draw.text((px + 4, 3), label, fill=(0, 229, 255, 245), font=font)

        for y in range(0, orig_h, 100):
            py = int(round(y * sy))
            major = y % 500 == 0
            color = (0, 229, 255, 115) if major else (0, 229, 255, 50)
            draw.line([(0, py), (iw, py)], fill=color, width=2 if major else 1)
            if y > 0 and y % 200 == 0:
                label = str(y)
                draw.rectangle([2, py + 2, 38, py + 16], fill=(15, 23, 42, 195))
                draw.text((4, py + 3), label, fill=(0, 229, 255, 245), font=font)

        return PILImage.alpha_composite(base, overlay_img).convert("RGB")

    def _grab_primary_image(self) -> tuple[PILImage.Image, str]:
        """Grab primary monitor via mss, falling back to ImageGrab / Qt grabWindow."""
        with mss.MSS() as sct:
            mon = self._primary_monitor(sct)
            try:
                shot = sct.grab(mon)
                img = PILImage.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
                return img, "mss"
            except Exception as mss_exc:
                log.warning("mss.grab failed (%s); trying ImageGrab fallback", mss_exc)

            bbox = (
                int(mon["left"]),
                int(mon["top"]),
                int(mon["left"] + mon["width"]),
                int(mon["top"] + mon["height"]),
            )
            try:
                return ImageGrab.grab(bbox=bbox).convert("RGB"), "ImageGrab"
            except Exception as ig_exc:
                log.warning("ImageGrab failed (%s); trying Qt grabWindow fallback", ig_exc)

        holder: dict[str, Any] = {"event": threading.Event()}
        self.bridge.sig_grab_screen.emit(holder)
        if not holder["event"].wait(timeout=3.0):
            raise TimeoutError("Qt screen grab timed out")
        if "error" in holder:
            raise holder["error"]
        with PILImage.open(io.BytesIO(holder["png_bytes"])) as qimg:
            return qimg.convert("RGB"), "Qt.grabWindow"

    def capture_screen(self, grid: bool = False) -> list[TextContent | ImageContent]:
        with self.state.action_lock:
            hidden_for_cap = False
            try:
                if not self.overlay.excluded_from_capture:
                    self.bridge.sig_hide_for_capture.emit(True)
                    hidden_for_cap = True
                    time.sleep(0.07)

                img, backend = self._grab_primary_image()
                orig_w, orig_h = img.size
            finally:
                if hidden_for_cap:
                    self.bridge.sig_hide_for_capture.emit(False)

            scale_note = "1:1 (图像像素坐标 = 屏幕物理坐标，可直接用于 visual_click)"
            if orig_w > 3840:
                ratio = 3840.0 / orig_w
                new_size = (3840, int(round(orig_h * ratio)))
                img = img.resize(new_size, PILImage.Resampling.LANCZOS)
                scale_note = (
                    f"已按 {ratio:.3f}x 缩放至 {new_size[0]}x{new_size[1]}，"
                    f"点击前请将图上坐标除以 {ratio:.3f}（网格标签已按真实坐标 {orig_w}x{orig_h} 标注）"
                )

            if grid:
                img = self._draw_coord_grid(img, orig_w, orig_h)

            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=75, optimize=True)
            jpeg_bytes = buf.getvalue()
            b64_str = base64.b64encode(jpeg_bytes).decode("ascii")

            cx, cy = get_cursor_pos()
            dpr = self.overlay._dpr()
            status = "⛔ 已紧急停止（等待用户按 F8 恢复）" if self.state.is_halted() else "运行中"
            meta = (
                f"主屏幕真实分辨率: {orig_w}x{orig_h} (有效坐标 x: 0..{orig_w - 1}, y: 0..{orig_h - 1})\n"
                f"Windows 缩放比例: {int(round(dpr * 100))}% (DPI感知={DPI_MODE}, 截图后端={backend})\n"
                f"坐标映射: {scale_note}\n"
                f"当前鼠标位置: ({cx}, {cy}) | 坐标网格: {'已叠加 (100px间隔)' if grid else '关闭'}\n"
                f"Pilot 状态: {status} | 图片大小: {len(jpeg_bytes) / 1024:.1f} KB"
            )
            return [
                TextContent(type="text", text=meta),
                ImageContent(type="image", data=b64_str, mime_type="image/jpeg"),
            ]

    def visual_click(
        self,
        x: int,
        y: int,
        reason: str,
        click_type: str = "left",
        box_w: int = 0,
        box_h: int = 0,
    ) -> str:
        with self.state.action_lock:
            self.state.check_stop()
            ct = click_type.strip().lower()
            if ct not in ("left", "double", "right"):
                return f"ERROR: 不支持的 click_type='{click_type}'，请使用 'left'、'double' 或 'right'。"
            if box_w < 0 or box_h < 0:
                return "ERROR: box_w 与 box_h 不能为负数。"
            try:
                tx, ty, _, _ = self._validate_xy(x, y)
            except ValueError as exc:
                return f"ERROR: {exc}"

            try:
                with self.state.track_busy():
                    self.bridge.sig_target.emit(
                        tx, ty, box_w, box_h, f"🤖 正在点击：{reason}", ct
                    )
                    self.bridge.sig_trail.emit(True)
                    self.state.interruptible_sleep(0.18)
                    self._smooth_move(tx, ty)
                    # Pause 0.25s on target so user can clearly see intent & reticle
                    self.state.interruptible_sleep(0.25)

                    self.bridge.sig_click_burst.emit(tx, ty, ct)
                    self.bridge.sig_trail.emit(False)

                    if not self.state.dry_run:
                        if ct == "left":
                            pyautogui.click(x=tx, y=ty, button="left")
                        elif ct == "double":
                            pyautogui.doubleClick(x=tx, y=ty, interval=0.08)
                        else:
                            pyautogui.click(x=tx, y=ty, button="right")

                    self.bridge.sig_fade_out.emit(1100)
                    prefix = "[DRY-RUN] " if self.state.dry_run else ""
                    return f"{prefix}OK: 已在 ({tx}, {ty}) 执行 {ct} 点击 — {reason}"
            except pyautogui.FailSafeException:
                self.state.trigger_stop("鼠标移至左上角触发 FailSafe")
                return "STOPPED: 鼠标移至左上角触发 FailSafe，动作已中止。请询问用户后再继续。"
            except PilotStopped as exc:
                self.bridge.sig_trail.emit(False)
                return str(exc)

    def visual_type(
        self,
        text: str,
        reason: str,
        press_enter: bool = False,
        force_paste: bool = False,
    ) -> str:
        with self.state.action_lock:
            self.state.check_stop()
            if not text and not press_enter:
                return "ERROR: text 为空且 press_enter=False，未执行输入。"

            preview = text.replace("\n", "↵")
            if len(preview) > 28:
                preview = preview[:28] + "…"
            cx, cy = get_cursor_pos()

            try:
                with self.state.track_busy():
                    caption = f"⌨️ 正在输入：{reason}" + (f"（{preview}）" if preview else "")
                    self.bridge.sig_caption_only.emit(cx, cy, caption)
                    self.state.interruptible_sleep(0.22)

                    use_clipboard = force_paste or (not text.isascii())
                    method = "none"

                    if text:
                        if use_clipboard:
                            method = "clipboard+Ctrl+V"
                            if not self.state.dry_run:
                                old_clip: str | None = None
                                try:
                                    old_clip = pyperclip.paste()
                                except Exception:
                                    old_clip = None

                                pyperclip.copy(text)
                                self.state.interruptible_sleep(0.08)
                                pyautogui.hotkey("ctrl", "v", interval=0.05)
                                self.state.interruptible_sleep(0.25)

                                if old_clip is not None:
                                    try:
                                        pyperclip.copy(old_clip)
                                    except Exception:
                                        pass
                        else:
                            method = "pyautogui.write"
                            if not self.state.dry_run:
                                for ch in text:
                                    self.state.check_stop()
                                    pyautogui.write(ch, interval=0.0, _pause=False)
                                    time.sleep(0.015)

                    if press_enter:
                        self.state.interruptible_sleep(0.10)
                        if not self.state.dry_run:
                            pyautogui.press("enter")

                    self.bridge.sig_fade_out.emit(1100)
                    prefix = "[DRY-RUN] " if self.state.dry_run else ""
                    return (
                        f"{prefix}OK: 已输入 {len(text)} 个字符 ({method})"
                        f"{' 并按下 Enter' if press_enter else ''} — {reason}"
                    )
            except pyautogui.FailSafeException:
                self.state.trigger_stop("鼠标移至左上角触发 FailSafe")
                return "STOPPED: 触发 FailSafe 紧急停止。"
            except PilotStopped as exc:
                return str(exc)

    def visual_hotkey(self, keys: list[str], reason: str) -> str:
        with self.state.action_lock:
            self.state.check_stop()
            if not keys:
                return "ERROR: keys 不能为空列表。"

            valid_keys = set(pyautogui.KEYBOARD_KEYS)
            norm_keys: list[str] = []
            for raw in keys:
                k = _KEY_ALIASES.get(raw.strip().lower(), raw.strip().lower())
                if k not in valid_keys:
                    return (
                        f"ERROR: 无效按键 '{raw}' (规范化为 '{k}')。"
                        "常用键名示例: ctrl, shift, alt, win, enter, esc, tab, space, c, v, a。"
                    )
                norm_keys.append(k)

            combo = " + ".join(k.upper() if len(k) == 1 else k.capitalize() for k in norm_keys)
            cx, cy = get_cursor_pos()

            try:
                with self.state.track_busy():
                    self.bridge.sig_caption_only.emit(cx, cy, f"⌨️ 快捷键：{combo} · {reason}")
                    self.state.interruptible_sleep(0.25)

                    if "esc" in norm_keys:
                        self.state.self_esc_until = time.monotonic() + 0.45

                    if not self.state.dry_run:
                        pyautogui.hotkey(*norm_keys, interval=0.05)

                    self.bridge.sig_fade_out.emit(1100)
                    prefix = "[DRY-RUN] " if self.state.dry_run else ""
                    return f"{prefix}OK: 已触发快捷键 [{combo}] — {reason}"
            except pyautogui.FailSafeException:
                self.state.trigger_stop("鼠标移至左上角触发 FailSafe")
                return "STOPPED: 触发 FailSafe 紧急停止。"
            except PilotStopped as exc:
                return str(exc)

    def visual_scroll(
        self,
        clicks: int,
        reason: str,
        x: int | None = None,
        y: int | None = None,
    ) -> str:
        with self.state.action_lock:
            self.state.check_stop()
            if clicks == 0:
                return "OK: clicks=0，未执行滚动。"

            mode = "scroll_up" if clicks > 0 else "scroll_down"
            dir_label = "⬆️ 向上滚动" if clicks > 0 else "⬇️ 向下滚动"

            try:
                with self.state.track_busy():
                    if x is not None and y is not None:
                        tx, ty, _, _ = self._validate_xy(x, y)
                        self.bridge.sig_target.emit(
                            tx, ty, 0, 0, f"🖱️ {dir_label}：{reason}", mode
                        )
                        self.bridge.sig_trail.emit(True)
                        self.state.interruptible_sleep(0.14)
                        self._smooth_move(tx, ty)
                        self.bridge.sig_trail.emit(False)
                        self.state.interruptible_sleep(0.18)
                    else:
                        tx, ty = get_cursor_pos()
                        self.bridge.sig_target.emit(
                            tx, ty, 0, 0, f"🖱️ {dir_label}：{reason}", mode
                        )
                        self.state.interruptible_sleep(0.22)

                    # On Windows pyautogui._scroll passes raw dwData where 120 = 1 wheel notch.
                    total_delta = clicks * 120 if abs(clicks) < 100 else clicks
                    steps = 4
                    per_step = int(total_delta / steps)
                    remainder = total_delta - per_step * steps

                    if not self.state.dry_run:
                        for idx in range(steps):
                            self.state.check_stop()
                            amt = per_step + (remainder if idx == steps - 1 else 0)
                            if amt != 0:
                                pyautogui.scroll(amt)
                            time.sleep(0.04)

                    self.bridge.sig_fade_out.emit(1100)
                    prefix = "[DRY-RUN] " if self.state.dry_run else ""
                    return f"{prefix}OK: 已在 ({tx}, {ty}) {dir_label} ({clicks} 格) — {reason}"
            except ValueError as exc:
                return f"ERROR: {exc}"
            except pyautogui.FailSafeException:
                self.state.trigger_stop("鼠标移至左上角触发 FailSafe")
                return "STOPPED: 触发 FailSafe 紧急停止。"
            except PilotStopped as exc:
                self.bridge.sig_trail.emit(False)
                return str(exc)


# ---------------------------------------------------------------------------
# 8. MCP Server & Tools Registration
# ---------------------------------------------------------------------------

mcp = MCPServer(
    "antigravity-screen-pilot",
    instructions=(
        "Antigravity Screen Pilot 提供桌面可视化操作与控制能力。"
        "每次执行点击/输入/快捷键/滚动前，HUD 都会在屏幕上实时显示目标准星、高亮框与意图字幕。"
        "所有坐标均为 capture_screen 报告的主屏幕物理像素坐标 (1:1)。"
        "若任何工具返回 STOPPED，说明用户触发了紧急停止，必须先询问用户并等待用户按 F8 恢复。"
    ),
)

_executor: ScreenPilotExecutor | None = None


def _get_executor() -> ScreenPilotExecutor:
    if _executor is None:
        raise RuntimeError("ScreenPilotExecutor 尚未初始化")
    return _executor


@mcp.tool(structured_output=False)
async def capture_screen(grid: bool = False) -> list[TextContent | ImageContent]:
    """截取当前主屏幕并返回真实物理分辨率信息与压缩后的 JPEG 截图。

    Args:
        grid: 是否在截图上叠加每 100px 间隔的浅色坐标网格与 1:1 真实像素刻度标签。
              需要精准定位按钮或输入框坐标时建议设为 True。

    Returns:
        包含屏幕元数据文本（主屏分辨率 WxH、DPI 缩放比例、当前鼠标坐标、Pilot 状态）
        以及 JPEG 截图（与 visual_click 坐标 1:1 对齐）。
    """
    ex = _get_executor()
    return await anyio.to_thread.run_sync(lambda: ex.capture_screen(grid=grid))


@mcp.tool()
async def visual_click(
    x: int,
    y: int,
    reason: str,
    click_type: str = "left",
    box_w: int = 0,
    box_h: int = 0,
) -> str:
    """在 HUD 上高亮目标并展示意图字幕，平滑移动鼠标至 (x, y) 停顿 0.25s 后执行点击。

    Args:
        x: 目标中心点的物理 X 坐标（来自 capture_screen 主屏坐标系）。
        y: 目标中心点的物理 Y 坐标（来自 capture_screen 主屏坐标系）。
        reason: 向用户展示的操作意图说明（例如："点击浏览器搜索框"）。
        click_type: 点击类型，可选 "left"（左键单击，默认）、"double"（双击）、"right"（右键）。
        box_w: 可选目标区域高亮框宽度（像素，>0 时显示圆角高亮框）。
        box_h: 可选目标区域高亮框高度（像素，>0 时显示圆角高亮框）。

    Returns:
        执行结果字符串；若用户触发紧急停止则返回 STOPPED 提示。
    """
    ex = _get_executor()
    return await anyio.to_thread.run_sync(
        lambda: ex.visual_click(
            x=x, y=y, reason=reason, click_type=click_type, box_w=box_w, box_h=box_h
        )
    )


@mcp.tool()
async def visual_type(
    text: str,
    reason: str,
    press_enter: bool = False,
    force_paste: bool = False,
) -> str:
    """在 HUD 上展示输入意图字幕，并在当前焦点位置自动输入中/英文文本。

    纯 ASCII 英文默认使用 pyautogui.write 逐字符输入；包含中文或非 ASCII 字符时
    自动通过剪贴板 (pyperclip) + Ctrl+V 粘贴，并在完成后恢复原剪贴板内容。

    Args:
        text: 要输入的文本内容（支持中文、英文及标点）。
        reason: 向用户展示的输入意图说明（例如："输入搜索关键词"）。
        press_enter: 输入完成后是否自动按下回车键 (Enter)。
        force_paste: 设为 True 时强制对纯英文也走剪贴板粘贴（适用于目标窗口处于中文输入法状态）。

    Returns:
        执行结果与所使用的输入方式说明。
    """
    ex = _get_executor()
    return await anyio.to_thread.run_sync(
        lambda: ex.visual_type(
            text=text, reason=reason, press_enter=press_enter, force_paste=force_paste
        )
    )


@mcp.tool()
async def visual_hotkey(keys: list[str], reason: str) -> str:
    """在 HUD 上展示快捷键提示气泡并执行组合键操作。

    Args:
        keys: 按键名称列表，按组合顺序传入，例如 ["ctrl", "c"]、["ctrl", "shift", "s"]、["alt", "tab"]。
        reason: 向用户展示的操作意图说明（例如："复制选中文本"）。

    Returns:
        执行结果字符串。
    """
    ex = _get_executor()
    return await anyio.to_thread.run_sync(
        lambda: ex.visual_hotkey(keys=keys, reason=reason)
    )


@mcp.tool()
async def visual_scroll(
    clicks: int,
    reason: str,
    x: int | None = None,
    y: int | None = None,
) -> str:
    """在 HUD 上展示滚动方向与意图，并执行鼠标滚轮滚动。

    Args:
        clicks: 滚轮滚动格数，正数表示向上滚动（如 5），负数表示向下滚动（如 -5）。
        reason: 向用户展示的滚动意图说明（例如："向下浏览网页内容"）。
        x: 可选目标 X 坐标；若同时传入 x 和 y，会先平滑移动鼠标至该位置再滚动。
        y: 可选目标 Y 坐标；留空则在当前鼠标位置直接滚动。

    Returns:
        执行结果字符串。
    """
    ex = _get_executor()
    return await anyio.to_thread.run_sync(
        lambda: ex.visual_scroll(clicks=clicks, reason=reason, x=x, y=y)
    )


# ---------------------------------------------------------------------------
# 9. Selftest, Demo, and MCP Main Loop
# ---------------------------------------------------------------------------

def _run_selftest_worker(
    ex: ScreenPilotExecutor,
    overlay: VisualOverlay,
    qt_warnings: list[str],
    preview_path: str | None,
) -> dict[str, Any]:
    """Run automated verification assertions from a background thread."""
    result: dict[str, Any] = {"ok": False, "errors": []}
    try:
        awareness = get_process_dpi_awareness()
        if sys.platform == "win32" and awareness not in (1, 2):
            result["errors"].append(f"DPI awareness expected 2, got {awareness}")

        with mss.MSS() as sct:
            mon = ex._primary_monitor(sct)
            mss_w, mss_h = int(mon["width"]), int(mon["height"])

        pg_w, pg_h = ex._screen_size()
        screen = QGuiApplication.primaryScreen()
        assert screen is not None
        geo = screen.geometry()
        dpr = float(screen.devicePixelRatio()) or 1.0
        qt_w, qt_h = round(geo.width() * dpr), round(geo.height() * dpr)

        if (mss_w, mss_h) != (pg_w, pg_h):
            result["errors"].append(
                f"Resolution mismatch mss=({mss_w},{mss_h}) vs pyautogui=({pg_w},{pg_h})"
            )
        if abs(qt_w - mss_w) > 4 or abs(qt_h - mss_h) > 4:
            result["errors"].append(
                f"Resolution mismatch qt*dpr=({qt_w},{qt_h}) vs mss=({mss_w},{mss_h})"
            )

        # Exercise queued signal animations across thread boundary
        cx, cy = mss_w // 2, mss_h // 2
        r_click = ex.visual_click(
            cx, cy, "自检：高亮浏览器搜索框", click_type="left", box_w=280, box_h=56
        )
        if not r_click.startswith("[DRY-RUN] OK"):
            result["errors"].append(f"visual_click failed: {r_click}")

        cap_res = ex.capture_screen(grid=True)
        if len(cap_res) != 2 or cap_res[1].mime_type != "image/jpeg":
            result["errors"].append("capture_screen did not return [TextContent, ImageContent]")

        # Exercise KeyGuard: Esc while idle must NOT halt; Esc while busy MUST halt
        guard = KeyGuard(ex.state)
        guard._on_press(keyboard.Key.esc)
        if ex.state.is_halted():
            result["errors"].append("KeyGuard halted on Esc while idle")

        with ex.state.track_busy():
            guard._on_press(keyboard.Key.esc)
        if not ex.state.is_halted():
            result["errors"].append("KeyGuard did not halt on Esc while busy")

        try:
            ex.state.check_stop()
            result["errors"].append("check_stop did not raise while halted")
        except PilotStopped:
            pass
        guard._on_press(keyboard.Key.f8)
        ex.state.check_stop()

        # Re-emit target right before optional preview capture so all HUD elements are active
        if preview_path:
            for step in range(10):
                ex.bridge.sig_virtual_cursor.emit(
                    cx - 240 + step * 24, cy + 140 - step * 14
                )
                time.sleep(0.015)
            ex.bridge.sig_target.emit(
                cx, cy, 300, 60, "🤖 正在点击：浏览器搜索框（HUD 预览）", "left"
            )
            ex.bridge.sig_click_burst.emit(cx, cy, "left")
            time.sleep(0.18)

        if qt_warnings:
            result["errors"].append(f"Qt warnings captured: {qt_warnings}")

        result["info"] = (
            f"dpi_mode={DPI_MODE} awareness={awareness} dpr={dpr:.2f} "
            f"res={mss_w}x{mss_h} excluded_from_capture={overlay.excluded_from_capture}"
        )
        result["ok"] = len(result["errors"]) == 0
    except Exception as exc:
        result["errors"].append(repr(exc))
    return result


def _run_demo_sequence(ex: ScreenPilotExecutor) -> None:
    """Visual HUD showcase in dry-run mode (no real clicks or keystrokes)."""
    sw, sh = ex._screen_size()
    ex.visual_click(sw // 2, sh // 2, "演示：锁定中央目标输入框", "left", box_w=300, box_h=56)
    ex.visual_type("你好 Antigravity Screen Pilot", "演示：智能中英文输入", press_enter=True)
    ex.visual_hotkey(["ctrl", "shift", "p"], "演示：触发组合快捷键")
    ex.visual_scroll(-4, "演示：向下滚动页面", x=sw // 2 + 120, y=sh // 2)
    ex.visual_click(sw - 120, sh - 80, "演示：右下角边缘气泡自动翻转", "right", box_w=120, box_h=44)
    time.sleep(1.0)
    ex.bridge.sig_quit.emit()


def main() -> int:
    global _executor

    parser = argparse.ArgumentParser(description="Antigravity Screen Pilot")
    parser.add_argument("--selftest", action="store_true", help="Run startup & Qt thread selftest")
    parser.add_argument("--save-preview", type=str, default=None, help="Save HUD preview PNG during --selftest")
    parser.add_argument("--demo", action="store_true", help="Run dry-run visual HUD demo")
    args = parser.parse_args()

    dry_run = args.selftest or args.demo or (os.environ.get("SCREEN_PILOT_DRY_RUN") == "1")

    qt_warnings: list[str] = []
    if args.selftest:
        def _qt_msg_handler(msg_type: Any, _ctx: Any, msg: str) -> None:
            if "warning" in str(msg_type).lower() or "critical" in str(msg_type).lower():
                qt_warnings.append(msg)
                log.error("Qt message: %s", msg)
        qInstallMessageHandler(_qt_msg_handler)

    QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)

    bridge = HudBridge()
    overlay = VisualOverlay(bridge)
    overlay.show()
    overlay.apply_win32_hardening()

    state = PilotState(bridge=bridge, dry_run=dry_run)
    _executor = ScreenPilotExecutor(state=state, overlay=overlay)
    key_guard = KeyGuard(state)
    if not args.selftest:
        key_guard.start()

    # Keep Ctrl+C responsive inside Qt event loop on Windows
    sig_pump = QTimer()
    sig_pump.start(400)
    sig_pump.timeout.connect(lambda: None)
    signal.signal(signal.SIGINT, lambda *_: bridge.sig_quit.emit())
    signal.signal(signal.SIGTERM, lambda *_: bridge.sig_quit.emit())

    selftest_outcome: dict[str, Any] = {"ok": True, "errors": []}

    if args.selftest:
        done_flag = threading.Event()

        def _worker() -> None:
            res = _run_selftest_worker(_executor, overlay, qt_warnings, args.save_preview)
            selftest_outcome.update(res)
            done_flag.set()
            if not args.save_preview:
                bridge.sig_quit.emit()

        if args.save_preview:
            poll = QTimer()

            def _check_preview() -> None:
                if done_flag.is_set():
                    poll.stop()
                    overlay.save_showcase_preview(Path(args.save_preview))
                    bridge.sig_quit.emit()

            poll.timeout.connect(_check_preview)
            poll.start(40)

        threading.Thread(target=_worker, name="selftest-worker", daemon=True).start()
    elif args.demo:
        threading.Thread(
            target=lambda: _run_demo_sequence(_executor),
            name="demo-worker",
            daemon=True,
        ).start()
    else:
        def _watch_parent_exit() -> None:
            if sys.platform != "win32":
                return
            ppid = os.getppid()
            SYNCHRONIZE = 0x00100000
            INFINITE = 0xFFFFFFFF
            kernel32 = ctypes.windll.kernel32
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel32.WaitForSingleObject.restype = wintypes.DWORD
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            handle = kernel32.OpenProcess(SYNCHRONIZE, False, ppid)
            if not handle:
                return
            try:
                kernel32.WaitForSingleObject(handle, INFINITE)
                log.info("Parent process %d exited; shutting down Screen Pilot", ppid)
                bridge.sig_quit.emit()
                time.sleep(1.5)
                os._exit(0)
            finally:
                kernel32.CloseHandle(handle)

        def _mcp_worker() -> None:
            try:
                log.info("Starting MCP stdio server (dry_run=%s, dpi=%s)", dry_run, DPI_MODE)
                mcp.run(transport="stdio")
            except Exception as exc:
                log.exception("MCP server stopped with error: %s", exc)
            finally:
                bridge.sig_quit.emit()

        threading.Thread(target=_watch_parent_exit, name="parent-watchdog", daemon=True).start()
        threading.Thread(target=_mcp_worker, name="mcp-worker", daemon=True).start()

    exit_code = app.exec()
    key_guard.stop()

    if args.selftest:
        if selftest_outcome.get("ok"):
            log.info("SELFTEST PASSED: %s", selftest_outcome.get("info", ""))
            return 0
        log.error("SELFTEST FAILED: %s", selftest_outcome.get("errors"))
        return 1
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
