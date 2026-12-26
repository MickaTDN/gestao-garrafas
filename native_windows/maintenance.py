"""Verified native backups, new-database rehearsals and migration orchestration."""

import concurrent.futures
import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

import psycopg
from psycopg import sql

from . import backup_origin, credentials
from .crypto_backup import decrypt, encrypt, stream_digest, wrap_django_key
from .encrypted_spool import EncryptedSpool
from .gateway_secrets import (
    CONFIGS,
    LEGACY_CONFIG_TEMP,
    cleanup_stopped,
    public_config,
    retire_legacy_tokens,
)
from .package import UnsafeOperation, digest, refuse_reparse, verify
from .runtime import environment, manage, read_state
from .state import exclusive, write_json
from .windows import SERVICES, activate, configure, disable_all, native, stop_all


def connection(root, database=None, *, credential=None, legacy=False):
    state = read_state(root)
    credential = credential if credential is not None else credentials.owner_for_backup(root, legacy=legacy)
    conn = psycopg.connect(
        host="127.0.0.1",
        port=state["db_port"],
        dbname=database or state["database"],
        user=credential["username"],
        password=credential["password"],
        autocommit=True,
        connect_timeout=5,
    )

    if not 170000 <= conn.info.server_version < 180000:
        conn.close()
        raise UnsafeOperation("A instalação exige PostgreSQL17.")
    return conn


def pg_tool(root, name, database, *, stdout=None, stdin=None, snapshot=None, legacy=False):
    state = read_state(root)
    credential = credentials.owner_for_backup(root, legacy=legacy)
    env = environment(root, owner=True)
    env["PGPASSWORD"] = credential["password"]
    args = [
        str(Path(state["release"]) / f"postgres/bin/{name}.exe"),
        "--host",
        "127.0.0.1",
        "--port",
        str(state["db_port"]),
        "--username",
        credential["username"],
        "--no-owner",
        "--no-acl",
    ]
    args += (
        ["--format=custom", database]
        if name == "pg_dump"
        else ["--exit-on-error", "--single-transaction", "--dbname", database]
    )
    if snapshot is not None:
        args += ["--snapshot", snapshot]
    # libpq needs the password in the child process only. Neither inherited
    # environment of this process nor its command line/file system carries it.
    with subprocess.Popen(
        args, env=env, stderr=subprocess.DEVNULL,
        stdout=subprocess.PIPE if stdout is not None else subprocess.DEVNULL,
        stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
    ) as process, concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        def transfer():
            if stdout is not None:
                shutil.copyfileobj(process.stdout, stdout, 1024 * 1024)
            if stdin is not None:
                with process.stdin:
                    shutil.copyfileobj(stdin, process.stdin, 1024 * 1024)

        task = pool.submit(transfer)
        try:
            task.result(timeout=1800)
            if process.wait(timeout=30):
                raise UnsafeOperation("O comando de cópia/restauro PostgreSQL falhou.")
        except Exception:
            process.kill()
            raise UnsafeOperation("Falha na transferência de dados da cópia/restauro PostgreSQL.") from None


def evidence(conn):
    """Logical rows, not schema version: detects lost history, sequences and PDF bytes."""
    values = {}
    for (table,) in conn.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename"
    ):
        # Stable per-row hash and ordering also checks binary payloads, identities and credentials.
        rows = conn.execute(
            sql.SQL(
                "SELECT encode(sha256(convert_to(row_to_json(t)::text,'UTF8')),'hex') FROM {} t ORDER BY 1"
            ).format(sql.Identifier(table))
        )
        h = hashlib.sha256()
        count = 0
        for (value,) in rows:
            h.update(value.encode())
            count += 1
        values[table] = {"rows": count, "sha256": h.hexdigest()}
    values["__sequences__"] = list(
        conn.execute(
            "SELECT schemaname,sequencename,last_value FROM pg_sequences WHERE schemaname='public' ORDER BY sequencename"
        )
    )
    return values


def matching_evidence(actual, expected):
    # PostgreSQL sequence values are not MVCC: pg_dump can legitimately capture a
    # higher reservation than the row snapshot (for example a simultaneous login).
    # Rows must match exactly; restored counters must never move backwards.
    actual = json.loads(json.dumps(actual))
    expected = json.loads(json.dumps(expected))
    actual_sequences = actual.pop("__sequences__")
    expected_sequences = expected.pop("__sequences__")
    if actual != expected:
        return False
    current = {(schema, name): value for schema, name, value in actual_sequences}
    old = {(schema, name): value for schema, name, value in expected_sequences}
    if current.keys() != old.keys():
        return False
    return all(
        value is None or (current[key] is not None and current[key] >= value)
        for key, value in old.items()
    )


