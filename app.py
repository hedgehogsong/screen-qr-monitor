"""Main desktop UI and application entry point for Real-Time Screen QR Monitor."""

from __future__ import annotations

import logging
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

from config import (
    APP_NAME,
    MATCH_TYPE_CONTAINS,
    MATCH_TYPE_EXACT,
    AppConfig,
    MutedRuleSnapshot,
    build_muted_snapshot,
    classify_codes_by_mute,
    ensure_working_dir,
    load_config,
    match_muted_rule,
    save_config,
)
from win_utils import (
    SingleInstanceGuard,
    copy_to_clipboard,
    enable_high_dpi_awareness,
    is_probably_url,
    open_url,
)

# 1. Switch CWD to script directory first so relative ASCII model paths always work
APP_DIR = ensure_working_dir()
# 2. Enable Windows Per-Monitor V2 DPI awareness before initializing Tk or mss
DPI_MODE = enable_high_dpi_awareness()

from PIL import ImageTk  # noqa: E402

from alarm import AlarmManager  # noqa: E402
from detector import QRDecoderEngine, ScreenMonitorWorker  # noqa: E402
from tray import TrayController, create_status_icon  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.FileHandler("qr_monitor.log", encoding="utf-8")],
)
logger = logging.getLogger("app")

ALARM_MODE_LABELS = {
    "continuous": "持续声音报警（约每2秒）",
    "once": "单次三声提示",
}
LABEL_TO_ALARM_MODE = {v: k for k, v in ALARM_MODE_LABELS.items()}

MONITOR_MODE_LABELS = {
    "primary": "仅主显示器（推荐）",
    "all": "全部显示器",
}
LABEL_TO_MONITOR_MODE = {v: k for k, v in MONITOR_MODE_LABELS.items()}

MATCH_TYPE_LABELS = {
    MATCH_TYPE_CONTAINS: "包含匹配",
    MATCH_TYPE_EXACT: "严格完全一致",
}


