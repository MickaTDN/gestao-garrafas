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
from native_windows.windows import SERVICES, exists, service_state, uninstall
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
    journal = root / "maintenance.json"
    started = time.monotonic()
    reconcile = migration._reconcile

    def stop_after_owner(root, previous, future):
        reconcile(root, previous, future)
        if previous["username"] == "gva_owner":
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
            raise RuntimeError("Synthetic interruption after sealing both roles")

    with patch.object(credentials, "write", side_effect=stop_after_sealing):
        try:
            update(root, manifest, UpdateActions(root, target / "payload"))
        except UnsafeOperation as error:
            assert "Rotação por concluir" in str(error)
        else:
            raise AssertionError("Expected second injected interruption")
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
    uninstall()
    root.rename(root.with_name(root.name + "-CredentialProbe"))
    program.rename(program.with_name(program.name + " Complete"))


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    probe(Path(sys.argv[1]))