def validate_material(root, *, legacy=False):
    """A restorable database without its matching signing identity is insufficient."""
    import base64

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    root = Path(root)
    state = read_state(root)
    installed = json.loads((Path(state["release"]).parent / "package.json").read_text())
    if installed["version"] != state["version"] or installed["channel"] != state["channel"]:
        raise UnsafeOperation("Identidade/versão do programa inconsistente.")
    if state.get("package_sha256") != digest(Path(state["release"]).parent / "package.json"):
        raise UnsafeOperation("Pacote instalado inconsistente. Backup/atualização recusados.")
    required = (
        "signing/signing.pem",
        "signing/origin.vatrust.json",
        "package-policy.json",
        "recovery-public.pem",
    )
    if any(not (root / name).is_file() or (root / name).is_symlink() for name in required):
        raise UnsafeOperation(
            "Configuração/chaves incompletas. Backup e atualização recusados; não regenere a identidade Android."
        )
    key = serialization.load_pem_private_key(
        (root / "signing/signing.pem").read_bytes(), password=None
    )
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise UnsafeOperation("Chave Android inválida.")
    der = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    trust = json.loads((root / "signing/origin.vatrust.json").read_text())
    public = base64.urlsafe_b64encode(der).rstrip(b"=").decode()
    if not any(item["spki"] == public for item in trust["keys"]):
        raise UnsafeOperation("A confiança Android não corresponde à chave da instalação.")
    with connection(root, legacy=legacy) as conn:
        # Provisioning uses the same lock; never inspect a half-written pair.
        # The connection closes on exit, also releasing this session lock.
        conn.execute("SELECT pg_advisory_lock(73194622)")
        row = conn.execute(
            "SELECT source_id::text FROM consultation_exportsource WHERE id=1"
        ).fetchone()
        if not row or row[0] != trust["source_id"]:
            raise UnsafeOperation("A origem Android não corresponde à base desta instalação.")
        exists = conn.execute("SELECT to_regclass('public.consultation_pendingsheet')").fetchone()[
            0
        ]
        needed = bool(
            exists
            and conn.execute("SELECT EXISTS(SELECT 1 FROM consultation_pendingsheet)").fetchone()[0]
        )
        needed = (
            needed
            or conn.execute(
                "SELECT EXISTS(SELECT 1 FROM inventory_auditevent WHERE action='sheets.recipient_provisioned')"
            ).fetchone()[0]
        )
        validate_pending_material(root, needed=needed)


def validate_pending_material(root, *, needed):
    import base64

    from jwcrypto import jwk

    path = Path(root) / "signing/pending-reception.pem"
    if not path.exists() and not needed:
        return  # Backups anteriores e instalações sem receção continuam válidos.
    try:
        key = jwk.JWK.from_pem(path.read_bytes())
        public = json.loads(path.with_suffix(".public.json").read_text())
        payload = json.loads(base64.urlsafe_b64decode(public["payload"] + "=="))
        if not key.has_private or key.key_type != "RSA" or key.thumbprint() != payload["key_id"]:
            raise ValueError
    except Exception as error:
        raise UnsafeOperation(
            "Material de receção de folhas ausente ou inconsistente. Preserve as chaves e backups anteriores."
        ) from error


def backup_sources(root):
    for name in (
        "installation.json", "backup-policy.json", "recovery-public.pem",
        "package-policy.json", "secrets", "signing", "tls", "publisher.json",
        "runtime/web/documents",
    ):
        source = root / name
        refuse_reparse(source)
        if source.is_dir():
            for child in source.rglob("*"):
                relative = child.relative_to(root).as_posix()
                if relative.casefold() in LEGACY_CONFIG_TEMP:
                    continue
                if name == "secrets" and (
                    child.name.casefold() in credentials.LEGACY
                    or child.suffix.casefold() == ".dpapi"
                    or child.name.startswith(".credential-")
                ):
                    continue
                refuse_reparse(child)
                if child.is_file():
                    yield relative, child
        elif source.is_file():
            yield name, source


