"""Resume only an authenticated, still-empty synthetic bootstrap."""

import hashlib
import json
import uuid
from pathlib import Path

from . import credentials
from .backup_vault import load, recovery_material
from .install import health_http, run_provision, wait_database, wait_postgres_service
from .maintenance import connection, evidence
from .package import UnsafeOperation, digest, refuse_reparse, verify
from .portable import matching_key
from .runtime import manage, read_state
from .state import exclusive, write_json
from .windows import (
    SERVICES,
    activate,
    assert_service_ownership,
    configure,
    disable_all,
    enable_autostart,
    free_port,
    native,
    service_state,
    stop_all,
)

# Original Clevo artifact 47094652745/1. Manifest extracted from the installer
# after verifying its published checksum. Policy hash comes from its provenance.
LEGACY_MANIFEST = "8d20f3378ffdbb540f95dc857317315b0666144139838c28644db3ff39fe7217"
LEGACY_POLICY = "fc9063df3c464f1f5e13ccf7294d8610842174f4d5f349789758a4941a3fce44"


def authorize_previous(root, package, state, trust_path):
    old_policy = root / "package-policy.json"
    refuse_reparse(old_policy)
    refuse_reparse(package / "package.json")
    refuse_reparse(package / "package.sig")
    refuse_reparse(package / "payload")
    old = json.loads(old_policy.read_text(encoding="utf-8"))
    incoming = json.loads(Path(trust_path).read_text(encoding="utf-8"))
    old_hash = digest(package / "package.json")
    if old_hash != state.get("package_sha256"):
        raise UnsafeOperation(
            "O manifesto original difere do registo. Preserve a instalação e contacte a informática."
        )
    if old != incoming:
        # Reconstruct the public policy serialized by that workflow (its installed
        # copy is sorted). Never learn a replacement anchor from installed state.
        pinned = {key: old.get(key) for key in ("channel", "authenticode_sha256", "public_key")}
        fingerprint = hashlib.sha256(json.dumps(pinned).encode()).hexdigest()
        if old != pinned or old_hash != LEGACY_MANIFEST or fingerprint != LEGACY_POLICY:
            raise UnsafeOperation(
                "Autoridade anterior não reconhecida para esta retoma. Use a compilação autorizada ou contacte a informática."
            )
    previous = verify(package, old_policy)
    if previous["version"] != "1.0.0" or previous["channel"] != "synthetic":
        raise UnsafeOperation("O pacote original não corresponde à primeira instalação sintética.")
    return incoming


def disabled_services(release):
    import winreg

    assert_service_ownership(release)
    for service in SERVICES.values():
        if service_state(service) != 1:
            raise UnsafeOperation(
                "Os seis serviços GVA devem estar parados e desativados para a retoma."
            )
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, rf"SYSTEM\CurrentControlSet\Services\{service}"
        ) as key:
            if winreg.QueryValueEx(key, "Start")[0] != 4:
                raise UnsafeOperation(
                    "Os seis serviços GVA devem estar parados e desativados para a retoma."
                )


