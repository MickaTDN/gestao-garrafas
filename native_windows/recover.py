"""Recovery ONLY into a new installation, using the matching code package."""

import json
import shutil
import tempfile
import uuid
from pathlib import Path

from . import credentials
from .crypto_backup import decrypt
from .encrypted_spool import EncryptedSpool
from .install import create_cluster, prepare_acl
from .maintenance import (
    backup_member,
    evidence,
    grants,
    matching_evidence,
    open_archive,
    pg_tool,
    restore_material,
    verify_archive,
)
from .package import UnsafeOperation, digest, refuse_reparse
from .recovery_cutover import ISOLATED, control_path, record_isolated
from .runtime import read_state
from .state import exclusive, write_json
from .windows import administrator, configure, protect


def recover(root, release, manifest, request, trust_path):
    administrator()
    root = Path(root)
    refuse_reparse(root)
    refuse_reparse(release)
    if root.exists() and any(root.iterdir()):
        raise UnsafeOperation(
            "A recuperação exige uma pasta NOVA; nenhum dado existente foi substituído."
        )
    from .quarantine import check_acl

    control = control_path(root)
    refuse_reparse(control)
    control.mkdir(exist_ok=True)
    protect(control)
    check_acl(control, private=True)
    with exclusive(control):
        return _recover(root, release, manifest, request, trust_path, control)


def _recover(root, release, manifest, request, trust_path, control):
    from .gateway_lifecycle import assert_reconciled
    from .recovery_wizard import check_other_archives

    if (root.exists() and any(root.iterdir())) or (control / "pending.json").exists():
        raise UnsafeOperation("É necessária uma pasta nova. Preserve o restauro interrompido.")
    check_other_archives(root)
    assert_reconciled(root)
    root.mkdir(parents=True, exist_ok=True)
    protect(root)
    operation = uuid.uuid4().hex
    write_json(root / "maintenance.json", {"phase": "recovery-started", "operation": operation}, durable=True)
    with tempfile.TemporaryDirectory(dir=control) as temporary, EncryptedSpool(root) as plain:
        archive = Path(request["archive"])
        refuse_reparse(archive)
        frozen = Path(temporary) / "input.gvabackup"
        shutil.copyfile(archive, frozen)
        backup_sha256 = digest(frozen)
        pem = Path(request["recovery_key"]).read_bytes()
        phrase = request["recovery_password"]
        metadata = decrypt(
            frozen,
            plain,
            pem,
            phrase,
        )
        if metadata.get("package_sha256") != digest(Path(release).parent / "package.json"):
            raise UnsafeOperation(
                "Recuperação exige o instalador exato do backup, não apenas o mesmo número de versão."
            )
        if metadata["version"] != manifest["version"] or metadata["channel"] != manifest["channel"]:
            raise UnsafeOperation(
                "Recupere primeiro com a versão exata do backup; atualize apenas depois da validação."
            )
        saved = verify_archive(plain)
        from .recovery_wizard import validate_snapshot

        with open_archive(plain) as data:
            state = validate_snapshot(data, metadata, saved, manifest)
            from .backup_origin import verify_recovery

            origin = verify_recovery(saved, metadata, request)
            django_key = credentials.portable_key(data, pem, phrase)
        from .windows import SERVICES, exists, free_port

        if any(exists(name) for name in SERVICES.values()):
            raise UnsafeOperation("A recuperação exige máquina/VM isolada sem estes serviços.")
        free_port(state["db_port"])
        free_port(state["http_port"])
        with open_archive(plain) as data:
            restore_material(data, root)
        (root / "secrets").mkdir(exist_ok=True)
        (root / "package-policy.json").write_bytes(Path(trust_path).read_bytes())
        publisher = root / "publisher.json"
        if publisher.is_file():
            config = json.loads(publisher.read_text())
            write_json(publisher, {**config, "enabled": False})
        state["release"] = str(release)
        state["program_dir"] = str(Path(release).parents[2])
        state["uninstalled"] = False
        write_json(root / "installation.json", state)
        assert_reconciled(root)
        try:
            configure(root, release, create=True)
            prepare_acl(root)
            credentials.initialize(root, django_key)
            create_cluster(root)
            with open_archive(plain) as data, backup_member(data, "database.dump") as dump:
                pg_tool(root, "pg_restore", state["database"], stdin=dump)
            from .maintenance import connection

            with connection(root) as conn:
                actual = evidence(conn)
                if not matching_evidence(actual, saved["evidence"]):
                    raise UnsafeOperation("O restauro difere do original; arranque continua bloqueado.")
            grants(root)
            from .backup_vault import bind_recovered

            try:
                bind_recovered(root, state["instance"], pem, phrase)
            except Exception as error:
                raise UnsafeOperation(
                    "Restauro conservado. Não foi possível configurar o cofre local; mantenha os serviços parados e guarde a credencial original."
                ) from error
            record_isolated(
                root, control, operation, source=saved, origin=origin,
                backup_sha256=backup_sha256, expected=saved["evidence"], actual=actual,
            )
        except Exception:
            from .windows import disable_all, stop_all

            disable_all()
            stop_all()
            raise
    # Keep the maintenance gate with only the local database available for
    # reconciliation. The restored Android sequence or history may be stale.
    return {"status": ISOLATED, "producer": origin, "operation": operation}


