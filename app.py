"""Windows keyboard and mouse macro recorder with a small Tkinter UI."""

from __future__ import annotations

import json
import math
import os
import queue
import re
import sys
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from pynput import keyboard, mouse

try:
    from PIL import Image, ImageGrab
except ImportError:  # pragma: no cover - shown as a friendly UI error at runtime
    Image = None
    ImageGrab = None


APP_NAME = "键盘鼠标录制、回放与画面监控工具"
FILE_VERSION = 2
MIN_CLICK_RATE = 0.5
MAX_CLICK_RATE = 100.0
MIN_AUTO_KEY_INTERVAL = 0.1
MAX_AUTO_KEY_INTERVAL = 86400.0
RED_DETECT_CONFIRMATIONS = 2
RED_MISSING_CONFIRMATIONS = 5
RED_RECORD_TAIL_MS = 2000
RED_SCREENSHOT_INTERVAL = 8
HotkeyInput = keyboard.Key | keyboard.KeyCode | mouse.Button


@dataclass
class KeyEvent:
    delay: float
    action: str
    key_type: str
    value: str | int | None


@dataclass
class MouseEvent:
    delay: float
    action: str
    x: int
    y: int
    button: str | None = None


MacroEvent = KeyEvent | MouseEvent


@dataclass(frozen=True)
class Region:
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top


@dataclass
class RedPresenceFilter:
    """Debounce noisy screenshots without assuming that the dot stays still."""

    detect_confirmations: int = RED_DETECT_CONFIRMATIONS
    missing_confirmations: int = RED_MISSING_CONFIRMATIONS
    present: bool = False
    positive_frames: int = 0
    missing_frames: int = 0

    def update(self, detected: bool) -> tuple[bool, bool]:
        """Return the stable state and whether that state changed this frame."""
        previous = self.present
        if detected:
            self.positive_frames += 1
            self.missing_frames = 0
            if self.positive_frames >= self.detect_confirmations:
                self.present = True
        else:
            self.positive_frames = 0
            self.missing_frames += 1
            if self.missing_frames >= self.missing_confirmations:
                self.present = False
        return self.present, self.present != previous


def encode_key(key: keyboard.Key | keyboard.KeyCode) -> tuple[str, str | int | None]:
    if isinstance(key, keyboard.Key):
        return "special", key.name
    # A listener event normally includes the virtual-key code. Prefer it over
    # the translated character so playback reproduces the physical key (and
    # lets separately recorded Shift/Ctrl/Alt state determine the result).
    if key.vk is not None:
        return "vk", key.vk
    if key.char is not None:
        return "char", key.char
    return "vk", key.vk


def decode_key(event: KeyEvent) -> keyboard.Key | keyboard.KeyCode:
    if event.key_type == "special":
        try:
            return keyboard.Key[event.value]  # type: ignore[index]
        except (KeyError, TypeError) as exc:
            raise ValueError(f"未知特殊按键: {event.value}") from exc
    if event.key_type == "char":
        return keyboard.KeyCode.from_char(str(event.value))
    if event.key_type == "vk":
        return keyboard.KeyCode.from_vk(int(event.value))
    raise ValueError(f"未知按键类型: {event.key_type}")


def save_events(path: Path, events: list[MacroEvent]) -> None:
    serialized = []
    for item in events:
        data = asdict(item)
        data["device"] = "keyboard" if isinstance(item, KeyEvent) else "mouse"
        serialized.append(data)
    payload = {"version": FILE_VERSION, "events": serialized}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def load_events(path: Path) -> list[MacroEvent]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("不是受支持的键盘鼠标录制文件")
    version = payload.get("version")
    if version not in {1, FILE_VERSION} or not isinstance(payload.get("events"), list):
        raise ValueError("不是受支持的键盘鼠标录制文件")
    events: list[MacroEvent] = []
    for data in payload["events"]:
        if not isinstance(data, dict):
            raise ValueError("录制文件中包含无效事件")
        item = dict(data)
        device = item.pop("device", "keyboard" if version == 1 else None)
        if device == "keyboard":
            events.append(KeyEvent(**item))
        elif device == "mouse":
            events.append(MouseEvent(**item))
        else:
            raise ValueError("录制文件中包含未知设备事件")
    for item in events:
        if not math.isfinite(item.delay) or item.delay < 0:
            raise ValueError("录制文件中包含无效事件")
        if isinstance(item, KeyEvent):
            if item.action not in {"press", "release"}:
                raise ValueError("录制文件中包含无效键盘事件")
            decode_key(item)
        elif (item.action not in {"move", "press", "release"}
              or (item.action == "move" and item.button is not None)
              or (item.action != "move" and item.button not in {"left", "middle", "right"})):
            raise ValueError("录制文件中包含无效鼠标事件")
    return events


def parse_click_rate(value: str) -> float:
    """Validate clicks per second separately from the Tk user interface."""
    try:
        rate = float(value)
    except ValueError as exc:
        raise ValueError("连点频率必须是数字") from exc
    if not MIN_CLICK_RATE <= rate <= MAX_CLICK_RATE:
        raise ValueError(f"连点频率必须在 {MIN_CLICK_RATE:g} 到 {MAX_CLICK_RATE:g} 次/秒之间")
    return rate


def program_directory() -> Path:
    """Return the directory containing the script or packaged executable."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def configuration_path() -> Path:
    base = os.environ.get("APPDATA") if sys.platform == "win32" else os.environ.get("XDG_CONFIG_HOME")
    return (Path(base) if base else Path.home() / ".config") / "KeyStrokeRecorder" / "settings.json"


def save_configuration(path: Path, settings: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def encode_config_key(key: HotkeyInput) -> dict:
    if isinstance(key, mouse.Button):
        return {"device": "mouse", "name": key.name}
    key_type, value = encode_key(key)
    return {"device": "keyboard", "key_type": key_type, "value": value}


def decode_config_key(data: dict) -> HotkeyInput:
    if data["device"] == "mouse":
        return mouse.Button[data["name"]]
    if data["device"] != "keyboard":
        raise ValueError("未知配置按键设备")
    return decode_key(KeyEvent(0, "press", data["key_type"], data["value"]))


def save_red_detection_screenshot(image, directory: Path | None = None,
                                  captured_at: datetime | None = None) -> Path:
    """Save the monitored region that caused the close action."""
    return save_monitor_screenshot(image, "red_dot_detection", directory or program_directory(), captured_at)


def save_monitor_screenshot(image, source: str, directory: Path,
                            captured_at: datetime | None = None) -> Path:
    """Write a PNG named for its trigger, creating the destination if necessary."""
    destination = Path(directory)
    destination.mkdir(parents=True, exist_ok=True)
    timestamp = (captured_at or datetime.now()).strftime("%Y%m%d_%H%M%S_%f")
    path = destination / f"{source}_{timestamp}.png"
    image.save(path, format="PNG")
    return path


def visual_signature(image, size: tuple[int, int] = (48, 16)) -> tuple[bytes, int]:
    """Return a compact signature and the number of yellow pixels in an image.

    The luminance portion catches changed digits while the yellow mask catches a
    moving/shrinking progress bar.  Coarse quantisation ignores tiny capture and
    anti-aliasing fluctuations without requiring an OCR runtime.
    """
    rgb = image.convert("RGB")
    yellow_count = sum(
        1 for red, green, blue in rgb.getdata()
        if red >= 150 and green >= 110 and red + green >= 330
        and blue <= 120 and min(red, green) - blue >= 55
    )
    resampling = getattr(getattr(Image, "Resampling", None), "BILINEAR", 2)
    small = rgb.resize(size, resampling)
    values = bytearray()
    for red, green, blue in small.getdata():
        luminance = (red * 3 + green * 6 + blue) // 10
        yellow = red >= 150 and green >= 110 and blue <= 120 and min(red, green) - blue >= 55
        values.append((luminance // 16) | (0x10 if yellow else 0))
    return bytes(values), yellow_count


def signature_difference(first: bytes, second: bytes) -> float:
    """Return the fraction of signature cells whose visual value changed."""
    if len(first) != len(second) or not first:
        return 1.0
    return sum(left != right for left, right in zip(first, second)) / len(first)


def parse_hotkey(value: str) -> frozenset[keyboard.Key | keyboard.KeyCode]:
    """Parse pynput's portable hotkey syntax and reserve F8 for emergency stop."""
    try:
        keys = frozenset(keyboard.HotKey.parse(value.strip().lower()))
    except (ValueError, TypeError) as exc:
        raise ValueError("热键格式无效，例如：<f6> 或 <ctrl>+<alt>+c") from exc
    if not keys:
        raise ValueError("热键不能为空")
    if keyboard.Key.f8 in keys:
        raise ValueError("F8 是紧急停止键，请选择其他热键")
    return keys


def format_hotkey(keys: frozenset[HotkeyInput]) -> str:
    """Return a readable label for a hotkey captured from input devices."""
    labels: list[str] = []
    for key in sorted(keys, key=str):
        if isinstance(key, keyboard.Key):
            labels.append(key.name.upper())
        elif isinstance(key, mouse.Button):
            labels.append({
                mouse.Button.left: "鼠标左键",
                mouse.Button.middle: "鼠标中键",
                mouse.Button.right: "鼠标右键",
            }.get(key, str(key).removeprefix("Button.")))
        else:
            labels.append(key.char.upper() if key.char else f"VK {key.vk}")
    return " + ".join(labels)


def play_notification_sound(root: tk.Misc) -> None:
    try:
        import winsound
        winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
    except (ImportError, RuntimeError):  # pragma: no cover - Windows normally supplies winsound
        root.bell()


def fit_window_geometry(root: tk.Tk, geometry: str | None = None) -> None:
    """Keep both new and restored windows inside the current desktop work area."""
    match = re.fullmatch(r"(\d+)x(\d+)([+-]\d+)?([+-]\d+)?", geometry or "720x500")
    if not match:
        match = re.fullmatch(r"(\d+)x(\d+)([+-]\d+)?([+-]\d+)?", "720x500")
    width, height = int(match[1]), int(match[2])
    left, top = 0, 0
    right, bottom = root.winfo_screenwidth(), root.winfo_screenheight()
    x, y = int(match[3] or 20), int(match[4] or 20)
    if match[3] and match[3].startswith("-"):
        x = right - width + x
    if match[4] and match[4].startswith("-"):
        y = bottom - height + y
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            class MonitorInfo(ctypes.Structure):
                _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                            ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]

            user32 = ctypes.windll.user32
            user32.MonitorFromRect.restype = wintypes.HANDLE
            user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MonitorInfo)]
            desired = wintypes.RECT(x, y, x + width, y + height)
            monitor = user32.MonitorFromRect(ctypes.byref(desired), 2)
            info = MonitorInfo()
            info.cbSize = ctypes.sizeof(info)
            if user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
                left, top, right, bottom = (info.rcWork.left, info.rcWork.top,
                                            info.rcWork.right, info.rcWork.bottom)
        except (AttributeError, OSError):
            pass
    # Leave room for the window border and title bar, including desktop scaling.
    margin_x = max(16, int(root.winfo_fpixels("0.17i")))
    margin_y = max(48, int(root.winfo_fpixels("0.5i")))
    available_width = max(1, right - left - margin_x)
    available_height = max(1, bottom - top - margin_y)
    width = min(max(480, width), available_width)
    height = min(max(320, height), available_height)
    x = min(max(left, x), right - width - margin_x)
    y = min(max(top, y), bottom - height - margin_y)
    root.minsize(min(480, available_width), min(320, available_height))
    # Tk treats negative positions as distances from the far edge. Calculate
    # offsets so monitors to the left/above the primary display remain usable.
    x_position = f"+{x}" if x >= 0 else f"-{root.winfo_screenwidth() - x - width}"
    y_position = f"+{y}" if y >= 0 else f"-{root.winfo_screenheight() - y - height}"
    root.geometry(f"{width}x{height}{x_position}{y_position}")


