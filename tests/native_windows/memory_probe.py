"""System memory observations for disposable hosted Windows tests only."""

import ctypes
import threading
from contextlib import contextmanager


@contextmanager
def sample_memory(label):
    from ctypes import wintypes

    class MemoryStatus(ctypes.Structure):
        _fields_ = [("length", wintypes.DWORD), ("load", wintypes.DWORD)] + [
            (field, ctypes.c_ulonglong)
            for field in (
                "physical",
                "available",
                "page",
                "page_available",
                "virtual",
                "virtual_available",
                "extended",
            )
        ]

    done = threading.Event()
    values = []

    def read():
        status = MemoryStatus(length=ctypes.sizeof(MemoryStatus))
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            values.append((status.physical, status.available))

    def collect():
        while not done.wait(0.25):
            read()

    read()
    worker = threading.Thread(target=collect, daemon=True)
    worker.start()
    try:
        yield
    finally:
        done.set()
        worker.join()
        read()
        if values:
            mib = 1024**2
            print(
                f"Windows CI memory {label}: physical={values[0][0] // mib} MiB; minimum available={min(value[1] for value in values) // mib} MiB; samples={len(values)}",
                flush=True,
            )
