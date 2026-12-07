"""High-accuracy real-time screen QR code detection and presence-based deduplication."""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable

import cv2
import mss
import numpy as np

try:
    import zxingcpp
except ImportError:
    zxingcpp = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)


class PresenceDeduplicator:
    """Suppress duplicate alerts while a QR code stays continuously on screen.

    A code triggers a new event only when it is not currently marked active.
    Once it disappears from screen for at least ``disappear_seconds``, it is
    removed from the active set and will trigger again if it reappears later.
    """

    def __init__(self) -> None:
        self._active: dict[str, float] = {}

    @property
    def active_count(self) -> int:
        return len(self._active)

    def reset(self) -> None:
        self._active.clear()

    def update(
        self,
        detected_codes: Iterable[str],
        now: float,
        disappear_seconds: float,
    ) -> list[str]:
        """Update presence state for the current frame and return newly appeared codes."""
        cooldown = max(0.5, float(disappear_seconds))

        # 1. Expire codes that have been absent from screen for >= disappear_seconds
        expired = [
            code
            for code, last_seen in self._active.items()
            if (now - last_seen) >= cooldown
        ]
        for code in expired:
            del self._active[code]

        # 2. Register all currently visible codes and collect newly appeared ones
        newly_appeared: list[str] = []
        seen_in_frame: set[str] = set()
        for raw_code in detected_codes:
            code = raw_code.strip()
            if not code or code in seen_in_frame:
                continue
            seen_in_frame.add(code)

            if code not in self._active:
                newly_appeared.append(code)
            self._active[code] = now

        return newly_appeared


