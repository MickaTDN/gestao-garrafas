"""SCM-owned consent, live authorization and fail-closed gateway reconciliation."""

import ctypes
import hashlib
import json
import socket
import struct
import time
from pathlib import Path
from uuid import uuid4

from .package import UnsafeOperation, refuse_reparse
from .runtime import read_state
from .state import exclusive
from .windows import SERVICES, administrator, native, service_state, stop

CONFIG = {
    "publisher": "publisher.json",
    "receiver": "secrets/sheet-receiver/config.json",
    "wifi": "secrets/management-wifi/config.json",
}
VALUE = "GVAGatewayConsent"


def _registry(role, *, write=False, access=0):
    import winreg

    return winreg.OpenKey(
        winreg.HKEY_LOCAL_MACHINE, rf"SYSTEM\CurrentControlSet\Services\{SERVICES[role]}",
        access=access or (winreg.KEY_QUERY_VALUE | (winreg.KEY_SET_VALUE if write else 0)),
    )


def config_for(root, role):
    path = Path(root) / CONFIG[role]
    refuse_reparse(path)
    return json.loads(path.read_text(encoding="utf-8"))


def _binding(root, role, config):
    public = {key: value for key, value in config.items() if key not in {"proxy_token", "enabled"}}
    value = [read_state(root)["instance"], role, public]
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def _consent(role):
    import winreg

    try:
        with _registry(role) as key:
            return winreg.QueryValueEx(key, VALUE)[0], winreg.QueryValueEx(key, "Start")[0]
    except FileNotFoundError:
        return None, None


def approved(root, role):
    if not (Path(root) / CONFIG[role]).is_file():
        return False
    consent, _ = _consent(role)
    if not isinstance(consent, str):
        return False
    return consent.split(":", 1)[0] == _binding(root, role, config_for(root, role))


def backend_authorized(role, consent):
    """Check current administrator intent and SCM revocation for every request."""
    if not consent:
        return False
    try:
        current, start_mode = _consent(role)
        return current == consent and start_mode in (2, 3)
    except OSError:
        return False


def revoke(role):
    import winreg

    try:
        with _registry(role, write=True) as key:
            winreg.DeleteValue(key, VALUE)
            winreg.FlushKey(key)
    except FileNotFoundError:
        pass


def revoke_all():
    for role in CONFIG:
        revoke(role)


def suspend(root):
    selected = [role for role in CONFIG if approved(root, role)]
    revoke_all()
    return selected


def restore_intent(root, selected):
    for role in selected:
        _authorize(root, role, config_for(root, role))


def _authorize(root, role, config):
    import winreg

    with _registry(role, write=True) as key:
        winreg.SetValueEx(key, VALUE, 0, winreg.REG_SZ, _binding(root, role, config) + ":" + uuid4().hex)
        winreg.FlushKey(key)


def _job(role, *, required=False):
    from ctypes import wintypes as w

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenJobObjectW.argtypes = [w.DWORD, w.BOOL, w.LPCWSTR]
    kernel.OpenJobObjectW.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.GetCurrentProcess.restype = w.HANDLE
    kernel.IsProcessInJob.argtypes = [w.HANDLE, w.HANDLE, ctypes.POINTER(w.BOOL)]
    job = kernel.OpenJobObjectW(4, False, r"Global\GVA.Gateway." + SERVICES[role])
    if not job:
        if ctypes.get_last_error() == 2 and not required:
            return False
        raise UnsafeOperation("Job do gateway inacessível ou não reconciliado.")
    try:
        if required:
            member = w.BOOL()
            if not kernel.IsProcessInJob(kernel.GetCurrentProcess(), job, ctypes.byref(member)) or not member.value:
                raise UnsafeOperation("O gateway não pertence ao Job do supervisor SCM.")
        return True
    finally:
        kernel.CloseHandle(job)


def listeners(family=2):
    """Return port and PID for local TCP listeners, without inspecting credentials."""
    api = ctypes.WinDLL("iphlpapi").GetExtendedTcpTable
    uint = ctypes.c_uint32
    api.argtypes = [ctypes.c_void_p, ctypes.POINTER(uint), ctypes.c_int, uint, uint, uint]
    api.restype = uint
    size = uint()
    for _ in range(3):
        data = ctypes.create_string_buffer(size.value)
        code = api(data if size.value else None, ctypes.byref(size), False, family, 3, 0)
        if code == 0:
            length, offset = (24, 8) if family == 2 else (56, 20)
            count = struct.unpack_from("<I", data, 0)[0]
            if 4 + length * count > len(data):
                break
            return {
                (
                    socket.ntohs(struct.unpack_from("<I", data, 4 + i * length + offset)[0] & 0xFFFF),
                    struct.unpack_from("<I", data, 4 + (i + 1) * length - 4)[0],
                )
                for i in range(count)
            }
        if code != 122:
            break
    raise UnsafeOperation("Não foi possível reconciliar os listeners TCP do gateway.")


def quiet_ports(config):
    requested = {config.get("port", 8444), config.get("backend_port")}
    if any(port in requested for port, _ in listeners() | listeners(23)):
        raise UnsafeOperation("Existe um listener não reconciliado numa porta do gateway.")