def verify_empty_database(root, state):
    pid_file = root / "cluster/postmaster.pid"
    refuse_reparse(pid_file)
    pid, data_directory, started, port, *_ = pid_file.read_text().splitlines()
    with connection(root, legacy=credentials.legacy_present(root)) as conn:
        database, owner, pg_started, pg_port = conn.execute(
            "SELECT current_database(), current_user, extract(epoch from pg_postmaster_start_time()), inet_server_port()"
        ).fetchone()
        owns_db = conn.execute(
            "SELECT datdba = (SELECT oid FROM pg_roles WHERE rolname=current_user) FROM pg_database WHERE datname=current_database()"
        ).fetchone()[0]
        if (
            database != state["database"]
            or owner != "gva_owner"
            or not owns_db
            or int(pid) <= 0
            or int(port) != state["db_port"]
            or pg_port != state["db_port"]
            or not 0 <= pg_started - int(started) <= 120
            or Path(data_directory).resolve() != (root / "cluster").resolve()
        ):
            raise UnsafeOperation("O PostgreSQL não corresponde ao destino registado.")
        seeded = {"django_migrations", "django_content_type", "auth_permission"}
        expected = {"accounts_accessprofile": 1, "inventory_location": 4, "inventory_sector": 27}
        rows = evidence(conn)
        if any(rows.get(name, {}).get("rows") != count for name, count in expected.items()) or any(
            value["rows"]
            for name, value in rows.items()
            if name not in seeded | expected.keys() | {"__sequences__"}
        ):
            raise UnsafeOperation(
                "Já existem contas ou dados nesta base. A retoma automática foi bloqueada; preserve o diário e contacte a informática."
            )
        profile = conn.execute(
            "SELECT name, active, capabilities FROM accounts_accessprofile"
        ).fetchone()
        if profile != ("Substituto", True, ["stock_view", "entry", "exit", "reports_view"]):
            raise UnsafeOperation("O perfil inicial foi alterado. A retoma foi bloqueada.")


def reconcile_credentials(root, release, state):
    from .credential_migration import _connect, rotate

    schema_check = ("shell", "-c", "from native_windows.schema import assert_current; assert_current()")
    pending = credentials.path_for(root, credentials.MIGRATION).exists()
    legacy = credentials.legacy_present(root)
    if legacy and not pending:
        if credentials.uses_sealed_roles(root):
            raise UnsafeOperation("Foram encontradas credenciais mistas sem diário de rotação.")
        wait_database(root, legacy=True)
        manage(root, *schema_check)
        verify_empty_database(root, state)
    if pending or legacy:
        wait_postgres_service(root)
        rotate(root, "first-install:" + digest(release.parent / "package.json"))

    # Both binary state markers may still point to the old release. After the
    # final unlink in rotate(), only the authenticated incoming Django works.
    credentials.require_clean(root)
    wait_postgres_service(root)
    roles = {kind: credentials.read(root, kind) for kind in credentials.ROLES}
    if (
        roles["owner"]["django_key"] != roles["app"]["django_key"]
        or roles["owner"]["password"] == roles["app"]["password"]
    ):
        raise UnsafeOperation("As credenciais seladas não correspondem à mesma instalação.")
    for kind, value in roles.items():
        with _connect(root, value) as conn:
            profile = conn.execute(
                "SELECT rolcanlogin, rolsuper, rolcreatedb, rolcreaterole, "
                "rolreplication, rolbypassrls, EXISTS ("
                "SELECT 1 FROM pg_auth_members WHERE member=pg_roles.oid"
                ") FROM pg_roles WHERE rolname=current_user"
            ).fetchone()
            if profile != (True, False, kind == "owner", False, False, False, False):
                raise UnsafeOperation("O perfil de acesso PostgreSQL diverge. Retoma bloqueada.")
    manage(root, *schema_check, release=release)
    verify_empty_database(root, state)