def backup(root, *, recovery_envelope=None, prune=True, legacy=False):
    root = Path(root)
    state = read_state(root)
    validate_material(root, legacy=legacy)
    envelope_path = root / "secrets/recovery-envelope.json"
    if recovery_envelope is None and envelope_path.exists():
        recovery_envelope = json.loads(envelope_path.read_text())
    manage(
        root, "shell", "-c", "from native_windows.schema import assert_current; assert_current()"
    )
    target_root = root / "backups"
    # Daily service sees only this admin-configured path; never accepts browser file paths.
    config = json.loads((root / "backup-policy.json").read_text())
    keep = config["retain"]
    if type(keep) is not int or not 2 <= keep <= 1000:
        raise UnsafeOperation("A retenção deve conservar entre 2 e 1000 backups.")
    with (
        exclusive(target_root),
        EncryptedSpool(target_root) as dump,
        EncryptedSpool(target_root) as archive,
    ):
        with connection(root, legacy=legacy) as conn:
            size = conn.execute("SELECT pg_database_size(current_database())").fetchone()[0]
            if shutil.disk_usage(target_root).free < 3 * size + 256 * 1024**2:
                raise UnsafeOperation(
                    "Espaço insuficiente para backup e restauro de ensaio; cópias anteriores conservadas."
                )
            conn.execute("SELECT pg_advisory_lock(73194622)")
            conn.execute("SELECT pg_advisory_lock(73194621)")
            try:
                conn.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
                snapshot = conn.execute("SELECT pg_export_snapshot()").fetchone()[0]
                before = evidence(conn)
                pg_tool(root, "pg_dump", state["database"], stdout=dump, snapshot=snapshot, legacy=legacy)
                dump_hash, dump_size = stream_digest(dump)
                django_key = credentials.owner_for_backup(root, legacy=legacy)["django_key"]
                wrapped = wrap_django_key(django_key, (root / "recovery-public.pem").read_bytes())
                files = {
                    "database.dump": {"size": dump_size, "sha256": dump_hash},
                    "secrets/django-key.portable": {
                        "size": len(wrapped), "sha256": hashlib.sha256(wrapped).hexdigest(),
                    },
                }
                with tarfile.open(fileobj=archive, mode="w") as handle:
                    add_backup_entry(handle, "database.dump", dump, dump_size)
                    add_backup_entry(handle, "secrets/django-key.portable", io.BytesIO(wrapped), len(wrapped))
                    for name, source in backup_sources(root):
                        with source.open("rb") as stream:
                            if name.casefold() in CONFIGS:
                                safe_config = json.dumps(public_config(stream), sort_keys=True).encode()
                                stream = io.BytesIO(safe_config)
                            sha256, size = stream_digest(stream)
                            files[name] = {"size": size, "sha256": sha256}
                            add_backup_entry(handle, name, stream, size)
                    snapshot_manifest = {
                        "schema": 1,
                        "instance": state["instance"],
                        "version": state["version"],
                        "package_sha256": state["package_sha256"],
                        "channel": state["channel"],
                        "evidence": before,
                        "files": files,
                    }
                    snapshot_manifest["producer"] = backup_origin.sign(
                        snapshot_manifest, (root / "signing/signing.pem").read_bytes(),
                    )
                    manifest = json.dumps(snapshot_manifest, sort_keys=True).encode()
                    add_backup_entry(handle, "manifest.json", io.BytesIO(manifest), len(manifest))
            finally:
                conn.execute("ROLLBACK")
                conn.execute("SELECT pg_advisory_unlock(73194621)")
                conn.execute("SELECT pg_advisory_unlock(73194622)")
        # Restoring the authenticated scratch archive is required before publication.
        restore_check(root, archive, legacy=legacy)
        target = target_root / (
            "gva-"
            + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            + "-"
            + uuid.uuid4().hex
            + ".gvabackup"
        )
        encrypt(
            archive,
            target,
            (root / "recovery-public.pem").read_bytes(),
            {
                "instance": state["instance"],
                "version": state["version"],
                "package_sha256": state["package_sha256"],
                "channel": state["channel"],
                "created_at": datetime.now(timezone.utc).isoformat(),
                "producer_proof": 1,
            },
            recovery_envelope=recovery_envelope,
        )
        # Store transport integrity and a rehearsal receipt. The producer
        # signature lives in the portable manifest and survives file export.
        origin = backup_origin.verify(snapshot_manifest, required=True)
        write_json(
            target.with_suffix(".sha256.json"),
            {
                "sha256": digest(target),
                "size": target.stat().st_size,
                "authenticated": True,
                "restore_verified": True,
                "producer_sha256": origin["sha256"],
                "source_digest": origin["source_digest"],
            },
        )
        destination = config.get("copy_to")
        if destination:
            directory = Path(destination)
            if not directory.is_absolute() or not directory.is_dir():
                raise UnsafeOperation(
                    "Destino empresarial de backup indisponível; cópia local conservada."
                )
            partial = directory / (target.name + ".partial")
            final = directory / target.name
            if final.exists() or partial.exists():
                raise UnsafeOperation("Destino de backup já existe.")
            shutil.copyfile(target, partial)
            if digest(partial) != digest(target):
                raise UnsafeOperation(
                    "A cópia empresarial falhou a integridade; cópia local conservada."
                )
            os.replace(partial, final)
        if prune:
            prune_backups(target_root, keep)
        return target


