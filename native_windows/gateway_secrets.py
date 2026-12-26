"""Private, one-start proxy credentials and portable non-secret settings."""

import ctypes
import json
import os
import re
import secrets
from contextlib import contextmanager
from ctypes import wintypes as w
from pathlib import Path
from uuid import uuid4

from .ntfs_security import PTR, handle_sddl, locked_object
from .package import UnsafeOperation, refuse_reparse
from .state import write_json

CONFIGS = {"secrets/management-wifi/config.json", "secrets/sheet-receiver/config.json"}
# Only interrupted atomic writes of these exact configurations, not arbitrary
# .new files or retained historical material. Never delete the originals.
LEGACY_CONFIG_TEMP = {name.casefold() + ".new" for name in CONFIGS}
CURRENT = re.compile(r"gva-nginx-[a-f0-9]{32}\.conf\Z")
ADMIN = re.compile(r"gva-nginx-admin-[a-f0-9]{32}\.conf\Z")
PREVIOUS = re.compile(r"nginx-[a-f0-9]{32}\.conf\Z")
PRINCIPALS = {"S-1-5-32-544": "BA", "S-1-5-18": "SY"}
RIGHTS = {"BA": {"FA", "0X1F01FF"}, "SY": {"FA", "0X1F01FF"}}


def public_config(stream):
    config = json.load(stream)
    config.pop("proxy_token", None)
    return config


def backend_token():
    token = os.environ.pop("GVA_GATEWAY_TOKEN", "")
    if not re.fullmatch(r"[a-f0-9]{64}", token):
        raise UnsafeOperation("Segredo transitório do proxy indisponível.")
    return token


def _check_acl(sddl, sid, *, directory=False, legacy=False, owner=None):
    preceding, dacl = sddl.split("D:", 1)
    actual_owner = preceding.split("G:", 1)[0].removeprefix("O:")
    actual_owner = PRINCIPALS.get(actual_owner, actual_owner)
    owners = {owner or sid}
    if directory or legacy:
        owners |= {"BA", "SY"}
    if actual_owner not in owners:
        raise UnsafeOperation("Proprietário do ficheiro transitório não autorizado.")
    flags, opener, entries = dacl.partition("(")
    if "P" not in flags and not legacy:
        raise UnsafeOperation("DACL transitória não protegida.")
    seen = set()
    allowed = {**RIGHTS, sid: {"0X1301BF"}}
    ace_flags_allowed = {"OICI", "CIOI"} if directory else ({"", "ID"} if legacy else {""})
    for ace in re.findall(r"\(([^()]*)\)", opener + entries):
        kind, ace_flags, mask, object_, inherited_type, principal = ace.split(";")
        principal = PRINCIPALS.get(principal, principal)
        if (
            kind != "A" or ace_flags not in ace_flags_allowed or object_ or inherited_type or principal in seen
            or mask.upper() not in allowed.get(principal, set())
        ):
            raise UnsafeOperation("ACL do ficheiro transitório não autorizada.")
        seen.add(principal)
    if seen != set(allowed):
        raise UnsafeOperation("Permissões obrigatórias do ficheiro transitório em falta.")


def _windows():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    api = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel.LocalFree.argtypes = [PTR]
    kernel.CloseHandle.argtypes = [w.HANDLE]
    api.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        w.LPCWSTR, w.DWORD, ctypes.POINTER(PTR), PTR,
    ]
    return kernel, api