def approve_recovery(root, request):
    """Authorize the exact reconciled result and then release the service gate."""
    from datetime import datetime, timezone

    from .gateway_lifecycle import assert_reconciled, revoke_all
    from .install import health_http, wait_database
    from .maintenance import connection, validate_material
    from .package import verify
    from .quarantine import check_acl
    from .recovery_cutover import (
        authorize_origin,
        fingerprint,
        material_fingerprint,
        read_record,
        verified_receipt,
    )
    from .runtime import manage
    from .windows import (
        SERVICES,
        activate,
        assert_service_ownership,
        disable_all,
        enable_autostart,
        native,
        service_state,
        stop_all,
    )

    administrator()
    root = Path(root)
    control = control_path(root)
    refuse_reparse(root)
    refuse_reparse(control)
    check_acl(root)
    check_acl(control, private=True)
    with exclusive(control), exclusive(root):
        permit = root / "activation-permit"
        refuse_reparse(permit)
        if (
            request.get("confirmed_identity_history") is not True
            or permit.exists()
        ):
            raise UnsafeOperation(
                "A aprovação exige um restauro verificado e conferência explícita da informática."
            )
        journal, receipt = verified_receipt(root, control)
        authorization = authorize_origin(root, receipt, request)
        state = read_state(root)
        package = verify(Path(state["release"]).parent, root / "package-policy.json")
        if package["version"] != state["version"] or package["channel"] != state["channel"]:
            raise UnsafeOperation("O pacote de destino diverge do restauro reconciliado.")
        assert_service_ownership(state["release"])
        assert_reconciled(root)
        pending = control / "pending.json"
        if pending.exists() and read_record(pending, private=True).get("id") != receipt["operation"]:
            raise UnsafeOperation("Existe outra recuperação pendente. Preserve os diários.")
        released = False
        try:
            disable_all()
            revoke_all()
            native(["sc.exe", "config", SERVICES["postgres"], "start=", "demand"])
            if service_state(SERVICES["postgres"]) not in (2, 4):
                native(["sc.exe", "start", SERVICES["postgres"]])
            wait_database(root)
            manage(root, "check", "--fail-level", "WARNING")
            manage(root, "migrate", "--check")
            validate_material(root)
            with connection(root) as conn:
                if (
                    fingerprint(evidence(conn)) != receipt["reconciliation"]["restored_sha256"]
                    or material_fingerprint(root) != receipt["signing_sha256"]
                ):
                    raise UnsafeOperation("Os dados ou a identidade restaurada mudaram após a reconciliação.")
            stop_all()
            assert_reconciled(root)
            pending.unlink(missing_ok=True)
            write_json(root / "recovery-approved.json", {
                "operation": receipt["operation"],
                "receipt_sha256": fingerprint(receipt),
                "authorization": authorization,
                "identity_and_history_reviewed": True,
                "approved_at": datetime.now(timezone.utc).isoformat(),
            }, durable=True)
            # The authorization is durable before the gate opens. At no point
            # does a temporary activation permit bypass a recovery journal.
            (root / "maintenance.json").unlink()
            released = True
            activate(root, demand=True)
            health_http(root)
            enable_autostart(root)
        except Exception:
            try:
                if released:
                    write_json(root / "maintenance.json", journal, durable=True)
            finally:
                try:
                    disable_all()
                finally:
                    stop_all()
            raise


def repair_program(root, release, manifest):
    """Replace program files with an exact signed package, without reseeding/migrating."""
    from .gateway_lifecycle import assert_reconciled
    from .install import health_http
    from .maintenance import UpdateActions
    from .runtime import manage
    from .state import exclusive
    from .windows import activate, assert_service_ownership, disable_all, enable_autostart, stop_all

    root = Path(root)
    with exclusive(root):
        state = read_state(root)
        if (
            manifest["version"] != state["version"]
            or digest(Path(release).parent / "package.json") != state.get("package_sha256")
            or (root / "maintenance.json").exists()
        ):
            raise UnsafeOperation(
                "Repor programa exige o pacote exato e ausência de manutenção interrompida."
            )
        actions = UpdateActions(root, release)
        assert_service_ownership(state["release"], expect_none=bool(state.get("uninstalled")))
        state = {**state, "release": str(release), "program_dir": str(Path(release).parents[2])}
        write_json(
            root / "maintenance.json", {"phase": "repair-program", "version": state["version"]}
        )
        try:
            disable_all()
            stop_all()
            assert_reconciled(root)
            write_json(root / "installation.json", state)
            configure(root, release, create=bool(state.get("uninstalled")))
            actions.backup_and_restore_check()
            manage(root, "check", "--fail-level", "WARNING")
            manage(root, "migrate", "--check")  # Never migrates during repair.
            stop_all()
            write_json(
                root / "installation.json", {**state, "release": str(release), "uninstalled": False}
            )
            (root / "activation-permit").write_text(str(release))
            activate(root, demand=True)
            health_http(root)
            (root / "activation-permit").unlink()
            enable_autostart(root)
            (root / "maintenance.json").unlink()
        except Exception:
            disable_all()
            stop_all()
            raise
        finally:
            (root / "activation-permit").unlink(missing_ok=True)