def add_backup_entry(archive, name, source, size):
    info = tarfile.TarInfo(name)
    info.size = size
    archive.addfile(info, source)


def open_archive(source):
    if hasattr(source, "read"):
        source.seek(0)
        return tarfile.open(fileobj=source, mode="r:")
    return tarfile.open(source, "r:")


def verify_archive(path):
    with open_archive(path) as archive:
        members = archive.getmembers()
        if len(members) > 50000 or any(
            not item.isfile() or item.size > 100 * 1024**3 for item in members
        ):
            raise UnsafeOperation("Backup com membros inválidos.")
        names = [item.name for item in members]
        if (
            len(names) != len({name.casefold() for name in names})
            or "manifest.json" not in names
            or archive.getmember("manifest.json").size > 16 * 1024 * 1024
        ):
            raise UnsafeOperation("Manifesto inválido.")
        manifest = json.load(archive.extractfile("manifest.json"))
        if (
            manifest["schema"] != 1
            or set(names) != set(manifest["files"]) | {"manifest.json"}
            or "database.dump" not in names
        ):
            raise UnsafeOperation("Backup incompleto.")
        total = 0
        for item in members:
            if item.name == "manifest.json":
                continue
            name = item.name
            if (
                "\\" in name
                or ":" in name
                or name.startswith("/")
                or any(not part or part.endswith((".", " ")) for part in name.split("/"))
            ):
                raise UnsafeOperation("Caminho inválido no backup.")
            if (
                name
                not in {
                    "database.dump",
                    "installation.json",
                    "backup-policy.json",
                    "recovery-public.pem",
                    "package-policy.json",
                    "publisher.json",
                }
                and name.split("/")[0] not in {"secrets", "signing", "tls"}
                and not name.startswith("runtime/web/documents/")
            ):
                raise UnsafeOperation("Ficheiro inesperado no backup.")
            total += item.size
            if total > 100 * 1024**3:
                raise UnsafeOperation("Backup demasiado grande.")
            expected = manifest["files"][name]
            if item.size != expected["size"]:
                raise UnsafeOperation("Tamanho inválido no backup.")
            h = hashlib.sha256()
            with archive.extractfile(item) as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    h.update(block)
            if h.hexdigest() != expected["sha256"]:
                raise UnsafeOperation("Integridade do backup falhou.")
        backup_origin.verify(manifest)
        return manifest


def backup_member(data, name):
    return data.extractfile(name) if isinstance(data, tarfile.TarFile) else (data / name).open("rb")


def has_backup_member(data, name):
    return name in data.getnames() if isinstance(data, tarfile.TarFile) else (data / name).is_file()


def restore_material(data, root):
    """Materialize operational files only after successful archive verification."""
    prefixes = ("secrets/", "signing/", "tls/", "runtime/web/documents/")
    names = {"recovery-public.pem", "backup-policy.json", "publisher.json"}
    excluded = {"secrets/" + name for name in (*credentials.LEGACY, "django-key.portable")}
    excluded |= LEGACY_CONFIG_TEMP
    members = data.getnames() if isinstance(data, tarfile.TarFile) else (
        item.relative_to(data).as_posix() for item in data.rglob("*") if item.is_file()
    )
    for name in members:
        if name.casefold() in excluded or name.casefold().endswith(".dpapi"):
            continue
        if name.startswith(prefixes) or name in names:
            destination = root / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            with destination.open("xb") as target, backup_member(data, name) as source:
                if name.casefold() in CONFIGS:
                    target.write(json.dumps(public_config(source), sort_keys=True).encode())
                else:
                    shutil.copyfileobj(source, target)


