"""Keeps the calendar sign-in token encrypted on disk with Windows' built-in protection (DPAPI).

Only the same Windows user on the same computer can decrypt it.
"""

import base64
import sys

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    class _Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    _crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p

    def _crypt(func, data):
        buf = ctypes.create_string_buffer(data, len(data))
        blob_in = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        blob_out = _Blob()
        if not func(ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)):
            raise OSError("Windows could not protect the sign-in token")
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            _kernel32.LocalFree(blob_out.pbData)

    def protect(text):
        return "dpapi:" + base64.b64encode(_crypt(_crypt32.CryptProtectData, text.encode("utf-8"))).decode("ascii")

    def unprotect(stored):
        if not stored.startswith("dpapi:"):
            return ""
        return _crypt(_crypt32.CryptUnprotectData, base64.b64decode(stored[6:])).decode("utf-8")
else:
    def protect(text):
        return "plain:" + text

    def unprotect(stored):
        return stored[6:] if stored.startswith("plain:") else ""
