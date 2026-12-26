"""Verified recovery with explicit consent and preservation of the previous root.

No in-place pg_restore, SQL DROP or automatic schema migration. The replacement
uses a fresh cluster. A crash leaves a journal and both roots, never silent success.
"""

import hashlib
import json
import shutil
import tempfile
import uuid
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import backup_origin, credentials
from .crypto_backup import LIMIT, decrypt
from .encrypted_spool import EncryptedSpool
from .install import create_cluster, health_http, prepare_acl, wait_database
from .maintenance import (
    backup_member,
    connection,
    evidence,
    grants,
    has_backup_member,
    matching_evidence,
    open_archive,
    pg_tool,
    restore_material,
    verify_archive,
)
from .package import UnsafeOperation, digest, refuse_reparse, verify, version
from .portable import header, matching_key, material
from .runtime import manage, read_state
from .state import exclusive, write_json
from .windows import (
    SERVICES,
    activate,
    administrator,
    assert_service_ownership,
    configure,
    disable_all,
    enable_autostart,
    exists,
    free_port,
    native,
    protect,
    stop_all,
)


def validate_snapshot(data, metadata, saved, manifest):
    with backup_member(data, "installation.json") as stream:
        state = json.load(stream)
    for field in ("instance", "version", "channel", "package_sha256"):
        if metadata.get(field) != saved.get(field) or saved.get(field) != state.get(field):
            raise UnsafeOperation("Identidade ou versão inconsistente no backup.")
    uuid.UUID(state["instance"])
    if (
        state.get("schema") != 1
        or state.get("postgres_major") != 17
        or state.get("database") not in ("gva_native", "gva_native_synthetic")
        or state["channel"] != manifest["channel"]
        or (state["channel"] == "synthetic" and state["database"] != "gva_native_synthetic")
        or not version(manifest["minimum_version"])
        <= version(state["version"])
        <= version(manifest["version"])
    ):
        raise UnsafeOperation(
            "Backup incompatível com a versão/canal deste instalador. Nenhum dado existente foi substituído."
        )
    if state["version"] != manifest["version"]:
        raise UnsafeOperation(
            "Esta cópia foi criada na versão "
            + state["version"]
            + ". Recupere primeiro com o instalador compatível dessa versão; depois atualize normalmente para "
            + manifest["version"]
            + ". Nenhum dado ou serviço foi alterado. Não são feitas migrações na recuperação."
        )
    for port in (state.get("db_port"), state.get("http_port")):
        if type(port) is not int or not 1024 <= port <= 65535 or port in (55433, 8100, 8447):
            raise UnsafeOperation("Porta inválida no backup.")
    if state["db_port"] == state["http_port"]:
        raise UnsafeOperation("Portas incompatíveis no backup.")
    required = (
        "recovery-public.pem",
        "package-policy.json",
        "backup-policy.json",
        "signing/signing.pem",
        "signing/origin.vatrust.json",
    )
    if any(not has_backup_member(data, name) for name in required):
        raise UnsafeOperation("Faltam configurações ou chaves necessárias à recuperação.")
    return state


def interrupted_update(root):
    journal = root / "maintenance.json"
    if not journal.exists():
        return None
    refuse_reparse(journal)
    record = json.loads(journal.read_text(encoding="utf-8"))
    if record.get("schema") not in (1, 2) or record.get("phase") not in {
        "prepared", "services-disabled", "services-stopped", "backup-restored-and-verified",
        "credentials-migrating", "migration-started", "migrated", "health-verified", "completed",
    } or not record.get("from") or not record.get("to"):
        raise UnsafeOperation("Operação interrompida sem prova de recuperação segura. Preserve os dados e contacte a informática.")
    return record