def resume(root, release, manifest, request, trust_path):
    root, release = Path(root), Path(release)
    if (
        manifest["channel"] != "synthetic"
        or manifest["version"] != "1.0.0"
        or request.get("confirmed") is not True
    ):
        raise UnsafeOperation(
            "A retoma exige confirmação e o instalador sintético 1.0.0 autorizado."
        )
    if verify(release.parent, trust_path) != manifest:
        raise UnsafeOperation("O pacote de retoma diverge do manifesto autenticado.")
    run_provision(release, request)
    for name in (
        "installation.json",
        "maintenance.json",
        "maintenance.lock",
        "activation-permit",
        "recovery-public.pem",
        "cluster/PG_VERSION",
        "secrets/owner.json",
        "secrets/app.json",
        "secrets/owner.dpapi",
        "secrets/app.dpapi",
        "secrets/recovery-envelope.json",
    ):
        refuse_reparse(root / name)
    journal = root / "maintenance.json"
    with exclusive(root):
        state = read_state(root)
        record = {"phase": "account-provisioning", "failed": True, "version": "1.0.0"}
        previous = Path(state["release"])
        if (
            json.loads(journal.read_text(encoding="utf-8")) != record
            or state.get("schema") != 1
            or state.get("channel") != "synthetic"
            or state.get("version") != "1.0.0"
            or state.get("postgres_major") != 17
            or state.get("database") != "gva_native_synthetic"
            or state.get("uninstalled")
            or previous.name != "payload"
            or previous.parents[2] != release.parents[2]
            or previous.parents[2] != Path(state["program_dir"])
            or previous == release
            or (root / "activation-permit").exists()
            or (root / "cluster/PG_VERSION").read_text().strip() != "17"
            or any(
                (root / name).exists()
                for name in (
                    "signing/signing.pem",
                    "signing/origin.vatrust.json",
                    "runtime/postgres/bootstrap-password",
                )
            )
        ):
            raise UnsafeOperation(
                "O diário ou o estado não corresponde a uma primeira instalação recuperável. Preserve os ficheiros e contacte a informática."
            )
        if str(uuid.UUID(state["instance"])) != state["instance"]:
            raise UnsafeOperation("Identidade da instalação inválida.")
        ports = (state["db_port"], state["http_port"])
        if len(set(ports)) != 2 or any(
            type(port) is not int or not 1024 <= port <= 65535 for port in ports
        ):
            raise UnsafeOperation("As portas registadas são inválidas.")
        policy = authorize_previous(root, previous.parent, state, trust_path)
        vault = load(root)
        if vault.get("instance") != state["instance"]:
            raise UnsafeOperation("O cofre não pertence à identidade registada.")
        recovery_material(root, vault)
        key = Path(request["recovery_key"])
        refuse_reparse(key)
        if not key.is_absolute() or not 0 < key.stat().st_size <= 32768:
            raise UnsafeOperation("Selecione a chave de recuperação original cifrada.")
        matching_key(
            key.read_bytes(),
            request["recovery_password"],
            (root / "recovery-public.pem").read_bytes(),
        )
        from .gateway_lifecycle import assert_reconciled

        disabled_services(previous)
        assert_reconciled(root)
        for port in ports:
            free_port(port)
        try:
            native(["sc.exe", "config", SERVICES["postgres"], "start=", "demand"])
            native(["sc.exe", "start", SERVICES["postgres"]])
            reconcile_credentials(root, release, state)
            run_provision(release, {**request, "synthetic": True}, root=root)
            # Provisioning is atomic. If it has committed and anything below is
            # interrupted, the guarded state deliberately requires assistance.
            write_json(
                journal,
                {
                    "phase": "initial-resume-finalizing",
                    "version": "1.0.0",
                    "instance": state["instance"],
                },
            )
            stop_all()
            disable_all()
            write_json(root / "package-policy.json", policy)
            write_json(
                root / "installation.json",
                {
                    **state,
                    "release": str(release),
                    "package_sha256": digest(release.parent / "package.json"),
                },
            )
            configure(root, release)
            native(["sc.exe", "config", SERVICES["postgres"], "start=", "demand"])
            native(["sc.exe", "start", SERVICES["postgres"]])
            wait_database(root)
            manage(root, "vertente_setup", "--directory", str(root / "signing"))
            manage(root, "check", "--fail-level", "WARNING")
            manage(root, "migrate", "--check")
            stop_all()
            permit = root / "activation-permit"
            permit.write_text(str(release))
            try:
                activate(root, demand=True)
                health_http(root)
            finally:
                permit.unlink(missing_ok=True)
            enable_autostart(root)
            journal.unlink()
        except Exception:
            disable_all()
            stop_all()
            raise