def assert_reconciled(root, roles=tuple(CONFIG)):
    """Called from elevated maintenance. Never kill a process based on a port/name."""
    from .credentials import _service_sid
    from .quarantine import system_tool

    root = Path(root)
    for _ in range(20):
        if all(service_state(SERVICES[role]) in (None, 1) and not _job(role) for role in roles):
            break
        time.sleep(0.25)
    else:
        raise UnsafeOperation("O gateway ou o Job anterior continua ativo. Preserve os dados.")
    for role in roles:
        if (root / CONFIG[role]).is_file():
            quiet_ports(config_for(root, role))

    # An earlier executable may never have joined a Job. Detect even a
    # gateway-owned process that has not opened its HTTP listener yet.
    sids = [_service_sid(SERVICES[role]) for role in roles]
    program = str(read_state(root)["program_dir"]) if (root / "installation.json").is_file() else ""
    command = r"""
$ErrorActionPreference='Stop'
[Console]::InputEncoding=[Text.UTF8Encoding]::new($false)
$spec=ConvertFrom-Json ([Console]::In.ReadToEnd())
$images='GVA.Native.exe','python.exe','nginx.exe'
foreach ($p in Get-CimInstance Win32_Process | Where-Object Name -In $images) {
    $fromGva = $spec.program -and $p.ExecutablePath -and $p.ExecutablePath.StartsWith($spec.program + '\', [StringComparison]::OrdinalIgnoreCase)
    try { $owner = Invoke-CimMethod -InputObject $p -MethodName GetOwnerSid }
    catch {
        if ($fromGva -and (Get-Process -Id $p.ProcessId -ErrorAction SilentlyContinue)) { exit 3 }
        continue
    }
    if ($owner.Sid -in $spec.sids -or ($fromGva -and $owner.ReturnValue -ne 0)) { exit 3 }
}
"""
    import subprocess

    result = subprocess.run(
        [system_tool(r"WindowsPowerShell\v1.0\powershell.exe"), "-NoProfile", "-NonInteractive", "-Command", command],
        input=json.dumps({"sids": sids, "program": program}), encoding="utf-8",
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30,
    )
    if result.returncode:
        raise UnsafeOperation("Existe um processo de gateway por reconciliar. Não foram terminados processos externos.")


def admit_start(root, role, config):
    _job(role, required=True)
    auth_registry_readonly(role)
    consent, mode = _consent(role)
    if (
        mode not in (2, 3) or not isinstance(consent, str)
        or consent.split(":", 1)[0] != _binding(root, role, config)
    ):
        raise UnsafeOperation("O gateway exige aprovação da informática registada no SCM.")
    quiet_ports(config)
    return consent


def auth_registry_readonly(role):
    """Prove that the effective virtual account cannot write its SCM consent."""
    for access in (0x0002, 0x40000, 0x80000):  # KEY_SET_VALUE, WRITE_DAC, WRITE_OWNER
        try:
            with _registry(role, access=access):
                raise UnsafeOperation("A conta do gateway pode alterar a sua autorização no SCM.")
        except PermissionError:
            continue


def control(root, role, request, validate):
    from .windows import assert_service_ownership

    administrator()
    root = Path(root)
    with exclusive(root):
        assert_service_ownership(read_state(root)["release"])
        name = SERVICES[role]
        revoke(role)
        native(["sc.exe", "config", name, "start=", "disabled"])
        stop(name)
        assert_reconciled(root, (role,))
        from .gateway_secrets import cleanup_stopped

        cleanup_stopped(root, (role,))
        if request.get("enable") is not True:
            return
        if request.get("it_network_ready") is not True or (root / "maintenance.json").exists():
            raise UnsafeOperation("Confirme DNS, certificados, revogação e firewall aprovados pela informática.")
        config = config_for(root, role)
        validate(config)
        _authorize(root, role, config)
        try:
            native(["sc.exe", "config", name, "start=", "delayed-auto"])
            native(["sc.exe", "start", name])
            for _ in range(120):
                status = service_state(name)
                if status == 4:
                    return
                if status in (None, 1):
                    break
                time.sleep(0.5)
            raise UnsafeOperation("O gateway não concluiu o arranque verificado.")
        except Exception:
            revoke(role)
            native(["sc.exe", "config", name, "start=", "disabled"])
            stop(name)
            raise


def wait_frontend(role, port, process):
    from ctypes import wintypes as w

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenJobObjectW.argtypes = [w.DWORD, w.BOOL, w.LPCWSTR]
    kernel.OpenJobObjectW.restype = w.HANDLE
    kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    kernel.OpenProcess.restype = w.HANDLE
    kernel.IsProcessInJob.argtypes = [w.HANDLE, w.HANDLE, ctypes.POINTER(w.BOOL)]
    kernel.CloseHandle.argtypes = [w.HANDLE]
    for _ in range(60):
        if process.poll() is not None:
            break
        owners = {pid for current, pid in listeners() | listeners(23) if current == port}
        if owners:
            # No child holds a job handle while waiting. The service remains the
            # only long-lived owner, including during Nginx start-up.
            job = kernel.OpenJobObjectW(4, False, r"Global\GVA.Gateway." + SERVICES[role])
            if not job:
                raise UnsafeOperation("Não foi possível verificar o Job do listener.")
            try:
                for pid in owners:
                    handle = kernel.OpenProcess(0x1000, False, pid)
                    if not handle:
                        raise UnsafeOperation("Listener do gateway não verificável.")
                    try:
                        member = w.BOOL()
                        if not kernel.IsProcessInJob(handle, job, ctypes.byref(member)) or not member.value:
                            raise UnsafeOperation("O listener não pertence ao Job do gateway.")
                    finally:
                        kernel.CloseHandle(handle)
                return
            finally:
                kernel.CloseHandle(job)
        time.sleep(0.25)
    raise UnsafeOperation("O gateway não abriu um listener próprio.")