class ScrollableFrame(ttk.Frame):
    """Allow every settings page to remain reachable on small displays."""

    def __init__(self, parent: tk.Misc) -> None:
        super().__init__(parent)
        self.canvas = tk.Canvas(self, highlightthickness=0, borderwidth=0)
        vertical = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        horizontal = ttk.Scrollbar(self, orient="horizontal", command=self.canvas.xview)
        self.canvas.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        self.rowconfigure(0, weight=1)
        self.columnconfigure(0, weight=1)
        self.content = ttk.Frame(self.canvas, padding=4)
        self.window = self.canvas.create_window(0, 0, window=self.content, anchor="nw")
        self.content.bind("<Configure>", self._resize)
        self.canvas.bind("<Configure>", self._resize)
        # Bind at the toplevel, but handle only events belonging to this page.
        self.winfo_toplevel().bind("<MouseWheel>", self._mousewheel, add="+")
        self.winfo_toplevel().bind("<Button-4>", self._mousewheel, add="+")
        self.winfo_toplevel().bind("<Button-5>", self._mousewheel, add="+")

    def _resize(self, _event=None) -> None:
        self.canvas.itemconfigure(self.window, width=max(self.canvas.winfo_width(), self.content.winfo_reqwidth()))
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _mousewheel(self, event) -> None:
        widget = event.widget
        while widget is not None and widget is not self:
            widget = getattr(widget, "master", None)
        if widget is self:
            direction = -1 if getattr(event, "num", None) == 4 or event.delta > 0 else 1
            self.canvas.yview_scroll(direction * 3, "units")


def ui_dispatcher(root: tk.Misc):
    """Only the Tk thread may enter Tcl, including to call after() itself."""
    pending = queue.SimpleQueue()

    def drain() -> None:
        root.after(8, drain)
        # Bound each batch so high-frequency mouse events can't starve Tk.
        for _ in range(128):
            try:
                callback = pending.get_nowait()
            except queue.Empty:
                break
            callback()

    root.after(8, drain)
    return pending.put


class PlaybackClock:
    """Schedule normal tasks in elapsed *active* time, red macros in real time."""

    def __init__(self) -> None:
        # The deadline check and a single input event are atomic with respect to
        # pause/stop. Never hold this lock while waiting for the Tk thread.
        self.changed = threading.Condition()
        self.paused_at: float | None = None
        self.paused_total = 0.0

    def now(self) -> float:
        with self.changed:
            now = self.paused_at if self.paused_at is not None else time.perf_counter()
            return now - self.paused_total

    def pause(self) -> None:
        with self.changed:
            if self.paused_at is None:
                self.paused_at = time.perf_counter()
                self.changed.notify_all()

    def resume(self) -> None:
        with self.changed:
            if self.paused_at is not None:
                self.paused_total += time.perf_counter() - self.paused_at
                self.paused_at = None
                self.changed.notify_all()

    def cancel(self, stop: threading.Event) -> None:
        with self.changed:
            stop.set()
            self.changed.notify_all()

    def run_at(self, deadline: float, stop: threading.Event, action, *, red: bool = False) -> bool:
        with self.changed:
            while not stop.is_set():
                if not red and self.paused_at is not None:
                    self.changed.wait()
                    continue
                remaining = deadline - (time.perf_counter() if red else self.now())
                if remaining <= 0:
                    action()
                    return True
                self.changed.wait(remaining)
            return False


class MacroOutput:
    """Track inputs owned by one macro, including across a red-dot interruption."""

    def __init__(self) -> None:
        self.keyboard = keyboard.Controller()
        self.mouse = mouse.Controller()
        self.held: dict[HotkeyInput, None] = {}
        self.suspended: tuple[HotkeyInput, ...] = ()

    def _controller(self, key: HotkeyInput):
        return self.mouse if isinstance(key, mouse.Button) else self.keyboard

    def send(self, event: MacroEvent) -> None:
        if isinstance(event, MouseEvent):
            self.mouse.position = (event.x, event.y)
            if event.action == "move":
                return
            key = mouse.Button[event.button]
        else:
            key = decode_key(event)
        if event.action == "press":
            self._controller(key).press(key)
            self.held[key] = None
        else:
            self._controller(key).release(key)
            self.held.pop(key, None)

    def release_all(self) -> None:
        for key in reversed(tuple(self.held)):
            try:
                self._controller(key).release(key)
            except Exception:
                continue  # Try the other held inputs even if one release fails.
            del self.held[key]

    def suspend(self) -> None:
        self.suspended = tuple(self.held)
        self.release_all()
        if self.held:
            raise RuntimeError("无法释放常规回放中按住的键或鼠标按钮。")

    def restore(self) -> None:
        for key in self.suspended:
            self._controller(key).press(key)
            self.held[key] = None
        self.suspended = ()

    def play_round(self, events: list[MacroEvent], clock: PlaybackClock, stop: threading.Event,
                   *, red: bool = False) -> bool:
        deadline = time.perf_counter() if red else clock.now()
        for event in events:
            deadline += event.delay
            if not clock.run_at(deadline, stop, lambda: self.send(event), red=red):
                return False
        return True


class MacroApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.post = ui_dispatcher(root)
        self.events: list[MacroEvent] = []
        self.file_path: Path | None = None
        self.recording = False
        self.playing = False
        self.record_listener: keyboard.Listener | None = None
        self.mouse_record_listener: mouse.Listener | None = None
        self.last_event_at = 0.0
        self.capture_lock = threading.Lock()
        self.clock = PlaybackClock()
        self.normal_output: MacroOutput | None = None
        self.red_output: MacroOutput | None = None
        self.resume_position: tuple[int, int] | None = None
        self.red_events: list[MacroEvent] = []
        self.red_file_path: Path | None = None
        self.red_enabled = tk.BooleanVar(value=False)
        self.red_trigger_minutes = tk.StringVar(value="6")
        self.red_trigger_count = tk.StringVar(value="3")
        self.recording_red = False
        self.record_stop_timer: str | None = None
        self.record_deadline: float | None = None
        self.red_playing = False
        self.red_present = False
        self.stop_red = threading.Event()
        self.stop_playback = threading.Event()
        self.clicking = False
        self.stop_clicking = threading.Event()
        self.click_hotkey: frozenset[HotkeyInput] = frozenset({keyboard.Key.f6})
        self.hotkey_pressed: set[HotkeyInput] = set()
        self.hotkey_armed = True
        self.f8_down = False
        self.capturing_hotkey = False
        self.hotkey_capture_started = False
        self.hotkey_capture_keys: set[HotkeyInput] = set()
        self.auto_key_slots: list[dict[str, object]] = []
        self.capturing_auto_key: int | None = None

        root.title(APP_NAME)
        fit_window_geometry(root)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self._build_ui()
        self._restore_configuration()
        self._red_state_changed()

        # F8 starts playback while idle and remains an emergency stop while a
        # task is running, even when another program has focus.
        self.hotkey_listener = keyboard.Listener(on_press=self._global_key_press, on_release=self._global_key_release)
        self.hotkey_listener.daemon = True
        self.hotkey_listener.start()
        self.mouse_hotkey_listener = mouse.Listener(
            on_click=self._global_mouse_click,
        )
        self.mouse_hotkey_listener.daemon = True
        self.mouse_hotkey_listener.start()

    def _build_ui(self) -> None:
        notebook = ttk.Notebook(self.root)
        self.notebook = notebook
        notebook.pack(fill="both", expand=True, padx=3, pady=3)
        pages = [ScrollableFrame(notebook) for _ in range(4)]
        outer, monitor_tab, yellow_tab, screenshot_tab = [page.content for page in pages]
        for page, title in zip(pages, ("宏与自动操作", "红点监控", "黄色进度监控", "屏幕截图")):
            notebook.add(page, text=title)
        self.screenshot_panel = ScreenshotPanel(screenshot_tab)
        self.red_monitor = RedMonitorPanel(monitor_tab, on_close_trigger=self.stop_all,
                                          on_before_close=self.screenshot_panel.capture_trigger,
                                          on_periodic_capture=self.screenshot_panel.capture_trigger,
                                          on_state_change=self._red_state_changed,
                                          on_presence_change=self._red_presence_changed,
                                          on_stop=self._stop_red_playback,
                                          validate_start=self._validate_red_start, post=self.post)
        self._build_red_controls(self.red_monitor.macro_frame)
        self.yellow_monitor = YellowStabilityMonitorPanel(yellow_tab, on_close_trigger=self.stop_all,
                                          on_before_close=self.screenshot_panel.capture_trigger,
                                          on_state_change=self._refresh_monitor_status, post=self.post)

        ttk.Label(outer, text="空闲时 F8 运行录制；运行中 F8 停止全部任务。", foreground="#555").pack(anchor="w", pady=(0, 3))

        feature_tabs = ttk.Notebook(outer)
        self.feature_tabs = feature_tabs
        feature_tabs.pack(fill="both", expand=True)
        macro_tab = ttk.Frame(feature_tabs, padding=4)
        click_tab = ttk.Frame(feature_tabs, padding=4)
        auto_tab = ttk.Frame(feature_tabs, padding=4)
        feature_tabs.add(macro_tab, text="录制 / 回放")
        feature_tabs.add(click_tab, text="鼠标连点")
        feature_tabs.add(auto_tab, text="定时按键")

        record_box = ttk.LabelFrame(macro_tab, text="录制", padding=4)
        record_box.pack(fill="x")
        self.record_button = ttk.Button(record_box, text="开始录制", command=self.toggle_recording)
        self.record_button.pack(side="left")
        self.save_button = ttk.Button(record_box, text="保存录制…", command=self.save, state="disabled")
        self.save_button.pack(side="left", padx=8)
        self.event_label = ttk.Label(record_box, text="尚未录制")
        self.event_label.pack(side="left", padx=10)

        play_box = ttk.LabelFrame(macro_tab, text="回放", padding=4)
        play_box.pack(fill="x", pady=(4, 0))
        self.open_button = ttk.Button(play_box, text="选择录制文件…", command=self.open_file)
        self.open_button.grid(row=0, column=0, padx=(0, 8))
        self.path_label = ttk.Label(play_box, text="未选择文件", wraplength=360)
        self.path_label.grid(row=0, column=1, columnspan=4, sticky="w")
        ttk.Label(play_box, text="循环方式：").grid(row=1, column=0, sticky="e", pady=(5, 0))
        self.loop_mode = tk.StringVar(value="count")
        ttk.Radiobutton(play_box, text="指定次数", variable=self.loop_mode, value="count", command=self._mode_changed).grid(row=1, column=1, pady=(5, 0))
        self.count_var = tk.StringVar(value="1")
        self.count_spin = ttk.Spinbox(play_box, from_=1, to=9999, width=7, textvariable=self.count_var)
        self.count_spin.grid(row=1, column=2, pady=(5, 0), padx=(4, 6))
        ttk.Radiobutton(play_box, text="一直循环", variable=self.loop_mode, value="forever", command=self._mode_changed).grid(row=1, column=3, pady=(5, 0))
        controls = ttk.Frame(play_box)
        controls.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(6, 0))
        self.play_button = ttk.Button(controls, text="开始运行", command=self.toggle_playback, state="disabled")
        self.play_button.pack(side="left")
        self.combined_run_button = ttk.Button(controls, text="运行录制并启动监控", command=self.start_with_monitors,
                                              state="disabled")
        self.combined_run_button.pack(side="left", padx=5)
        indicators = ttk.Frame(play_box)
        indicators.grid(row=3, column=0, columnspan=4, sticky="w", pady=(4, 0))
        self.run_red_monitor = tk.BooleanVar(value=True)
        self.run_yellow_monitor = tk.BooleanVar(value=True)
        ttk.Checkbutton(indicators, text="联动红点", variable=self.run_red_monitor).pack(side="left")
        self.red_monitor_indicator = ttk.Label(indicators, text="红点：未设置", foreground="#777")
        self.red_monitor_indicator.pack(side="left", padx=(0, 10))
        ttk.Checkbutton(indicators, text="联动黄色", variable=self.run_yellow_monitor).pack(side="left")
        self.yellow_monitor_indicator = ttk.Label(indicators, text="黄色：未设置", foreground="#777")
        self.yellow_monitor_indicator.pack(side="left")
        play_box.columnconfigure(1, weight=1)

        click_box = ttk.LabelFrame(click_tab, text="鼠标连点", padding=8)
        click_box.pack(fill="x")
        ttk.Label(click_box, text="频率（次/秒）：").grid(row=0, column=0, sticky="e")
        self.click_rate_var = tk.StringVar(value="10")
        ttk.Spinbox(click_box, from_=MIN_CLICK_RATE, to=MAX_CLICK_RATE, increment=0.5, width=8,
                    textvariable=self.click_rate_var).grid(row=0, column=1, sticky="w")
        ttk.Label(click_box, text="开关热键：").grid(row=0, column=2, sticky="e", padx=(18, 0))
        self.click_hotkey_var = tk.StringVar(value=format_hotkey(self.click_hotkey))
        ttk.Label(click_box, width=18, textvariable=self.click_hotkey_var, relief="sunken", padding=(5, 3)).grid(
            row=0, column=3, sticky="ew")
        self.capture_hotkey_button = ttk.Button(click_box, text="设置热键", command=self.start_hotkey_capture)
        self.capture_hotkey_button.grid(row=0, column=4, padx=(8, 0))
        ttk.Label(click_box, text="点击“设置热键”后，按下键盘按键、组合键或鼠标键", foreground="#666").grid(
            row=1, column=0, columnspan=5, sticky="w", pady=(6, 0))
        self.click_button = ttk.Button(click_box, text="开始连点", command=self.toggle_clicking)
        self.click_button.grid(row=2, column=0, columnspan=5, sticky="ew", pady=(10, 0))
        click_box.columnconfigure(3, weight=1)

        auto_box = ttk.LabelFrame(auto_tab, text="定时按键（最多 5 个，可同时运行）", padding=8)
        auto_box.pack(fill="x")
        ttk.Label(auto_box, text="按键").grid(row=0, column=0)
        ttk.Label(auto_box, text="间隔（秒）").grid(row=0, column=2)
        for index in range(5):
            key_var = tk.StringVar(value="未设置")
            interval_var = tk.StringVar(value="10")
            stop_event = threading.Event()
            slot: dict[str, object] = {
                "key": None, "key_var": key_var, "interval_var": interval_var,
                "stop_event": stop_event, "running": False,
            }
            self.auto_key_slots.append(slot)
            ttk.Label(auto_box, text=f"{index + 1}.").grid(row=index + 1, column=0, sticky="e", pady=3)
            ttk.Label(auto_box, width=14, textvariable=key_var, relief="sunken", padding=(5, 3)).grid(
                row=index + 1, column=1, sticky="ew", padx=(4, 8), pady=3)
            ttk.Entry(auto_box, width=10, textvariable=interval_var).grid(row=index + 1, column=2, pady=3)
            ttk.Button(auto_box, text="录入按键", command=lambda i=index: self.start_auto_key_capture(i)).grid(
                row=index + 1, column=3, padx=8, pady=3)
            button = ttk.Button(auto_box, text="开始", command=lambda i=index: self.toggle_auto_key(i))
            button.grid(row=index + 1, column=4, pady=3)
            slot["button"] = button
        ttk.Label(auto_box, text="每项会等待设定间隔后按一次键；F8 可停止全部任务。", foreground="#666").grid(
            row=6, column=0, columnspan=5, sticky="w", pady=(5, 0))
        auto_box.columnconfigure(1, weight=1)

        status_box = ttk.Frame(outer, padding=(4, 5, 4, 0))
        status_box.pack(fill="x")
        self.status = tk.StringVar(value="就绪")
        ttk.Label(status_box, textvariable=self.status, wraplength=570).pack(anchor="w")
        self.progress = ttk.Progressbar(status_box, mode="indeterminate")
        self.progress.pack(fill="x", pady=(4, 0))

    def _build_red_controls(self, frame: ttk.LabelFrame) -> None:
        self.red_check = ttk.Checkbutton(frame, text="检测到红点时循环播放专属录制", variable=self.red_enabled)
        self.red_check.pack(anchor="w")
        limit = ttk.Frame(frame)
        limit.pack(anchor="w", pady=(2, 0))
        ttk.Label(limit, text="专属回放在").pack(side="left")
        self.trigger_minutes_entry = ttk.Entry(limit, width=5, textvariable=self.red_trigger_minutes)
        self.trigger_minutes_entry.pack(side="left", padx=3)
        ttk.Label(limit, text="分钟内触发").pack(side="left")
        self.trigger_count_entry = ttk.Entry(limit, width=4, textvariable=self.red_trigger_count)
        self.trigger_count_entry.pack(side="left", padx=3)
        ttk.Label(limit, text="次时关闭窗口（0 次停用）").pack(side="left")
        ttk.Label(frame, text="暂停常规回放、连点和定时按键。红点消失后播完当前轮再继续原任务。",
                  foreground="#555", wraplength=440).pack(anchor="w")
        buttons = ttk.Frame(frame)
        buttons.pack(anchor="w", pady=3)
        self.red_record_button = ttk.Button(buttons, text="开始录制", command=lambda: self.toggle_recording(red=True))
        self.red_save_button = ttk.Button(buttons, text="保存录制…", command=lambda: self.save(red=True))
        self.red_open_button = ttk.Button(buttons, text="选择录制文件…", command=lambda: self.open_file(red=True))
        self.red_preview_button = ttk.Button(buttons, text="试播一次", command=self._preview_red)
        for button in (self.red_record_button, self.red_save_button, self.red_open_button, self.red_preview_button):
            button.pack(side="left", padx=(0, 4))
        self.red_path_label = ttk.Label(frame, text="未选择文件", wraplength=440)
        self.red_path_label.pack(anchor="w")
        self.red_event_label = ttk.Label(frame, text="尚未录制", wraplength=440)
        self.red_event_label.pack(anchor="w")

    def _red_state_changed(self) -> None:
        self._refresh_monitor_status()
        self._refresh_macro_controls()

    def _refresh_macro_controls(self) -> None:
        monitoring = self.red_monitor.running
        busy = self.red_playing or self.recording
        can_record = not (busy or self.playing)
        normal_record = can_record and not (monitoring and self.red_enabled.get())
        self.record_button.configure(state="normal" if normal_record or (self.recording and not self.recording_red)
                                     else "disabled")
        self.open_button.configure(state="disabled" if self.recording or self.playing else "normal")
        self.save_button.configure(state="normal" if self.events and not self.recording else "disabled")
        for button in (self.play_button, self.combined_run_button):
            button.configure(state="normal" if self.events and not self.recording else "disabled")
        self.red_check.configure(state="disabled" if monitoring or busy else "normal")
        for entry in (self.trigger_minutes_entry, self.trigger_count_entry):
            entry.configure(state="disabled" if monitoring else "normal")
        can_stop_red = self.recording_red and self.record_stop_timer is None
        self.red_record_button.configure(state="normal" if can_stop_red or (can_record and not monitoring)
                                         else "disabled")
        self.red_open_button.configure(state="disabled" if monitoring or busy else "normal")
        self.red_save_button.configure(state="normal" if self.red_events and not self.recording else "disabled")
        previewing = self.red_playing and not monitoring
        can_preview = self.red_events and not monitoring and not busy
        self.red_preview_button.configure(text="停止试播" if previewing else "试播一次",
                                          state="normal" if previewing or can_preview else "disabled")

    def _validate_red_start(self) -> tuple[float, int]:
        """Snapshot the rolling trigger limit on Tk's thread when monitoring starts."""
        if self.red_playing or self.recording_red:
            raise ValueError("请先停止专属录制或试播。")
        if not self.red_enabled.get():
            return 0.0, 0
        if self.recording:
            raise ValueError("请先停止常规录制。")
        if not self.red_events:
            raise ValueError("请先录制或加载红点专属录制，或取消勾选专属回放。")
        try:
            count = int(self.red_trigger_count.get())
            if count < 0:
                raise ValueError
        except ValueError as exc:
            raise ValueError("专属回放触发次数须为非负整数，填 0 停用次数限制。") from exc
        if count == 0:
            return 0.0, 0
        try:
            minutes = float(self.red_trigger_minutes.get())
            if minutes <= 0 or not math.isfinite(minutes * 60):
                raise ValueError
        except ValueError as exc:
            raise ValueError("专属回放的统计时长须为大于 0 的分钟数。") from exc
        return minutes, count

    def _preview_red(self) -> None:
        if self.red_playing:
            self._stop_red_playback()
        elif self.red_events and not self.red_monitor.running and not self.recording:
            self._start_red_playback()

    def _red_presence_changed(self, present: bool) -> None:
        if not self.red_enabled.get():
            return
        self.red_present = present
        if present and not self.red_playing:
            self._start_red_playback()
        elif self.red_playing:
            self._red_status("红点再次出现，继续循环专属录制。" if present else "红点已消失，正在播完本轮专属录制…")

    def _red_status(self, text: str) -> None:
        self.red_event_label.configure(text=text)
        self.status.set(text)

    def _start_red_playback(self) -> None:
        self.clock.pause()
        self.red_playing = True
        self.stop_red.clear()
        self._refresh_macro_controls()
        self._red_status("常规任务已暂停，正在循环播放红点专属录制。" if self.red_present else "正在试播红点专属录制…")
        try:
            with self.clock.changed:
                if self.normal_output:
                    self.normal_output.suspend()
                self.red_output = MacroOutput()
                if self.playing or self.clicking:
                    self.resume_position = self.red_output.mouse.position
        except Exception as exc:
            self._red_finished(exc)
            return
        threading.Thread(target=self._red_worker, daemon=True).start()

    def _stop_red_playback(self) -> None:
        self.red_present = False
        if self.red_playing:
            with self.clock.changed:
                self.clock.cancel(self.stop_red)
                if self.red_output:
                    self.red_output.release_all()

    def _red_worker(self) -> None:
        error = None
        output = self.red_output
        try:
            while not self.stop_red.is_set():
                started = time.perf_counter()
                if not output.play_round(self.red_events, self.clock, self.stop_red, red=True):
                    break
                with self.clock.changed:
                    output.release_all()
                    if output.held:
                        raise RuntimeError("无法释放专属回放中按住的键或鼠标按钮。")
                if not self.red_present:
                    break
                # Bound repeats even for a file containing a single zero-delay event.
                self.stop_red.wait(max(0.0, 0.01 - (time.perf_counter() - started)))
                if not self.red_present:
                    break
        except Exception as exc:
            error = exc
        self.post(lambda: self._red_finished(error))

    def _red_finished(self, error: Exception | None) -> None:
        # If the dot returned while this callback was queued, keep the same
        # suspended inputs and cursor snapshot for the next round.
        if self.red_present and error is None and not self.stop_red.is_set():
            threading.Thread(target=self._red_worker, daemon=True).start()
            return
        resume_play = self.playing and not self.stop_playback.is_set()
        resume_click = self.clicking and not self.stop_clicking.is_set()
        with self.clock.changed:
            try:
                if error:
                    self._stop_inputs()
                else:
                    if self.resume_position is not None and (resume_play or resume_click):
                        self.red_output.mouse.position = self.resume_position
                    if resume_play and self.normal_output:
                        self.normal_output.restore()
            except Exception as exc:
                self._stop_inputs()
                error = exc
            finally:
                self.resume_position = None
                self.red_output = None
                self.red_playing = self.red_present = False
                self.clock.resume()
        self._refresh_macro_controls()
        if error:
            self._red_status(f"专属回放失败，已停止自动操作：{error}")
            self.red_monitor._log(f"专属回放失败：{error}")
        else:
            self.red_event_label.configure(text=f"专属录制共 {len(self.red_events)} 个事件")
            resumed = resume_play or resume_click or any(slot["running"] and not slot["stop_event"].is_set()
                                                        for slot in self.auto_key_slots)
            self.status.set(("专属回放已停止。" if self.stop_red.is_set() else "专属回放完成。")
                            + ("已恢复常规任务。" if resumed else ""))

    def _refresh_monitor_status(self) -> None:
        for panel, indicator, name in ((self.red_monitor, self.red_monitor_indicator, "红点"),
                                       (self.yellow_monitor, self.yellow_monitor_indicator, "黄色")):
            state = "已激活" if panel.running else ("未激活" if panel.region else "未设置")
            indicator.configure(text=f"{name}：{state}", foreground="#16803a" if panel.running else "#777")

    def start_with_monitors(self) -> None:
        if self.playing:
            self.stop_all()
            return
        if self.recording or not self.events:
            messagebox.showwarning("无法运行", "请先停止录制，并录制或加载键盘鼠标记录。")
            return
        selected = []
        try:
            # Validate the whole request before starting any new task.
            self._playback_count()
            for enabled, panel, name in ((self.run_red_monitor.get(), self.red_monitor, "红点"),
                                          (self.run_yellow_monitor.get(), self.yellow_monitor, "黄色进度")):
                if not enabled or panel.running:
                    continue
                if panel.region is None:
                    raise ValueError(f"请先设置{name}监控区域，或取消对应的联动勾选。")
                if ImageGrab is None:
                    raise ValueError("画面监控需要 Pillow，请重新运行 run.bat 安装依赖。")
                if panel is self.red_monitor:
                    panel._validated_settings()
                else:
                    panel._settings()
                selected.append(panel)
        except (ValueError, tk.TclError) as exc:
            messagebox.showwarning("运行设置无效", str(exc))
            return
        started = []
        try:
            for panel in selected:
                if not panel.start():
                    return
                started.append(panel)
            self.toggle_playback()
        finally:
            if not self.playing:
                for panel in started:
                    panel.stop()
            self._refresh_monitor_status()

    def _playback_count(self) -> int | None:
        if self.loop_mode.get() == "forever":
            return None
        try:
            count = int(self.count_var.get())
            if not 1 <= count <= 9999:
                raise ValueError
        except ValueError as exc:
            raise ValueError("请输入 1 到 9999 之间的整数。") from exc
        return count

    def start_hotkey_capture(self) -> None:
        """Arm global listeners to learn the next complete keyboard/mouse chord."""
        if self.clicking:
            messagebox.showwarning("无法设置热键", "请先停止鼠标连点。")
            return
        if self.capturing_auto_key is not None:
            messagebox.showwarning("无法设置热键", "请先完成定时按键的录入。")
            return
        self.capturing_hotkey = True
        self.hotkey_capture_started = False
        self.hotkey_capture_keys.clear()
        self.hotkey_pressed.clear()
        self.capture_hotkey_button.configure(state="disabled")
        self.click_button.configure(state="disabled")
        self.click_hotkey_var.set("等待按下热键…")
        self.status.set("请按下要使用的键盘按键、组合键或鼠标键；松开后即完成设置。")

    def start_auto_key_capture(self, index: int) -> None:
        if self.capturing_hotkey:
            messagebox.showwarning("无法录入按键", "请先完成鼠标连点热键的设置。")
            return
        if bool(self.auto_key_slots[index]["running"]):
            messagebox.showwarning("无法录入按键", "请先停止这一项定时按键。")
            return
        self.capturing_auto_key = index
        key_var = self.auto_key_slots[index]["key_var"]
        assert isinstance(key_var, tk.StringVar)
        key_var.set("请按一个键…")
        self.status.set(f"请按下第 {index + 1} 项要自动发送的单个键；F8 不可使用。")

    def _capture_auto_key(self, key: keyboard.Key | keyboard.KeyCode) -> None:
        index = self.capturing_auto_key
        if index is None:
            return
        if key == keyboard.Key.f8:
            messagebox.showwarning("按键不可用", "F8 是紧急停止键，请选择其他按键。")
            return
        self.capturing_auto_key = None
        slot = self.auto_key_slots[index]
        slot["key"] = key
        key_var = slot["key_var"]
        assert isinstance(key_var, tk.StringVar)
        key_var.set(format_hotkey(frozenset({key})))
        self.status.set(f"第 {index + 1} 项按键已录入。")

    def _capture_hotkey_press(self, key: HotkeyInput) -> None:
        if key == keyboard.Key.f8:
            self.post(lambda: self._finish_hotkey_capture(None, "F8 是紧急停止键，请选择其他热键。"))
            return
        if key == mouse.Button.left:
            self.post(lambda: self._finish_hotkey_capture(None, "鼠标左键用于执行连点，请选择其他鼠标键。"))
            return
        self.hotkey_capture_started = True
        self.hotkey_capture_keys.add(key)
        self.hotkey_pressed.add(key)

    def _capture_hotkey_release(self, key: HotkeyInput) -> None:
        self.hotkey_pressed.discard(key)
        if self.hotkey_capture_started and not self.hotkey_pressed:
            captured = frozenset(self.hotkey_capture_keys)
            self.post(lambda: self._finish_hotkey_capture(captured))

    def _finish_hotkey_capture(self, keys: frozenset[HotkeyInput] | None, error: str | None = None) -> None:
        if not self.capturing_hotkey:
            return
        self.capturing_hotkey = False
        self.hotkey_capture_started = False
        self.hotkey_capture_keys.clear()
        self.hotkey_pressed.clear()
        self.capture_hotkey_button.configure(state="normal")
        self.click_button.configure(state="normal")
        if keys:
            self.click_hotkey = keys
            self.click_hotkey_var.set(format_hotkey(keys))
            self.status.set(f"鼠标连点热键已设置为：{format_hotkey(keys)}。")
        else:
            self.click_hotkey_var.set(format_hotkey(self.click_hotkey))
            if error:
                messagebox.showwarning("热键不可用", error)
                self.status.set("热键未更改。")

    def _mode_changed(self) -> None:
        self.count_spin.configure(state="normal" if self.loop_mode.get() == "count" else "disabled")

    def _global_key_press(self, key: keyboard.Key | keyboard.KeyCode) -> None:
        if key == keyboard.Key.f8:
            # Ignore OS key repeats until release, especially after emergency stop.
            if self.f8_down:
                return
            self.f8_down = True
            if (self.recording or self.playing or self.clicking or self.red_playing
                    or self.red_monitor.running or self.yellow_monitor.running
                    or any(slot["running"] for slot in self.auto_key_slots)):
                self.post(self.stop_all)
                return
            if self.capturing_hotkey:
                self._capture_hotkey_press(key)
                return
            if self.capturing_auto_key is None:
                self.post(self.toggle_playback)
                return
        if self.red_playing or self.recording_red:
            return
        if self.capturing_auto_key is not None:
            canonical = self.hotkey_listener.canonical(key)
            self.post(lambda captured=canonical: self._capture_auto_key(captured))
            return
        canonical = self.hotkey_listener.canonical(key)
        if self.capturing_hotkey:
            self._capture_hotkey_press(canonical)
            return
        self.hotkey_pressed.add(canonical)
        if self.hotkey_armed and self.click_hotkey.issubset(self.hotkey_pressed):
            self.hotkey_armed = False
            self.post(self.toggle_clicking)

    def _global_key_release(self, key: keyboard.Key | keyboard.KeyCode) -> None:
        if key == keyboard.Key.f8:
            self.f8_down = False
            return
        canonical = self.hotkey_listener.canonical(key)
        if self.capturing_hotkey and not (self.red_playing or self.recording_red):
            self._capture_hotkey_release(canonical)
            return
        self.hotkey_pressed.discard(canonical)
        if not self.click_hotkey.issubset(self.hotkey_pressed):
            self.hotkey_armed = True

    def _global_mouse_click(self, _x: int, _y: int, button: mouse.Button, pressed: bool) -> None:
        if pressed and (self.red_playing or self.recording_red):
            return
        if self.capturing_hotkey and not (self.red_playing or self.recording_red):
            if pressed:
                self._capture_hotkey_press(button)
            else:
                self._capture_hotkey_release(button)
            return
        if pressed:
            self.hotkey_pressed.add(button)
            if self.hotkey_armed and self.click_hotkey.issubset(self.hotkey_pressed):
                self.hotkey_armed = False
                self.post(self.toggle_clicking)
        else:
            self.hotkey_pressed.discard(button)
            if not self.click_hotkey.issubset(self.hotkey_pressed):
                self.hotkey_armed = True

    def toggle_recording(self, red: bool = False) -> None:
        if self.recording:
            if not self.recording_red:
                self.stop_recording()
            elif self.record_stop_timer is None:
                # Only the button requests a tail. F8 and shutdown call stop_recording directly.
                with self.capture_lock:
                    self.record_deadline = time.perf_counter() + RED_RECORD_TAIL_MS / 1000
                self.record_stop_timer = self.root.after(RED_RECORD_TAIL_MS, self.stop_recording)
                self.red_record_button.configure(state="disabled")
                self.red_event_label.configure(text="继续录制最后 2 秒…按 F8 可立即停止")
            return
        if self.playing or self.red_playing or (self.red_monitor.running and (red or self.red_enabled.get())):
            return
        if red:
            self.red_events = []
            self.red_file_path = None
        else:
            self.events = []
            self.file_path = None
        self.recording_red = red
        self.recording = True
        (self.red_path_label if red else self.path_label).configure(text="未保存")
        (self.red_event_label if red else self.event_label).configure(text="正在录制…按 F8 停止")
        (self.red_record_button if red else self.record_button).configure(text="停止录制")
        self._refresh_macro_controls()
        self.last_event_at = time.perf_counter()
        self.record_listener = keyboard.Listener(on_press=lambda key: self._capture("press", key),
                                                 on_release=lambda key: self._capture("release", key))
        self.record_listener.start()
        self.mouse_record_listener = mouse.Listener(on_move=self._capture_mouse_move,
                                                    on_click=self._capture_mouse_click)
        self.mouse_record_listener.start()
        self.status.set("正在录制键盘、鼠标移动和点击…完成后点击“停止录制”或按 F8。")
        self.progress.start(12)

    def _capture(self, action: str, key: keyboard.Key | keyboard.KeyCode) -> None:
        if key != keyboard.Key.f8:
            self._append_event(KeyEvent(0, action, *encode_key(key)))

    def _capture_mouse_move(self, x: int, y: int) -> None:
        self._append_event(MouseEvent(0, "move", int(x), int(y)))

    def _capture_mouse_click(self, x: int, y: int, button: mouse.Button, pressed: bool) -> None:
        if button in (mouse.Button.left, mouse.Button.middle, mouse.Button.right):
            self._append_event(MouseEvent(0, "press" if pressed else "release", int(x), int(y), button.name))

    def _append_event(self, event: MacroEvent) -> None:
        # Serialize timestamps and appends across both listeners.
        with self.capture_lock:
            if not self.recording:
                return
            now = time.perf_counter()
            # A busy Tk loop can deliver the stop timer late.
            if self.record_deadline is not None and now >= self.record_deadline:
                return
            event.delay = now - self.last_event_at
            self.last_event_at = now
            events = self.red_events if self.recording_red else self.events
            label = self.red_event_label if self.recording_red else self.event_label
            events.append(event)
            count = len(events)

        def update_count():
            if (self.recording and self.record_stop_timer is None
                    and (self.red_events if self.recording_red else self.events) is events):
                label.configure(text=f"已记录 {count} 个事件")

        self.post(update_count)

    def stop_recording(self) -> None:
        with self.capture_lock:
            if not self.recording:
                return
            self.recording = False
            self.record_deadline = None
            red = self.recording_red
            self.recording_red = False
        if self.record_stop_timer is not None:
            self.root.after_cancel(self.record_stop_timer)
            self.record_stop_timer = None
        if self.record_listener:
            self.record_listener.stop()
            self.record_listener = None
        if self.mouse_record_listener:
            self.mouse_record_listener.stop()
            self.mouse_record_listener = None
        (self.red_record_button if red else self.record_button).configure(text="开始录制")
        self._refresh_macro_controls()
        self.progress.stop()
        count = len(self.red_events if red else self.events)
        (self.red_event_label if red else self.event_label).configure(text=f"录制完成，共 {count} 个事件")
        self.status.set(f"录制完成，共 {count} 个键盘和鼠标事件。请保存录制。")

    def save(self, red: bool = False) -> None:
        events = self.red_events if red else self.events
        if not events or self.recording:
            return
        chosen = filedialog.asksaveasfilename(title="保存红点专属录制" if red else "保存键盘鼠标录制",
                                              defaultextension=".ksr.json",
                                              filetypes=[("键盘鼠标录制", "*.ksr.json"), ("JSON", "*.json")])
        if not chosen:
            return
        try:
            path = Path(chosen)
            save_events(path, events)
            if red:
                self.red_file_path = path
            else:
                self.file_path = path
            (self.red_path_label if red else self.path_label).configure(text=str(path))
            self.status.set("录制已保存。")
        except OSError as exc:
            messagebox.showerror("保存失败", str(exc))

    def open_file(self, red: bool = False) -> None:
        chosen = filedialog.askopenfilename(title="选择红点专属录制" if red else "选择键盘鼠标录制",
                                            filetypes=[("键盘鼠标录制", "*.ksr.json"), ("JSON", "*.json"),
                                                       ("所有文件", "*.*")])
        if not chosen:
            return
        try:
            self._load_macro(Path(chosen), red)
        except (OSError, ValueError, TypeError, OverflowError) as exc:
            messagebox.showerror("打开失败", str(exc))
            return
        self._refresh_macro_controls()
        self.status.set("录制文件已加载，可以开始运行。")

    def _load_macro(self, path: Path, red: bool) -> None:
        events = load_events(path)
        if red:
            self.red_file_path, self.red_events = path, events
        else:
            self.file_path, self.events = path, events
        (self.red_path_label if red else self.path_label).configure(text=str(path))
        (self.red_event_label if red else self.event_label).configure(text=f"已加载 {len(events)} 个事件")

    def toggle_playback(self) -> None:
        if self.playing:
            self.clock.cancel(self.stop_playback)
            self.status.set("正在停止，请稍候…")
            return
        if not self.events or self.recording:
            return
        try:
            count = self._playback_count()
        except ValueError as exc:
            messagebox.showwarning("循环次数无效", str(exc))
            return
        self.playing = True
        self.stop_playback.clear()
        self.play_button.configure(text="停止运行")
        self.combined_run_button.configure(text="停止全部任务")
        self._refresh_macro_controls()
        self.progress.start(12)
        threading.Thread(target=self._play_worker, args=(count,), daemon=True).start()

    def _play_worker(self, loops: int | None) -> None:
        completed = 0
        error = None
        try:
            output = MacroOutput()
            with self.clock.changed:
                self.normal_output = output
            next_update = 0.0
            while not self.stop_playback.is_set() and (loops is None or completed < loops):
                # Very short looping macros must not crowd out stop/monitor callbacks.
                now = time.perf_counter()
                if now >= next_update and not self.red_playing:
                    self.post(lambda n=completed + 1: self.status.set(f"正在运行第 {n} 次…按 F8 可停止。"))
                    next_update = now + 0.1
                if not output.play_round(self.events, self.clock, self.stop_playback):
                    break
                completed += 1
        except Exception as exc:
            error = exc
        finally:
            with self.clock.changed:
                if self.normal_output:
                    self.normal_output.release_all()
                    self.normal_output = None
        self.post(lambda: self._play_finished(completed, error))

    def toggle_clicking(self) -> None:
        if self.clicking:
            self.clock.cancel(self.stop_clicking)
            return
        try:
            rate = parse_click_rate(self.click_rate_var.get())
        except ValueError as exc:
            messagebox.showwarning("连点设置无效", str(exc))
            return
        self.hotkey_pressed.clear()
        self.hotkey_armed = False  # re-arm after the currently held hotkey is released
        self.clicking = True
        self.stop_clicking.clear()
        self.click_button.configure(text="停止连点")
        self.status.set(f"正在以 {rate:g} 次/秒连点；按设置的热键或 F8 停止。")
        threading.Thread(target=self._click_worker, args=(rate,), daemon=True).start()

    def _click_worker(self, rate: float) -> None:
        controller = mouse.Controller()
        interval = 1.0 / rate
        next_click = self.clock.now()
        error: Exception | None = None
        try:
            while self.clock.run_at(next_click, self.stop_clicking, lambda: controller.click(mouse.Button.left)):
                next_click += interval
                now = self.clock.now()
                if next_click <= now - interval:
                    next_click = now
        except Exception as exc:
            error = exc
        self.post(lambda: self._click_finished(error))

    def _click_finished(self, error: Exception | None) -> None:
        self.clicking = False
        self.click_button.configure(text="开始连点")
        if error:
            messagebox.showerror("连点失败", str(error))
            self.status.set("连点失败。")
        else:
            self.status.set("鼠标连点已停止。")

    def toggle_auto_key(self, index: int) -> None:
        slot = self.auto_key_slots[index]
        stop_event = slot["stop_event"]
        button = slot["button"]
        assert isinstance(stop_event, threading.Event) and isinstance(button, ttk.Button)
        if bool(slot["running"]):
            self.clock.cancel(stop_event)
            return
        key = slot["key"]
        if key is None:
            messagebox.showwarning("定时按键未设置", "请先点击“录入按键”。")
            return
        interval_var = slot["interval_var"]
        assert isinstance(interval_var, tk.StringVar)
        try:
            interval = float(interval_var.get())
            if not MIN_AUTO_KEY_INTERVAL <= interval <= MAX_AUTO_KEY_INTERVAL:
                raise ValueError
        except ValueError:
            messagebox.showwarning("间隔无效", "间隔必须是 0.1 到 86400 秒之间的数字。")
            return
        slot["running"] = True
        stop_event.clear()
        button.configure(text="停止")
        self.status.set(f"第 {index + 1} 项定时按键已启动，每 {interval:g} 秒按一次。")
        threading.Thread(target=self._auto_key_worker, args=(index, key, interval), daemon=True).start()

    def _auto_key_worker(self, index: int, key: keyboard.Key | keyboard.KeyCode, interval: float) -> None:
        slot = self.auto_key_slots[index]
        stop_event = slot["stop_event"]
        assert isinstance(stop_event, threading.Event)
        controller = keyboard.Controller()
        error: Exception | None = None

        def tap():
            controller.press(key)
            controller.release(key)

        try:
            next_press = self.clock.now() + interval
            while self.clock.run_at(next_press, stop_event, tap):
                next_press += interval
                now = self.clock.now()
                if next_press < now:
                    next_press = now + interval
        except Exception as exc:
            error = exc
        self.post(lambda: self._auto_key_finished(index, error))

    def _auto_key_finished(self, index: int, error: Exception | None) -> None:
        slot = self.auto_key_slots[index]
        slot["running"] = False
        button = slot["button"]
        assert isinstance(button, ttk.Button)
        button.configure(text="开始")
        if error:
            messagebox.showerror("定时按键失败", str(error))
        self.status.set(f"第 {index + 1} 项定时按键已停止。")

    def _play_finished(self, completed: int, error: Exception | None) -> None:
        self.playing = False
        self.progress.stop()
        self.play_button.configure(text="开始运行", state="normal")
        self.combined_run_button.configure(text="运行录制并启动监控", state="normal")
        self._refresh_macro_controls()
        if error:
            messagebox.showerror("运行失败", str(error))
            self.status.set("运行失败。")
        else:
            self.status.set(f"运行已停止，完整执行 {completed} 次。")

    def _stop_inputs(self) -> None:
        # Stop all sources before releasing the clock. This also runs on a
        # playback error, when the monitor and its timeout must remain active.
        with self.clock.changed:
            self._stop_red_playback()
            self.clock.cancel(self.stop_playback)
            self.clock.cancel(self.stop_clicking)
            if self.normal_output:
                self.normal_output.release_all()
            for slot in self.auto_key_slots:
                if slot["running"]:
                    self.clock.cancel(slot["stop_event"])

    def stop_all(self) -> None:
        if self.recording:
            self.stop_recording()
        self._stop_inputs()
        self.red_monitor.stop(silent=True)
        self.yellow_monitor.stop(silent=True)

    def _configuration_variables(self) -> dict[str, tk.Variable]:
        variables = {"loop_mode": self.loop_mode, "loop_count": self.count_var,
                     "click_rate": self.click_rate_var,
                     "run_red_monitor": self.run_red_monitor,
                     "run_yellow_monitor": self.run_yellow_monitor,
                     "red_enabled": self.red_enabled,
                     "red_trigger_minutes": self.red_trigger_minutes,
                     "red_trigger_count": self.red_trigger_count,
                     "red_sound": self.red_monitor.sound_on_detection}
        variables.update({f"red_{key}": value for key, value in self.red_monitor.settings.items()})
        variables.update({f"yellow_{key}": getattr(self.yellow_monitor, key) for key in
                          ("stall_seconds", "check_interval", "min_yellow_pixels", "change_percent", "close_on_disappearance")})
        variables.update({f"auto_interval_{index}": slot["interval_var"]
                          for index, slot in enumerate(self.auto_key_slots)})
        return variables

    def _configuration(self) -> dict:
        return {
            "version": 1,
            # Read raw entry text so an unfinished numeric edit can still be saved.
            "variables": {name: str(self.root.globalgetvar(str(var)))
                          for name, var in self._configuration_variables().items()},
            "click_hotkey": [encode_config_key(key) for key in self.click_hotkey],
            "auto_keys": [encode_config_key(slot["key"]) if slot["key"] is not None else None
                          for slot in self.auto_key_slots],
            "red_region": asdict(self.red_monitor.region) if self.red_monitor.region else None,
            "red_regions": [asdict(region) for region in self.red_monitor.regions],
            "yellow_region": asdict(self.yellow_monitor.region) if self.yellow_monitor.region else None,
            "screenshot_region": asdict(self.screenshot_panel.region) if self.screenshot_panel.region else None,
            "screenshot_directory": str(self.screenshot_panel.directory),
            "red_file_path": str(self.red_file_path) if self.red_file_path else None,
            "file_path": str(self.file_path) if self.file_path else None,
            "geometry": self.root.geometry(),
            "tab": self.notebook.index("current"),
            "feature_tab": self.feature_tabs.index("current"),
        }

    def _restore_configuration(self) -> None:
        path = configuration_path()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("version") != 1:
                raise ValueError("不支持的配置文件")
            # Decode structural values before applying any configuration.
            keys = frozenset(decode_config_key(item) for item in data["click_hotkey"])
            if not keys or keyboard.Key.f8 in keys or mouse.Button.left in keys:
                raise ValueError("配置中的连点热键无效")
            auto_keys = [decode_config_key(item) if item else None for item in data["auto_keys"]]
            if len(auto_keys) != 5 or any(isinstance(key, mouse.Button) or key == keyboard.Key.f8
                                          for key in auto_keys if key is not None):
                raise ValueError("配置中的定时按键无效")
            # Older settings store only red_region. Newer ones keep the first
            # area there too, so reverting to a previous version still works.
            areas = data.get("red_regions", [data["red_region"]] if data.get("red_region") else [])
            if not isinstance(areas, list):
                raise ValueError("配置中的红点监控区域列表无效")
            regions = [(self.red_monitor, Region(**area)) for area in areas]
            for panel, name in ((self.yellow_monitor, "yellow_region"), (self.screenshot_panel, "screenshot_region")):
                if data.get(name):
                    regions.append((panel, Region(**data[name])))
            if any(region.width <= 0 or region.height <= 0 for _, region in regions):
                raise ValueError("配置中的监控区域无效")
            for name, variable in self._configuration_variables().items():
                if name in data["variables"]:
                    variable.set(data["variables"][name])
            self.click_hotkey = keys
            self.click_hotkey_var.set(format_hotkey(keys))
            for slot, key in zip(self.auto_key_slots, auto_keys):
                slot["key"] = key
                slot["key_var"].set(format_hotkey(frozenset({key})) if key is not None else "未设置")
            for panel, region in regions:
                panel._region_selected(region)
            if data.get("screenshot_directory"):
                self.screenshot_panel.set_directory(Path(data["screenshot_directory"]))
            self._mode_changed()
            if data.get("geometry"):
                fit_window_geometry(self.root, data["geometry"])
            self.notebook.select(data.get("tab", 0))
            self.feature_tabs.select(data.get("feature_tab", 0))
            for field, red in (("file_path", False), ("red_file_path", True)):
                if not data.get(field):
                    continue
                try:
                    self._load_macro(Path(data[field]), red)
                except (OSError, ValueError, TypeError, OverflowError):
                    label = self.red_path_label if red else self.path_label
                    label.configure(text=f"无法加载，请重新选择：{data[field]}")
                    self.status.set("已恢复配置，但上次的录制文件无法加载，请重新选择。")
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError, KeyError, AttributeError, tk.TclError) as exc:
            messagebox.showwarning("配置恢复失败", f"无法完整恢复上次的配置：{exc}")

    def close(self) -> None:
        self.stop_all()
        try:
            save_configuration(configuration_path(), self._configuration())
        except (OSError, ValueError, tk.TclError) as exc:
            messagebox.showerror("配置保存失败", f"设置未保存：{exc}\n请检查配置目录权限后再次关闭程序。")
            return
        self.hotkey_listener.stop()
        self.mouse_hotkey_listener.stop()
        self.root.destroy()


