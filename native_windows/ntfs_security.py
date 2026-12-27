"""NTFS handle and security descriptor operations used by native protection."""

import ctypes
import os
from contextlib import contextmanager
from ctypes import wintypes as w

from .package import UnsafeOperation

PTR = ctypes.c_void_p
SECURITY = 7  # Owner, group and DACL.


def handle_sddl(handle):
    api = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [PTR]
    api.GetSecurityInfo.argtypes = [
        w.HANDLE, w.DWORD, w.DWORD, PTR, PTR, PTR, PTR, ctypes.POINTER(PTR),
    ]
    api.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        PTR, w.DWORD, w.DWORD, ctypes.POINTER(w.LPWSTR), PTR,
    ]
    descriptor, result = PTR(), w.LPWSTR()
    if api.GetSecurityInfo(handle, 1, SECURITY, None, None, None, None, ctypes.byref(descriptor)):
        raise UnsafeOperation("Não foi possível verificar a segurança do objeto aberto.")
    try:
        if not api.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor, 1, SECURITY, ctypes.byref(result), None,
        ):
            raise UnsafeOperation("Não foi possível ler a DACL do objeto aberto.")
        return result.value
    finally:
        if result:
            kernel.LocalFree(result)
        kernel.LocalFree(descriptor)


@contextmanager
def locked_object(path, *, directory=False, deleting=False):
    """Refuse redirects and exclude replacement until the caller closes the handle."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, PTR, w.DWORD, w.DWORD, w.HANDLE]
    kernel.CreateFileW.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]

    access = 0x30080 if deleting else (0x20080 if directory else 0x80000000)
    flags = 0x02200000 if directory else 0x00200000  # OPEN_REPARSE_POINT, optional BACKUP_SEMANTICS
    handle = kernel.CreateFileW(str(path), access, 1, None, 3, flags, None)
    if handle == PTR(-1).value:
        raise UnsafeOperation("Não foi possível abrir o objeto NTFS com exclusão de escrita e remoção.")
    try:
        verify_object(handle, directory=directory)
        yield handle
    finally:
        kernel.CloseHandle(handle)


def verify_object(handle, *, directory=False):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)

    class Information(ctypes.Structure):
        _fields_ = [
            ("attributes", w.DWORD), ("created", w.FILETIME), ("accessed", w.FILETIME),
            ("written", w.FILETIME), ("volume", w.DWORD), ("size_high", w.DWORD),
            ("size_low", w.DWORD), ("links", w.DWORD), ("id_high", w.DWORD), ("id_low", w.DWORD),
        ]

    kernel.GetFileInformationByHandle.argtypes = [w.HANDLE, ctypes.POINTER(Information)]
    info = Information()
    if (
        not kernel.GetFileInformationByHandle(handle, ctypes.byref(info))
        or info.attributes & 0x400
        or bool(info.attributes & 0x10) != directory
        or (not directory and info.links != 1)
    ):
        raise UnsafeOperation("Objeto NTFS redirecionado ou com ligações físicas.")


def replace_by_handle(handle, target):
    """Atomically rename the open, verified NTFS object over a sibling."""
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.SetFileInformationByHandle.argtypes = [w.HANDLE, w.DWORD, PTR, w.DWORD]
    name = str(target.absolute()).encode("utf-16-le")

    class Rename(ctypes.Structure):
        _fields_ = [
            ("replace", w.BOOL), ("root", w.HANDLE), ("length", w.DWORD),
            ("name", ctypes.c_ubyte * (len(name) + 2)),
        ]

    info = Rename()
    info.replace, info.length = True, len(name)
    info.name[:len(name)] = name
    if not api.SetFileInformationByHandle(handle, 3, ctypes.byref(info), ctypes.sizeof(info)):
        raise UnsafeOperation("Não foi possível substituir atomicamente a configuração verificada.")


def read_handle(handle, limit):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.ReadFile.argtypes = [w.HANDLE, PTR, w.DWORD, ctypes.POINTER(w.DWORD), PTR]
    data, length = ctypes.create_string_buffer(limit), w.DWORD()
    if not kernel.ReadFile(handle, data, limit, ctypes.byref(length), None):
        raise UnsafeOperation("Não foi possível ler o objeto NTFS verificado.")
    return data.raw[:length.value]


@contextmanager
def restore_privilege():
    if os.name != "nt":
        raise UnsafeOperation("O restauro de permissões requer Windows.")
    api = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]

    class Luid(ctypes.Structure):
        _fields_ = [("low", w.DWORD), ("high", w.LONG)]

    class Privileges(ctypes.Structure):
        _fields_ = [("count", w.DWORD), ("luid", Luid), ("attributes", w.DWORD)]

    api.OpenProcessToken.argtypes = [w.HANDLE, w.DWORD, ctypes.POINTER(w.HANDLE)]
    api.LookupPrivilegeValueW.argtypes = [w.LPCWSTR, w.LPCWSTR, ctypes.POINTER(Luid)]
    api.AdjustTokenPrivileges.argtypes = [
        w.HANDLE, w.BOOL, ctypes.POINTER(Privileges), w.DWORD,
        ctypes.POINTER(Privileges), ctypes.POINTER(w.DWORD),
    ]
    token, uid, previous, size = w.HANDLE(), Luid(), Privileges(), w.DWORD()
    if not api.OpenProcessToken(kernel.GetCurrentProcess(), 0x28, ctypes.byref(token)):
        raise UnsafeOperation("Não foi possível verificar o privilégio de restauro de ACL.")
    try:
        if not api.LookupPrivilegeValueW(None, "SeRestorePrivilege", ctypes.byref(uid)):
            raise UnsafeOperation("O privilégio de restauro de ACL não está disponível.")
        requested = Privileges(1, uid, 2)
        ctypes.set_last_error(0)
        if not api.AdjustTokenPrivileges(
            token, False, ctypes.byref(requested), ctypes.sizeof(previous),
            ctypes.byref(previous), ctypes.byref(size),
        ) or ctypes.get_last_error():
            raise UnsafeOperation("O privilégio de restauro de ACL não foi concedido.")
        try:
            yield
        finally:
            if not api.AdjustTokenPrivileges(token, False, ctypes.byref(previous), 0, None, None):
                raise UnsafeOperation("Não foi possível repor o estado do privilégio de restauro.")
    finally:
        kernel.CloseHandle(token)


def set_sddl(path, sddl):
    api = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    api.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        w.LPCWSTR, w.DWORD, ctypes.POINTER(PTR), PTR,
    ]
    api.SetFileSecurityW.argtypes = [w.LPCWSTR, w.DWORD, PTR]
    kernel.LocalFree.argtypes = [PTR]
    descriptor = PTR()
    if not api.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(descriptor), None):
        raise UnsafeOperation("O descritor original de segurança é inválido.")
    try:
        flags = sddl.split("D:", 1)[1].split("(", 1)[0]
        protection = 0x80000000 if "P" in flags else 0x20000000
        if not api.SetFileSecurityW(str(path), SECURITY | protection, descriptor):
            raise UnsafeOperation("Não foi possível repor o descritor original de segurança.")
    finally:
        kernel.LocalFree(descriptor)
