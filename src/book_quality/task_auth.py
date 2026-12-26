"""Local Windows generic credential. Never sent to the Web UI."""

import os
import ctypes as c
from ctypes import wintypes as w

TARGET = "paddleocr/book-v1/pc-gpu"


class Credential(c.Structure):
    _fields_ = [
        ("flags", w.DWORD),
        ("kind", w.DWORD),
        ("name", w.LPWSTR),
        ("comment", w.LPWSTR),
        ("stamp", w.FILETIME),
        ("size", w.DWORD),
        ("data", c.c_void_p),
        ("persist", w.DWORD),
        ("count", w.DWORD),
        ("attrs", c.c_void_p),
        ("alias", w.LPWSTR),
        ("user", w.LPWSTR),
    ]


def token(value=None):
    if os.name != "nt":
        return os.getenv("SCAN_BOOK_TOKEN", "")
    lib = c.WinDLL("advapi32", use_last_error=True)
    if value:
        buf = c.create_string_buffer(value.encode())
        entry = Credential(
            kind=1,
            name=TARGET,
            user="home",
            size=len(buf) - 1,
            data=c.addressof(buf),
            persist=2,
        )
        if not lib.CredWriteW(c.byref(entry), 0):
            raise c.WinError(c.get_last_error())
    ptr = c.POINTER(Credential)()
    if not lib.CredReadW(TARGET, 1, 0, c.byref(ptr)):
        if c.get_last_error() == 1168:
            return ""
        raise c.WinError(c.get_last_error())
    try:
        return c.string_at(ptr.contents.data, ptr.contents.size).decode()
    finally:
        lib.CredFree(ptr)