class RegionSelector(tk.Toplevel):
    """Transparent full-screen overlay used to choose the monitored area."""

    def __init__(self, master: tk.Misc, callback) -> None:
        super().__init__(master)
        self.callback = callback
        self.start_x = self.start_y = 0
        self.start_root_x = self.start_root_y = 0
        self.rectangle: int | None = None
        self.attributes("-fullscreen", True)
        self.attributes("-alpha", 0.25)
        self.attributes("-topmost", True)
        self.configure(bg="black")
        self.canvas = tk.Canvas(self, cursor="cross", bg="gray20", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._drag)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        self.bind("<Escape>", lambda _event: self.destroy())

    def _press(self, event: tk.Event) -> None:
        self.start_x, self.start_y = event.x, event.y
        self.start_root_x, self.start_root_y = event.x_root, event.y_root
        if self.rectangle is not None:
            self.canvas.delete(self.rectangle)
        self.rectangle = self.canvas.create_rectangle(event.x, event.y, event.x, event.y, outline="red", width=2)

    def _drag(self, event: tk.Event) -> None:
        if self.rectangle is not None:
            self.canvas.coords(self.rectangle, self.start_x, self.start_y, event.x, event.y)

    def _release(self, event: tk.Event) -> None:
        region = Region(
            min(self.start_root_x, event.x_root), min(self.start_root_y, event.y_root),
            max(self.start_root_x, event.x_root), max(self.start_root_y, event.y_root),
        )
        if region.width < 5 or region.height < 5:
            messagebox.showwarning("区域太小", "请至少选择 5×5 像素的区域。", parent=self)
            return
        self.callback(region)
        self.destroy()


