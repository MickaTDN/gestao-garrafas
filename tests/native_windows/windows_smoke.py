"""Actual EXE/services/update/restore with synthetic data on disposable Windows CI.

Hosted runners are Windows Server, NOT evidence of a physical Windows11 reboot.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.dont_write_bytecode = True  # Never contaminate the authenticated installed package inventory.

SMOKE_SUCCESS = (
    "Native installer: fresh EXE, services stop/start, 1.0->1.1, verified encrypted restore, "
    "downgrade refusal, stable Android identity, non-destructive uninstall: PASS"
)


def log(message, *, error=False):
    """Diagnostics must work with redirected Windows cp1252 as well as UTF-8."""
    stream = sys.stderr if error else sys.stdout
    encoding = getattr(stream, "encoding", None) or "utf-8"
    printable = str(message).encode(encoding, errors="backslashreplace").decode(encoding)
    print(printable, file=stream, flush=True)


def run(args, *, expected=0, expect_failure=False, error_log=None, **kwargs):
    # The synthetic host keeps the last preflight error across successful runs.
    # Scope that evidence to THIS invocation, including expected downgrade refusal.
    if error_log is not None:
        error_log = Path(error_log)
        error_log.unlink(missing_ok=True)
    if Path(str(args[0])).name.lower() == "powershell.exe" and "env" not in kwargs:
        # Windows PowerShell 5.1 must not import PowerShell7 modules inherited
        # from the hosted runner shell. This changes only the child process env.
        kwargs["env"] = {
            key: value for key, value in os.environ.items() if key.lower() != "psmodulepath"
        }
    kwargs.setdefault("timeout", 480)
    result = subprocess.run(list(map(str, args)), **kwargs)
    failed = result.returncode == 0 if expect_failure else result.returncode != expected
    if failed:
        detail = ""
        if error_log is not None and error_log.is_file():
            detail = "; current host error=" + error_log.read_text(encoding="utf-8-sig")
        raise RuntimeError(
            f"Synthetic command failed: {Path(str(args[0])).name}, exit={result.returncode}"
            + detail
        )
    return result


def main(directory):
    if sys.platform != "win32" or os.environ.get("GITHUB_ACTIONS") != "true":
        raise RuntimeError("Disposable Windows CI only")
    directory = Path(directory)
    from tests.native_windows.memory_probe import sample_memory

    root = Path(os.environ["PROGRAMDATA"]) / "GestaoVertenteAveludada-Teste"
    if root.exists():
        raise RuntimeError("Synthetic root already exists; never adopted")
    key = directory / "recovery.pem"
    phrase = "synthetic-recovery-only-never-use-in-production"
    host_error = directory / "host-error.txt"
    program = Path(os.environ["ProgramFiles"]) / "GVA Homologacao CI"

    def install(version, *, automatic_update=False, target=None, expected=0, password="Synthetic-only-validation-390127!", resume=False):
        log("::notice::Native smoke: installing " + version)
        request = directory / f"request-{version}.json"
        request.write_text(
            json.dumps(
                {
                    "username": "synthetic-ci-admin",
                    "password": password,
                    "synthetic": True,
                    "confirmed": resume,
                    **({"recovery_key": str(key)} if not automatic_update else {}),
                    **({"recovery_password": phrase} if not automatic_update else {}),
                }
            )
        )
        run(
            [
                directory / f"artifacts/GVA-synthetic-{version}-win-x64.exe",
                "/S",
                "/CITestRequest=" + str(request),
            ],
            expected=expected,
            error_log=host_error,
            env={**os.environ, "GVA_CI_REQUEST": str(request), "GVA_CI_PROGRAM": str(target or "")},
        )

    install("1.0.0", target=directory, expected=14)
    for password in ("12345678901234567890", "q1w2e3r4t5y6", "synthetic-ci-admin"):
        install("1.0.0", target=program, expected=1, password=password)
        assert "Palavra-passe recusada" in host_error.read_text(encoding="utf-8-sig")
        assert password not in host_error.read_text(encoding="utf-8-sig")
        assert not root.exists() and not program.exists() and not key.exists()

    from unittest.mock import patch

    from native_windows import credentials
    from native_windows.initial_resume import resume
    from native_windows.install import run_provision
    from native_windows.package import UnsafeOperation, verify
    from native_windows.windows import SERVICES, exists, native, protect

    assert not any(exists(name) for name in SERVICES.values())
    legacy = program / "releases/1.0.0"
    legacy.parent.mkdir(parents=True)
    for folder in (program, legacy.parent):
        protect(folder)
        native(["icacls.exe", folder, "/setowner", "*S-1-5-32-544"])
        native(["icacls.exe", folder, "/grant:r", "*S-1-5-32-545:(OI)(CI)RX"])
    shutil.copytree(directory / "legacy-package-1.0.0", legacy)
    old_policy = directory / "policy.json"
    request = {
        "username": "synthetic-ci-admin", "password": "Synthetic-only-validation-390127!",
        "synthetic": True, "recovery_key": str(key), "recovery_password": phrase,
        "confirmed": True,
    }
    legacy_fixture = """