class QRDecoderEngine:
    """Dual-engine QR decoder combining WeChatQRCode (CNN+SR) and zxing-cpp.

    Models are always loaded through pure-ASCII relative paths under ``models/``
    (after ``os.chdir`` to the application root) so non-ASCII Windows paths on
    drives without 8.3 short names never interfere with OpenCV's C++ loader.
    """

    def __init__(self) -> None:
        self._wechat = None
        self._fallback_cv = cv2.QRCodeDetector()
        self._clahe = cv2.createCLAHE(clipLimit=3.2, tileGridSize=(8, 8))
        self.engine_status = "未初始化"
        self._init_engines()

    def _init_engines(self) -> None:
        parts: list[str] = []

        # 1) Initialize OpenCV WeChatQRCode using pure-ASCII relative paths
        caffe_files = (
            "models/detect.prototxt",
            "models/detect.caffemodel",
            "models/sr.prototxt",
            "models/sr.caffemodel",
        )
        onnx_files = (
            "models/detect.onnx",
            "models/sr.onnx",
        )

        wechat_ctor = getattr(cv2, "wechat_qrcode_WeChatQRCode", None)
        if wechat_ctor is None and hasattr(cv2, "wechat_qrcode"):
            wechat_ctor = getattr(cv2.wechat_qrcode, "WeChatQRCode", None)

        if wechat_ctor is not None:
            loaded = False
            if all(Path(p).is_file() for p in caffe_files):
                try:
                    self._wechat = wechat_ctor(*caffe_files)
                    parts.append("WeChatQRCode(CNN+SR)")
                    loaded = True
                except TypeError:
                    # OpenCV 5.x accepts 2 ONNX model paths instead of 4 Caffe paths
                    pass
                except Exception as exc:
                    logger.warning("Failed to load WeChatQRCode Caffe models: %s", exc)

            if not loaded and all(Path(p).is_file() for p in onnx_files):
                try:
                    self._wechat = wechat_ctor(*onnx_files)
                    parts.append("WeChatQRCode(ONNX)")
                    loaded = True
                except Exception as exc:
                    logger.warning("Failed to load WeChatQRCode ONNX models: %s", exc)

            if not loaded:
                try:
                    self._wechat = wechat_ctor()
                    parts.append("WeChatQRCode(无模型降级)")
                except Exception as exc:
                    logger.warning("Failed to initialize fallback WeChatQRCode: %s", exc)

        # 2) Check zxing-cpp availability
        if zxingcpp is not None:
            parts.append("zxing-cpp")

        if not parts:
            parts.append("OpenCV QRCodeDetector(兜底)")

        self.engine_status = " + ".join(parts)

    def _run_wechat(self, img: np.ndarray) -> list[str]:
        if self._wechat is None:
            return []
        try:
            texts, _ = self._wechat.detectAndDecode(img)
            return [t for t in texts if t and t.strip()]
        except Exception:
            return []

    def _run_zxing(self, img: np.ndarray, *, try_denoise: bool = False) -> list[str]:
        if zxingcpp is None:
            return []
        try:
            results = zxingcpp.read_barcodes(
                img,
                formats=zxingcpp.BarcodeFormat.QRCode,
                try_rotate=True,
                try_downscale=True,
                try_invert=True,
                try_denoise=try_denoise,
            )
            return [r.text for r in results if r.text and r.text.strip()]
        except Exception:
            return []

    def _run_cv_fallback(self, img: np.ndarray) -> list[str]:
        try:
            ok, decoded_info, _, _ = self._fallback_cv.detectAndDecodeMulti(img)
            if ok and decoded_info is not None:
                return [t for t in decoded_info if t and t.strip()]
        except Exception:
            pass
        return []

    @staticmethod
    def _merge_unique(target: list[str], seen: set[str], items: Iterable[str]) -> None:
        for raw in items:
            cleaned = raw.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                target.append(cleaned)

    def _decode_overlapping_tiles(
        self, img_bgr: np.ndarray, half: str = "all"
    ) -> list[str]:
        """Scan 2x2 overlapping tiles with WeChatQRCode to catch tiny screen QR codes.

        Args:
            img_bgr: Full BGR screen frame.
            half: ``"all"`` (all 4 quadrants), ``"top"`` (top 2), or ``"bottom"`` (bottom 2).
        """
        if self._wechat is None:
            return []
        h, w = img_bgr.shape[:2]
        if h < 480 or w < 640:
            return []

        found: list[str] = []
        seen: set[str] = set()

        # 16% center overlap guarantees a QR sitting on the split line
        # remains completely intact inside at least one quadrant.
        y_mid = h // 2
        x_mid = w // 2
        y_pad = int(h * 0.08)
        x_pad = int(w * 0.08)

        top_tiles = (
            img_bgr[0 : min(h, y_mid + y_pad), 0 : min(w, x_mid + x_pad)],
            img_bgr[0 : min(h, y_mid + y_pad), max(0, x_mid - x_pad) : w],
        )
        bottom_tiles = (
            img_bgr[max(0, y_mid - y_pad) : h, 0 : min(w, x_mid + x_pad)],
            img_bgr[max(0, y_mid - y_pad) : h, max(0, x_mid - x_pad) : w],
        )

        if half == "top":
            tiles = top_tiles
        elif half == "bottom":
            tiles = bottom_tiles
        else:
            tiles = top_tiles + bottom_tiles

        for tile in tiles:
            self._merge_unique(found, seen, self._run_wechat(tile))

        return found

    def _decode_enhanced_contrast(self, img_gray: np.ndarray) -> list[str]:
        """CLAHE contrast boost + adaptive binarization for faint/translucent QR codes."""
        found: list[str] = []
        seen: set[str] = set()

        clahe_gray = self._clahe.apply(img_gray)
        self._merge_unique(found, seen, self._run_zxing(clahe_gray, try_denoise=True))
        if found:
            return found

        adaptive = cv2.adaptiveThreshold(
            clahe_gray,
            255,
            cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
            cv2.THRESH_BINARY,
            25,
            7,
        )
        self._merge_unique(found, seen, self._run_zxing(adaptive))
        return found

    def _decode_enhanced_color(self, img_bgr: np.ndarray) -> list[str]:
        """RGB darkest/brightest channel extraction for pale colored or dark-theme QR codes."""
        found: list[str] = []
        seen: set[str] = set()

        # Darkest channel boosts light colored QR codes (cyan/blue/green/pink on white)
        min_chan = np.min(img_bgr, axis=2)
        min_clahe = self._clahe.apply(min_chan)
        self._merge_unique(found, seen, self._run_zxing(min_clahe))
        if found:
            return found

        # Brightest channel boosts subtle light-colored QR codes on dark themes
        max_chan = np.max(img_bgr, axis=2)
        max_clahe = self._clahe.apply(max_chan)
        self._merge_unique(found, seen, self._run_zxing(max_clahe))
        return found

    def decode_frame(
        self,
        img_bgr: np.ndarray,
        high_accuracy: bool = True,
        deep_stage: int | None = None,
    ) -> list[str]:
        """Decode all QR codes present in ``img_bgr`` with high accuracy.

        Args:
            img_bgr: Captured BGR screen image.
            high_accuracy: Enable deep enhancement passes when fast passes find nothing.
            deep_stage: When running in a real-time loop, pass ``0..3`` to rotate one
                lightweight deep-enhancement pass per frame so even 3K/4K screens stay
                comfortably within the 0.5s budget. Pass ``None`` to run all stages.
        """
        if img_bgr is None or img_bgr.size == 0:
            return []

        found: list[str] = []
        seen: set[str] = set()

        # Pass 1: WeChatQRCode CNN + Super-Resolution on full frame
        self._merge_unique(found, seen, self._run_wechat(img_bgr))

        # Pass 2: zxing-cpp on full-resolution grayscale (fast, handles inverted/dense/multi-QR)
        img_gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY)
        self._merge_unique(found, seen, self._run_zxing(img_gray))

        # Fallback if neither primary engine is available
        if self._wechat is None and zxingcpp is None:
            self._merge_unique(found, seen, self._run_cv_fallback(img_bgr))

        if found or not high_accuracy:
            return found

        # Pass 3 (high-accuracy mode, only when fast dual-engine passes found nothing):
        if deep_stage is None:
            self._merge_unique(found, seen, self._decode_overlapping_tiles(img_bgr, "all"))
            if found:
                return found
            self._merge_unique(found, seen, self._decode_enhanced_contrast(img_gray))
            if found:
                return found
            self._merge_unique(found, seen, self._decode_enhanced_color(img_bgr))
            return found

        stage = deep_stage % 4
        if stage == 0:
            self._merge_unique(found, seen, self._decode_overlapping_tiles(img_bgr, "top"))
        elif stage == 1:
            self._merge_unique(found, seen, self._decode_overlapping_tiles(img_bgr, "bottom"))
        elif stage == 2:
            self._merge_unique(found, seen, self._decode_enhanced_contrast(img_gray))
        else:
            self._merge_unique(found, seen, self._decode_enhanced_color(img_bgr))
        return found


