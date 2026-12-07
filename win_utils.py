"""Windows-specific utilities: HiDPI awareness, Win32 clipboard, URL helper, single-instance guard."""

from __future__ import annotations

import ctypes
import sys
import time
import webbrowser
from ctypes import wintypes

# Win32 constants
_CF_UNICODETEXT = 13
_GMEM_MOVEABLE = 0x0002
_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
_ERROR_ALREADY_EXISTS = 183


def enable_high_dpi_awareness() -> str:
    """Enable Windows Per-Monitor V2 DPI awareness before Tk or mss initializes.

    Returns a short string describing the awareness mode applied.
    """
    if sys.platform != "win32":
        return "non-windows"

    # 1) Windows 10 1703+ Per-Monitor V2 (best for mixed-DPI multi-monitor & crisp UI/mss)
    try:
        user32 = ctypes.windll.user32
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        if user32.SetProcessDpiAwarenessContext(_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2):
            return "Per-Monitor V2"
    except Exception:
        pass

    # 2) Windows 8.1+ Per-Monitor V1
    try:
        shcore = ctypes.windll.shcore
        shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
        shcore.SetProcessDpiAwareness.restype = ctypes.c_long
        if shcore.SetProcessDpiAwareness(2) == 0:
            return "Per-Monitor V1"
    except Exception:
        pass

    # 3) Legacy System DPI Aware
    try:
        ctypes.windll.user32.SetProcessDPIAware()
        return "System DPI Aware"
    except Exception:
        return "Default"


def copy_to_clipboard(text: str) -> bool:
    """Write Unicode text directly to the Windows clipboard via Win32 API.

    Using Win32 API directly ensures clipboard updates succeed even when the
    Tkinter window is hidden in the system tray, and data persists after exit.
    """
    if sys.platform != "win32" or text is None:
        return False

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    # Explicitly declare 64-bit safe signatures so HANDLE/pointers never truncate
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL

    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL

    encoded = (text + "\0").encode("utf-16-le")
    size = len(encoded)

    # Another app may briefly lock the clipboard; retry a few times gracefully
    opened = False
    for _ in range(6):
        if user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.015)

    if not opened:
        return False

    hglobal = None
    try:
        if not user32.EmptyClipboard():
            return False

        hglobal = kernel32.GlobalAlloc(_GMEM_MOVEABLE, size)
        if not hglobal:
            return False

        ptr = kernel32.GlobalLock(hglobal)
        if not ptr:
            kernel32.GlobalFree(hglobal)
            hglobal = None
            return False

        try:
            ctypes.memmove(ptr, encoded, size)
        finally:
            kernel32.GlobalUnlock(hglobal)

        if not user32.SetClipboardData(_CF_UNICODETEXT, hglobal):
            kernel32.GlobalFree(hglobal)
            hglobal = None
            return False

        # Ownership of hglobal now belongs to Windows; do NOT free it
        hglobal = None
        return True
    finally:
        user32.CloseClipboard()


def is_probably_url(text: str) -> bool:
    """Return True if text looks like an http/https URL."""
    stripped = text.strip()
    lower = stripped.lower()
    return lower.startswith("http://") or lower.startswith("https://")


def open_url(text: str) -> bool:
    """Open URL in the user's default browser if it has a safe web scheme."""
    stripped = text.strip()
    if not is_probably_url(stripped):
        return False
    return bool(webbrowser.open(stripped))


class SingleInstanceGuard:
    """Prevent accidental duplicate launches via a named Windows mutex."""

    def __init__(self, mutex_name: str = "Local\\AntigravityScreenQRMonitorMutex") -> None:
        self._handle = None
        self.already_running = False
        if sys.platform != "win32":
            return

        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.GetLastError.argtypes = []
        kernel32.GetLastError.restype = wintypes.DWORD

        handle = kernel32.CreateMutexW(None, False, mutex_name)
        if handle:
            self._handle = handle
            if kernel32.GetLastError() == _ERROR_ALREADY_EXISTS:
                self.already_running = True

    def release(self) -> None:
        if self._handle and sys.platform == "win32":
            try:
                kernel32 = ctypes.windll.kernel32
                kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
                kernel32.CloseHandle.restype = wintypes.BOOL
                kernel32.CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None