import json, sys
from pathlib import Path
from unittest.mock import patch
from native_windows.install import initial, run_provision
from native_windows.package import UnsafeOperation, verify
root, package, policy = map(Path, sys.argv[1:])
def interrupt(release, request, *, root=None):
    if root is not None:
        request = {**request, "password": "12345678901234567890"}
    return run_provision(release, request, root=root)
with patch("native_windows.install.run_provision", side_effect=interrupt):
    try:
        initial(root, package / "payload", verify(package, policy), json.load(sys.stdin), policy)
    except UnsafeOperation as error:
        assert "account-provisioning" in str(error)
    else:
        raise AssertionError("Expected first installation interruption")
"""
    run(
        [legacy / "payload/python/python.exe", "-B", "-c", legacy_fixture, root, legacy, old_policy],
        cwd=legacy / "payload/app", input=json.dumps(request), text=True,
    )
    journal = root / "maintenance.json"
    assert json.loads(journal.read_text()) == {"failed": True, "phase": "account-provisioning", "version": "1.0.0"}
    original = json.loads((root / "installation.json").read_text())
    vault = root / "secrets/backup-vault.dpapi"
    preserved = {path: path.read_bytes() for path in (vault, root / "recovery-public.pem", key)}
    assert credentials.legacy_present(root)
    incoming = legacy.with_name("1.0.0-attempt-4b191bb81a514eab8ef65c11ac0a2ce6")
    shutil.copytree(directory / "package-1.0.0", incoming)
    manifest = verify(incoming, old_policy)
    sealed = None

    def stop_after_rotation(release, request, *, root=None):
        if root is None:
            return run_provision(release, request)
        raise UnsafeOperation("Synthetic interruption after credentials were committed")

    with patch("native_windows.initial_resume.run_provision", side_effect=stop_after_rotation):
        for _ in range(2):
            try:
                resume(root, incoming / "payload", manifest, request, old_policy)
            except UnsafeOperation as error:
                assert str(error) == "Synthetic interruption after credentials were committed"
            else:
                raise AssertionError("Expected interruption after rotation")
            credentials.require_clean(root)
            record = json.loads((root / "installation.json").read_text())
            assert record == original
            current = {kind: credentials.path_for(root, kind).read_bytes() for kind in credentials.ROLES}
            assert sealed is None or current == sealed
            sealed = current
    log("::notice::Legacy first install: two interruptions after DPAPI commit, prior binary still registered")
    with sample_memory("first installation resume"):
        install("1.0.0", target=program, resume=True)
    assert not journal.exists()
    assert json.loads((root / "installation.json").read_text())["instance"] == original["instance"]
    assert all(path.read_bytes() == value for path, value in preserved.items())
    log("::notice::Native smoke: initial installation complete")
    state = json.loads((root / "installation.json").read_text())
    assert Path(state["program_dir"]) == program
    release = Path(state["release"])
    sys.path.insert(0, str(release / "app"))
    from native_windows.crypto_backup import decrypt
    from native_windows.install import health_http
    from native_windows.maintenance import backup, connection, restore_check
    from native_windows.package import digest
    from native_windows.runtime import manage, read_state
    from native_windows.windows import SERVICES, activate, stop_all

    health_http(root)
    run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-File",
            Path(__file__).parent / "Test-PrivateCRT.ps1",
            "-Root",
            root,
            "-Release",
            release,
        ]
    )
    manage(root, "pending_sheet_setup")
    pending_key_before = (root / "signing/pending-reception.pem").read_bytes()
    manage(
        root,
        "shell",
        "-c",
        (Path(__file__).parent / "operation_fixture.py").read_text(encoding="utf-8"),
    )

    def export_stock(filename):
        manage(
            root,
            "shell",
            "-c",
            "import json;from pathlib import Path;from accounts.models import User;from consultation.exports import export_snapshot;Path("
            + repr(str(filename))
            + ").write_text(json.dumps(export_snapshot(actor=User.objects.get(username='synthetic-ci-admin'))))",
        )
        return json.loads(Path(filename).read_text())

    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from tests.native_windows.tls_probe import main as tls_probe

    tls_probe(root, directory)
    from tests.native_windows.sheet_receiver_probe import main as receiver_probe

    receiver_probe(root, directory)
    from tests.native_windows.management_wifi_probe import main as management_wifi_probe

    management_wifi_probe(root, directory)
    from tests.native_windows.credentials_probe import prove_service_acl

    prove_service_acl(root, gateway_keys=True)
    run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-File",
            Path(__file__).parent / "Test-StandardUser.ps1",
            "-Root",
            root,
            "-Release",
            release,
        ]
    )
    tls_before = {
        path.name: path.read_bytes() for path in (root / "tls").iterdir() if path.is_file()
    }
    packet_before = export_stock(root / "runtime/web/before.vastock.json")
    with connection(root) as conn:
        assert conn.execute(
            "SELECT count(*),sum(current_stock) FROM inventory_reference"
        ).fetchone() == (4, 33)
        assert conn.execute("SELECT count(*) FROM inventory_importbatch").fetchone()[0] == 0
        assert conn.execute("SELECT upper('água'),lower('ÁGUA')").fetchone() == ("ÁGUA", "água")
        assert (
            conn.execute("SELECT to_regclass('public.gva_native_ci_probe')").fetchone()[0] is None
        )
        source = conn.execute(
            "SELECT source_id::text,sequence FROM consultation_exportsource"
        ).fetchone()
    key_before = (root / "signing/signing.pem").read_bytes()
    # Real stop/start preserves confirmed opening balances and identity.
    stop_all()
    activate(root)
    health_http(root)
    with connection(root) as conn:
        assert (
            conn.execute("SELECT sum(current_stock) FROM inventory_reference").fetchone()[0] == 33
        )
    # Generate encrypted backup and actually restore ALL rows to a new PG database.
    stop_all()
    run(["sc.exe", "start", SERVICES["postgres"]])
    from native_windows.install import wait_database

    wait_database(root)
    with sample_memory("backup and trial restore"):
        encrypted = backup(root)
    plain = directory / "verified.tar"
    decrypt(encrypted, plain, key.read_bytes(), phrase)
    from native_windows.maintenance import backup_member, open_archive, verify_archive

    snapshot = verify_archive(plain)
    assert not any(
        name.startswith("runtime/") and not name.startswith("runtime/web/documents/")
        for name in snapshot["files"]
    )
    with open_archive(plain) as files:
        for name in ("secrets/sheet-receiver/config.json", "secrets/management-wifi/config.json"):
            with backup_member(files, name) as exported:
                assert "proxy_token" not in json.load(exported)
    restore_check(root, plain)
    plain.unlink()
    activate(root)
    # Reproduce a failed copy left by the previous installer; never reuse its bytes.
    orphan = program / "releases/1.1.0"
    orphan.mkdir()
    (orphan / "package.json").write_text("untrusted interrupted copy")
    vault = root / "secrets/backup-vault.dpapi"
    vault_before = vault.read_bytes()
    vault.unlink()
    try:
        install("1.1.0", automatic_update=True, expected=10)
        vault.write_bytes(b"corrupt synthetic vault")
        install("1.1.0", automatic_update=True, expected=10)
    finally:
        vault.write_bytes(vault_before)
        from native_windows.windows import protect

        protect(vault)
    assert read_state(root)["version"] == "1.0.0"
    install("1.1.0", automatic_update=True, target=directory, expected=15)
    with sample_memory("upgrade"):
        install("1.1.0", automatic_update=True)
    assert (orphan / "package.json").read_text() == "untrusted interrupted copy"
    assert "-attempt-" in json.loads((root / "installation.json").read_text())["release"]
    from native_windows.package import UnsafeOperation
    from native_windows.recovery_wizard import preview

    incompatible = directory / "backup-1.0.0.gvabackup"
    shutil.copyfile(encrypted, incompatible)
    state_now = (root / "installation.json").read_bytes()
    target_release = Path(json.loads(state_now)["release"])
    target_manifest = json.loads((target_release.parent / "package.json").read_text())
    try:
        preview(
            root,
            target_release,
            target_manifest,
            {"archive": str(incompatible), "recovery_key": str(key), "recovery_password": phrase},
        )
        raise AssertionError("Cross-version recovery accepted")
    except UnsafeOperation as error:
        assert "Recupere primeiro" in str(error)
    assert (root / "installation.json").read_bytes() == state_now
    assert not (root / "maintenance.json").exists()
    health_http(root)
    assert json.loads((root / "installation.json").read_text())["version"] == "1.1.0"
    assert (root / "signing/signing.pem").read_bytes() == key_before
    assert {
        path.name: path.read_bytes() for path in (root / "tls").iterdir() if path.is_file()
    } == tls_before
    with connection(root) as conn:
        assert (
            conn.execute("SELECT label FROM gva_native_ci_probe WHERE id=1").fetchone()[0]
            == "synthetic-forward-migration"
        )
    packet_after = export_stock(root / "runtime/web/after.vastock.json")
    import base64

    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

    key_object = serialization.load_pem_private_key(key_before, password=None)
    decoded = []
    for packet in (packet_before, packet_after):
        raw = base64.urlsafe_b64decode(packet["payload"] + "==")
        signature = base64.urlsafe_b64decode(packet["signature"] + "==")
        key_object.public_key().verify(
            encode_dss_signature(
                int.from_bytes(signature[:32], "big"), int.from_bytes(signature[32:], "big")
            ),
            b"vertente-stock-v2\0" + raw,
            ec.ECDSA(hashes.SHA256()),
        )
        decoded.append(json.loads(raw))
    assert decoded[0]["source_id"] == decoded[1]["source_id"]
    assert decoded[0]["sequence"] + 1 == decoded[1]["sequence"]
    assert decoded[0]["references"] == decoded[1]["references"]
    assert decoded[0]["receipts"] == decoded[1]["receipts"]
    with connection(root) as conn:
        assert conn.execute(
            "SELECT source_id::text,sequence FROM consultation_exportsource"
        ).fetchone() == (source[0], source[1] + 1)
        assert (
            conn.execute("SELECT sum(current_stock) FROM inventory_reference").fetchone()[0] == 33
        )
    log("::notice::Native smoke: update 1.0->1.1 and signed export identity verified")
    # Simulate stale filesystem version metadata after an interrupted upgrade.
    # Old 1.0 code must refuse a DB containing the NEW irreversible migration.
    from native_windows.runtime import environment
    from native_windows.state import write_json

    old_release = program / "releases/1.0.0/payload"
    current_state = json.loads((root / "installation.json").read_text())
    stop_all()
    run(["sc.exe", "start", SERVICES["postgres"]])
    wait_database(root)
    write_json(root / "installation.json", {**current_state, "release": str(old_release)})
    try:
        result = subprocess.run(
            [
                str(old_release / "python/python.exe"),
                "-s",
                "-B",
                str(old_release / "app/manage.py"),
                "shell",
                "-c",
                "from native_windows.schema import assert_current;assert_current()",
            ],
            cwd=old_release / "app",
            env=environment(root, owner=True),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=60,
        )
        assert result.returncode != 0
    finally:
        write_json(root / "installation.json", current_state)
    activate(root)
    health_http(root)
    # Old package is refused before overwriting files or changing service configuration.
    request = directory / "old.json"
    request.write_text("{}")
    run(
        [
            str(directory / "artifacts/GVA-synthetic-1.0.0-win-x64.exe"),
            "/S",
        ],
        error_log=host_error,
        expect_failure=True,
        timeout=120,
    )
    assert json.loads((root / "installation.json").read_text())["version"] == "1.1.0"
    log("::notice::Native smoke: expected downgrade refusal verified (not a recovery failure)")
    # Exact repair must replace damaged PROGRAM files without updating schema/data.
    damaged = Path(read_state(root)["release"])
    (damaged / "host/GVA.Native.exe").write_bytes(b"corrupt synthetic program file")
    install("1.1.0", automatic_update=True)
    assert Path(read_state(root)["release"]) != damaged
    assert (damaged / "host/GVA.Native.exe").read_bytes() == b"corrupt synthetic program file"
    health_http(root)
    # SQL roles are isolated; web cannot alter users' installation roles or enroll devices.
    from native_windows.credentials import read

    app = read(root, "app")
    assert not any((root / f"secrets/{role}.json").exists() for role in ("app", "owner"))
    import psycopg

    with psycopg.connect(
        host="127.0.0.1",
        port=state["db_port"],
        dbname=state["database"],
        user=app["username"],
        password=app["password"],
    ) as conn:
        assert conn.execute(
            "SELECT rolsuper,rolcreatedb,rolcreaterole FROM pg_roles WHERE rolname=current_user"
        ).fetchone() == (False, False, False)
    # Reinstall matching code after uninstall, preserving the SAME cluster/data.
    # This is not a downgrade, migration or synthetic reseed.
    uninstaller = program / "Uninstall.exe"

    def uninstall_program(*, expected=0):
        # NSIS normally launches a temporary copy and returns the launch status.
        # The documented _?= switch keeps CI attached to the actual section.
        # It is last and unquoted even though the path contains spaces.
        host_error.unlink(missing_ok=True)
        result = subprocess.run(
            f'"{uninstaller}" /S _?={program}', executable=uninstaller, cwd=directory, timeout=480
        )
        if result.returncode != expected:
            detail = host_error.read_text(encoding="utf-8-sig") if host_error.is_file() else "unavailable"
            raise RuntimeError(f"Uninstaller exit={result.returncode}, expected={expected}; Host status: {detail}")

    uninstall_program()
    assert json.loads((root / "installation.json").read_text())["uninstalled"] is True
    install("1.1.0", automatic_update=True)
    health_http(root)
    assert json.loads((root / "installation.json").read_text())["uninstalled"] is False
    assert (root / "signing/signing.pem").read_bytes() == key_before
    with connection(root) as conn:
        assert conn.execute(
            "SELECT source_id::text,sequence FROM consultation_exportsource"
        ).fetchone() == (source[0], source[1] + 1)
        assert (
            conn.execute("SELECT sum(current_stock) FROM inventory_reference").fetchone()[0] == 33
        )
    log("::notice::Native smoke: exact-version repair preserved data and signing identity")
    # The uninstaller removed the 1.0 package directory. Python cached its
    # package search path; subsequent imports must use the installed 1.1 code.
    import native_windows

    native_windows.__path__ = [
        str(
            Path(json.loads((root / "installation.json").read_text())["release"])
            / "app/native_windows"
        )
    ]
    from tests.native_windows.portable_probe import run as portable_probe

    portable_request = portable_probe(root, directory, key, phrase)
    log(
        "::notice::Native smoke: portable backup, failed-restore rollback and verified replacement: PASS"
    )
    # Actual service/DB failure after migration: all services remain disabled,
    # a durable journal blocks restart, and only NEW-root recovery may resume.
    from native_windows.maintenance import UpdateActions
    from native_windows.state import update

    class InterruptedUpdate(UpdateActions):
        def migrate(self):
            super().migrate()
            raise RuntimeError("Synthetic interruption after migration")

    current_release = Path(json.loads((root / "installation.json").read_text())["release"])
    try:
        update(root, {"version": "1.2.0"}, InterruptedUpdate(root, current_release, key, phrase))
        raise AssertionError("Synthetic update should fail")
    except RuntimeError as error:
        assert str(error) == "Synthetic interruption after migration"
    assert (root / "maintenance.json").is_file()
    for name in SERVICES.values():
        if name == SERVICES["publisher"]:
            continue
        result = subprocess.run(["sc.exe", "start", name], capture_output=True)
        assert result.returncode != 0  # disabled persists across OS restarts
    log("::notice::Native smoke: expected post-migration interruption blocked service restart")
    encrypted = max((root / "backups").glob("gva-*.gvabackup"), key=lambda p: p.stat().st_mtime)
    from native_windows.recovery_wizard import restore

    recovery_manifest = json.loads((current_release.parent / "package.json").read_text())
    request = {"credential": phrase}
    view = preview(root, current_release, recovery_manifest, request)
    assert view["maintenance"] == "possibly-migrated"
    assert view["sha256"] == digest(encrypted)
    uninstall_program(expected=1)
    with sample_memory("interrupted maintenance recovery"):
        outcome = restore(root, current_release, recovery_manifest, {
            **request, "token": view["token"], "confirmed": True,
            "source_offline": True, "confirmed_identity_history": True,
        }, root / "package-policy.json")
    interrupted = root.parent / outcome["previous_preserved"]
    assert (interrupted / "maintenance.json").is_file()
    assert (interrupted / "cluster/PG_VERSION").is_file()
    prove_service_acl(root, archived=interrupted)
    assert view["producer"]["status"] == "verified"
    assert (interrupted / "signing/signing.pem").read_bytes() == key_before
    encrypted = interrupted / "backups" / encrypted.name
    health_http(root)
    with connection(root) as conn:
        assert conn.execute("SELECT sum(current_stock) FROM inventory_reference").fetchone()[0] == 33
    # Uninstaller removes only code/services; private state, keys and encrypted backups survive.
    uninstall_program()
    assert (root / "cluster/PG_VERSION").read_text().strip() == "17"
    assert (root / "signing/signing.pem").read_bytes() == key_before
    assert encrypted.is_file()
    # Recover an actual encrypted backup in a NEW root after retaining the original
    # synthetic installation. No existing directory or database is overwritten.
    # ProgramData is on C:, while RUNNER_TEMP may be on D:. Rename only on
    # the same volume; preserve the original test cluster without copying/deleting.
    import uuid

    from native_windows.recovery_wizard import archive_installation

    archive_id = uuid.uuid4().hex
    preserved = root.with_name(root.name + "-Preserved-" + archive_id)
    archive_installation(root, preserved, root.with_name(root.name + "-RecoveryControl"), archive_id, "preserved")
    recovery_request = directory / "recovery-request.json"
    recovery_request.write_text(
        json.dumps(
            {
                "archive": str(encrypted),
                "recovery_key": str(key),
                "recovery_password": phrase,
            }
        )
    )
    run(
        [
            directory / "artifacts/GVA-synthetic-1.1.0-win-x64.exe",
            "/S",
            "/CITestRequest=" + str(recovery_request),
        ],
        error_log=host_error,
        env={**os.environ, "GVA_CI_REQUEST": str(recovery_request)},
    )
    verified = json.loads((root / "recovery-verified.json").read_text(encoding="utf-8"))
    assert verified["instance"] == current_state["instance"]
    assert verified["version"] == "1.1.0"
    assert verified["status"] == "verified-awaiting-IT-cutover"
    assert verified["producer"]["status"] == "signed-unpinned"
    assert len(verified["producer"]["source_digest"]) == 64
    # This journal intentionally survives SUCCESS: no automatic recovery cutover.
    assert json.loads((root / "maintenance.json").read_text())["phase"] == "recovery-awaiting-approval"
    assert not (root / "activation-permit").exists()
    for kind in ("web", "backup", "publisher"):
        result = subprocess.run(["sc.exe", "start", SERVICES[kind]], capture_output=True)
        assert result.returncode != 0
    assert (root / "signing/signing.pem").read_bytes() == key_before
    with connection(root) as conn:
        assert (
            conn.execute("SELECT sum(current_stock) FROM inventory_reference").fetchone()[0] == 33
        )
        assert (
            conn.execute(
                "SELECT count(*) FROM inventory_movement WHERE status='confirmed'"
            ).fetchone()[0]
            == 7
        )
        assert conn.execute(
            "SELECT source_id::text,sequence FROM consultation_exportsource"
        ).fetchone() == (source[0], source[1] + 1)
    assert preserved.is_dir()  # Original data retained, not replaced/deleted.
    assert (root / "signing/pending-reception.pem").read_bytes() == pending_key_before
    with connection(root) as conn:
        # Legacy sheets, v2 proposal/approval/exit and the device/Wi-Fi sheet.
        assert conn.execute("SELECT count(*) FROM consultation_pendingsheet").fetchone()[0] == 6
        assert (
            conn.execute(
                "SELECT count(*) FROM consultation_sheetreceipt WHERE outcome IN ('pending','duplicate') AND octet_length(original)>0"
            ).fetchone()[0]
            == 9
        )
        assert (
            conn.execute(
                "SELECT count(*) FROM consultation_sheetreceipt WHERE actor_id IS NULL"
            ).fetchone()[0]
            == 2
        )
        assert conn.execute("SELECT count(*) FROM consultation_sheetaction").fetchone()[0] == 10
        assert (
            conn.execute(
                "SELECT count(*) FROM inventory_movement WHERE status='draft' AND source_metadata ? 'reference_proposals'"
            ).fetchone()[0]
            == 1
        )
        assert (
            conn.execute(
                "SELECT current_stock FROM inventory_reference WHERE name='Nova referência sintética portátil'"
            ).fetchone()[0]
            == 0
        )
    # Retried confirmations remain read-only after a real encrypted Windows recovery.
    manage(
        root,
        "shell",
        "-c",
        "from consultation.models import SheetAction; from consultation.review import confirm_sheet; "
        "rows=list(SheetAction.objects.filter(kind='confirmed').select_related('actor')); "
        "assert len(rows)==4; "
        "[confirm_sheet(r.sheet_id,actor=r.actor,sequence=r.sequence-1,token=r.data['token'],confirmed=True) for r in rows]",
    )
    with connection(root) as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM inventory_movement WHERE status='confirmed'"
            ).fetchone()[0]
            == 7
        )
        assert conn.execute("SELECT count(*) FROM inventory_reportnumber").fetchone()[0] == 7
        assert (
            conn.execute("SELECT sum(current_stock) FROM inventory_reference").fetchone()[0] == 33
        )
    assert not (root / "runtime/receiver/approved").exists()
    assert not (root / "runtime/wifi/approved").exists()
    log(
        "::notice::Native smoke: encrypted recovery verified; data, movements and identity "
        "preserved; activation remains blocked awaiting IT cutover (journal retained by design)"
    )
    from tests.native_windows.portable_probe import fresh_destination

    fresh_destination(root, directory, portable_request)
    log("::notice::Native smoke: portable restore into a clean root with fresh services: PASS")
    log(SMOKE_SUCCESS)


def report_failure(error, root):
    # Host errors are attached by run() only when that child actually fails.
    # A prior, deliberately rejected downgrade is not evidence of recovery failure.
    detail = str(error)
    marker = Path(root) / "maintenance.json"
    if marker.is_file():
        detail += "; maintenance journal=" + marker.read_text(encoding="utf-8")
    # Safe service categories only; never dump secret/config/request files.
    from native_windows.windows import service_failure

    for kind in ("postgres", "web", "backup", "publisher", "receiver", "wifi"):
        log("::notice::Service diagnostic " + kind + ": " + service_failure(root, kind))
    import re

    for name in ("startup.json", "backend.json"):
        path = root / "runtime/receiver" / name
        if path.is_file():
            data = json.loads(path.read_text())
            safe = {
                key: value
                for key, value in data.items()
                if key in {"phase", "category"}
                and isinstance(value, str)
                and re.fullmatch(r"[A-Za-z_]{1,80}", value)
            }
            log("::notice::Receiver diagnostic " + name + ": " + json.dumps(safe))
    log(
        "::error::Native Windows smoke: " + type(error).__name__ + ": " + detail.replace("\n", " "),
        error=True,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directory")
    try:
        main(parser.parse_args().directory)
    except Exception as error:
        root = Path(os.environ["PROGRAMDATA"]) / "GestaoVertenteAveludada-Teste"
        report_failure(error, root)
        raise