def update_backup(root, record, archive):
    backups = root / "backups"
    refuse_reparse(backups)
    pinned = record.get("backup")
    if pinned:
        name = pinned["name"]
        if Path(name).name != name or Path(name).suffix != ".gvabackup":
            raise UnsafeOperation("Referência de backup inválida no diário.")
        candidates = [backups / name]
    elif archive is None:
        candidates = sorted(backups.glob("gva-*.gvabackup"), reverse=True)
    else:
        candidates = [backups / archive.name]
    cutoff = (root / "maintenance.json").stat().st_mtime_ns
    for candidate in candidates:
        receipt_path = candidate.with_suffix(".sha256.json")
        refuse_reparse(candidate)
        refuse_reparse(receipt_path)
        try:
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            if not candidate.is_file() or receipt_path.stat().st_mtime_ns > cutoff:
                continue
            if receipt.get("authenticated") is True and receipt.get("restore_verified") is True:
                expected = receipt.get("sha256")
                if isinstance(expected, str) and len(expected) == 64 and (not pinned or expected == pinned["sha256"]):
                    return archive or candidate, expected
        except (OSError, ValueError):
            continue
    raise UnsafeOperation("Não foi localizada uma cópia anterior com recibo de restauro verificado. Preserve a instalação interrompida.")


def matching_package(root, release, manifest, metadata):
    package_hash = metadata.get("package_sha256")
    if package_hash == digest(release.parent / "package.json"):
        return release, manifest
    releases = release.parent.parent
    for package in releases.iterdir():
        refuse_reparse(package)
        path = package / "package.json"
        if not path.is_file() or digest(path) != package_hash:
            continue
        return package / "payload", verify(package, root / "package-policy.json")
    raise UnsafeOperation(
        "Use o instalador exato que criou esta cópia: versão " + ".".join(map(str, version(metadata.get("version"))))
        + ", SHA-256 do manifesto " + str(package_hash) + ". Instalação preservada."
    )


def authorize_backup_package(root, release, manifest, metadata, request, trust_path, interrupted):
    expected = metadata["package_sha256"]
    if expected == digest(release.parent / "package.json"):
        return release, manifest
    candidate = request.get("source_package")
    if candidate:
        package = Path(candidate)
        refuse_reparse(package)
        if not package.is_absolute() or package.name != "package.json" or trust_path is None:
            raise UnsafeOperation("Selecione o manifesto assinado do pacote original.")
        source = verify(package.parent, trust_path)
        if digest(package) != expected or source["version"] != metadata["version"]:
            raise UnsafeOperation("O pacote original não corresponde ao backup.")
        if source["channel"] != manifest["channel"]:
            raise UnsafeOperation("O canal do pacote original não corresponde ao destino.")
        # Import using the newly verified code, at the same schema/version.
        return release, manifest
    if interrupted:
        original, original_manifest = matching_package(root, release, manifest, metadata)
        if metadata["version"] == manifest["version"]:
            return release, manifest
        if "app/native_windows/credentials.py" in original_manifest["files"]:
            return original, original_manifest
    raise UnsafeOperation(
        "Use o instalador exato que criou esta cópia ou selecione o manifesto original assinado "
        "num instalador atualizado da mesma versão e autoridade. Instalação preservada."
    )


