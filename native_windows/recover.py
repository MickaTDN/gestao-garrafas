"""Recovery ONLY into a new installation, using the matching code package."""

import json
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
from .runtime import read_state
from .state import write_json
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
    from .gateway_lifecycle import assert_reconciled
    from .recovery_wizard import check_other_archives

    check_other_archives(root)
    assert_reconciled(root)
    root.mkdir(parents=True, exist_ok=True)
    protect(root)
    write_json(root / "maintenance.json", {"phase": "recovery-started"})
    with EncryptedSpool(root) as plain:
        pem = Path(request["recovery_key"]).read_bytes()
        phrase = request["recovery_password"]
        metadata = decrypt(
            request["archive"],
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
                if not matching_evidence(evidence(conn), saved["evidence"]):
                    raise UnsafeOperation("O restauro difere do original; arranque continua bloqueado.")
            grants(root)
            from .backup_vault import bind_recovered

            try:
                bind_recovered(root, state["instance"], pem, phrase)
            except Exception as error:
                raise UnsafeOperation(
                    "Restauro conservado. Não foi possível configurar o cofre local; mantenha os serviços parados e guarde a credencial original."
                ) from error
            write_json(
                root / "recovery-verified.json",
                {
                    "instance": state["instance"],
                    "version": state["version"],
                    "status": "verified-awaiting-IT-cutover",
                    "producer": origin,
                },
            )
        except Exception:
            from .windows import disable_all, stop_all

            disable_all()
            stop_all()
            raise
    # Keep services disabled and journal present. Restored source may have a stale
    # Android sequence/history: no automatic publication, cutover or duplicate origin.
    return {"status": "verified-awaiting-IT-cutover", "producer": origin}


def approve_recovery(root, request):
    """Explicit IT cutover, not an automatic rollback or sequence rewrite."""
    from .install import health_http, wait_database
    from .runtime import manage
    from .state import exclusive
    from .windows import (
        SERVICES,
        activate,
        disable_all,
        enable_autostart,
        native,
        service_state,
        stop_all,
    )

    root = Path(root)
    with exclusive(root):
        if (
            request.get("confirmed_identity_history") is not True
            or not (root / "recovery-verified.json").is_file()
            or not (root / "maintenance.json").is_file()
        ):
            raise UnsafeOperation(
                "A aprovação exige um restauro verificado e conferência explícita da informática."
            )
        try:
            native(["sc.exe", "config", SERVICES["postgres"], "start=", "demand"])
            if service_state(SERVICES["postgres"]) not in (2, 4):
                native(["sc.exe", "start", SERVICES["postgres"]])
            wait_database(root)
            manage(root, "check", "--fail-level", "WARNING")
            manage(root, "migrate", "--check")
            stop_all()
            (root / "activation-permit").write_text(str(read_state(root)["release"]))
            activate(root, demand=True)
            health_http(root)
            (root / "activation-permit").unlink()
            enable_autostart(root)
            write_json(root / "recovery-approved.json", {"identity_and_history_reviewed": True})
            (root / "maintenance.json").unlink()
            (root / "recovery-verified.json").unlink()
        except Exception:
            disable_all()
            stop_all()
            raise
        finally:
            (root / "activation-permit").unlink(missing_ok=True)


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
