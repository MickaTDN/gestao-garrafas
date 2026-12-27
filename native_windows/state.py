"""Durable maintenance journal. A failed migration never re-enables older code."""

import json
import os
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path

from .package import UnsafeOperation, refuse_reparse


def write_json(path, value, *, durable=False):
    path = Path(path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".gva-json-", delete=False,
        ) as stream:
            temporary = Path(stream.name)
            json.dump(value, stream, ensure_ascii=False, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        if durable and os.name == "nt":
            from .quarantine import durable_move

            durable_move(temporary, path, replace=True)
        else:
            os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


@contextmanager
def exclusive(root):
    """OS lock is released after crashes; the durable journal remains fail-closed."""
    path = Path(root) / "maintenance.lock"
    with path.open("a+b") as stream:
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise UnsafeOperation("Já existe uma instalação ou manutenção em curso.") from error
        try:
            # Windows byte locks are mandatory, including reads by another handle.
            # Acquire byte 0 BEFORE touching it; _locking permits a region past EOF.
            # Initialization is inside the lock, so competing processes never read
            # or append to somebody else's locked region. Never truncate this file.
            if os.fstat(stream.fileno()).st_size == 0:
                stream.write(b"0")
                stream.flush()
            yield
        finally:
            if os.name == "nt":
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream, fcntl.LOCK_UN)


def update(root, manifest, actions):
    """Injected OS/DB boundary permits fault tests at every transition."""
    root = Path(root)
    journal = root / "maintenance.json"
    with exclusive(root):
        refuse_reparse(journal)
        refuse_reparse(journal.with_name(journal.name + ".new"))
        previous = json.loads((root / "installation.json").read_text())
        record = json.loads(journal.read_text()) if journal.exists() else None
        check_services = getattr(actions, "check_services", None)
        if check_services is not None:
            check_services(previous)
        seal = getattr(actions, "seal_credentials", None)
        resuming = record is not None
        if resuming:
            try:
                operation = str(uuid.UUID(record["id"]))
            except (TypeError, ValueError, KeyError, AttributeError):
                raise UnsafeOperation("Identificador de manutenção inválido. Preserve o diário.") from None
            if (
                record["id"] != operation or seal is None or record.get("schema") != 2 or record.get("phase") != "credentials-migrating"
                or record.get("instance") != previous.get("instance")
                or record.get("package_sha256") != previous.get("package_sha256")
                or record.get("from") != previous["version"] or record.get("to") != manifest["version"]
                or record.get("target_sha256") != actions.package_sha256
            ):
                raise UnsafeOperation("Manutenção interrompida: use o pacote autenticado e preserve a cópia anterior.")
            actions.verify_rotation_backup(record)
            record.pop("failed", None)
        else:
            record = {
                "schema": 2,
                "id": str(uuid.uuid4()),
                "from": previous["version"],
                "to": manifest["version"],
                "package_sha256": previous.get("package_sha256"),
                "phase": "prepared",
            }
            write_json(journal, record)
        migration_started = resuming
        try:
            # Disables service autostart BEFORE any migration. Reboot cannot start old code.
            if resuming:
                actions.disable()
                actions.stop()
            else:
                for phase, operation in (
                    ("services-disabled", actions.disable),
                    ("services-stopped", actions.stop),
                    ("backup-restored-and-verified", actions.backup_and_restore_check),
                ):
                    result = operation()
                    if phase == "backup-restored-and-verified" and result:
                        record["backup"] = result
                    record["phase"] = phase
                    write_json(journal, record)
            if seal is not None and (resuming or actions.needs_credential_migration()):
                record.update(
                    phase="credentials-migrating", instance=previous["instance"],
                    target_sha256=actions.package_sha256,
                )
                write_json(journal, record, durable=True)
                migration_started = True
                seal()
            record["phase"] = "migration-started"
            write_json(journal, record)
            migration_started = True
            for phase, operation in (("migrated", actions.migrate), ("health-verified", actions.health)):
                operation()
                record["phase"] = phase
                write_json(journal, record)
            # Activation is the final commit point; same data root and identity.
            next_state = {
                **previous,
                "version": manifest["version"],
                "release": str(actions.release),
            }
            next_state["package_sha256"] = actions.package_sha256
            write_json(root / "installation.json", next_state)
            actions.activate()
            record["phase"] = "completed"
            write_json(root / ("update-" + record["id"] + ".json"), record)
            journal.unlink()
        except Exception:
            # A proven pre-migration failure may restart the unchanged old schema.
            # Never execute older code after entering migrate(), even if it raised.
            rollback = getattr(actions, "rollback_before_migration", None)
            if not migration_started and rollback is not None:
                try:
                    rollback()
                    record["phase"] = "rolled-back-before-migration"
                    write_json(root / ("update-" + record["id"] + ".json"), record)
                    journal.unlink()
                except Exception:
                    pass
                else:
                    raise UnsafeOperation(
                        "Atualização não instalada. A versão anterior foi verificada e está disponível; preserve o diagnóstico e contacte a informática."
                    )
            # Even if activate partly succeeded, stop and disable everything again.
            try:
                actions.disable()
                actions.stop()
            finally:
                record["failed"] = True
                write_json(journal, record)
            raise