def count_red_blob_pixels(image, red_threshold: int, delta_threshold: int, green_max: int,
                          blue_max: int, min_saturation: int, min_blob_pixels: int,
                          min_blob_density: int, max_secondary_ratio: int = 55) -> int:
    """Count compact, genuinely red components while rejecting yellow/orange UI art."""
    rgb = image.convert("RGB")
    width, height = rgb.size
    candidates: list[bool] = []
    for red, green, blue in rgb.getdata():
        maximum, minimum = max(red, green, blue), min(red, green, blue)
        saturation = int((maximum - minimum) / maximum * 255) if maximum else 0
        secondary_limit = red * max_secondary_ratio / 100
        candidates.append(red >= red_threshold and green <= green_max and blue <= blue_max
                          and green <= secondary_limit and blue <= secondary_limit
                          and red - green >= delta_threshold and red - blue >= delta_threshold
                          and saturation >= min_saturation)

    visited = [False] * len(candidates)
    valid_count = 0
    for start, candidate in enumerate(candidates):
        if not candidate or visited[start]:
            continue
        queue = deque([start])
        visited[start] = True
        component: list[tuple[int, int]] = []
        while queue:
            current = queue.popleft()
            y, x = divmod(current, width)
            component.append((x, y))
            for dx, dy in ((-1, -1), (0, -1), (1, -1), (-1, 0), (1, 0),
                           (-1, 1), (0, 1), (1, 1)):
                nx, ny = x + dx, y + dy
                if 0 <= nx < width and 0 <= ny < height:
                    index = ny * width + nx
                    if candidates[index] and not visited[index]:
                        visited[index] = True
                        queue.append(index)
        xs, ys = zip(*component)
        area = (max(xs) - min(xs) + 1) * (max(ys) - min(ys) + 1)
        if len(component) >= min_blob_pixels and len(component) / area >= min_blob_density / 100:
            valid_count += len(component)
    return valid_count


