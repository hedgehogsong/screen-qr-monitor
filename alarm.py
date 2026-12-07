"""Sound alarm manager using Windows built-in winsound with synthesized WAV audio."""

from __future__ import annotations

import io
import math
import struct
import threading
import wave
from typing import Callable

try:
    import winsound
except ImportError:  # pragma: no cover - Windows-only module
    winsound = None  # type: ignore[assignment]


def _build_wav_bytes(
    tones: list[tuple[float, float]],
    sample_rate: int = 44100,
    volume: float = 0.72,
) -> bytes:
    """Synthesize a clean, high-clarity multi-tone alert WAV completely in memory.

    Args:
        tones: List of ``(frequency_hz, duration_sec)`` pairs. ``frequency_hz == 0``
            produces silence.
        sample_rate: Audio sample rate in Hz.
        volume: Peak amplitude ratio in ``(0, 1]``.
    """
    frames = bytearray()
    fade_samples = int(sample_rate * 0.012)  # 12ms smooth fade-in/out to avoid clicks

    for freq, duration in tones:
        n_samples = max(1, int(sample_rate * duration))
        if freq <= 0:
            frames.extend(b"\x00\x00" * n_samples)
            continue

        for i in range(n_samples):
            t = i / sample_rate
            # Fundamental + gentle 2nd harmonic makes the tone cut through clearly
            # on laptop speakers as well as headphones.
            raw = 0.80 * math.sin(2.0 * math.pi * freq * t) + 0.20 * math.sin(
                2.0 * math.pi * (freq * 2.0) * t
            )
            env = 1.0
            if i < fade_samples:
                env = i / fade_samples
            elif i >= n_samples - fade_samples:
                env = (n_samples - 1 - i) / fade_samples
            sample = max(-1.0, min(1.0, raw * env * volume))
            frames.extend(struct.pack("<h", int(sample * 32767)))

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))
    return buf.getvalue()


class AlarmManager:
    """Thread-safe sound alarm controller supporting continuous and single-shot modes."""

    def __init__(
        self,
        on_state_change: Callable[[bool], None] | None = None,
    ) -> None:
        self._on_state_change = on_state_change
        self._lock = threading.Lock()
        self._alarm_active = False
        self._mode = "continuous"  # "continuous" | "once"
        self._repeat_interval = 2.0
        self._shutdown = False

        self._wakeup = threading.Event()
        self._stop_signal = threading.Event()

        # Pre-generate crisp WAV waveforms in memory (zero external audio files needed)
        # Continuous pulse: sharp attention-grabbing dual-beep (~0.42s)
        self._continuous_wav = _build_wav_bytes(
            [
                (1046.5, 0.14),  # C6
                (0.0, 0.06),
                (1396.9, 0.18),  # F6
            ]
        )
        # Single / triple alert: three rising clear tones (~0.62s)
        self._once_wav = _build_wav_bytes(
            [
                (987.8, 0.13),  # B5
                (0.0, 0.06),
                (1318.5, 0.13),  # E6
                (0.0, 0.06),
                (1568.0, 0.22),  # G6
            ]
        )

        self._worker = threading.Thread(
            target=self._loop,
            name="QRAlarmWorker",
            daemon=True,
        )
        self._worker.start()

    @property
    def is_ringing(self) -> bool:
        with self._lock:
            return self._alarm_active

    def configure(self, mode: str, repeat_interval: float = 2.0) -> None:
        with self._lock:
            self._mode = "once" if mode == "once" else "continuous"
            self._repeat_interval = max(0.8, min(15.0, float(repeat_interval)))

    def trigger(self) -> None:
        """Start sounding the alarm according to the currently configured mode."""
        notify = False
        with self._lock:
            if self._shutdown:
                return
            if not self._alarm_active:
                self._alarm_active = True
                notify = True
            self._stop_signal.clear()
            self._wakeup.set()
        if notify:
            self._notify(True)

    def stop(self) -> None:
        """Immediately stop any active alarm and purge queued audio."""
        notify = False
        with self._lock:
            if self._alarm_active:
                self._alarm_active = False
                notify = True
            self._stop_signal.set()
            self._wakeup.set()
        self._purge_sound()
        if notify:
            self._notify(False)

    def play_test_sound(self, mode: str | None = None) -> None:
        """Play a one-shot preview chime asynchronously without changing alarm state."""
        use_mode = mode or self._mode
        wav = self._once_wav if use_mode == "once" else self._continuous_wav

        def _play() -> None:
            self._play_wav(wav)

        threading.Thread(target=_play, name="QRAlarmTest", daemon=True).start()

    def shutdown(self) -> None:
        with self._lock:
            self._shutdown = True
            self._alarm_active = False
            self._stop_signal.set()
            self._wakeup.set()
        self._purge_sound()

    def _notify(self, active: bool) -> None:
        if self._on_state_change is not None:
            try:
                self._on_state_change(active)
            except Exception:
                pass

    def _purge_sound(self) -> None:
        if winsound is not None:
            try:
                winsound.PlaySound(None, winsound.SND_PURGE)
            except Exception:
                pass

    def _play_wav(self, wav_bytes: bytes) -> None:
        if winsound is None:
            return
        try:
            # SND_MEMORY + SND_NODEFAULT plays synchronously on the worker thread
            # and can still be interrupted immediately by SND_PURGE from another thread.
            winsound.PlaySound(wav_bytes, winsound.SND_MEMORY | winsound.SND_NODEFAULT)
        except Exception:
            try:
                winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
            except Exception:
                pass

    def _loop(self) -> None:
        while True:
            self._wakeup.wait()
            self._wakeup.clear()

            while True:
                with self._lock:
                    if self._shutdown:
                        return
                    if not self._alarm_active:
                        break
                    mode = self._mode
                    interval = self._repeat_interval

                if mode == "once":
                    self._play_wav(self._once_wav)
                    with self._lock:
                        still_active = self._alarm_active
                        self._alarm_active = False
                    if still_active:
                        self._notify(False)
                    break

                # Continuous mode: play pulse and wait ~interval seconds unless stopped.
                self._play_wav(self._continuous_wav)
                if self._stop_signal.wait(timeout=interval):
                    break
