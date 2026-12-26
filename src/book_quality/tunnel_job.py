"""Terminate only this client's tunnel when Windows closes the application."""

import ctypes as c
from ctypes import wintypes as w


class Limits(c.Structure):
    _fields_ = [
        ("process_time", c.c_longlong),
        ("job_time", c.c_longlong),
        ("flags", w.DWORD),
        ("min", c.c_size_t),
        ("max", c.c_size_t),
        ("count", w.DWORD),
        ("affinity", c.c_size_t),
        ("priority", w.DWORD),
        ("schedule", w.DWORD),
    ]


class Extended(c.Structure):
    _fields_ = [
        ("limits", Limits),
        ("counters", c.c_ulonglong * 6),
        ("memory", c.c_size_t * 4),
    ]


_job = None


def bind(proc):
    global _job
    lib = c.WinDLL("kernel32", use_last_error=True)
    if _job is None:
        lib.CreateJobObjectW.restype = w.HANDLE
        job = w.HANDLE(lib.CreateJobObjectW(None, None))
        settings = Extended()
        settings.limits.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not job or not lib.SetInformationJobObject(
            job, 9, c.byref(settings), c.sizeof(settings)
        ):
            raise c.WinError(c.get_last_error())
        _job = job
    if not lib.AssignProcessToJobObject(_job, w.HANDLE(int(proc._handle))):
        raise c.WinError(c.get_last_error())
