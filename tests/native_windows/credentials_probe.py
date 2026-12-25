"""Install the signed PR #48 fixture and exercise real SCM/PG forward rotation."""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

from native_windows import credential_migration as migration
from native_windows import credentials
from native_windows.install import health_http
from native_windows.maintenance import UpdateActions, connection
from native_windows.package import UnsafeOperation, digest, verify
from native_windows.runtime import manage, read_state
from native_windows.state import update
from native_windows.windows import SERVICES, exists, service_state, stop, uninstall
from tests.native_windows.windows_smoke import run


def probe(directory):
    if sys.platform != "win32" or os.getenv("GITHUB_ACTIONS") != "true":
        raise RuntimeError("Disposable Windows CI only")
    root = Path(os.environ["ProgramData"]) / "GestaoVertenteAveludada-Teste"
    program = Path(os.environ["ProgramFiles"]) / "GVA Credential Migration CI"
    if root.exists() or program.exists() or any(exists(name) for name in SERVICES.values()):
        raise RuntimeError("Requires clean synthetic paths/services")
    old = program / "releases/legacy-pr48"
    target = program / "releases/1.1.0"
    shutil.copytree(directory / "legacy-package-1.0.0", old)
    shutil.copytree(directory / "package-1.1.0", target)
    policy = directory / "policy.json"
    verify(old, policy)
    manifest = verify(target, policy)
    release = old / "payload"
    started = time.monotonic()
    run(
        [
            release / "python/python.exe", "-B", "-m", "native_windows.cli", "install",
            "--package", old, "--trust", policy, "--request-stdin",
        ],
        input=json.dumps({
            "username": "fictional-ci-admin", "password": "Validation-only-passphrase-04178!",
            "synthetic": True, "recovery_key": str(directory / "legacy-probe-recovery.pem"),
            "recovery_password": "fictional legacy probe phrase",
        }),
        cwd=release / "app", text=True,
        env={**os.environ, "GVA_NATIVE_CHANNEL": "synthetic", "PYTHONUTF8": "1"},
    )
    health_http(root)
    print(f"PR #48 installation and HTTP: {time.monotonic() - started:.1f}s", flush=True)
    state = read_state(root)
    before = credentials.legacy_roles(root)
    signed_identity = digest(root / "signing/signing.pem")
    recovery_identity = digest(root / "recovery-public.pem")
    manage(root, "shell", "-c",
        "from inventory.models import AuditEvent; AuditEvent.objects.create(action='synthetic.secrets.probe')")
    stop(SERVICES["backup"])
    backup_started = time.monotonic()
    run(
        [release / "python/python.exe", "-B", "-m", "native_windows.cli", "backup"],
        cwd=release / "app", env={**os.environ, "GVA_NATIVE_CHANNEL": "synthetic"},
    )
    original_backup = max((root / "backups").glob("gva-*.gvabackup"), key=lambda file: file.stat().st_mtime_ns)
    legacy_backup = directory / "legacy-original.gvabackup"
    shutil.copyfile(original_backup, legacy_backup)
    print(f"PR #48 backup and rehearsal: {time.monotonic() - backup_started:.1f}s", flush=True)
    journal = root / "maintenance.json"
    started = time.monotonic()
    reconcile = migration._reconcile
    injections = []

    def stop_after_owner(root, previous, future):
        reconcile(root, previous, future)
        if previous["username"] == "gva_owner":
            injections.append("first-role-committed")
            raise RuntimeError("Synthetic interruption after committing owner rotation")

    with patch.object(migration, "_reconcile", side_effect=stop_after_owner):
        try:
            update(root, manifest, UpdateActions(root, target / "payload"))
        except UnsafeOperation as error:
            assert "Rotação por concluir" in str(error)
        else:
            raise AssertionError("Expected first injected interruption")
    assert json.loads(journal.read_text())["phase"] == "credentials-migrating"
    assert credentials.path_for(root, credentials.MIGRATION).is_file()
    assert credentials.legacy_present(root)
    assert all(service_state(name) == 1 for name in SERVICES.values())

    write = credentials.write

    def stop_after_sealing(root, role, value):
        write(root, role, value)
        if role == "app":
            injections.append("both-files-sealed")
            raise RuntimeError("Synthetic interruption after sealing both roles")

    with patch.object(credentials, "write", side_effect=stop_after_sealing):
        try:
            update(root, manifest, UpdateActions(root, target / "payload"))
        except UnsafeOperation as error:
            assert "Rotação por concluir" in str(error)
        else:
            raise AssertionError("Expected second injected interruption")
    assert injections == ["first-role-committed", "both-files-sealed"]
    assert credentials.uses_sealed_roles(root) and credentials.legacy_present(root)
    assert all(service_state(name) == 1 for name in SERVICES.values())
    update(root, manifest, UpdateActions(root, target / "payload"))
    health_http(root)
    credentials.require_clean(root)
    assert not journal.exists()
    assert read_state(root)["instance"] == state["instance"]
    assert digest(root / "signing/signing.pem") == signed_identity
    assert digest(root / "recovery-public.pem") == recovery_identity
    for role, value in before.items():
        current = credentials.read(root, role)
        assert current["password"] != value["password"]
        assert current["django_key"] == value["django_key"]
        import psycopg

        try:
            with connection(root, credential=value):
                raise AssertionError("A retired password was accepted")
        except psycopg.OperationalError:
            pass
    with connection(root) as conn:
        assert conn.execute(
            "SELECT count(*) FROM inventory_auditevent WHERE action='synthetic.secrets.probe'"
        ).fetchone() == (1,)
    print(f"PR #48 update with two real interruptions and resumed activation: {time.monotonic() - started:.1f}s", flush=True)
    prove_service_acl(root)
    uninstall()
    root.rename(root.with_name(root.name + "-CredentialProbe"))
    program.rename(program.with_name(program.name + " Complete"))

    from native_windows.recovery_wizard import preview, restore

    recovery_program = program.with_name(program.name + " Recovery")
    rebuild = recovery_program / "releases/1.0.0"
    shutil.copytree(directory / "package-1.0.0", rebuild)
    manifest = verify(rebuild, policy)
    request = {
        "archive": str(legacy_backup),
        "recovery_key": str(directory / "legacy-probe-recovery.pem"),
        "recovery_password": "fictional legacy probe phrase",
        "source_package": str(directory / "legacy-package-1.0.0/package.json"),
    }
    started = time.monotonic()
    view = preview(root, rebuild / "payload", manifest, request, policy)
    outcome = restore(root, rebuild / "payload", manifest, {
        **request, "token": view["token"], "confirmed": True, "source_offline": True,
        "confirmed_identity_history": True,
    }, policy)
    assert outcome["status"] == "verified-and-running"
    assert read_state(root)["instance"] == state["instance"]
    assert digest(root / "signing/signing.pem") == signed_identity
    assert digest(root / "recovery-public.pem") == recovery_identity
    for kind in credentials.ROLES:
        current = credentials.read(root, kind)
        assert current["django_key"] == before[kind]["django_key"]
        assert current["password"] != before[kind]["password"]
    credentials.require_clean(root)
    health_http(root)
    print(f"Legacy portable recovery without source vault: {time.monotonic() - started:.1f}s", flush=True)
    uninstall()
    root.rename(root.with_name(root.name + "-LegacyRecoveryProbe"))
    recovery_program.rename(recovery_program.with_name(recovery_program.name + " Complete"))


