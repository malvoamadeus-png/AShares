from __future__ import annotations

import os


def disable_quick_edit_mode() -> bool:
    """Disable QuickEdit for the current Windows console when possible.

    In the classic Windows console host, selecting text can suspend the attached
    process until the selection is cleared. This is a no-op on non-Windows
    platforms or when the current stdin is not backed by a console.
    """

    if os.name != "nt":
        return False

    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        std_input_handle = -10
        enable_extended_flags = 0x0080
        enable_quick_edit_mode = 0x0040

        handle = kernel32.GetStdHandle(std_input_handle)
        if handle in (0, -1):
            return False

        mode = wintypes.DWORD()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False

        new_mode = (mode.value | enable_extended_flags) & ~enable_quick_edit_mode
        if new_mode == mode.value:
            return True

        if not kernel32.SetConsoleMode(handle, new_mode):
            return False

        return True
    except Exception:
        return False