class ScreenshotPanel:
    """Configure a shared capture area for manual and monitor-triggered images."""

    def __init__(self, parent: ttk.Frame) -> None:
        self.parent = parent
        self.root = parent.winfo_toplevel()
        self.region: Region | None = None
        self.directory = program_directory() / "screenshots"
        ttk.Label(parent, text="屏幕截图", font=("Microsoft YaHei UI", 12, "bold")).pack(anchor="w")
        ttk.Label(parent, text=f"红点持续存在时每 {RED_SCREENSHOT_INTERVAL} 秒截图一次。监控触发关闭前也会截图。"
                               "未框选时使用对应监控区域。",
                  foreground="#555", wraplength=470).pack(anchor="w", pady=(2, 6))
        buttons = ttk.Frame(parent)
        buttons.pack(fill="x")
        ttk.Button(buttons, text="选择截图范围", command=self.select_region).pack(side="left")
        ttk.Button(buttons, text="立即截图", command=self.capture_now).pack(side="left", padx=4)
        ttk.Button(buttons, text="使用监控区域", command=self.clear_region).pack(side="left")
        self.region_label = ttk.Label(parent, text="截图范围：使用触发监控的区域", wraplength=470)
        self.region_label.pack(anchor="w", pady=5)
        ttk.Button(parent, text="选择保存目录…", command=self.select_directory).pack(anchor="w")
        self.directory_label = ttk.Label(parent, text=str(self.directory), wraplength=470)
        self.directory_label.pack(anchor="w", pady=4)
        self.status = tk.StringVar(value="截图就绪")
        ttk.Label(parent, textvariable=self.status, wraplength=470).pack(anchor="w", pady=4)

    def select_region(self) -> None:
        RegionSelector(self.root, self._region_selected)

    def _region_selected(self, region: Region) -> None:
        self.region = region
        self.region_label.configure(text=f"截图范围：({region.left}, {region.top})–"
                                    f"({region.right}, {region.bottom})，{region.width}×{region.height}")

    def clear_region(self) -> None:
        self.region = None
        self.region_label.configure(text="截图范围：使用触发监控的区域")

    def set_directory(self, directory: Path) -> None:
        self.directory = Path(directory)
        self.directory_label.configure(text=str(self.directory))

    def select_directory(self) -> None:
        chosen = filedialog.askdirectory(title="选择截图保存目录", initialdir=str(self.directory))
        if chosen:
            self.set_directory(Path(chosen))

    def capture_trigger(self, source: str, fallback_region: Region | None) -> Path:
        region = self.region or fallback_region
        try:
            if region is None:
                raise ValueError("请先选择截图范围。")
            if ImageGrab is None:
                raise RuntimeError("屏幕截图需要 Pillow，请重新运行 run.bat 安装依赖。")
            image = ImageGrab.grab(bbox=(region.left, region.top, region.right, region.bottom))
            path = save_monitor_screenshot(image, source, self.directory)
        except Exception as exc:
            self.status.set(f"截图保存失败：{exc}")
            raise
        self.status.set(f"已保存截图：{path}")
        return path

    def capture_now(self) -> None:
        if self.region is None:
            messagebox.showwarning("屏幕截图", "请先选择截图范围，再点击立即截图。")
            return
        try:
            self.capture_trigger("manual", None)
        except Exception as exc:
            messagebox.showerror("截图失败", str(exc))