class ScreenMonitorWorker:
    """Background screen monitoring thread using mss + QRDecoderEngine."""

    def __init__(
        self,
        decoder: QRDecoderEngine,
        on_new_codes: Callable[[list[str], str], None],
        on_stats: Callable[[float, int, str], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        self._decoder = decoder
        self._on_new_codes = on_new_codes
        self._on_stats = on_stats
        self._on_error = on_error

        self._lock = threading.Lock()
        self._scan_interval = 0.5
        self._disappear_seconds = 5.0
        self._monitor_mode = "primary"  # "primary" | "all"
        self._high_accuracy = True

        # Start paused by default (Requirement 2)
        self._monitoring_event = threading.Event()
        self._shutdown_event = threading.Event()
        self._config_changed_event = threading.Event()

        self._dedup = PresenceDeduplicator()
        self._prev_frame: np.ndarray | None = None
        self._prev_codes: list[str] = []
        self._static_deep_done: bool = False
        self._deep_stage: int = 0

        self._thread = threading.Thread(
            target=self._run,
            name="ScreenQRMonitorWorker",
            daemon=True,
        )
        self._thread.start()

    @property
    def is_monitoring(self) -> bool:
        return self._monitoring_event.is_set()

    def configure(
        self,
        *,
        scan_interval: float,
        disappear_seconds: float,
        monitor_mode: str,
        high_accuracy: bool,
    ) -> None:
        with self._lock:
            mode_changed = (
                self._monitor_mode != monitor_mode
                or self._high_accuracy != bool(high_accuracy)
            )
            self._scan_interval = max(0.2, min(10.0, float(scan_interval)))
            self._disappear_seconds = max(1.0, min(120.0, float(disappear_seconds)))
            self._monitor_mode = "all" if monitor_mode == "all" else "primary"
            self._high_accuracy = bool(high_accuracy)
            if mode_changed:
                self._prev_frame = None
                self._static_deep_done = False
                self._deep_stage = 0
        self._config_changed_event.set()

    def start_monitoring(self) -> None:
        with self._lock:
            self._dedup.reset()
            self._prev_frame = None
            self._prev_codes = []
            self._static_deep_done = False
            self._deep_stage = 0
        self._monitoring_event.set()

    def pause_monitoring(self) -> None:
        self._monitoring_event.clear()
        with self._lock:
            self._dedup.reset()
            self._prev_frame = None
            self._prev_codes = []
            self._static_deep_done = False
            self._deep_stage = 0

    def shutdown(self) -> None:
        self._shutdown_event.set()
        self._monitoring_event.set()  # wake up if paused

    def _select_monitor(self, sct: mss.mss, mode: str) -> tuple[dict, str]:
        monitors = sct.monitors
        if mode == "all" or len(monitors) < 2:
            mon = monitors[0]
            label = f"全部显示器 {mon['width']}×{mon['height']}"
            return mon, label
        mon = monitors[1]
        label = f"主显示器 {mon['width']}×{mon['height']}"
        return mon, label

    def _run(self) -> None:
        # mss must be created inside the thread that uses it (Windows GDI thread-local)
        mss_cls = getattr(mss, "MSS", mss.mss)
        with mss_cls() as sct:
            while not self._shutdown_event.is_set():
                if not self._monitoring_event.is_set():
                    self._monitoring_event.wait(timeout=0.25)
                    continue

                t0 = time.perf_counter()
                try:
                    with self._lock:
                        interval = self._scan_interval
                        disappear_sec = self._disappear_seconds
                        monitor_mode = self._monitor_mode
                        high_acc = self._high_accuracy

                    mon, mon_label = self._select_monitor(sct, monitor_mode)
                    raw_shot = sct.grab(mon)
                    frame_bgra = np.asarray(raw_shot, dtype=np.uint8)

                    # Lossless static-screen fast path: once a static screen has either
                    # found codes or completed all 4 deep-enhancement stages, skip decoding
                    # until any pixel changes.
                    same_frame = (
                        self._prev_frame is not None
                        and self._prev_frame.shape == frame_bgra.shape
                        and np.array_equal(self._prev_frame, frame_bgra)
                    )

                    if same_frame and (self._prev_codes or not high_acc or self._static_deep_done):
                        codes = list(self._prev_codes)
                    else:
                        if not same_frame:
                            self._deep_stage = 0
                            self._static_deep_done = False

                        frame_bgr = np.ascontiguousarray(frame_bgra[:, :, :3])
                        stage_arg = self._deep_stage if high_acc else None
                        codes = self._decoder.decode_frame(
                            frame_bgr,
                            high_accuracy=high_acc,
                            deep_stage=stage_arg,
                        )
                        if not same_frame:
                            self._prev_frame = frame_bgra.copy()
                        self._prev_codes = list(codes)

                        if high_acc and not codes:
                            self._deep_stage += 1
                            if self._deep_stage >= 4:
                                self._static_deep_done = True
                                self._deep_stage = 0
                        else:
                            self._static_deep_done = True

                    # Re-check if user paused while scan was in flight
                    if not self._monitoring_event.is_set() or self._shutdown_event.is_set():
                        continue

                    now = time.monotonic()
                    with self._lock:
                        new_codes = self._dedup.update(codes, now, disappear_sec)
                        active_count = self._dedup.active_count

                    elapsed_ms = (time.perf_counter() - t0) * 1000.0

                    if new_codes:
                        ts = datetime.now().strftime("%H:%M:%S")
                        self._on_new_codes(new_codes, ts)

                    if self._on_stats is not None:
                        self._on_stats(elapsed_ms, active_count, mon_label)

                except mss.exception.ScreenShotError:
                    # Occurs normally during Windows lock screen (Win+L) or UAC prompt
                    self._prev_frame = None
                    self._static_deep_done = False
                    if self._on_stats is not None:
                        self._on_stats(0.0, 0, "桌面暂时不可捕获（锁屏/UAC），等待恢复")
                    interval = max(1.0, self._scan_interval)
                except Exception as exc:
                    logger.exception("Error during screen QR scan")
                    if self._on_error is not None:
                        self._on_error(str(exc))
                    interval = 1.0

                # Wait remaining time up to scan_interval, waking immediately if stopped/reconfigured
                elapsed = time.perf_counter() - t0
                sleep_time = max(0.05, interval - elapsed)
                self._config_changed_event.clear()
                deadline = time.perf_counter() + sleep_time
                while (
                    time.perf_counter() < deadline
                    and self._monitoring_event.is_set()
                    and not self._shutdown_event.is_set()
                    and not self._config_changed_event.is_set()
                ):
                    remaining = deadline - time.perf_counter()
                    time.sleep(min(0.05, max(0.0, remaining)))
