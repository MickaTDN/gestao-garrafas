"""One-use local kernel pipe for PostgreSQL's restricted-token initdb child."""

import ctypes
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from ctypes import wintypes as w

from .package import UnsafeOperation


@contextmanager
def password_pipe(password, postgres_sid):
    # initdb re-executes on Windows with a restricted token. An explicit
    # endpoint survives that re-exec without relying on inherited stdin.
    class SecurityAttributes(ctypes.Structure):
        _fields_ = [
            ("length", w.DWORD), ("descriptor", ctypes.c_void_p), ("inherit", w.BOOL),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    ptr = ctypes.c_void_p
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        w.LPCWSTR, w.DWORD, ctypes.POINTER(ptr), ptr,
    ]
    kernel.CreateNamedPipeW.argtypes = [
        w.LPCWSTR, w.DWORD, w.DWORD, w.DWORD, w.DWORD, w.DWORD, w.DWORD,
        ctypes.POINTER(SecurityAttributes),
    ]
    kernel.CreateNamedPipeW.restype = w.HANDLE
    kernel.ConnectNamedPipe.argtypes = [w.HANDLE, ptr]
    kernel.WriteFile.argtypes = [w.HANDLE, ptr, w.DWORD, ctypes.POINTER(w.DWORD), ptr]
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.LocalFree.argtypes = [ptr]

    descriptor = ptr()
    if not advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        f"D:P(A;;GRGW;;;{postgres_sid})", 1, ctypes.byref(descriptor), None,
    ):
        raise UnsafeOperation("Não foi possível restringir o pipe de inicialização PostgreSQL.")
    name = rf"\\.\pipe\GVA-Postgres-{uuid.uuid4().hex}"
    try:
        # First instance, outbound only, one local client, nonblocking I/O.
        attributes = SecurityAttributes(ctypes.sizeof(SecurityAttributes), descriptor, False)
        pipe = kernel.CreateNamedPipeW(name, 0x80002, 0x9, 1, 4096, 0, 0, ctypes.byref(attributes))
    finally:
        kernel.LocalFree(descriptor)
    if pipe == ptr(-1).value:
        raise UnsafeOperation("Não foi possível reservar o pipe local de inicialização PostgreSQL.")
    stopped = threading.Event()

    def send():
        while not stopped.is_set():
            connected = kernel.ConnectNamedPipe(pipe, None)
            code = ctypes.get_last_error()
            if connected or code == 535:  # ERROR_PIPE_CONNECTED
                data = (password + "\n").encode("ascii")
                size = w.DWORD()
                return bool(
                    kernel.WriteFile(pipe, data, len(data), ctypes.byref(size), None)
                    and size.value == len(data)
                )
            if code != 536:  # ERROR_PIPE_LISTENING
                return False
            stopped.wait(0.02)
        return False

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(send)
            try:
                yield name
                if not result.result(timeout=1):
                    raise UnsafeOperation("O PostgreSQL não recebeu a credencial temporária.")
            finally:
                stopped.set()
    finally:
        kernel.CloseHandle(pipe)