@contextmanager
def prepared(root, release, manifest, request, trust_path=None):
    """Authenticate and validate in a private disposable workspace, before stopping services."""
    root, release = Path(root), Path(release)
    refuse_reparse(root)
    refuse_reparse(release)
    interrupted = interrupted_update(root)
    journal_hash = digest(root / "maintenance.json") if interrupted else None
    archive = Path(request["archive"]) if request.get("archive") else None
    expected_hash = None
    if interrupted:
        archive, expected_hash = update_backup(root, interrupted, archive)
    if archive is None:
        raise UnsafeOperation("Selecione uma cópia ou use a cópia anterior à atualização.")
    refuse_reparse(archive)
    archive = archive.resolve()
    if not archive.is_file() or not 1 <= archive.stat().st_size <= LIMIT + 16414:
        raise UnsafeOperation("Selecione um ficheiro de backup válido com tamanho suportado.")
    required = 3 * archive.stat().st_size + 512 * 1024**2
    if shutil.disk_usage(tempfile.gettempdir()).free < required:
        raise UnsafeOperation(
            "Espaço insuficiente para validar a cópia; instalação existente preservada."
        )
    if not interrupted and (root == archive or root in archive.parents):
        raise UnsafeOperation("Selecione a cópia externa, fora da instalação a recuperar.")
    with ExitStack() as stack:
        temporary = stack.enter_context(tempfile.TemporaryDirectory(prefix="gva-recovery-"))
        temp = Path(temporary)
        refuse_reparse(temp)
        protect(temp)
        # Stable private copy closes file-selection/replacement races; it remains encrypted.
        frozen = temp / "input.gvabackup"
        shutil.copyfile(archive, frozen)
        backup_hash = digest(frozen)
        if expected_hash is not None and backup_hash != expected_hash:
            raise UnsafeOperation("A cópia não corresponde ao recibo da atualização.")
        plain = stack.enter_context(EncryptedSpool(temp))
        pem, phrase = material(request, manifest["channel"], frozen)
        metadata = decrypt(frozen, plain, pem, phrase)
        saved = verify_archive(plain)
        data = stack.enter_context(open_archive(plain))
        if interrupted:
            previous = read_state(root)
            package_hash = interrupted.get("package_sha256") or (
                previous.get("package_sha256") if previous.get("version") == interrupted["from"] else None
            )
            if (
                metadata.get("instance") != previous["instance"]
                or metadata.get("version") != interrupted["from"]
                or not package_hash or metadata.get("package_sha256") != package_hash
            ):
                raise UnsafeOperation("A cópia não corresponde à identidade e versão anteriores à atualização.")
        # Check version compatibility before expensive package verification for
        # an ordinary cross-version refusal. Interrupted maintenance also admits
        # the authenticated pre-update signed build when it supports sealed roles.
        if not interrupted or request.get("source_package"):
            validate_snapshot(data, metadata, saved, manifest)
        release, manifest = authorize_backup_package(
            root, release, manifest, metadata, request, trust_path, interrupted,
        )
        state = validate_snapshot(data, metadata, saved, manifest)
        recovery_envelope = header(frozen).get("recovery")
        with backup_member(data, "recovery-public.pem") as public:
            matching_key(pem, phrase, public.read(32769))
        anchors = set()
        local_trust = root / "signing/origin.vatrust.json"
        if (root / "installation.json").is_file() and read_state(root)["instance"] == state["instance"]:
            refuse_reparse(local_trust)
            if local_trust.is_file():
                anchors = backup_origin.trust_fingerprints(local_trust)
        origin = backup_origin.verify(
            saved, required=metadata.get("producer_proof") is not None, trusted_keys=anchors,
            independent_anchor=request.get("origin_anchor"),
        )
        django_key = credentials.portable_key(data, pem, phrase)
        portable_password = None
        if recovery_envelope:
            # Header was authenticated by decrypt_backup; preserve unattended portability.
            if not any(request.get(key) for key in ("demo_kit", "recovery_key", "recovery_private_b64")):
                portable_password = request["credential"]
        current = (
            digest(root / "installation.json") if (root / "installation.json").exists() else None
        )
        binding = {
            "backup": backup_hash,
            "producer": origin,
            "destination": current,
            "package": digest(release.parent / "package.json"),
            "journal": journal_hash,
        }
        token = hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()
        summary = {
            "token": token,
            "sha256": binding["backup"],
            "producer": origin,
            "instance": state["instance"],
            "version": state["version"],
            "source_package_sha256": state["package_sha256"],
            "target_version": manifest["version"],
            "package_sha256": binding["package"],
            "created_at": metadata.get("created_at"),
            "file_date": datetime.fromtimestamp(archive.stat().st_mtime, timezone.utc).isoformat(),
            "maintenance": (
                "before-migration" if interrupted["phase"] in {
                    "prepared", "services-disabled", "services-stopped"
                } or (interrupted["schema"] == 2 and interrupted["phase"] == "backup-restored-and-verified")
                else "possibly-migrated"
            ) if interrupted else None,
            "replaces_existing": current is not None,
            "rows": {
                name: value["rows"]
                for name, value in saved["evidence"].items()
                if name != "__sequences__"
            },
            "network": "disabled-pending-destination-approval",
            "android_local_preferences": "not-in-server-backup",
        }
        yield data, saved, state, summary, release, manifest, (pem, phrase, portable_password, django_key, recovery_envelope), journal_hash


