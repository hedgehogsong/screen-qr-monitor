"""Windows system tray icon and right-click menu controller."""

from __future__ import annotations

import threading
from typing import Callable

import pystray
from PIL import Image, ImageDraw

from config import APP_NAME


def create_status_icon(state: str, size: int = 64) -> Image.Image:
    """Render a crisp, high-contrast status icon for the window and system tray.

    Args:
        state: One of ``"paused"``, ``"monitoring"``, ``"alarming"``.
        size: Output icon width/height in pixels.
    """
    # Draw at 2x resolution and downsample with LANCZOS for crisp anti-aliased edges
    s = size * 2
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    palette = {
        "paused": ("#64748B", "#475569"),      # Slate gray
        "monitoring": ("#16A34A", "#15803D"),  # Emerald green
        "alarming": ("#DC2626", "#B91C1C"),    # Crimson red
    }
    fill_color, border_color = palette.get(state, palette["paused"])

    pad = int(s * 0.06)
    radius = int(s * 0.22)
    draw.rounded_rectangle(
        [pad, pad, s - pad, s - pad],
        radius=radius,
        fill=fill_color,
        outline=border_color,
        width=max(2, s // 32),
    )

    white = "#FFFFFF"

    def draw_finder(x0: int, y0: int, box: int) -> None:
        stroke = max(4, box // 5)
        draw.rectangle([x0, y0, x0 + box, y0 + box], outline=white, width=stroke)
        inner = max(4, box // 3)
        ix = x0 + (box - inner) // 2
        iy = y0 + (box - inner) // 2
        draw.rectangle([ix, iy, ix + inner, iy + inner], fill=white)

    if state == "alarming":
        # Bold white exclamation mark inside the crimson badge
        bar_w = int(s * 0.16)
        cx = s // 2
        draw.rounded_rectangle(
            [cx - bar_w // 2, int(s * 0.20), cx + bar_w // 2, int(s * 0.62)],
            radius=bar_w // 2,
            fill=white,
        )
        dot_r = int(s * 0.09)
        cy = int(s * 0.77)
        draw.ellipse([cx - dot_r, cy - dot_r, cx + dot_r, cy + dot_r], fill=white)
    elif state == "paused":
        # Three subtle QR corners + crisp center pause bars (||)
        m = int(s * 0.19)
        b = int(s * 0.22)
        draw_finder(m, m, b)
        draw_finder(s - m - b, m, b)
        draw_finder(m, s - m - b, b)
        # Pause bars at bottom-right
        bw = int(s * 0.085)
        gap = int(s * 0.06)
        top = int(s * 0.54)
        bot = int(s * 0.81)
        x1 = int(s * 0.56)
        x2 = x1 + bw + gap
        draw.rounded_rectangle([x1, top, x1 + bw, bot], radius=3, fill=white)
        draw.rounded_rectangle([x2, top, x2 + bw, bot], radius=3, fill=white)
    else:
        # Monitoring: three crisp QR finder patterns + active scanning block
        m = int(s * 0.19)
        b = int(s * 0.24)
        draw_finder(m, m, b)
        draw_finder(s - m - b, m, b)
        draw_finder(m, s - m - b, b)
        # Active data modules in bottom-right
        bx = int(s * 0.56)
        by = int(s * 0.56)
        u = int(s * 0.10)
        draw.rectangle([bx, by, bx + u, by + u], fill=white)
        draw.rectangle([bx + u + 4, by + u + 4, bx + 2 * u + 4, by + 2 * u + 4], fill=white)
        draw.rectangle([bx + u + 4, by, bx + 2 * u + 4, by + u], fill=white)

    return img.resize((size, size), Image.Resampling.LANCZOS)


class TrayController:
    """Manages the Windows notification area icon and context menu."""

    def __init__(
        self,
        *,
        on_show_window: Callable[[], None],
        on_toggle_monitor: Callable[[], None],
        on_stop_alarm: Callable[[], None],
        on_exit: Callable[[], None],
        is_monitoring: Callable[[], bool],
        is_alarming: Callable[[], bool],
    ) -> None:
        self._on_show_window = on_show_window
        self._on_toggle_monitor = on_toggle_monitor
        self._on_stop_alarm = on_stop_alarm
        self._on_exit = on_exit
        self._is_monitoring = is_monitoring
        self._is_alarming = is_alarming

        self._icons = {
            "paused": create_status_icon("paused", 64),
            "monitoring": create_status_icon("monitoring", 64),
            "alarming": create_status_icon("alarming", 64),
        }
        self._icon: pystray.Icon | None = None
        self._thread: threading.Thread | None = None

    def _build_menu(self) -> pystray.Menu:
        return pystray.Menu(
            pystray.MenuItem(
                "打开主界面",
                lambda icon, item: self._on_show_window(),
                default=True,
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                lambda item: "暂停实时识别" if self._is_monitoring() else "开启实时识别",
                lambda icon, item: self._on_toggle_monitor(),
            ),
            pystray.MenuItem(
                "停止报警",
                lambda icon, item: self._on_stop_alarm(),
                enabled=lambda item: self._is_alarming(),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "彻底退出",
                lambda icon, item: self._on_exit(),
            ),
        )

    def start(self, initial_state: str = "paused") -> None:
        self._icon = pystray.Icon(
            name="screen_qr_monitor",
            icon=self._icons.get(initial_state, self._icons["paused"]),
            title=self._title_for(initial_state),
            menu=self._build_menu(),
        )
        # Run in an explicit daemon thread so exit can never hang on a pystray shutdown race
        self._thread = threading.Thread(
            target=self._icon.run,
            name="SystemTrayWorker",
            daemon=True,
        )
        self._thread.start()

    def update_state(self, state: str) -> None:
        if self._icon is None:
            return
        try:
            self._icon.icon = self._icons.get(state, self._icons["paused"])
            self._icon.title = self._title_for(state)
            self._icon.update_menu()
        except Exception:
            pass

    def notify(self, message: str, title: str = APP_NAME) -> None:
        if self._icon is None:
            return
        try:
            self._icon.notify(message, title)
        except Exception:
            pass

    def stop(self) -> None:
        icon = self._icon
        self._icon = None
        if icon is None:
            return
        try:
            icon.visible = False
        except Exception:
            pass
        try:
            icon.stop()
        except Exception:
            pass

    @staticmethod
    def _title_for(state: str) -> str:
        if state == "alarming":
            return f"{APP_NAME} - 检测到二维码（报警中）"
        if state == "monitoring":
            return f"{APP_NAME} - 监控中"
        return f"{APP_NAME} - 已暂停"
