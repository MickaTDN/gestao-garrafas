"""Install the signed PR #48 fixture and exercise real SCM/PG forward rotation."""

import json
import os
import shutil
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

PRIVATE_KEYS = (
    "signing/signing.pem", "signing/pending-reception.pem", "tls/server.key",
    "secrets/sheet-receiver/server.key", "secrets/management-wifi/server.key",
)


def configure_legacy_gateways(root, release, directory):
    """Use only the authenticated legacy package to configure all three gateways."""
    import ipaddress
    import socket
    import uuid

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes

    from tests.wifi.certificates import certificates

    if not shutil.which("openssl"):
        os.environ["PATH"] = r"C:\Program Files\Git\usr\bin" + os.pathsep + os.environ["PATH"]
    address = next(
        value for value in socket.gethostbyname_ex(socket.gethostname())[2]
        if any(ipaddress.ip_address(value) in ipaddress.ip_network(net)
               for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
    )
    configs = {}
    for kind, host, port in (
        ("publisher", "legacy-stock.synthetic.test", 8444),
        ("receiver", "legacy-sheets.synthetic.test", 8446),
        ("wifi", "legacy-wifi.synthetic.test", 8443),
    ):
        pki = directory / ("legacy-" + kind + "-pki")
        certificates(pki, host)
        config = {
            "it_approved": True, "address": address, "hostname": host,
            "port": port, "clients": [address + "/32"],
        }
        if kind == "receiver":
            fingerprint = x509.load_pem_x509_certificate((pki / "device.crt").read_bytes()).fingerprint(hashes.SHA256()).hex()
            config.update(backend_port=8767, stock_origin="https://legacy-stock.synthetic.test:8444",
                          devices={fingerprint: str(uuid.uuid4())})
        elif kind == "wifi":
            config["backend_port"] = 8766
        path = pki / "config.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        configs[kind] = str(path)
    # Old code must create its own keys and ACLs; never emulate a legacy DACL
    # using the candidate's new protection routines.
    script = """
import json, sys
from pathlib import Path
from native_windows.runtime import manage
from native_windows.publisher import configure_publisher
from native_windows.sheet_receiver import setup as receiver
from native_windows.management_wifi import setup as wifi
root = Path(sys.argv[1])
configs = json.load(sys.stdin)
manage(root, "pending_sheet_setup")
configure_publisher(root, Path(configs["publisher"]))
receiver(root, {"configuration": configs["receiver"]})
wifi(root, {"configuration": configs["wifi"]})
"""
    run(
        [release / "python/python.exe", "-B", "-c", script, root],
        input=json.dumps(configs), cwd=release / "app", text=True,
        env={**os.environ, "GVA_NATIVE_CHANNEL": "synthetic", "PYTHONUTF8": "1",
             "PYTHONPATH": str(release / "app"), "PYTHONNOUSERSITE": "1"},
    )
    assert all((root / name).is_file() for name in PRIVATE_KEYS)


def prove_standard_user(root, release, *, legacy=False):
    args = [
        "powershell.exe", "-NoProfile", "-NonInteractive", "-File",
        Path(__file__).parent / "Test-StandardUser.ps1", "-Root", root, "-Release", release,
    ]
    if legacy:
        args.append("-Legacy")
    run(args)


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
    configure_legacy_gateways(root, release, directory)
    prove_service_acl(root, gateway_keys=True, legacy=True)
    prove_standard_user(root, release, legacy=True)
    key_hashes = {name: digest(root / name) for name in PRIVATE_KEYS}
    legacy_configs = ("secrets/sheet-receiver/config.json", "secrets/management-wifi/config.json")
    for path in legacy_configs:
        assert "proxy_token" in json.loads((root / path).read_text())
    protected_fixture = directory / "legacy-token-link-original.txt"
    protected_fixture.write_bytes(b'{"proxy_token":"synthetic-retired-token"}')
    staged_link = root / (legacy_configs[0] + ".new")
    os.link(protected_fixture, staged_link)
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
    from native_windows.gateway_secrets import retire_legacy_tokens

    before_probe = digest(root / legacy_configs[0])
    try:
        retire_legacy_tokens(root)
        raise AssertionError("Legacy hardlink was accepted")
    except UnsafeOperation as error:
        assert "temporária inesperada" in str(error)
    assert staged_link.samefile(protected_fixture)
    assert protected_fixture.read_bytes() == b'{"proxy_token":"synthetic-retired-token"}'
    assert digest(root / legacy_configs[0]) == before_probe
    staged_link.unlink()  # Only the hardlink owned by this disposable probe.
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
    prove_service_acl(root, gateway_keys=True)
    prove_standard_user(root, target / "payload")
    assert {name: digest(root / name) for name in PRIVATE_KEYS} == key_hashes
    from native_windows.gateway_lifecycle import approved
    from native_windows.maintenance import backup_sources

    for role in ("publisher", "receiver", "wifi"):
        assert not approved(root, role)
        assert service_state(SERVICES[role]) == 1
    assert not any(name.endswith("/config.json.new") for name, _ in backup_sources(root))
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
    assert outcome["status"] == "verified-awaiting-IT-cutover"
    assert service_state(SERVICES["web"]) == 1
    from native_windows.recover import approve_recovery

    try:
        approve_recovery(root, {"confirmed_identity_history": True})
        raise AssertionError("An unanchored legacy backup was authorized")
    except UnsafeOperation as error:
        assert "Origem sem prova independente" in str(error)
    import base64

    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    from native_windows.recovery_cutover import CONTEXT, canonical

    isolated = json.loads((root / "recovery-verified.json").read_text())
    authority = serialization.load_pem_private_key((directory / "signing.pem").read_bytes(), password=None)
    signature = authority.sign(CONTEXT + canonical(isolated), ec.ECDSA(hashes.SHA256()))
    approve_recovery(root, {
        "confirmed_identity_history": True, "historical_receipt": base64.b64encode(signature).decode(),
    })
    assert read_state(root)["instance"] == state["instance"]
    assert digest(root / "signing/signing.pem") == signed_identity
    assert digest(root / "recovery-public.pem") == recovery_identity
    for kind in credentials.ROLES:
        current = credentials.read(root, kind)
        assert current["django_key"] == before[kind]["django_key"]
        assert current["password"] != before[kind]["password"]
    credentials.require_clean(root)
    health_http(root)
    prove_service_acl(root, gateway_keys=True)
    prove_standard_user(root, rebuild / "payload")
    assert {name: digest(root / name) for name in PRIVATE_KEYS} == key_hashes
    for role in ("publisher", "receiver", "wifi"):
        assert not approved(root, role)
        assert service_state(SERVICES[role]) == 1
    for path in ("secrets/sheet-receiver/config.json", "secrets/management-wifi/config.json"):
        assert "proxy_token" not in json.loads((root / path).read_text())
        assert not (root / (path + ".new")).exists()
    print("PASS: five legacy private keys retain identity and exact service access through migration and recovery.", flush=True)
    print(f"Legacy portable recovery without source vault: {time.monotonic() - started:.1f}s", flush=True)
    uninstall()
    root.rename(root.with_name(root.name + "-LegacyRecoveryProbe"))
    recovery_program.rename(recovery_program.with_name(recovery_program.name + " Complete"))


def prove_service_acl(root, *, archived=None, gateway_keys=False, legacy=False):
    """Ask Windows Authz to evaluate the installed DACL for each SCM SID."""
    import ctypes
    from ctypes import wintypes as w

    from native_windows.quarantine import operator_sid, security
    from native_windows.windows import assert_service_ownership

    assert_service_ownership(read_state(root)["release"])
    authz = ctypes.WinDLL("authz", use_last_error=True)
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    ptr = ctypes.c_void_p
    class Luid(ctypes.Structure):
        _fields_ = [("low", w.DWORD), ("high", w.LONG)]

    class Request(ctypes.Structure):
        _fields_ = [
            ("access", w.DWORD), ("principal", ptr), ("objects", ptr),
            ("count", w.DWORD), ("args", ptr),
        ]

    class Reply(ctypes.Structure):
        _fields_ = [
            ("count", w.DWORD), ("granted", ctypes.POINTER(w.DWORD)),
            ("sacl", ctypes.POINTER(w.DWORD)), ("error", ctypes.POINTER(w.DWORD)),
        ]

    authz.AuthzInitializeResourceManager.argtypes = [w.DWORD, ptr, ptr, ptr, w.LPCWSTR, ctypes.POINTER(ptr)]
    authz.AuthzInitializeContextFromSid.argtypes = [w.DWORD, ptr, ptr, ptr, Luid, ptr, ctypes.POINTER(ptr)]
    authz.AuthzAccessCheck.argtypes = [
        w.DWORD, ptr, ctypes.POINTER(Request), ptr, ptr, ptr, w.DWORD, ctypes.POINTER(Reply), ptr,
    ]
    authz.AuthzFreeContext.argtypes = authz.AuthzFreeResourceManager.argtypes = [ptr]
    advapi.ConvertStringSidToSidW.argtypes = [w.LPCWSTR, ctypes.POINTER(ptr)]
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        w.LPCWSTR, w.DWORD, ctypes.POINTER(ptr), ptr,
    ]
    kernel.LocalFree.argtypes = [ptr]
    manager = ptr()
    assert authz.AuthzInitializeResourceManager(1, None, None, None, None, ctypes.byref(manager))
    try:
        paths = {} if legacy else {kind: credentials.path_for(archived or root, kind) for kind in credentials.ROLES}
        if archived is not None:
            paths["postgres"] = archived / "cluster/PG_VERSION"
        keys = {}
        if gateway_keys:
            keys = {
                "signing/signing.pem": {"web", "backup", "receiver", "wifi"},
                "signing/pending-reception.pem": {"web", "backup", "receiver", "wifi"},
                "tls/server.key": {"publisher", "backup"},
                "secrets/sheet-receiver/server.key": {"receiver", "backup"},
                "secrets/management-wifi/server.key": {"wifi", "backup"},
            }
            owners = {"BA", "SY", operator_sid()}
            for name in keys:
                path = root / name
                assert security(path).split("G:", 1)[0].removeprefix("O:") in owners, name
                paths[name] = path
        by_role = {
            "postgres": set(), "web": {"app"}, "backup": {"owner"}, "publisher": set(),
            "wifi": {"app"}, "receiver": {"app"},
        }
        for service, allowed in by_role.items():
            if archived is not None:
                allowed = set()
            sid, context = ptr(), ptr()
            assert advapi.ConvertStringSidToSidW(credentials._service_sid(SERVICES[service]), ctypes.byref(sid))
            try:
                assert authz.AuthzInitializeContextFromSid(2, sid, manager, None, Luid(), None, ctypes.byref(context))
                for kind, path in paths.items():
                    if archived is None and kind in credentials.ROLES:
                        credentials._verify_acl(path, kind)
                    descriptor = ptr()
                    assert advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                        security(path), 1, ctypes.byref(descriptor), None,
                    )
                    try:
                        can_read = kind in allowed or service in keys.get(kind, set())
                        for access, admitted in (
                            (1, can_read), (2, False), (4, False),
                            (0x100, False), (0x10000, False),
                            (0x40000, False), (0x80000, False),
                        ):
                            granted, error = w.DWORD(), w.DWORD()
                            request = Request(access, None, None, 0, None)
                            reply = Reply(1, ctypes.pointer(granted), None, ctypes.pointer(error))
                            assert authz.AuthzAccessCheck(
                                0, context, ctypes.byref(request), None, descriptor,
                                None, 0, ctypes.byref(reply), None,
                            )
                            assert (error.value, granted.value) == ((0, access) if admitted else (5, 0)), (
                                service, kind, access, error.value, granted.value,
                            )
                    finally:
                        kernel.LocalFree(descriptor)
            finally:
                if context:
                    authz.AuthzFreeContext(context)
                kernel.LocalFree(sid)
    finally:
        authz.AuthzFreeResourceManager(manager)
    print("Windows Authz: permissions verified for all six SCM SIDs", flush=True)


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    probe(Path(sys.argv[1]))