class RedMonitorPanel:
    """Red-dot monitor embedded in the application's second tab."""

    def __init__(self, parent: ttk.Frame, on_close_trigger=None, on_before_close=None,
                 on_state_change=None, on_presence_change=None, on_stop=None, validate_start=None, post=None,
                 on_periodic_capture=None) -> None:
        self.parent = parent
        self.root = parent.winfo_toplevel()
        self.post = post or ui_dispatcher(self.root)
        self.regions: list[Region] = []
        self.stop_event = threading.Event()
        self.worker: threading.Thread | None = None
        self.running = False
        self.on_close_trigger = on_close_trigger or (lambda: None)
        self.on_before_close = on_before_close
        self.on_state_change = on_state_change or (lambda: None)
        self.on_presence_change = on_presence_change
        self.on_periodic_capture = on_periodic_capture
        self.on_stop = on_stop
        self.validate_start = validate_start
        self.sound_on_detection = tk.BooleanVar(value=True)
        self.settings = {
            # Include dim/anti-aliased edge pixels commonly found in small UI
            # notification dots. Component and temporal filtering below still
            # reject isolated red noise.
            "red_threshold": tk.IntVar(value=180), "delta_threshold": tk.IntVar(value=55),
            "green_max": tk.IntVar(value=165), "blue_max": tk.IntVar(value=165),
            "min_saturation": tk.IntVar(value=85), "min_blob_pixels": tk.IntVar(value=5),
            "min_blob_density": tk.IntVar(value=30), "min_red_pixels": tk.IntVar(value=5),
            "max_secondary_ratio": tk.IntVar(value=55),
            "check_interval": tk.IntVar(value=120), "close_delay": tk.DoubleVar(value=10),
        }
        self._build_ui()

    def _build_ui(self) -> None:
        header = ttk.Frame(self.parent)
        header.grid(row=0, column=0, columnspan=4, sticky="ew")
        ttk.Label(header, text="红点监控", font=("Microsoft YaHei UI", 12, "bold")).pack(side="left")
        self.start_button = ttk.Button(header, text="开始监控", command=self.start)
        self.start_button.pack(side="left", padx=(12, 4))
        self.stop_button = ttk.Button(header, text="停止监控", command=self.stop, state="disabled")
        self.stop_button.pack(side="left")
        self.status = tk.StringVar(value="可多次添加区域。任一区域出现红点即开始计时，所有区域均无红点时取消倒计时。")
        ttk.Label(self.parent, textvariable=self.status, foreground="#555", wraplength=470).grid(
            row=1, column=0, columnspan=4, sticky="w", pady=(2, 5))
        areas = ttk.Frame(self.parent)
        areas.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(0, 4))
        areas.columnconfigure(1, weight=1)
        ttk.Button(areas, text="添加区域", command=self.select_region).grid(row=0, column=0)
        self.region_list = ttk.Combobox(areas, state="readonly", width=30)
        self.region_list.grid(row=0, column=1, sticky="ew", padx=(5, 0))
        self.region_list.set("尚未选择区域")
        actions = ttk.Frame(areas)
        actions.grid(row=1, column=0, columnspan=2, sticky="w", pady=(3, 0))
        self.region_actions = []
        for label, command in (("重新框选", self.replace_region), ("删除所选", self.remove_region),
                               ("清空", self.clear_regions)):
            button = ttk.Button(actions, text=label, command=command, state="disabled")
            button.pack(side="left", padx=(0, 5))
            self.region_actions.append(button)

        fields = [
            ("红色阈值 (R ≥)", "red_threshold"), ("红色优势 (R-G/B ≥)", "delta_threshold"),
            ("绿色上限", "green_max"), ("蓝色上限", "blue_max"),
            ("最小饱和度 (0–255)", "min_saturation"), ("最少红像素", "min_red_pixels"),
            ("最小红团像素", "min_blob_pixels"), ("最小红团密度 (%)", "min_blob_density"),
            ("绿/蓝占红色上限 (%)", "max_secondary_ratio"),
            ("检测间隔 (ms)", "check_interval"), ("持续 N 秒后关闭窗口", "close_delay"),
        ]
        for index, (label, key) in enumerate(fields):
            row, pair = 3 + index // 2, index % 2
            column = pair * 2
            ttk.Label(self.parent, text=label).grid(row=row, column=column, sticky="w", pady=2)
            ttk.Entry(self.parent, textvariable=self.settings[key], width=7).grid(row=row, column=column + 1, sticky="w")

        ttk.Checkbutton(self.parent, text="检测到红点时播放提示音", variable=self.sound_on_detection).grid(
            row=9, column=0, columnspan=4, sticky="w", pady=(4, 0))
        self.macro_frame = ttk.LabelFrame(self.parent, text="红点专属录制", padding=4)
        self.macro_frame.grid(row=10, column=0, columnspan=4, sticky="ew", pady=(4, 0))
        log_frame = ttk.LabelFrame(self.parent, text="运行日志", padding=6)
        log_frame.grid(row=11, column=0, columnspan=4, sticky="nsew", pady=(4, 0))
        self.log_text = tk.Text(log_frame, width=40, height=4, wrap="word", state="disabled")
        self.log_text.pack(fill="both", expand=True)
        for column in range(4):
            self.parent.columnconfigure(column, weight=1)
        self.parent.rowconfigure(11, weight=1)

    @property
    def region(self) -> Region | None:
        """Keep the single-region interface used by the shared monitor controls."""
        return self.regions[0] if self.regions else None

    @region.setter
    def region(self, region: Region | None) -> None:
        self.regions = [region] if region else []

    def select_region(self) -> None:
        RegionSelector(self.root, self._region_selected)

    def replace_region(self) -> None:
        index = self.region_list.current()
        if index >= 0:
            RegionSelector(self.root, lambda region: self._region_selected(region, index))

    def _region_selected(self, region: Region, index: int | None = None) -> None:
        if region in self.regions:
            self.region_list.current(self.regions.index(region))
            self._log("该区域已在监控列表中")
            return
        if index is None:
            index = len(self.regions)
            self.regions.append(region)
        else:
            self.regions[index] = region
        self._refresh_regions(index)

    def remove_region(self) -> None:
        index = self.region_list.current()
        if index >= 0:
            self.regions.pop(index)
            self._refresh_regions(index)

    def clear_regions(self) -> None:
        self.regions.clear()
        self._refresh_regions(0)

    def _refresh_regions(self, index: int) -> None:
        count = len(self.regions)
        self.region_list.configure(values=[
            f"{i}/{count}  ({r.left}, {r.top})–({r.right}, {r.bottom})  {r.width}×{r.height}"
            for i, r in enumerate(self.regions, 1)])
        if count:
            self.region_list.current(min(index, count - 1))
        else:
            self.region_list.set("尚未选择区域")
        for button in self.region_actions:
            button.configure(state="normal" if count else "disabled")
        self._log(f"已设置 {count} 个监控区域" + ("，下次启动监控时生效" if self.running else ""))
        self.on_state_change()

    def _validated_settings(self) -> dict[str, float | int]:
        try:
            values = {key: variable.get() for key, variable in self.settings.items()}
        except OverflowError as exc:
            raise ValueError("监控参数超出可用范围。") from exc
        byte_fields = ("red_threshold", "green_max", "blue_max", "min_saturation")
        if any(not 0 <= values[key] <= 255 for key in byte_fields):
            raise ValueError("颜色阈值必须在 0 到 255 之间。")
        if values["delta_threshold"] < 0 or values["min_blob_pixels"] < 1 or values["min_red_pixels"] < 1:
            raise ValueError("像素数量必须至少为 1，红色优势不能小于 0。")
        if not 1 <= values["min_blob_density"] <= 100:
            raise ValueError("红团密度必须在 1% 到 100% 之间。")
        if not 1 <= values["max_secondary_ratio"] <= 100:
            raise ValueError("绿/蓝占红色比例必须在 1% 到 100% 之间。")
        if not 20 <= values["check_interval"] <= threading.TIMEOUT_MAX * 1000:
            raise ValueError("检测间隔至少为 20 ms，且不能超过系统计时上限。")
        if not math.isfinite(values["close_delay"]) or values["close_delay"] < 0:
            raise ValueError("关闭等待时间必须是大于或等于 0 的有限秒数。")
        values["trigger_minutes"], values["trigger_count"] = self.validate_start() if self.validate_start else (0.0, 0)
        return values

    def start(self) -> bool:
        if self.running:
            return True
        if self.region is None:
            messagebox.showwarning("提示", "请先选择监控区域。")
            return False
        if ImageGrab is None:
            messagebox.showerror("缺少依赖", "红点监控需要 Pillow，请重新运行 run.bat 安装依赖。")
            return False
        try:
            settings = self._validated_settings()
        except (ValueError, tk.TclError) as exc:
            messagebox.showwarning("监控设置无效", str(exc))
            return False
        self.running = True
        self.active_region = self.region
        self.stop_event = threading.Event()
        self.start_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self.status.set(f"状态：正在监控 {len(self.regions)} 个区域")
        self._log(f"开始监控 {len(self.regions)} 个区域")
        self.worker = threading.Thread(target=self._monitor, args=(tuple(self.regions), settings, self.stop_event),
                                       daemon=True)
        self.worker.start()
        getattr(self, "on_state_change", lambda: None)()
        return True

    def stop(self, silent: bool = False) -> None:
        if not self.running:
            return
        self.running = False
        self.stop_event.set()
        self.start_button.configure(state="normal")
        self.stop_button.configure(state="disabled")
        self.status.set("状态：已停止")
        if not silent:
            self._log("停止监控")
        if getattr(self, "on_stop", None):
            self.on_stop()
        getattr(self, "on_state_change", lambda: None)()

    def _monitor(self, regions: tuple[Region, ...], settings: dict[str, float | int],
                 stop_event: threading.Event) -> None:
        # A stopped session can still have callbacks queued on Tk when a new one starts.
        def post(callback, *args, **kwargs):
            def dispatch():
                if self.stop_event is stop_event and not stop_event.is_set():
                    callback(*args, **kwargs)
            self.post(dispatch)

        detected_at: float | None = None
        next_capture_at: float | None = None
        last_hit = None
        presence = RedPresenceFilter()
        # One history per monitoring session. Count debounced rising edges,
        # never individual regions, frames or repeats of the same macro.
        triggers: deque[float] = deque()
        minutes, limit = settings["trigger_minutes"], settings["trigger_count"]
        try:
            thresholds = tuple(int(settings[key]) for key in (
                "red_threshold", "delta_threshold", "green_max", "blue_max", "min_saturation",
                "min_blob_pixels", "min_blob_density", "max_secondary_ratio"))
            while not stop_event.is_set():
                # Each area must pass on its own. Debounce their union so a dot
                # moving between areas never restarts the action or countdown.
                hit = False
                for region in regions:
                    if stop_event.is_set():
                        return
                    image = ImageGrab.grab(bbox=(region.left, region.top, region.right, region.bottom))
                    red_count = count_red_blob_pixels(image, *thresholds)
                    if red_count >= settings["min_red_pixels"]:
                        hit = True
                        last_hit = region
                        break
                now = time.monotonic()
                wait = int(settings["check_interval"]) / 1000
                has_red, changed = presence.update(hit)
                if has_red and changed:
                    detected_at = now
                    next_capture_at = now + RED_SCREENSHOT_INTERVAL
                    if limit and settings["close_delay"] > 0:
                        while triggers and now - triggers[0] > minutes * 60:
                            triggers.popleft()
                        triggers.append(now)
                        if len(triggers) >= limit:
                            post(self._close_foreground_window, trigger_region=last_hit,
                                 reason=f"红点专属回放在 {minutes:g} 分钟内触发 {limit} 次")
                            return
                        post(self._log, f"最近 {minutes:g} 分钟内专属回放触发 {len(triggers)}/{limit} 次")
                    post(self._first_detected, red_count, settings["close_delay"] > 0)
                elif not has_red and changed:
                    detected_at = None
                    next_capture_at = None
                    post(self._red_disappeared)
                if has_red and detected_at is not None:
                    remaining = float(settings["close_delay"]) - (now - detected_at)
                    if remaining <= 0:
                        post(self._close_foreground_window, trigger_region=last_hit)
                        return
                    post(self.status.set, f"状态：检测到红点，若持续存在将在 {remaining:.1f} 秒后关闭当前窗口")
                    # A screenshot can fall between scans. Keep the original
                    # sampling cadence and let a simultaneous close take priority.
                    if self.on_periodic_capture and next_capture_at is not None:
                        scan_at = now + wait
                        until = min(scan_at, detected_at + settings["close_delay"])
                        while next_capture_at < until:
                            if next_capture_at > now:
                                if stop_event.wait(next_capture_at - now):
                                    return
                                now = time.monotonic()
                                if now >= until:
                                    break
                            post(self._capture_periodic, last_hit)
                            elapsed_intervals = int((now - detected_at) // RED_SCREENSHOT_INTERVAL)
                            next_capture_at = detected_at + (elapsed_intervals + 1) * RED_SCREENSHOT_INTERVAL
                        wait = max(0.0, scan_at - now)
                stop_event.wait(wait)
        except Exception as exc:
            post(self._monitor_failed, exc)

    def _capture_periodic(self, region: Region) -> None:
        try:
            path = self.on_periodic_capture("red_dot_periodic", region)
        except Exception as exc:
            self._log(f"红点定时截图保存失败：{exc}")
        else:
            self._log(f"已保存红点定时截图：{path}")

    def _first_detected(self, count: int, start_macro: bool = True) -> None:
        if not self.running or self.stop_event.is_set():
            return
        if start_macro and getattr(self, "on_presence_change", None):
            self.on_presence_change(True)
        if self.sound_on_detection.get():
            play_notification_sound(self.root)
            self._log(f"检测到红点（{count} 像素），已播放提示音并开始倒计时")
        else:
            self._log(f"检测到红点（{count} 像素），已开始倒计时")

    def _red_disappeared(self) -> None:
        if self.on_presence_change:
            self.on_presence_change(False)
        self.status.set("状态：红点已消失，继续监控")
        self._log("红点在倒计时结束前消失，已取消关闭窗口")

    def _close_foreground_window(self, *, trigger_region: Region | None = None,
                                 reason: str = "红点持续存在") -> None:
        if not self.running or self.stop_event.is_set():
            return
        # Keep the target fixed while stopping tasks and saving the evidence.
        close_error: Exception | None = None
        hwnd = None
        try:
            import ctypes
            hwnd = ctypes.windll.user32.GetForegroundWindow()
            if not hwnd:
                raise RuntimeError("未找到前台窗口")
        except Exception as exc:
            close_error = exc
        # Run on Tk's main thread: stop_all also updates both monitor panels.
        self.on_close_trigger()
        self.stop(silent=True)
        capture = getattr(self, "on_before_close", None)
        if capture is not None:
            try:
                screenshot_path = capture("red_dot_detection", trigger_region or getattr(self, "active_region", None)
                                          or self.region)
            except Exception as exc:
                self._log(f"关闭前截图保存失败：{exc}")
            else:
                self._log(f"已保存关闭前截图：{screenshot_path}")
        play_notification_sound(self.root)
        try:
            if close_error is not None:
                raise close_error
            ctypes.windll.user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
            self.status.set(f"状态：{reason}，已发送关闭当前窗口指令")
            self._log(f"{reason}，已发送关闭当前窗口指令")
        except Exception as exc:  # pragma: no cover - depends on the Windows desktop
            self._log(f"关闭当前窗口失败：{exc}")

    def _monitor_failed(self, error: Exception) -> None:
        self.stop()
        messagebox.showerror("红点监控失败", str(error))
        self._log(f"监控失败：{error}")

    def _log(self, message: str) -> None:
        line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {message}\n"
        self.log_text.configure(state="normal")
        self.log_text.insert("end", line)
        self.log_text.see("end")
        self.log_text.configure(state="disabled")


class YellowStabilityMonitorPanel:
    """Close the foreground window when a selected progress display stalls."""

    MISSING_SECONDS = 3

    def __init__(self, parent: ttk.Frame, on_close_trigger=None, on_before_close=None,
                 on_state_change=None, post=None) -> None:
        self.parent = parent
        self.root = parent.winfo_toplevel()
        self.post = post or ui_dispatcher(self.root)
        self.region: Region | None = None
        self.running = False
        self.stop_event = threading.Event()
        self.on_close_trigger = on_close_trigger or (lambda: None)
        self.on_before_close = on_before_close
        self.on_state_change = on_state_change or (lambda: None)
        self.stall_seconds = tk.DoubleVar(value=10)
        self.check_interval = tk.IntVar(value=250)
        self.min_yellow_pixels = tk.IntVar(value=8)
        self.change_percent = tk.DoubleVar(value=1.0)
        self.close_on_disappearance = tk.BooleanVar(value=False)
        self._build_ui()

    def _build_ui(self) -> None:
        ttk.Label(self.parent, text="黄色进度条与数字监控",
                  font=("Microsoft YaHei UI", 12, "bold")).grid(row=0, column=0, columnspan=4, sticky="w")
        ttk.Label(self.parent,
                  text="框选同时包含黄色进度条和数字的区域；整个画面持续不变时关闭前台窗口。",
                  foreground="#555", wraplength=470).grid(row=1, column=0, columnspan=4, sticky="w", pady=(2, 5))
        ttk.Button(self.parent, text="选择监控区域", command=self.select_region).grid(row=2, column=0, sticky="w")
        self.region_label = ttk.Label(self.parent, text="尚未选择区域", wraplength=340)
        self.region_label.grid(row=2, column=1, columnspan=3, sticky="w", padx=8)
        fields = [
            ("无变化秒数", self.stall_seconds), ("检测间隔 (ms)", self.check_interval),
            ("最少黄色像素", self.min_yellow_pixels), ("变化容差 (%)", self.change_percent),
        ]
        for index, (label, variable) in enumerate(fields):
            row, pair = 3 + index // 2, index % 2
            ttk.Label(self.parent, text=label).grid(row=row, column=pair * 2, sticky="w", pady=3)
            ttk.Entry(self.parent, textvariable=variable, width=7).grid(row=row, column=pair * 2 + 1, sticky="w")
        ttk.Checkbutton(self.parent, text=f"已追踪的黄色进度条连续消失 {self.MISSING_SECONDS} 秒后关闭窗口",
                        variable=self.close_on_disappearance).grid(row=5, column=0, columnspan=4, sticky="w")
        buttons = ttk.Frame(self.parent)
        buttons.grid(row=6, column=0, columnspan=4, sticky="w", pady=5)
        self.start_button = ttk.Button(buttons, text="开始监控", command=self.start)
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(buttons, text="停止监控", command=self.stop, state="disabled")
        self.stop_button.pack(side="left", padx=8)
        self.status = tk.StringVar(value="状态：待机")
        ttk.Label(self.parent, textvariable=self.status, wraplength=470).grid(row=7, column=0, columnspan=4, sticky="w")
        ttk.Label(self.parent, text="提示：区域尽量只包含进度条和数字；动态背景会被视为变化。",
                  foreground="#666", wraplength=470).grid(row=8, column=0, columnspan=4, sticky="w", pady=(5, 0))

    def select_region(self) -> None:
        RegionSelector(self.root, self._region_selected)

    def _region_selected(self, region: Region) -> None:
        self.region = region
        self.region_label.configure(
            text=f"({region.left}, {region.top})–({region.right}, {region.bottom})，{region.width}×{region.height}")
        getattr(self, "on_state_change", lambda: None)()

    def _settings(self) -> tuple[float, int, int, float, bool]:
        values = (self.stall_seconds.get(), self.check_interval.get(),
                  self.min_yellow_pixels.get(), self.change_percent.get(), self.close_on_disappearance.get())
        if values[0] <= 0 or values[1] < 50 or values[2] < 1 or not 0 <= values[3] <= 100:
            raise ValueError("无变化秒数须大于 0，间隔至少 50 ms，黄色像素至少 1，容差须为 0–100%。")
        return values

    def start(self) -> bool:
        if self.running:
            return True
        if self.region is None:
            messagebox.showwarning("提示", "请先选择同时包含黄色进度条和数字的区域。")
            return False
        if ImageGrab is None:
            messagebox.showerror("缺少依赖", "画面监控需要 Pillow，请重新运行 run.bat 安装依赖。")
            return False
        try:
            settings = self._settings()
        except (ValueError, tk.TclError) as exc:
            messagebox.showwarning("监控设置无效", str(exc))
            return False
        self.running = True
        self.active_region = self.region
        self.stop_event = threading.Event()
        self.start_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self.status.set("状态：正在等待黄色进度画面")
        threading.Thread(target=self._monitor, args=(self.region, settings, self.stop_event), daemon=True).start()
        getattr(self, "on_state_change", lambda: None)()
        return True

    def stop(self, silent: bool = False) -> None:
        if not self.running:
            return
        self.running = False
        self.stop_event.set()
        self.start_button.configure(state="normal")
        self.stop_button.configure(state="disabled")
        self.status.set("状态：已停止" if not silent else "状态：待机")
        getattr(self, "on_state_change", lambda: None)()

    def _monitor(self, region: Region, settings: tuple[float, int, int, float, bool],
                 stop_event: threading.Event | None = None) -> None:
        if stop_event is None:
            stop_event = self.stop_event

        def post(callback, *args, **kwargs):
            def dispatch():
                if self.stop_event is stop_event and not stop_event.is_set():
                    callback(*args, **kwargs)
            self.post(dispatch)

        stall_seconds, interval, min_yellow, tolerance, close_on_disappearance = settings
        previous: bytes | None = None
        unchanged_since: float | None = None
        missing_since: float | None = None
        tracking = False
        try:
            while not stop_event.is_set():
                image = ImageGrab.grab(bbox=(region.left, region.top, region.right, region.bottom))
                signature, yellow_count = visual_signature(image)
                now = time.monotonic()
                wait = interval / 1000
                if yellow_count < min_yellow:
                    # After recovery even an identical signature starts a fresh stall timer.
                    previous = None
                    unchanged_since = None
                    if tracking and close_on_disappearance:
                        if missing_since is None:
                            missing_since = now
                        remaining = self.MISSING_SECONDS - (now - missing_since)
                        if remaining <= 0:
                            post(self._close_foreground_window, disappeared=True)
                            return
                        wait = min(wait, remaining)
                        post(self.status.set, f"状态：黄色进度条消失，若未恢复将在 {remaining:.1f} 秒后关闭当前窗口")
                    else:
                        post(self.status.set, "状态：区域内未检测到足够的黄色进度条")
                else:
                    tracking = True
                    missing_since = None
                    if previous is None or signature_difference(previous, signature) > tolerance / 100:
                        unchanged_since = now
                        post(self.status.set, "状态：检测到进度或数字变化，重新计时")
                    elif unchanged_since is not None:
                        remaining = stall_seconds - (now - unchanged_since)
                        if remaining <= 0:
                            post(self._close_foreground_window)
                            return
                        post(self.status.set, f"状态：画面未变化，{remaining:.1f} 秒后关闭当前窗口")
                    previous = signature
                stop_event.wait(wait)
        except Exception as exc:
            post(self._failed, exc)

    def _close_foreground_window(self, disappeared: bool = False) -> None:
        if not self.running or self.stop_event.is_set():
            return
        close_error: Exception | None = None
        hwnd = None
        try:
            import ctypes
            hwnd = ctypes.windll.user32.GetForegroundWindow()
            if not hwnd:
                raise RuntimeError("未找到前台窗口")
        except Exception as exc:
            close_error = exc
        self.on_close_trigger()
        self.stop(silent=True)
        screenshot_result = ""
        capture = getattr(self, "on_before_close", None)
        if capture is not None:
            try:
                path = capture("yellow_disappeared" if disappeared else "yellow_stall",
                               getattr(self, "active_region", None) or self.region)
                screenshot_result = f"；截图：{path}"
            except Exception as exc:
                screenshot_result = f"；截图保存失败：{exc}"
        play_notification_sound(self.root)
        try:
            if close_error is not None:
                raise close_error
            ctypes.windll.user32.PostMessageW(hwnd, 0x0010, 0, 0)
            self.status.set((f"状态：黄色进度条连续消失 {self.MISSING_SECONDS} 秒，已发送关闭指令" if disappeared
                             else "状态：黄色进度条和数字长时间未变化，已发送关闭指令") + screenshot_result)
        except Exception as exc:  # pragma: no cover - depends on the Windows desktop
            self.status.set(f"状态：关闭当前窗口失败：{exc}{screenshot_result}")
        finally:
            self.running = False
            self.stop_event.set()
            self.start_button.configure(state="normal")
            self.stop_button.configure(state="disabled")

    def _failed(self, error: Exception) -> None:
        self.stop()
        messagebox.showerror("黄色进度监控失败", str(error))


def main() -> None:
    try:
        import ctypes
        ctypes.windll.user32.SetProcessDPIAware()
    except (ImportError, AttributeError):  # pragma: no cover - only available on Windows
        pass
    root = tk.Tk()
    try:
        root.iconname(APP_NAME)
        ttk.Style().theme_use("vista")
    except tk.TclError:
        pass
    MacroApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