def prove_service_acl(root):
    import ctypes
    from ctypes import wintypes as w

    checks = {"postgres": set(), "web": {"app"}, "backup": {"owner"}}
    pids = json.loads(subprocess.check_output([
        "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
        "Get-CimInstance Win32_Service | Where-Object Name -In GVAPostgres17,GVAWeb,GVABackup | "
        "Select-Object Name,ProcessId | ConvertTo-Json -Compress",
    ]))
    by_name = {row["Name"]: row["ProcessId"] for row in pids}
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    api = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    kernel.OpenProcess.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]
    api.OpenProcessToken.argtypes = [w.HANDLE, w.DWORD, ctypes.POINTER(w.HANDLE)]
    api.DuplicateToken.argtypes = [w.HANDLE, ctypes.c_int, ctypes.POINTER(w.HANDLE)]
    api.ImpersonateLoggedOnUser.argtypes = [w.HANDLE]
    # The disposable runner admin needs SeDebugPrivilege to duplicate the
    # virtual-account tokens. The read probes run under those tokens only.
    class Luid(ctypes.Structure):
        _fields_ = [("low", w.DWORD), ("high", w.LONG)]

    class TokenPrivileges(ctypes.Structure):
        _fields_ = [("count", w.DWORD), ("luid", Luid), ("attributes", w.DWORD)]

    privilege = Luid()

    kernel.GetCurrentProcess.restype = w.HANDLE
    api.LookupPrivilegeValueW.argtypes = [w.LPCWSTR, w.LPCWSTR, ctypes.POINTER(Luid)]
    api.AdjustTokenPrivileges.argtypes = [
        w.HANDLE, w.BOOL, ctypes.POINTER(TokenPrivileges), w.DWORD,
        ctypes.POINTER(TokenPrivileges), ctypes.POINTER(w.DWORD),
    ]
    assert api.LookupPrivilegeValueW(None, "SeDebugPrivilege", ctypes.byref(privilege))
    enabled, previous = TokenPrivileges(1, privilege, 2), TokenPrivileges()
    size = w.DWORD()
    current = w.HANDLE()
    assert api.OpenProcessToken(kernel.GetCurrentProcess(), 0x28, ctypes.byref(current))
    try:
        ctypes.set_last_error(0)
        assert api.AdjustTokenPrivileges(
            current, False, ctypes.byref(enabled), ctypes.sizeof(previous),
            ctypes.byref(previous), ctypes.byref(size),
        ) and not ctypes.get_last_error()
        try:
            for service, allowed in checks.items():
                process = kernel.OpenProcess(0x1000, False, by_name[SERVICES[service]])
                token, impersonation = w.HANDLE(), w.HANDLE()
                try:
                    if not process or not api.OpenProcessToken(process, 0xA, ctypes.byref(token)):
                        raise AssertionError(f"Cannot query synthetic {service} token (Win32 {ctypes.get_last_error()})")
                    assert api.DuplicateToken(token, 2, ctypes.byref(impersonation))
                    assert api.ImpersonateLoggedOnUser(impersonation)
                    try:
                        for kind in credentials.ROLES:
                            try:
                                with credentials.path_for(root, kind).open("rb") as stream:
                                    assert stream.read(1)
                            except PermissionError:
                                assert kind not in allowed
                            else:
                                assert kind in allowed
                    finally:
                        assert api.RevertToSelf()
                finally:
                    for handle in (impersonation, token, process):
                        if handle:
                            kernel.CloseHandle(handle)
        finally:
            assert api.AdjustTokenPrivileges(current, False, ctypes.byref(previous), 0, None, None)
    finally:
        kernel.CloseHandle(current)
    print("Effective SCM-token ACLs: PostgreSQL, Web and Backup separation verified", flush=True)


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    probe(Path(sys.argv[1]))