class MuteRulesDialog(tk.Toplevel):
    """Modal dialog for managing per-rule muted QR codes / URLs."""

    def __init__(
        self,
        parent: tk.Tk,
        config: AppConfig,
        on_rules_changed,
        highlight_pattern: str | None = None,
    ) -> None:
        super().__init__(parent)
        self._parent = parent
        self._config = config
        self._on_rules_changed = on_rules_changed
        self._iid_to_index: dict[str, int] = {}

        self.title("管理屏蔽链接")
        self.geometry("640x480")
        self.minsize(560, 420)
        self.configure(bg="#F3F4F6")
        self.transient(parent)
        self.grab_set()
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.bind("<Escape>", lambda e: self._close())

        self._build_ui()
        self._reload_tree(select_pattern=highlight_pattern)
        self._center_over_parent()

        if highlight_pattern:
            self._set_status(
                "已定位到命中的屏蔽规则，可双击切换匹配方式或删除",
                color="#2563EB",
            )
        else:
            self.pattern_entry.focus_set()

    def _center_over_parent(self) -> None:
        try:
            self.update_idletasks()
            px = self._parent.winfo_rootx()
            py = self._parent.winfo_rooty()
            pw = self._parent.winfo_width()
            ph = self._parent.winfo_height()
            w = self.winfo_width()
            h = self.winfo_height()
            if pw > 100 and ph > 100:
                x = max(0, px + (pw - w) // 2)
                y = max(0, py + (ph - h) // 2)
                self.geometry(f"+{x}+{y}")
        except Exception:
            pass

    def _build_ui(self) -> None:
        container = ttk.Frame(self, style="App.TFrame", padding=14)
        container.pack(fill=tk.BOTH, expand=True)

        # ---- 1. Add Rule Area ----
        add_frame = ttk.LabelFrame(container, text=" 添加 / 更新屏蔽规则 ", padding=(12, 8, 12, 10))
        add_frame.pack(fill=tk.X, pady=(0, 10))

        input_row = ttk.Frame(add_frame, style="App.TFrame")
        input_row.pack(fill=tk.X, pady=(0, 8))

        ttk.Label(input_row, text="链接 / 关键字：").pack(side=tk.LEFT)
        self.pattern_var = tk.StringVar(value="")
        self.pattern_entry = ttk.Entry(input_row, textvariable=self.pattern_var)
        self.pattern_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(4, 8))
        self.pattern_entry.bind("<Return>", lambda e: self._add_rule())

        self.add_btn = ttk.Button(input_row, text="添加", command=self._add_rule, width=9)
        self.add_btn.pack(side=tk.LEFT)

        mode_row = ttk.Frame(add_frame, style="App.TFrame")
        mode_row.pack(fill=tk.X)

        ttk.Label(mode_row, text="匹配方式：").pack(side=tk.LEFT)
        self.match_type_var = tk.StringVar(value=MATCH_TYPE_CONTAINS)
        ttk.Radiobutton(
            mode_row,
            text="包含匹配（忽略大小写）",
            value=MATCH_TYPE_CONTAINS,
            variable=self.match_type_var,
        ).pack(side=tk.LEFT, padx=(4, 16))
        ttk.Radiobutton(
            mode_row,
            text="严格完全一致（区分大小写）",
            value=MATCH_TYPE_EXACT,
            variable=self.match_type_var,
        ).pack(side=tk.LEFT)

        # ---- 2. Rules Table Area ----
        list_frame = ttk.LabelFrame(container, text=" 已配置的屏蔽规则 ", padding=(10, 8, 10, 8))
        list_frame.pack(fill=tk.BOTH, expand=True, pady=(0, 10))

        tree_wrap = ttk.Frame(list_frame, style="App.TFrame")
        tree_wrap.pack(fill=tk.BOTH, expand=True)

        self.rules_tree = ttk.Treeview(
            tree_wrap,
            columns=("match_type", "pattern"),
            show="headings",
            selectmode="extended",
        )
        self.rules_tree.heading("match_type", text="匹配方式", anchor=tk.CENTER)
        self.rules_tree.heading("pattern", text="链接 / 关键字（双击可切换匹配方式）", anchor=tk.W)
        self.rules_tree.column("match_type", width=120, minwidth=105, stretch=False, anchor=tk.CENTER)
        self.rules_tree.column("pattern", width=440, minwidth=220, stretch=True, anchor=tk.W)

        yscroll = ttk.Scrollbar(tree_wrap, orient=tk.VERTICAL, command=self.rules_tree.yview)
        self.rules_tree.configure(yscrollcommand=yscroll.set)
        self.rules_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        yscroll.pack(side=tk.RIGHT, fill=tk.Y)

        self.rules_tree.bind("<<TreeviewSelect>>", lambda e: self._update_action_buttons())
        self.rules_tree.bind("<Double-1>", lambda e: self._toggle_selected_match_type())
        self.rules_tree.bind("<Delete>", lambda e: self._delete_selected())

        # ---- 3. Action Buttons ----
        btn_row = ttk.Frame(container, style="App.TFrame")
        btn_row.pack(fill=tk.X, pady=(0, 8))

        self.toggle_mode_btn = ttk.Button(
            btn_row,
            text="切换匹配方式",
            command=self._toggle_selected_match_type,
            state=tk.DISABLED,
        )
        self.toggle_mode_btn.pack(side=tk.LEFT, padx=(0, 8))

        self.delete_btn = ttk.Button(
            btn_row,
            text="删除选中",
            command=self._delete_selected,
            state=tk.DISABLED,
        )
        self.delete_btn.pack(side=tk.LEFT, padx=(0, 8))

        self.clear_all_btn = ttk.Button(
            btn_row,
            text="清空全部",
            command=self._clear_all,
            state=tk.DISABLED,
        )
        self.clear_all_btn.pack(side=tk.LEFT)

        ttk.Button(btn_row, text="关闭", command=self._close, width=9).pack(side=tk.RIGHT)

        # ---- 4. Inline Feedback & Brief Explanation ----
        self.status_label = tk.Label(
            container,
            text="",
            bg="#F3F4F6",
            fg="#15803D",
            font=("Microsoft YaHei UI", 8),
            anchor=tk.W,
        )
        self.status_label.pack(fill=tk.X, pady=(0, 4))

        hint = tk.Label(
            container,
            text=(
                "说明：「包含匹配」忽略大小写，二维码内容包含关键字即静默记录不报警；"
                "「严格完全一致」去除首尾空白后区分大小写完全相等才屏蔽。"
                "规则仅保存在本地 config.json，重启后自动生效。"
            ),
            bg="#F3F4F6",
            fg="#6B7280",
            font=("Microsoft YaHei UI", 8),
            justify=tk.LEFT,
            wraplength=600,
            anchor=tk.W,
        )
        hint.pack(fill=tk.X)

    def _set_status(self, text: str, color: str = "#15803D") -> None:
        self.status_label.config(text=text, fg=color)

    def _reload_tree(self, select_pattern: str | None = None) -> None:
        for iid in self.rules_tree.get_children():
            self.rules_tree.delete(iid)
        self._iid_to_index.clear()

        target_iid: str | None = None
        for idx, rule in enumerate(self._config.muted_rules):
            mt_label = MATCH_TYPE_LABELS.get(rule["match_type"], MATCH_TYPE_LABELS[MATCH_TYPE_CONTAINS])
            iid = self.rules_tree.insert("", tk.END, values=(mt_label, rule["pattern"]))
            self._iid_to_index[iid] = idx
            if select_pattern is not None and rule["pattern"] == select_pattern:
                target_iid = iid

        if target_iid is not None:
            self.rules_tree.selection_set(target_iid)
            self.rules_tree.focus(target_iid)
            self.rules_tree.see(target_iid)

        self._update_action_buttons()

    def highlight_pattern(self, pattern: str) -> None:
        """Select and scroll to ``pattern`` if the dialog is already open."""
        self._reload_tree(select_pattern=pattern)
        self._set_status(
            "已定位到命中的屏蔽规则，可双击切换匹配方式或删除",
            color="#2563EB",
        )

    def _update_action_buttons(self) -> None:
        has_selection = bool(self.rules_tree.selection())
        has_rules = bool(self._config.muted_rules)
        self.toggle_mode_btn.config(state=tk.NORMAL if has_selection else tk.DISABLED)
        self.delete_btn.config(state=tk.NORMAL if has_selection else tk.DISABLED)
        self.clear_all_btn.config(state=tk.NORMAL if has_rules else tk.DISABLED)

    def _add_rule(self) -> None:
        pattern = self.pattern_var.get().strip()
        if not pattern:
            self._set_status("请输入需要屏蔽的链接或关键字", color="#D97706")
            self.pattern_entry.focus_set()
            return

        match_type = self.match_type_var.get()
        if match_type not in (MATCH_TYPE_CONTAINS, MATCH_TYPE_EXACT):
            match_type = MATCH_TYPE_CONTAINS

        updated_existing = False
        for rule in self._config.muted_rules:
            if rule["pattern"] == pattern:
                rule["match_type"] = match_type
                updated_existing = True
                break

        if not updated_existing:
            self._config.muted_rules.append({"pattern": pattern, "match_type": match_type})

        self._on_rules_changed()
        self._reload_tree(select_pattern=pattern)
        self.pattern_var.set("")
        self.pattern_entry.focus_set()

        mt_label = MATCH_TYPE_LABELS[match_type]
        if updated_existing:
            self._set_status(f"规则已存在，已更新匹配方式为「{mt_label}」并保存", color="#2563EB")
        else:
            self._set_status(f"已添加「{mt_label}」屏蔽规则并保存到本地", color="#15803D")

    def _toggle_selected_match_type(self) -> None:
        selection = self.rules_tree.selection()
        if not selection:
            return

        indices = [self._iid_to_index[iid] for iid in selection if iid in self._iid_to_index]
        if not indices:
            return

        first_pattern = self._config.muted_rules[indices[0]]["pattern"]
        for idx in indices:
            cur = self._config.muted_rules[idx]["match_type"]
            self._config.muted_rules[idx]["match_type"] = (
                MATCH_TYPE_EXACT if cur == MATCH_TYPE_CONTAINS else MATCH_TYPE_CONTAINS
            )

        self._on_rules_changed()
        self._reload_tree(select_pattern=first_pattern)
        if len(indices) == 1:
            new_label = MATCH_TYPE_LABELS[self._config.muted_rules[indices[0]]["match_type"]]
            self._set_status(f"已切换匹配方式为「{new_label}」并保存", color="#2563EB")
        else:
            self._set_status(f"已切换 {len(indices)} 条规则的匹配方式并保存", color="#2563EB")

    def _delete_selected(self) -> None:
        selection = self.rules_tree.selection()
        if not selection:
            return

        indices = sorted(
            {self._iid_to_index[iid] for iid in selection if iid in self._iid_to_index},
            reverse=True,
        )
        if not indices:
            return

        for idx in indices:
            del self._config.muted_rules[idx]

        self._on_rules_changed()
        self._reload_tree()
        self._set_status(f"已删除 {len(indices)} 条屏蔽规则并保存", color="#6B7280")

    def _clear_all(self) -> None:
        if not self._config.muted_rules:
            return
        confirmed = messagebox.askyesno(
            "确认清空",
            f"确定要清空全部 {len(self._config.muted_rules)} 条屏蔽规则吗？",
            parent=self,
        )
        if not confirmed:
            return

        self._config.muted_rules.clear()
        self._on_rules_changed()
        self._reload_tree()
        self._set_status("已清空全部屏蔽规则并保存", color="#6B7280")

    def _close(self) -> None:
        try:
            self.grab_release()
        except Exception:
            pass
        self.destroy()


class QRMonitorApp:
    """Clean Windows desktop GUI + system tray controller."""

    def __init__(self, root: tk.Tk, instance_guard: SingleInstanceGuard) -> None:
        self.root = root
        self._instance_guard = instance_guard
        self._closing = False
        self._notified_tray_once = False
        self._feedback_after_id: str | None = None

        self.config: AppConfig = load_config()
        self._muted_lock = threading.Lock()
        self._muted_snapshot: MutedRuleSnapshot = build_muted_snapshot(self.config.muted_rules)
        self._mute_dialog: MuteRulesDialog | None = None
        self.history_items: dict[str, tuple[str, str]] = {}  # treeview iid -> (time, raw content)

        # Core services
        self.decoder = QRDecoderEngine()
        self.alarm = AlarmManager(on_state_change=self._on_alarm_state_changed_bg)
        self.alarm.configure(
            mode=self.config.alarm_mode,
            repeat_interval=self.config.alarm_repeat_interval,
        )

        self.monitor = ScreenMonitorWorker(
            decoder=self.decoder,
            on_new_codes=self._on_new_codes_bg,
            on_stats=self._on_stats_bg,
            on_error=self._on_monitor_error_bg,
        )
        self.monitor.configure(
            scan_interval=self.config.scan_interval,
            disappear_seconds=self.config.disappear_seconds,
            monitor_mode=self.config.monitor_mode,
            high_accuracy=self.config.high_accuracy_mode,
        )

        self._window_icons: dict[str, ImageTk.PhotoImage] = {}

        # Setup UI and Tray
        self._setup_window()
        self._build_ui()
        self._sync_status_ui()

        self.tray = TrayController(
            on_show_window=lambda: self._schedule(self.show_window),
            on_toggle_monitor=lambda: self._schedule(self.toggle_monitoring),
            on_stop_alarm=lambda: self._schedule(self.stop_alarm),
            on_exit=lambda: self._schedule(self.exit_app),
            is_monitoring=lambda: self.monitor.is_monitoring,
            is_alarming=lambda: self.alarm.is_ringing,
        )
        self.tray.start(initial_state="paused")

    # ------------------------------------------------------------------
    # Thread-safe UI scheduling helper
    # ------------------------------------------------------------------
    def _schedule(self, fn, *args) -> None:
        if self._closing:
            return
        try:
            self.root.after(0, lambda: fn(*args) if not self._closing else None)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Window & UI construction
    # ------------------------------------------------------------------
    def _setup_window(self) -> None:
        self.root.title(APP_NAME)
        self.root.geometry("760x620")
        self.root.minsize(680, 540)
        self.root.configure(bg="#F3F4F6")

        # Keep clean native Windows ttk look
        style = ttk.Style(self.root)
        available = style.theme_names()
        for preferred in ("vista", "xpnative", "clam"):
            if preferred in available:
                style.theme_use(preferred)
                break

        default_font = ("Microsoft YaHei UI", 9)
        self.root.option_add("*Font", default_font)

        style.configure("App.TFrame", background="#F3F4F6")
        style.configure("Card.TFrame", background="#FFFFFF")
        style.configure("TLabelframe", background="#F3F4F6")
        style.configure(
            "TLabelframe.Label",
            background="#F3F4F6",
            foreground="#1F2937",
            font=("Microsoft YaHei UI", 9, "bold"),
        )
        style.configure("TLabel", background="#F3F4F6", foreground="#1F2937")
        style.configure("Card.TLabel", background="#FFFFFF", foreground="#1F2937")
        style.configure("Sub.TLabel", background="#FFFFFF", foreground="#6B7280")
        style.configure("TCheckbutton", background="#F3F4F6", foreground="#1F2937")
        style.configure("TRadiobutton", background="#F3F4F6", foreground="#1F2937")
        style.configure("Treeview", rowheight=26, font=("Microsoft YaHei UI", 9))
        style.configure("Treeview.Heading", font=("Microsoft YaHei UI", 9, "bold"))

        # Pre-render Tk window titlebar icons for each state
        for state in ("paused", "monitoring", "alarming"):
            self._window_icons[state] = ImageTk.PhotoImage(create_status_icon(state, 32))
        self.root.iconphoto(True, self._window_icons["paused"])

        # Clicking X minimizes to system tray instead of quitting
        self.root.protocol("WM_DELETE_WINDOW", self.hide_to_tray)

    def _build_ui(self) -> None:
        container = ttk.Frame(self.root, style="App.TFrame", padding=14)
        container.pack(fill=tk.BOTH, expand=True)

        # ---- 1. Top Status & Control Card ----
        card_outer = tk.Frame(
            container,
            bg="#FFFFFF",
            highlightbackground="#D1D5DB",
            highlightthickness=1,
            bd=0,
        )
        card_outer.pack(fill=tk.X, pady=(0, 12))

        card = tk.Frame(card_outer, bg="#FFFFFF", padx=16, pady=14)
        card.pack(fill=tk.X)

        left_status = tk.Frame(card, bg="#FFFFFF")
        left_status.pack(side=tk.LEFT, fill=tk.X, expand=True)

        top_line = tk.Frame(left_status, bg="#FFFFFF")
        top_line.pack(anchor=tk.W)

        self.status_dot = tk.Canvas(
            top_line, width=16, height=16, bg="#FFFFFF", highlightthickness=0
        )
        self.status_dot.pack(side=tk.LEFT, padx=(0, 8), pady=2)
        self._dot_oval = self.status_dot.create_oval(2, 2, 14, 14, fill="#64748B", outline="")

        self.status_label = tk.Label(
            top_line,
            text="已暂停",
            bg="#FFFFFF",
            fg="#334155",
            font=("Microsoft YaHei UI", 14, "bold"),
        )
        self.status_label.pack(side=tk.LEFT)

        self.stats_label = tk.Label(
            left_status,
            text="点击右侧“开始监控”或右键托盘图标即可启动实时扫描",
            bg="#FFFFFF",
            fg="#6B7280",
            font=("Microsoft YaHei UI", 9),
        )
        self.stats_label.pack(anchor=tk.W, pady=(4, 0))

        self.engine_label = tk.Label(
            left_status,
            text=f"识别引擎：{self.decoder.engine_status}  |  DPI：{DPI_MODE}",
            bg="#FFFFFF",
            fg="#9CA3AF",
            font=("Microsoft YaHei UI", 8),
        )
        self.engine_label.pack(anchor=tk.W, pady=(2, 0))

        right_btns = tk.Frame(card, bg="#FFFFFF")
        right_btns.pack(side=tk.RIGHT, padx=(12, 0))

        self.toggle_btn = tk.Button(
            right_btns,
            text="▶  开始监控",
            command=self.toggle_monitoring,
            bg="#16A34A",
            fg="#FFFFFF",
            activebackground="#15803D",
            activeforeground="#FFFFFF",
            relief=tk.FLAT,
            cursor="hand2",
            font=("Microsoft YaHei UI", 10, "bold"),
            padx=18,
            pady=9,
            bd=0,
        )
        self.toggle_btn.pack(side=tk.LEFT, padx=(0, 8))

        self.stop_alarm_btn = tk.Button(
            right_btns,
            text="停止报警",
            command=self.stop_alarm,
            bg="#E5E7EB",
            fg="#9CA3AF",
            activebackground="#B91C1C",
            activeforeground="#FFFFFF",
            disabledforeground="#9CA3AF",
            relief=tk.FLAT,
            font=("Microsoft YaHei UI", 10, "bold"),
            padx=14,
            pady=9,
            bd=0,
            state=tk.DISABLED,
        )
        self.stop_alarm_btn.pack(side=tk.LEFT)

        # ---- 2. Settings Panel ----
        settings_frame = ttk.LabelFrame(container, text=" 基础设置 ", padding=(12, 8, 12, 10))
        settings_frame.pack(fill=tk.X, pady=(0, 12))

        # Row 1: scan interval, disappear cooldown, monitor scope
        row1 = ttk.Frame(settings_frame, style="App.TFrame")
        row1.pack(fill=tk.X, pady=(0, 8))

        ttk.Label(row1, text="检测间隔(秒)：").pack(side=tk.LEFT)
        self.interval_var = tk.StringVar(value=f"{self.config.scan_interval:.1f}")
        self.interval_spin = ttk.Spinbox(
            row1,
            from_=0.2,
            to=10.0,
            increment=0.1,
            textvariable=self.interval_var,
            width=6,
            command=self._apply_settings,
        )
        self.interval_spin.pack(side=tk.LEFT, padx=(0, 16))
        self.interval_spin.bind("<Return>", lambda e: self._apply_settings())
        self.interval_spin.bind("<FocusOut>", lambda e: self._apply_settings())

        ttk.Label(row1, text="消失后重报冷却(秒)：").pack(side=tk.LEFT)
        self.cooldown_var = tk.StringVar(value=f"{self.config.disappear_seconds:.0f}")
        self.cooldown_spin = ttk.Spinbox(
            row1,
            from_=1,
            to=120,
            increment=1,
            textvariable=self.cooldown_var,
            width=6,
            command=self._apply_settings,
        )
        self.cooldown_spin.pack(side=tk.LEFT, padx=(0, 16))
        self.cooldown_spin.bind("<Return>", lambda e: self._apply_settings())
        self.cooldown_spin.bind("<FocusOut>", lambda e: self._apply_settings())

        ttk.Label(row1, text="监控范围：").pack(side=tk.LEFT)
        self.monitor_mode_var = tk.StringVar(
            value=MONITOR_MODE_LABELS.get(self.config.monitor_mode, MONITOR_MODE_LABELS["primary"])
        )
        self.monitor_combo = ttk.Combobox(
            row1,
            textvariable=self.monitor_mode_var,
            values=list(MONITOR_MODE_LABELS.values()),
            state="readonly",
            width=16,
        )
        self.monitor_combo.pack(side=tk.LEFT)
        self.monitor_combo.bind("<<ComboboxSelected>>", lambda e: self._apply_settings())

        # Row 2: alarm mode + test sound button
        row2 = ttk.Frame(settings_frame, style="App.TFrame")
        row2.pack(fill=tk.X, pady=(0, 8))

        ttk.Label(row2, text="声音报警模式：").pack(side=tk.LEFT)
        self.alarm_mode_var = tk.StringVar(
            value=ALARM_MODE_LABELS.get(self.config.alarm_mode, ALARM_MODE_LABELS["continuous"])
        )
        self.alarm_combo = ttk.Combobox(
            row2,
            textvariable=self.alarm_mode_var,
            values=list(ALARM_MODE_LABELS.values()),
            state="readonly",
            width=24,
        )
        self.alarm_combo.pack(side=tk.LEFT, padx=(0, 10))
        self.alarm_combo.bind("<<ComboboxSelected>>", lambda e: self._apply_settings())

        self.test_sound_btn = ttk.Button(
            row2, text="🔊 测试音效", command=self._test_sound, width=12
        )
        self.test_sound_btn.pack(side=tk.LEFT, padx=(0, 10))

        self.mute_rules_btn = ttk.Button(
            row2,
            text=self._mute_rules_button_text(),
            command=self.open_mute_rules_dialog,
        )
        self.mute_rules_btn.pack(side=tk.LEFT)

        # Row 3: toggles
        row3 = ttk.Frame(settings_frame, style="App.TFrame")
        row3.pack(fill=tk.X)

        self.auto_copy_var = tk.BooleanVar(value=self.config.auto_copy)
        ttk.Checkbutton(
            row3,
            text="识别到新二维码后自动复制到剪贴板",
            variable=self.auto_copy_var,
            command=self._apply_settings,
        ).pack(side=tk.LEFT, padx=(0, 20))

        self.high_acc_var = tk.BooleanVar(value=self.config.high_accuracy_mode)
        ttk.Checkbutton(
            row3,
            text="高精度增强（提升极小/浅色/彩色二维码检出率）",
            variable=self.high_acc_var,
            command=self._apply_settings,
        ).pack(side=tk.LEFT)

        # ---- 3. History List Panel ----
        history_frame = ttk.LabelFrame(container, text=" 历史识别列表 ", padding=(10, 8, 10, 10))
        history_frame.pack(fill=tk.BOTH, expand=True)

        tree_wrap = ttk.Frame(history_frame, style="App.TFrame")
        tree_wrap.pack(fill=tk.BOTH, expand=True)

        self.tree = ttk.Treeview(
            tree_wrap,
            columns=("time", "status", "content"),
            show="headings",
            selectmode="browse",
        )
        self.tree.heading("time", text="识别时间", anchor=tk.CENTER)
        self.tree.heading("status", text="状态", anchor=tk.CENTER)
        self.tree.heading("content", text="二维码内容（双击即可复制）", anchor=tk.W)
        self.tree.column("time", width=88, minwidth=78, stretch=False, anchor=tk.CENTER)
        self.tree.column("status", width=68, minwidth=58, stretch=False, anchor=tk.CENTER)
        self.tree.column("content", width=500, minwidth=240, stretch=True, anchor=tk.W)
        self.tree.tag_configure("muted", foreground="#9CA3AF")
        self.tree.tag_configure("normal", foreground="#1F2937")

        yscroll = ttk.Scrollbar(tree_wrap, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=yscroll.set)

        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        yscroll.pack(side=tk.RIGHT, fill=tk.Y)

        self.tree.bind("<<TreeviewSelect>>", lambda e: self._on_history_select())
        self.tree.bind("<Double-1>", lambda e: self.copy_selected())
        self.tree.bind("<Button-3>", self._show_tree_context_menu)

        # Selected full content preview (for very long URLs / multi-line QR payloads)
        preview_bar = ttk.Frame(history_frame, style="App.TFrame")
        preview_bar.pack(fill=tk.X, pady=(8, 6))
        ttk.Label(preview_bar, text="完整内容：").pack(side=tk.LEFT)
        self.preview_var = tk.StringVar(value="")
        self.preview_entry = ttk.Entry(
            preview_bar, textvariable=self.preview_var, state="readonly"
        )
        self.preview_entry.pack(side=tk.LEFT, fill=tk.X, expand=True)

        # Bottom action buttons + feedback bar
        actions = ttk.Frame(history_frame, style="App.TFrame")
        actions.pack(fill=tk.X)

        self.copy_btn = ttk.Button(
            actions, text="复制选中内容", command=self.copy_selected, state=tk.DISABLED
        )
        self.copy_btn.pack(side=tk.LEFT, padx=(0, 8))

        self.open_btn = ttk.Button(
            actions, text="一键打开链接", command=self.open_selected_url, state=tk.DISABLED
        )
        self.open_btn.pack(side=tk.LEFT, padx=(0, 8))

        self.clear_btn = ttk.Button(actions, text="清空列表", command=self.clear_history)
        self.clear_btn.pack(side=tk.LEFT)

        self.feedback_label = tk.Label(
            actions,
            text="提示：点击右上角关闭按钮将隐藏到右下角托盘继续运行",
            bg="#F3F4F6",
            fg="#6B7280",
            font=("Microsoft YaHei UI", 8),
        )
        self.feedback_label.pack(side=tk.RIGHT)

        # Right-click popup menu for history rows (indices preserved explicitly)
        self._menu_idx_open = 1
        self._menu_idx_mute = 3
        self._row_menu = tk.Menu(self.root, tearoff=0)
        self._row_menu.add_command(label="复制内容", command=self.copy_selected)
        self._row_menu.add_command(label="在浏览器中打开", command=self.open_selected_url)
        self._row_menu.add_separator()
        self._row_menu.add_command(
            label="屏蔽此链接（精确匹配）",
            command=self._quick_mute_selected_exact,
        )
        self._row_menu.add_separator()
        self._row_menu.add_command(label="删除此条记录", command=self._delete_selected_row)

    # ------------------------------------------------------------------
    # Status synchronization
    # ------------------------------------------------------------------
    def _current_visual_state(self) -> str:
        if self.alarm.is_ringing:
            return "alarming"
        if self.monitor.is_monitoring:
            return "monitoring"
        return "paused"

    def _sync_status_ui(self) -> None:
        state = self._current_visual_state()
        is_mon = self.monitor.is_monitoring
        is_ring = self.alarm.is_ringing

        if state == "alarming":
            self.status_dot.itemconfig(self._dot_oval, fill="#DC2626")
            self.status_label.config(text="检测到二维码 · 报警中", fg="#DC2626")
        elif state == "monitoring":
            self.status_dot.itemconfig(self._dot_oval, fill="#16A34A")
            self.status_label.config(text="监控中", fg="#15803D")
        else:
            self.status_dot.itemconfig(self._dot_oval, fill="#64748B")
            self.status_label.config(text="已暂停", fg="#334155")
            self.stats_label.config(
                text="当前未扫描屏幕 · 点击“开始监控”或右键托盘图标开启"
            )

        if is_mon:
            self.toggle_btn.config(
                text="⏸  暂停监控",
                bg="#D97706",
                activebackground="#B45309",
            )
        else:
            self.toggle_btn.config(
                text="▶  开始监控",
                bg="#16A34A",
                activebackground="#15803D",
            )

        if is_ring:
            self.stop_alarm_btn.config(
                state=tk.NORMAL,
                text="🔇 停止报警",
                bg="#DC2626",
                fg="#FFFFFF",
                cursor="hand2",
            )
        else:
            self.stop_alarm_btn.config(
                state=tk.DISABLED,
                text="停止报警",
                bg="#E5E7EB",
                fg="#9CA3AF",
                cursor="arrow",
            )

        try:
            self.root.iconphoto(True, self._window_icons[state])
        except Exception:
            pass

        if hasattr(self, "tray"):
            self.tray.update_state(state)

    def _set_feedback(self, text: str, color: str = "#15803D", reset_ms: int = 4000) -> None:
        if self._feedback_after_id is not None:
            try:
                self.root.after_cancel(self._feedback_after_id)
            except Exception:
                pass
            self._feedback_after_id = None

        self.feedback_label.config(text=text, fg=color)
        if reset_ms > 0:
            self._feedback_after_id = self.root.after(
                reset_ms,
                lambda: self.feedback_label.config(
                    text="提示：点击右上角关闭按钮将隐藏到右下角托盘继续运行",
                    fg="#6B7280",
                ),
            )

    # ------------------------------------------------------------------
    # Settings handlers
    # ------------------------------------------------------------------
    def _apply_settings(self) -> None:
        try:
            scan_interval = float(self.interval_var.get())
        except ValueError:
            scan_interval = self.config.scan_interval

        try:
            disappear_sec = float(self.cooldown_var.get())
        except ValueError:
            disappear_sec = self.config.disappear_seconds

        alarm_mode = LABEL_TO_ALARM_MODE.get(self.alarm_mode_var.get(), "continuous")
        monitor_mode = LABEL_TO_MONITOR_MODE.get(self.monitor_mode_var.get(), "primary")

        self.config.scan_interval = scan_interval
        self.config.disappear_seconds = disappear_sec
        self.config.alarm_mode = alarm_mode
        self.config.monitor_mode = monitor_mode
        self.config.auto_copy = bool(self.auto_copy_var.get())
        self.config.high_accuracy_mode = bool(self.high_acc_var.get())
        self.config.clamp()

        # Normalize displayed values after clamp
        self.interval_var.set(f"{self.config.scan_interval:.1f}")
        self.cooldown_var.set(f"{self.config.disappear_seconds:.0f}")

        self.monitor.configure(
            scan_interval=self.config.scan_interval,
            disappear_seconds=self.config.disappear_seconds,
            monitor_mode=self.config.monitor_mode,
            high_accuracy=self.config.high_accuracy_mode,
        )
        self.alarm.configure(
            mode=self.config.alarm_mode,
            repeat_interval=self.config.alarm_repeat_interval,
        )

        try:
            save_config(self.config)
        except Exception as exc:
            logger.warning("Failed to save config: %s", exc)

    def _test_sound(self) -> None:
        self._apply_settings()
        self.alarm.play_test_sound(self.config.alarm_mode)
        self._set_feedback("正在播放测试音效...", color="#2563EB", reset_ms=2500)

    # ------------------------------------------------------------------
    # Monitoring & Alarm actions
    # ------------------------------------------------------------------
    def toggle_monitoring(self) -> None:
        if self.monitor.is_monitoring:
            self.pause_monitoring()
        else:
            self.start_monitoring()

    def start_monitoring(self) -> None:
        self._apply_settings()
        self.monitor.start_monitoring()
        self._sync_status_ui()
        self._set_feedback("已开启实时屏幕二维码监控", color="#15803D")

    def pause_monitoring(self) -> None:
        self.monitor.pause_monitoring()
        self.alarm.stop()
        self._sync_status_ui()
        self._set_feedback("已暂停监控并停止报警", color="#6B7280")

    def stop_alarm(self) -> None:
        self.alarm.stop()
        self._sync_status_ui()
        self._set_feedback("已停止声音报警（同码在屏期间不重复报警）", color="#2563EB")

    # ------------------------------------------------------------------
    # Muted rules management (thread-safe snapshot + persistence)
    # ------------------------------------------------------------------
    def _mute_rules_button_text(self) -> str:
        return f"管理屏蔽链接 ({len(self.config.muted_rules)})"

    def _get_muted_snapshot(self) -> MutedRuleSnapshot:
        with self._muted_lock:
            return self._muted_snapshot

    def _refresh_muted_rules(self, *, save: bool = True) -> None:
        self.config.clamp()
        snapshot = build_muted_snapshot(self.config.muted_rules)
        with self._muted_lock:
            self._muted_snapshot = snapshot

        if hasattr(self, "mute_rules_btn"):
            self.mute_rules_btn.config(text=self._mute_rules_button_text())

        if save:
            try:
                save_config(self.config)
            except Exception as exc:
                logger.warning("Failed to save muted rules to config: %s", exc)

    def open_mute_rules_dialog(self, highlight_pattern: str | None = None) -> None:
        if self._mute_dialog is not None:
            try:
                if self._mute_dialog.winfo_exists():
                    self._mute_dialog.lift()
                    self._mute_dialog.focus_force()
                    if highlight_pattern:
                        self._mute_dialog.highlight_pattern(highlight_pattern)
                    return
            except Exception:
                self._mute_dialog = None

        self._mute_dialog = MuteRulesDialog(
            self.root,
            self.config,
            on_rules_changed=lambda: self._refresh_muted_rules(save=True),
            highlight_pattern=highlight_pattern,
        )

    def _quick_mute_selected_exact(self) -> None:
        content = self._get_selected_content()
        if content is None:
            return
        pattern = content.strip()
        if not pattern:
            return

        updated = False
        for rule in self.config.muted_rules:
            if rule["pattern"] == pattern:
                rule["match_type"] = MATCH_TYPE_EXACT
                updated = True
                break
        if not updated:
            self.config.muted_rules.append(
                {"pattern": pattern, "match_type": MATCH_TYPE_EXACT}
            )

        self._refresh_muted_rules(save=True)
        self._set_feedback("已加入精确屏蔽列表，后续再出现将静默记录不报警", color="#2563EB")

    def _quick_unmute_selected_exact(self) -> None:
        content = self._get_selected_content()
        if content is None:
            return
        pattern = content.strip()
        if not pattern:
            return

        before = len(self.config.muted_rules)
        self.config.muted_rules = [
            rule
            for rule in self.config.muted_rules
            if not (rule["match_type"] == MATCH_TYPE_EXACT and rule["pattern"] == pattern)
        ]
        if len(self.config.muted_rules) < before:
            self._refresh_muted_rules(save=True)
            self._set_feedback("已将该链接移出屏蔽列表", color="#15803D")

    # ------------------------------------------------------------------
    # Background worker callbacks (marshaled onto Tk main thread)
    # ------------------------------------------------------------------
    def _on_new_codes_bg(self, codes: list[str], timestamp_str: str) -> None:
        snapshot = self._get_muted_snapshot()
        classified, unmuted_codes, _muted_codes = classify_codes_by_mute(codes, snapshot)

        # Trigger sound only if at least one non-muted QR code is present;
        # never interrupt an existing ongoing alarm when a muted code appears.
        if unmuted_codes:
            self.alarm.trigger()

        self._schedule(self._handle_new_codes_ui, classified, timestamp_str)

    def _handle_new_codes_ui(
        self,
        classified: list[tuple[str, bool]],
        timestamp_str: str,
    ) -> None:
        copied = False
        latest_iid = None
        latest_unmuted_iid = None
        unmuted_codes: list[str] = []
        muted_count = 0

        for code, is_muted in classified:
            display = code.replace("\r\n", " ").replace("\n", " ")
            status_text = "已屏蔽" if is_muted else "正常"
            row_tag = "muted" if is_muted else "normal"
            iid = self.tree.insert(
                "",
                0,
                values=(timestamp_str, status_text, display),
                tags=(row_tag,),
            )
            # Store pure raw QR text so copy/preview/open are never polluted by status
            self.history_items[iid] = (timestamp_str, code)
            latest_iid = iid
            if is_muted:
                muted_count += 1
            else:
                unmuted_codes.append(code)
                latest_unmuted_iid = iid

        # Trim oldest history entries beyond max_history
        children = self.tree.get_children()
        if len(children) > self.config.max_history:
            for old_iid in children[self.config.max_history :]:
                self.tree.delete(old_iid)
                self.history_items.pop(old_iid, None)

        focus_iid = latest_unmuted_iid if latest_unmuted_iid is not None else latest_iid
        if focus_iid is not None:
            self.tree.selection_set(focus_iid)
            self.tree.see(focus_iid)
            self._on_history_select()

        # Clipboard isolation: never auto-copy muted QR codes
        if self.config.auto_copy and unmuted_codes:
            copied = copy_to_clipboard(unmuted_codes[-1])

        self._sync_status_ui()
        if unmuted_codes:
            muted_suffix = f"（另有 {muted_count} 条已屏蔽）" if muted_count > 0 else ""
            if copied:
                self._set_feedback(
                    f"[{timestamp_str}] 识别到新二维码{muted_suffix}，已自动复制到剪贴板！",
                    color="#DC2626",
                    reset_ms=6000,
                )
            else:
                self._set_feedback(
                    f"[{timestamp_str}] 识别到新二维码{muted_suffix}！",
                    color="#DC2626",
                    reset_ms=6000,
                )
        elif muted_count > 0:
            self._set_feedback(
                f"[{timestamp_str}] 识别到已屏蔽二维码，已静默记录（未报警）",
                color="#475569",
                reset_ms=5000,
            )

    def _on_alarm_state_changed_bg(self, active: bool) -> None:
        self._schedule(self._sync_status_ui)

    def _on_stats_bg(self, scan_ms: float, active_count: int, monitor_desc: str) -> None:
        self._schedule(self._update_stats_ui, scan_ms, active_count, monitor_desc)

    def _update_stats_ui(self, scan_ms: float, active_count: int, monitor_desc: str) -> None:
        if not self.monitor.is_monitoring:
            return
        in_screen_note = f"当前在屏二维码：{active_count} 个" if active_count > 0 else "屏幕暂无二维码"
        self.stats_label.config(
            text=f"{monitor_desc}  ·  单次耗时 {scan_ms:.0f} ms  ·  {in_screen_note}"
        )

    def _on_monitor_error_bg(self, err_msg: str) -> None:
        self._schedule(self._set_feedback, f"截屏/识别异常：{err_msg}", "#DC2626", 6000)

    # ------------------------------------------------------------------
    # History list actions
    # ------------------------------------------------------------------
    def _get_selected_content(self) -> str | None:
        sel = self.tree.selection()
        if not sel:
            return None
        item = self.history_items.get(sel[0])
        return item[1] if item else None

    def _on_history_select(self) -> None:
        content = self._get_selected_content()
        if content is None:
            self.preview_var.set("")
            self.copy_btn.config(state=tk.DISABLED)
            self.open_btn.config(state=tk.DISABLED)
            return

        self.preview_var.set(content.replace("\r\n", " ").replace("\n", " "))
        self.copy_btn.config(state=tk.NORMAL)
        self.open_btn.config(state=tk.NORMAL if is_probably_url(content) else tk.DISABLED)

    def copy_selected(self) -> None:
        content = self._get_selected_content()
        if content is None:
            return
        ok = copy_to_clipboard(content)
        if not ok:
            # Fallback to Tk clipboard
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(content)
                self.root.update_idletasks()
                ok = True
            except Exception:
                ok = False
        if ok:
            self._set_feedback("已复制选中内容到剪贴板", color="#15803D")
        else:
            self._set_feedback("复制到剪贴板失败，请重试", color="#DC2626")

    def open_selected_url(self) -> None:
        content = self._get_selected_content()
        if content is None:
            return
        if open_url(content):
            self._set_feedback("已在默认浏览器中打开链接", color="#2563EB")
        else:
            self._set_feedback("选中内容不是有效的 http/https 网址", color="#D97706")

    def _delete_selected_row(self) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        iid = sel[0]
        self.tree.delete(iid)
        self.history_items.pop(iid, None)
        self._on_history_select()

    def clear_history(self) -> None:
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        self.history_items.clear()
        self._on_history_select()
        self._set_feedback("已清空历史记录", color="#6B7280")

    def _show_tree_context_menu(self, event: tk.Event) -> None:
        row_id = self.tree.identify_row(event.y)
        if not row_id:
            return
        self.tree.selection_set(row_id)
        self._on_history_select()
        content = self._get_selected_content() or ""
        self._row_menu.entryconfig(
            self._menu_idx_open,
            state=tk.NORMAL if is_probably_url(content) else tk.DISABLED,
        )

        matched = match_muted_rule(content, self._get_muted_snapshot())
        if matched is None:
            self._row_menu.entryconfig(
                self._menu_idx_mute,
                label="屏蔽此链接（精确匹配）",
                command=self._quick_mute_selected_exact,
            )
        elif matched[1] == MATCH_TYPE_EXACT:
            self._row_menu.entryconfig(
                self._menu_idx_mute,
                label="移出屏蔽列表",
                command=self._quick_unmute_selected_exact,
            )
        else:
            matched_pattern = matched[0]
            self._row_menu.entryconfig(
                self._menu_idx_mute,
                label="管理命中的屏蔽规则...",
                command=lambda p=matched_pattern: self.open_mute_rules_dialog(highlight_pattern=p),
            )

        try:
            self._row_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self._row_menu.grab_release()

    # ------------------------------------------------------------------
    # Window hide / restore / exit
    # ------------------------------------------------------------------
    def hide_to_tray(self) -> None:
        self.root.withdraw()
        if not self._notified_tray_once:
            self._notified_tray_once = True
            self.tray.notify("已最小化到系统托盘，右键托盘图标可随时启停监控或彻底退出。")

    def show_window(self) -> None:
        self.root.deiconify()
        self.root.state("normal")
        self.root.lift()
        # Brief topmost toggle reliably brings window above other Windows apps
        self.root.attributes("-topmost", True)
        self.root.after(120, lambda: self.root.attributes("-topmost", False) if not self._closing else None)
        self.root.focus_force()

    def exit_app(self) -> None:
        if self._closing:
            return
        self._closing = True
        if self._mute_dialog is not None:
            try:
                if self._mute_dialog.winfo_exists():
                    self._mute_dialog.destroy()
            except Exception:
                pass
            self._mute_dialog = None
        try:
            self._apply_settings()
        except Exception:
            pass
        self.monitor.shutdown()
        self.alarm.shutdown()
        if hasattr(self, "tray"):
            self.tray.stop()
        self._instance_guard.release()
        try:
            self.root.quit()
            self.root.destroy()
        except Exception:
            pass


def main() -> int:
    guard = SingleInstanceGuard()
    if guard.already_running:
        tmp = tk.Tk()
        tmp.withdraw()
        messagebox.showinfo(
            APP_NAME,
            "程序已在后台运行，请点击右下角系统托盘图标打开主界面或右键控制。",
        )
        tmp.destroy()
        return 0

    root = tk.Tk()
    app = QRMonitorApp(root, guard)
    try:
        root.mainloop()
    finally:
        app.exit_app()
    return 0


if __name__ == "__main__":
    sys.exit(main())