def extract_verified(path, target):
    manifest = verify_archive(path)
    target = Path(target)
    if target.exists():
        raise UnsafeOperation("O destino de extração deve ser novo.")
    target.mkdir()
    with open_archive(path) as archive:
        for name in manifest["files"]:
            destination = target / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            with destination.open("xb") as output, archive.extractfile(name) as inp:
                shutil.copyfileobj(inp, output)
    return manifest


def restore_check(root, archive, *, legacy=False):
    manifest = verify_archive(archive)
    state = read_state(root)
    if (
        manifest["instance"] != state["instance"]
        or manifest["version"] != state["version"]
        or manifest["channel"] != state["channel"]
        or manifest.get("package_sha256") != state.get("package_sha256")
    ):
        raise UnsafeOperation("O backup não corresponde a esta instalação/versão.")
    database = "gva_restore_" + uuid.uuid4().hex
    # The rehearsal database is NEW and never substituted for the operational DB.
    with connection(root, "postgres", legacy=legacy) as conn:
        conn.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(database))
        )
    with open_archive(archive) as handle, handle.extractfile("database.dump") as source:
        pg_tool(root, "pg_restore", database, stdin=source, legacy=legacy)
    with connection(root, database, legacy=legacy) as conn:
        actual = evidence(conn)
        if not matching_evidence(actual, manifest["evidence"]):
            raise UnsafeOperation(
                "O restauro de ensaio difere do original; preservado para diagnóstico."
            )
    # Only drop the generated rehearsal after exact verification; never accept an input DB name.
    with connection(root, "postgres", legacy=legacy) as conn:
        conn.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(database)))
    return manifest


def legacy_rotation_in_progress(root):
    journal = root / "maintenance.json"
    return journal.is_file() and json.loads(journal.read_text()).get("phase") == "credentials-migrating"


