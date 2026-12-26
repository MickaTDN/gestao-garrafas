"""Private, one-start proxy credentials and portable non-secret settings."""

import ctypes
import json
import os
import re
import secrets
from contextlib import contextmanager
from ctypes import wintypes as w
from pathlib import Path, PurePosixPath
from uuid import uuid4

from .ntfs_security import (
    PTR,
    handle_sddl,
    locked_object,
    read_handle,
    replace_by_handle,
    verify_object,
)
from .package import UnsafeOperation, refuse_reparse

CONFIGS = {"secrets/management-wifi/config.json", "secrets/sheet-receiver/config.json"}
# Only interrupted atomic writes of these exact configurations, not arbitrary
# .new files or retained historical material. Never delete the originals.
LEGACY_CONFIG_TEMP = {name.casefold() + ".new" for name in CONFIGS}
CURRENT = re.compile(r"gva-nginx-[a-f0-9]{32}\.conf\Z")
ADMIN = re.compile(r"gva-nginx-admin-[a-f0-9]{32}\.conf\Z")
RETIRE = re.compile(r"\.gva-retire-[a-f0-9]{32}\.tmp\Z")
PREVIOUS = re.compile(r"nginx-[a-f0-9]{32}\.conf\Z")
PRINCIPALS = {"S-1-5-32-544": "BA", "S-1-5-18": "SY"}
RIGHTS = {"BA": {"FA", "0X1F01FF"}, "SY": {"FA", "0X1F01FF"}}


def is_config_temporary(name):
    member = PurePosixPath(name.casefold())
    return member.as_posix() in LEGACY_CONFIG_TEMP or (
        (member.parent / "config.json").as_posix() in CONFIGS and RETIRE.fullmatch(member.name) is not None
    )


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


def _create(path, sid, data, *, owner, replace=None, backup_sid=None):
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
    acl = f"O:{owner}D:P(A;;FA;;;BA)(A;;FA;;;SY)"
    acl += f"(A;;FR;;;{sid})(A;;FR;;;{backup_sid})" if replace else f"(A;;0x1301bf;;;{sid})"
    if not api.ConvertStringSecurityDescriptorToSecurityDescriptorW(acl, 1, ctypes.byref(descriptor), None):
        raise UnsafeOperation("Não foi possível preparar a ACL do ficheiro transitório.")
    try:
        # CREATE_NEW plus an explicit security descriptor at the kernel boundary.
        # No secret bytes exist before the effective descriptor is checked.
        attributes = Attributes(ctypes.sizeof(Attributes), descriptor, False)
        access = 0x40020080 | (0x10000 if replace else 0)
        flags = 0x80200080 if replace else 0x00200100
        handle = kernel.CreateFileW(str(path), access, 0, ctypes.byref(attributes), 1, flags, None)
    finally:
        kernel.LocalFree(descriptor)
    if handle == PTR(-1).value:
        raise UnsafeOperation("Não foi possível criar exclusivamente a configuração transitória do gateway.")
    try:
        verify_object(handle)
        if replace:
            _check_retirement_acl(handle_sddl(handle), {sid, backup_sid})
        else:
            _check_acl(handle_sddl(handle), sid, owner=owner)
        length = w.DWORD()
        if (
            not kernel.WriteFile(handle, data, len(data), ctypes.byref(length), None)
            or length.value != len(data) or not kernel.FlushFileBuffers(handle)
        ):
            raise UnsafeOperation("Não foi possível concluir a configuração transitória do gateway.")
        if replace:
            verify_object(handle)
            replace_by_handle(handle, replace)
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


def _check_retirement_acl(sddl, readers):
    owner, dacl = sddl.split("D:", 1)
    if owner.split("G:", 1)[0] not in {"O:BA", "O:S-1-5-32-544"} or "P" not in dacl.split("(", 1)[0]:
        raise UnsafeOperation("Proprietário ou DACL da configuração temporária inválidos.")
    expected = {**RIGHTS, **{sid: {"FR", "0X120089"} for sid in readers}}
    for kind, flags, mask, obj, inherited, sid in (
        ace.split(";") for ace in re.findall(r"\(([^()]*)\)", dacl)
    ):
        if kind != "A" or flags or obj or inherited or mask.upper() not in expected.pop(PRINCIPALS.get(sid, sid), ()):
            raise UnsafeOperation("ACL da configuração temporária inválida.")
    if expected:
        raise UnsafeOperation("ACL da configuração temporária incompleta.")


def _reject_legacy_staging(path):
    # Refuse the old deterministic slot, even a dangling link or a regular
    # unexpected file. Never open it for writing or remove it.
    try:
        path.with_name(path.name + ".new").lstat()
    except FileNotFoundError:
        pass
    else:
        raise UnsafeOperation("Configuração temporária inesperada. Preserve os ficheiros para diagnóstico.")


def _retire_config(path, role):
    from .quarantine import admit_acl, operator_sid

    operator = operator_sid()
    sid, backup_sid = _sid(role), _sid("backup")
    with locked_object(path.parent, directory=True) as directory:
        admit_acl(handle_sddl(directory), operator)
        _reject_legacy_staging(path)
        for stale in path.parent.glob(".gva-retire-*.tmp"):
            if not RETIRE.fullmatch(stale.name):
                raise UnsafeOperation("Nome de configuração temporária inesperado.")
            kernel, _ = _windows()
            kernel.SetFileInformationByHandle.argtypes = [w.HANDLE, w.DWORD, PTR, w.DWORD]
            with locked_object(stale, deleting=True) as handle:
                _check_retirement_acl(handle_sddl(handle), {sid, backup_sid})
                delete = w.BOOL(True)
                if not kernel.SetFileInformationByHandle(handle, 4, ctypes.byref(delete), ctypes.sizeof(delete)):
                    raise UnsafeOperation("Configuração temporária não pôde ser reconciliada.")
        with locked_object(path) as handle:
            admit_acl(handle_sddl(handle), operator)
            raw = read_handle(handle, 1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise UnsafeOperation("Configuração de gateway demasiado grande.")
            config = json.loads(raw)
        if "proxy_token" in config:
            del config["proxy_token"]
            temporary = path.parent / (".gva-retire-" + uuid4().hex + ".tmp")
            _create(temporary, sid, json.dumps(config, sort_keys=True).encode(), owner="BA",
                    replace=path, backup_sid=backup_sid)


def retire_legacy_tokens(root):
    # Call only after reconciliation with all gateway services stopped.
    paths = [Path(root) / name for name in sorted(CONFIGS)]
    for path in paths:
        refuse_reparse(path)
        _reject_legacy_staging(path)
    for path in paths:
        if path.exists():
            _retire_config(path, "wifi" if "management-wifi" in path.parts else "receiver")
    cleanup_stopped(root)


def cleanup_stopped(root, roles=("wifi", "receiver", "publisher")):
    for role in roles:
        runtime = Path(root) / "runtime" / role
        if runtime.is_dir():
            sid = _sid(role)
            with _runtime(runtime, sid):
                _cleanup(runtime, sid)