def preview(root, release, manifest, request, trust_path=None):
    administrator()
    with prepared(root, release, manifest, request, trust_path) as (_, _, _, summary, *_):
        return summary


def archive_installation(root, destination, control, operation, label):
    from .quarantine import (
        admit_trees,
        durable_move,
        inventory,
        seal_archived_tree,
        verify_sealed_tree,
    )

    refuse_reparse(root)
    refuse_reparse(destination)
    if destination.exists():
        raise UnsafeOperation("O destino de preservação já existe.")
    original = inventory(root)
    admit_trees({"data": original})
    write_json(control / f"{operation}-{label}-inventory.json", original, durable=True)
    seal_archived_tree(root, original)
    durable_move(root, destination)
    verify_sealed_tree(destination, original)
    return original


def check_other_archives(root):
    from .quarantine import admit_acl, inventory

    for suffix in ("-Preserved-", "-Failed-"):
        for directory in root.parent.glob(root.name + suffix + "*"):
            refuse_reparse(directory)
            if not directory.is_dir():
                raise UnsafeOperation("Destino de preservação anterior inválido.")
            for row in inventory(directory).values():
                admit_acl(row["acl"], "BA", private=True)


def restore(root, release, manifest, request, trust_path):
    from .gateway_lifecycle import assert_reconciled, restore_intent, suspend
    from .gateway_secrets import cleanup_stopped
    from .quarantine import check_acl, durable_move, restore_archived_tree

    administrator()
    root, release = Path(root), Path(release)
    trusted_policy = Path(trust_path).read_bytes()
    # Serialises wizard invocations outside the root that will be renamed.
    control = root.parent / (root.name + "-RecoveryControl")
    refuse_reparse(control)
    control.mkdir(exist_ok=True)
    protect(control)
    check_acl(control, private=True)
    pending = control / "pending.json"
    with (
        exclusive(control),
        prepared(root, release, manifest, request, trust_path) as (
            data, saved, source, summary, release, manifest, credential, journal_hash
        ),
    ):
        if pending.exists():
            raise UnsafeOperation("Há uma recuperação interrompida. Mantenha os serviços parados e preserve todas as pastas para a informática.")
        if (
            request.get("confirmed") is not True
            or request.get("token") != summary["token"]
            or request.get("source_offline") is not True
            or request.get("confirmed_identity_history") is not True
        ):
            raise UnsafeOperation(
                "Reveja o resumo e confirme a substituição, o isolamento da origem e a conferência do histórico/exportações posteriores ao backup."
            )
        previous = read_state(root) if (root / "installation.json").exists() else None
        if root.exists() and previous is None:
            raise UnsafeOperation(
                "Destino contém dados não reconhecidos; nenhum ficheiro foi adotado."
            )
        registered = [name for name in SERVICES.values() if exists(name)]
        if registered and (previous is None or previous.get("uninstalled")):
            raise UnsafeOperation(
                "Existem serviços não pertencentes a uma instalação ativa reconhecida."
            )
        if registered:
            assert_service_ownership(previous["release"], release)
        if previous and previous["channel"] != source["channel"]:
            raise UnsafeOperation("Não é permitida a conversão entre testes e produção.")
        if previous and not journal_hash and version(previous["version"]) > version(manifest["version"]):
            raise UnsafeOperation(
                "Instalador anterior à instalação existente; recuperação recusada."
            )
        if (
            shutil.disk_usage(root.parent).free
            < 3 * (
                data.getmember("database.dump").size
                if hasattr(data, "getmember") else (data / "database.dump").stat().st_size
            ) + 512 * 1024**2
        ):
            raise UnsafeOperation(
                "Espaço insuficiente para preservar a instalação anterior e criar um cluster novo."
            )
        operation = uuid.uuid4().hex
        preserved = root.parent / (root.name + "-Preserved-" + operation)
        failed = root.parent / (root.name + "-Failed-" + operation)
        record = {
            "id": operation,
            "phase": "validated",
            "backup_sha256": summary["sha256"],
            "producer": summary.get("producer"),
            "source_instance": summary["instance"],
            "source_version": summary["version"],
            "source_package_sha256": summary["source_package_sha256"],
            "target_package_sha256": summary["package_sha256"],
            "previous_preserved": preserved.name if previous else None,
        }
        # Only known service configurations are ever changed. A fresh destination
        # is required when another application's services occupy these names.
        previous_inventory = None
        owns_journal = False
        vault_failed = False
        previous_intent = []
        check_other_archives(root)
        try:
            if previous:
                with exclusive(root):
                    journal = root / "maintenance.json"
                    current_journal = digest(journal) if journal.is_file() else None
                    if current_journal != journal_hash or read_state(root) != previous:
                        raise UnsafeOperation("Outra manutenção está em curso.")
                    if journal_hash is None:
                        write_json(journal, record)
                        owns_journal = True
                    disable_all()
                    stop_all()
                    assert_reconciled(root)
                    cleanup_stopped(root)
                    previous_intent = suspend(root)
                    write_json(pending, record, durable=True)
                    owns_journal = True
                previous_inventory = archive_installation(root, preserved, control, operation, "preserved")
            else:
                assert_reconciled(root)
                write_json(pending, record, durable=True)
                root.mkdir(exist_ok=False)
            root.mkdir(exist_ok=True)
            protect(root)

            def mark(phase):
                record["phase"] = phase
                write_json(root / "maintenance.json", record)

            mark("recovery-new-cluster")
            owns_journal = True
            restore_material(data, root)
            pem, phrase, portable_password, django_key, recovery_envelope = credential
            (root / "secrets").mkdir(exist_ok=True)
            if recovery_envelope:
                write_json(root / "secrets/recovery-envelope.json", recovery_envelope)
            # A recovered archive cannot appoint its own executable signing authority.
            (root / "package-policy.json").write_bytes(trusted_policy)
            config = json.loads((root / "backup-policy.json").read_text())
            write_json(root / "backup-policy.json", {**config, "copy_to": None})
            if (root / "publisher.json").exists():
                config = json.loads((root / "publisher.json").read_text())
                write_json(root / "publisher.json", {**config, "enabled": False})
            ports = {
                name: previous[name] if previous else source[name]
                for name in ("db_port", "http_port")
            }
            for port in ports.values():
                free_port(port)
            state = {
                **source,
                **ports,
                "program_dir": str(release.parents[2]),
                "release": str(release),
                "version": manifest["version"],
                "package_sha256": digest(release.parent / "package.json"),
                "uninstalled": False,
            }
            write_json(root / "installation.json", state)
            assert_reconciled(root)
            configure(root, release, create=not registered)
            prepare_acl(root)
            credentials.initialize(root, django_key)
            create_cluster(root)
            mark("recovery-database")
            with backup_member(data, "database.dump") as dump:
                pg_tool(root, "pg_restore", state["database"], stdin=dump)
            with connection(root) as conn:
                if not matching_evidence(evidence(conn), saved["evidence"]):
                    raise UnsafeOperation(
                        "O restauro não corresponde ao backup. Arranque recusado."
                    )
            mark("recovery-schema-and-identity")
            # No migration here: reject newer/older schemas before any web process starts.
            manage(
                root,
                "shell",
                "-c",
                "from native_windows.schema import assert_current; assert_current()",
            )
            from .maintenance import validate_material

            validate_material(root)
            grants(root)
            mark("recovery-vault")
            from .backup_vault import bind_recovered

            try:
                bind_recovered(root, state["instance"], pem, phrase, portable_password=portable_password)
            except Exception as error:
                vault_failed = True
                raise UnsafeOperation("Não foi possível configurar o cofre local. Mantenha os serviços parados, guarde a credencial original e contacte a informática.") from error
            manage(
                root,
                "shell",
                "-c",
                "from inventory.models import AuditEvent; AuditEvent.objects.create(action='native.recovery.verified', details="
                + repr(
                    {
                        "backup_sha256": summary["sha256"],
                        "authorization": "Windows administrator",
                        "producer": summary.get("producer"),
                        "previous_preserved": preserved.name if previous else None,
                    }
                )
                + ")",
            )
            manage(root, "check", "--fail-level", "WARNING")
            mark("recovery-activation")
            stop_all()
            (root / "activation-permit").write_text(str(release))
            activate(root, demand=True)
            health_http(root)
            (root / "activation-permit").unlink()
            enable_autostart(root)
            record.update(
                phase="completed", restored_instance=source["instance"], network_enabled=False,
                completed_at=datetime.now(timezone.utc).isoformat(),
            )
            write_json(root / ("recovery-" + operation + ".json"), record)
            pending.unlink()
            (root / "maintenance.json").unlink()
            return {
                "status": "verified-and-running",
                "previous_preserved": preserved.name if previous else None,
            }
        except Exception as error:
            if not owns_journal:
                raise
            # Preserve both sides on ALL failures. Never run old code on restored data.
            try:
                disable_all()
                stop_all()
                record.update(failed=True, category=type(error).__name__)
                if (
                    previous_inventory is not None and not journal_hash and not vault_failed
                    and not credentials.legacy_present(preserved)
                ):
                    if root.exists():
                        write_json(root / "maintenance.json", record)
                        archive_installation(root, failed, control, operation, "failed")
                    durable_move(preserved, root)
                    restore_archived_tree(root, previous_inventory)
                    assert_reconciled(root)
                    if previous.get("uninstalled"):
                        from .windows import uninstall

                        uninstall()
                    else:
                        configure(
                            root,
                            previous["release"],
                            create=not any(exists(name) for name in SERVICES.values()),
                        )
                    if not previous.get("uninstalled"):
                        restore_intent(root, previous_intent)
                        # Original cluster and keys are untouched. Verify schema before resuming.
                        native(["sc.exe", "config", SERVICES["postgres"], "start=", "demand"])
                        native(["sc.exe", "start", SERVICES["postgres"]])
                        wait_database(root)
                        manage(
                            root,
                            "shell",
                            "-c",
                            "from native_windows.schema import assert_current; assert_current()",
                        )
                        (root / "activation-permit").write_text(previous["release"])
                        activate(root, demand=True)
                        health_http(root)
                        (root / "activation-permit").unlink()
                        enable_autostart(root)
                    write_json(root / ("recovery-failed-" + operation + ".json"), record)
                    (root / "maintenance.json").unlink(missing_ok=True)
                    pending.unlink(missing_ok=True)
                elif root.exists() and (journal_hash is None or previous_inventory is not None):
                    write_json(root / "maintenance.json", record)
            except Exception:
                # If rollback cannot be proven, retain the maintenance gate.
                disable_all()
                stop_all()
                raise UnsafeOperation(
                    "Recuperação interrompida. Os dados anteriores foram preservados; é necessária assistência antes de iniciar serviços."
                ) from error
            if vault_failed:
                raise error
            raise UnsafeOperation(
                "Recuperação recusada na etapa "
                + record["phase"]
                + ". Dados anteriores preservados. Categoria: "
                + type(error).__name__
            ) from error
        finally:
            if owns_journal and root.exists():
                (root / "activation-permit").unlink(missing_ok=True)