class UpdateActions:
    def __init__(self, root, release, recovery_key=None, password=None):
        self.root, self.release = Path(root), Path(release)
        self.recovery_key = Path(recovery_key) if recovery_key else None
        self.password = password
        self.private_pem = None
        if not recovery_key:
            from .backup_vault import recovery_material

            try:
                self.private_pem, self.password = recovery_material(root)
            except Exception as error:
                raise UnsafeOperation(
                    "Não foi possível preparar a atualização automática. Abra Cópias de segurança e configure novamente a frase original. Dados e serviços não foram alterados."
                ) from error
        self.old = read_state(root)
        self.package_sha256 = digest(self.release.parent / "package.json")

    def check_services(self, previous):
        from .windows import assert_service_ownership

        if previous != self.old:
            raise UnsafeOperation("A instalação mudou durante a preparação; repita a atualização.")
        assert_service_ownership(previous["release"])
        if self.needs_credential_migration() or legacy_rotation_in_progress(self.root):
            release = Path(previous["release"]).parent
            policy = self.root / "package-policy.json"
            refuse_reparse(release)
            refuse_reparse(policy)
            original = verify(release, policy)
            if (
                digest(release / "package.json") != previous["package_sha256"]
                or original["version"] != previous["version"]
                or original["channel"] != previous["channel"]
            ):
                raise UnsafeOperation("O pacote de origem não corresponde à instalação antes da rotação.")

    def needs_credential_migration(self):
        return credentials.legacy_present(self.root) or os.path.lexists(
            credentials.path_for(self.root, credentials.MIGRATION)
        )

    def verify_rotation_backup(self, record):
        from .recovery_wizard import update_backup

        path, expected = update_backup(self.root, record, None)
        if digest(path) != expected:
            raise UnsafeOperation("A cópia anterior à rotação não corresponde ao recibo verificado.")

    def seal_credentials(self):
        from .credential_migration import rotate
        from .windows import free_port

        # Do not let a mixed pair drive wait_database(). Rotation itself probes
        # old and new logins while exclusively owning the stopped SCM services.
        stop_all()
        free_port(self.old["db_port"])
        native(["sc.exe", "config", SERVICES["postgres"], "start=", "demand"])
        native(["sc.exe", "start", SERVICES["postgres"]])
        from .install import wait_postgres_service

        wait_postgres_service(self.root)
        rotate(self.root, self.package_sha256)

    def disable(self):
        disable_all()

    def stop(self):
        from .gateway_lifecycle import assert_reconciled

        stop_all()
        assert_reconciled(self.root)
        cleanup_stopped(self.root)

    def database_start(self):
        # Launch only the existing PG17 service, still DISABLED for the next boot.
        native(["sc.exe", "config", SERVICES["postgres"], "start=", "demand"])
        native(["sc.exe", "start", SERVICES["postgres"]])
        from .install import wait_database

        wait_database(self.root, legacy=credentials.legacy_present(self.root))

    def backup_and_restore_check(self):
        self.database_start()
        legacy = credentials.legacy_present(self.root)
        encrypted = backup(self.root, legacy=legacy)
        with EncryptedSpool(self.root / "backups") as plain:
            decrypt(
                encrypted,
                plain,
                self.private_pem if self.private_pem is not None else self.recovery_key.read_bytes(),
                self.password,
            )
            restore_check(self.root, plain, legacy=legacy)
        self.password = ""
        self.private_pem = None
        return {"name": encrypted.name, "sha256": digest(encrypted)}

    def rollback_before_migration(self):
        # Called ONLY before entering migrate; no reverse migrations or restore over live data.
        if credentials.legacy_present(self.root):
            raise UnsafeOperation("O código anterior necessita de ficheiros claros. Recuperação controlada necessária.")
        from .gateway_lifecycle import assert_reconciled

        assert_reconciled(self.root)
        if read_state(self.root) != self.old:
            raise UnsafeOperation("Estado alterado: recuperação automática recusada.")
        original = self.release
        try:
            self.release = Path(self.old["release"])
            self.health()
            self.activate()
        finally:
            self.release = original

    def migrate(self):
        # Old code never starts again. Schema migration runs as owner with NEW code.
        retire_legacy_tokens(self.root)
        state_path = self.root / "installation.json"
        write_json(state_path, {**self.old, "release": str(self.release)})
        try:
            manage(self.root, "migrate", "--noinput")
            grants(self.root)
        finally:
            # Keep old version marker until the final commit point; journal blocks startup.
            write_json(state_path, self.old)

    def health(self):
        state_path = self.root / "installation.json"
        write_json(state_path, {**self.old, "release": str(self.release)})
        try:
            manage(self.root, "check", "--fail-level", "WARNING")
            manage(self.root, "migrate", "--check")
        finally:
            write_json(state_path, self.old)
        stop_all()

    def activate(self):
        configure(self.root, self.release)
        # Journal is removed only AFTER activation. Web deliberately refuses to start
        # until a separate activation permit is created, bound to the new release.
        (self.root / "activation-permit").write_text(str(self.release))
        try:
            activate(self.root, demand=True)
            from .install import health_http

            health_http(self.root)
        finally:
            (self.root / "activation-permit").unlink(missing_ok=True)
        from .windows import enable_autostart

        enable_autostart(self.root)


def grants(root):
    state = read_state(root)
    text = (
        (Path(state["release"]) / "app/deploy/app-role.sql")
        .read_text()
        .replace(':"app_role"', '"gva_web"')
        .replace(':"DBNAME"', '"' + state["database"] + '"')
    )
    with connection(root) as conn:
        conn.execute(text)


def prune_backups(target_root, keep):
    """Legacy/unknown files and the most recent trial-restored copy are protected.

    Retention may exceed its target rather than remove the only known restorable
    copy. External backups and files without bound authentication receipts are
    never pruned by this installation.
    """
    candidates = []
    anchor = None
    for path in sorted(
        Path(target_root).glob("gva-*.gvabackup"), key=lambda p: p.stat().st_mtime, reverse=True
    ):
        if path.is_symlink() or path.is_junction():
            continue
        receipt_path = path.with_suffix(".sha256.json")
        try:
            receipt = json.loads(receipt_path.read_text())
            if (
                not isinstance(receipt, dict)
                or receipt.get("authenticated") is not True
                or receipt.get("size") != path.stat().st_size
                or receipt.get("sha256") != digest(path)
            ):
                continue
        except (OSError, ValueError):
            continue
        candidates.append(path)
        if anchor is None and receipt.get("restore_verified") is True:
            anchor = path
    for path in candidates[keep:]:
        if path != anchor:
            path.unlink()
            path.with_suffix(".sha256.json").unlink(missing_ok=True)