def _create(path, sid, data, *, owner):
    class Attributes(ctypes.Structure):
        _fields_ = [("length", w.DWORD), ("descriptor", PTR), ("inherit", w.BOOL)]

    kernel, api = _windows()
    kernel.CreateFileW.argtypes = [
        w.LPCWSTR, w.DWORD, w.DWORD, ctypes.POINTER(Attributes), w.DWORD, w.DWORD, w.HANDLE,
    ]
    kernel.CreateFileW.restype = w.HANDLE
    kernel.WriteFile.argtypes = [w.HANDLE, PTR, w.DWORD, ctypes.POINTER(w.DWORD), PTR]
    kernel.FlushFileBuffers.argtypes = [w.HANDLE]
    descriptor = PTR()
    acl = f"O:{owner}D:P(A;;FA;;;BA)(A;;FA;;;SY)(A;;0x1301bf;;;{sid})"
    if not api.ConvertStringSecurityDescriptorToSecurityDescriptorW(acl, 1, ctypes.byref(descriptor), None):
        raise UnsafeOperation("Não foi possível preparar a ACL do ficheiro transitório.")
    try:
        # CREATE_NEW plus an explicit security descriptor at the kernel boundary.
        # No secret bytes exist before the effective descriptor is checked.
        attributes = Attributes(ctypes.sizeof(Attributes), descriptor, False)
        handle = kernel.CreateFileW(str(path), 0x40020000, 0, ctypes.byref(attributes), 1, 0x00200100, None)
    finally:
        kernel.LocalFree(descriptor)
    if handle == PTR(-1).value:
        raise UnsafeOperation("Não foi possível criar exclusivamente a configuração transitória do gateway.")
    try:
        _check_acl(handle_sddl(handle), sid, owner=owner)
        length = w.DWORD()
        if (
            not kernel.WriteFile(handle, data, len(data), ctypes.byref(length), None)
            or length.value != len(data) or not kernel.FlushFileBuffers(handle)
        ):
            raise UnsafeOperation("Não foi possível concluir a configuração transitória do gateway.")
    finally:
        kernel.CloseHandle(handle)


def _remove(path, sid, *, legacy=False, owner=None):
    # Check and dispose of the same handle. A substitute file, reparse point,
    # hardlink or handle held by an unreconciled process is never removed.
    kernel, _ = _windows()
    kernel.SetFileInformationByHandle.argtypes = [w.HANDLE, w.DWORD, PTR, w.DWORD]
    with locked_object(path, deleting=True) as handle:
        _check_acl(handle_sddl(handle), sid, legacy=legacy, owner=owner)
        delete = w.BOOL(True)
        if not kernel.SetFileInformationByHandle(handle, 4, ctypes.byref(delete), ctypes.sizeof(delete)):
            raise UnsafeOperation("Não foi possível remover com segurança a configuração transitória.")


@contextmanager
def _runtime(runtime, sid):
    refuse_reparse(runtime)
    with locked_object(runtime, directory=True) as handle:
        _check_acl(handle_sddl(handle), sid, directory=True)
        yield


def _cleanup(runtime, sid):
    for path in runtime.iterdir():
        name = path.name.casefold()
        if CURRENT.fullmatch(name):
            _remove(path, sid)
        elif ADMIN.fullmatch(name):
            _remove(path, sid, owner="BA")
        elif name == "nginx.conf" or PREVIOUS.fullmatch(name):
            _remove(path, sid, legacy=True)
        elif name.startswith(("gva-nginx-", "nginx-")) and name.endswith(".conf"):
            raise UnsafeOperation("Foi encontrada uma configuração transitória não reconhecida.")


def _sid(role):
    from .credentials import _service_sid
    from .windows import SERVICES

    return _service_sid(SERVICES[role])


@contextmanager
def runtime_config(runtime, role, config, render, *, token=True, administrative=False):
    runtime = Path(runtime)
    sid = _sid(role)
    owner = "BA" if administrative else sid
    if token:
        config = {**config, "proxy_token": secrets.token_hex(32)}
    prefix = "gva-nginx-admin-" if administrative else "gva-nginx-"
    path = runtime / (prefix + uuid4().hex + ".conf")
    with _runtime(runtime, sid):
        _cleanup(runtime, sid)
        _create(path, sid, render(config).encode("utf-8"), owner=owner)
        try:
            yield config, path
        finally:
            _remove(path, sid, owner=owner)


def retire_legacy_tokens(root):
    # Call only after reconciliation with all gateway services stopped.
    for name in sorted(CONFIGS):
        path = Path(root) / name
        refuse_reparse(path)
        if path.exists():
            refuse_reparse(path.with_suffix(".json.new"))
            config = json.loads(path.read_text(encoding="utf-8"))
            if "proxy_token" in config:
                config.pop("proxy_token")
                write_json(path, config, durable=True)
    cleanup_stopped(root)


def cleanup_stopped(root, roles=("wifi", "receiver", "publisher")):
    for role in roles:
        runtime = Path(root) / "runtime" / role
        if runtime.is_dir():
            sid = _sid(role)
            with _runtime(runtime, sid):
                _cleanup(runtime, sid)
