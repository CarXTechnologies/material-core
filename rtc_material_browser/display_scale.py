"""Resolve the catalog's per-window scale on Windows."""
import ctypes
from ctypes import wintypes as win
from functools import lru_cache

from .drag_overlay import function


REFERENCE_EDGE = 1440
SM_CYVIRTUALSCREEN = 79
MONITOR_DEFAULTTONEAREST = 2


class MonitorInfo(ctypes.Structure):
    _fields_ = [("size", win.DWORD), ("monitor", win.RECT), ("work", win.RECT), ("flags", win.DWORD)]


@lru_cache(maxsize=1)
def monitor_api():
    user = ctypes.WinDLL("user32")
    return (
        function(user, "GetSystemMetrics", ctypes.c_int, ctypes.c_int),
        function(user, "MonitorFromRect", win.HANDLE, ctypes.POINTER(win.RECT), win.DWORD),
        function(user, "GetMonitorInfoW", win.BOOL, win.HANDLE, ctypes.POINTER(MonitorInfo)),
    )


def monitor_edge(window):
    if not window.width or not window.height:
        return None
    try:
        metrics, find_monitor, info_for = monitor_api()
    except (AttributeError, OSError):
        return None
    # Blender measures window Y from the bottom of the Windows virtual desktop.
    height = metrics(SM_CYVIRTUALSCREEN)
    top = height - window.y - window.height
    bounds = win.RECT(window.x, top, window.x + window.width, top + window.height)
    monitor = find_monitor(ctypes.byref(bounds), MONITOR_DEFAULTTONEAREST)
    info = MonitorInfo(ctypes.sizeof(MonitorInfo))
    if monitor and info_for(monitor, ctypes.byref(info)):
        rect = info.monitor
        return min(rect.right - rect.left, rect.bottom - rect.top)
    return None


def interface_scale(window, preferences):
    edge = monitor_edge(window)
    resolution_scale = (edge / REFERENCE_EDGE) * preferences.view.ui_scale if edge else 1.0
    # The native Blender scale can be larger on high-DPI or accessibility setups.
    return round(min(4.0, max(0.75, resolution_scale, preferences.system.ui_scale)), 3)
