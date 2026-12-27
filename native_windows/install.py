"""Fresh-install bootstrap; never adopts a pre-existing directory or database."""

import json
import os
import secrets
import subprocess
import time
import uuid
from pathlib import Path

import psycopg
from psycopg import sql

from . import credentials
from .crypto_backup import create_recovery_key
from .maintenance import connection, grants
from .package import UnsafeOperation, digest, refuse_reparse
from .runtime import manage, read_state
from .state import write_json
from .windows import SERVICES, activate, administrator, configure, free_port, native, protect


def run_provision(release, request, *, root=None):
    from .runtime import environment

    release = Path(release)
    command = [str(release / "python/python.exe"), "-s", "-B", "-m", "native_windows.provision"]
    if root is None:
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("DJANGO_", "DB_", "PG", "GVA_", "GG_", "PYTHON", "APP_ENV"))}
        # windows_native inherits the validators from this module. No state,
        # database connection or secrets are needed to load them.
        env.update(DJANGO_SETTINGS_MODULE="config.settings", DJANGO_SECRET_KEY="local-validation-only", DB_ENGINE="sqlite")
        command.append("--validate")
    else:
        env = environment(root, owner=True)
    env.update(PYTHONPATH=str(release / "app"), PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    try:
        result = subprocess.run(
            command, input=json.dumps({key: request.get(key) for key in ("username", "password", "synthetic")}),
            env=env, cwd=release / "app", text=True, encoding="utf-8", stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, timeout=120,
        )
    except subprocess.TimeoutExpired as error:
        raise UnsafeOperation("Tempo limite ao preparar a conta inicial. Verifique a disponibilidade do PostgreSQL se a instalação já estiver em curso.") from error
    if result.returncode == 2:
        raise UnsafeOperation(result.stderr.strip()[:1024])
    if result.returncode:
        raise UnsafeOperation("Falha ao validar ou gravar a conta inicial. Verifique a integridade do pacote e, se existir um diário, preserve a instalação para retoma.")


def prepare_acl(root):
    root = Path(root)
    protect(root, [(kind, "RX") for kind in SERVICES])
    for name, rights in {
        "cluster": [("postgres", "M")],
        "runtime": [(kind, "RX") for kind in SERVICES],
        "runtime/web": [("web", "M"), ("wifi", "M"), ("backup", "R")],
        "runtime/postgres": [("postgres", "M")],
        "runtime/backup": [("backup", "M")],
        "runtime/publisher": [("publisher", "M")],
        "runtime/receiver": [("receiver", "M")],
        "runtime/wifi": [("wifi", "M")],
        "secrets": [("web", "RX"), ("backup", "RX"), ("receiver", "RX"), ("wifi", "RX")],
        "signing": [("web", "R"), ("backup", "R"), ("receiver", "R"), ("wifi", "R")],
        "tls": [("publisher", "R"), ("backup", "R")],
        "backups": [("backup", "M")],
    }.items():
        path = root / name
        path.mkdir(parents=True, exist_ok=True)
        protect(path, rights)
        if name in {"runtime/publisher", "runtime/receiver", "runtime/wifi"}:
            native(["icacls.exe", path, "/setowner", "*S-1-5-32-544"])
    private = root / "secrets"
    native(["icacls.exe", private, "/setowner", "*S-1-5-32-544"])
    native(["icacls.exe", private, "/grant:r", f"NT SERVICE\\{SERVICES['postgres']}:RX"])
    if (root / "secrets/backup-vault.dpapi").exists():
        protect(root / "secrets/backup-vault.dpapi")
    if (root / "secrets/recovery-envelope.json").exists():
        protect(root / "secrets/recovery-envelope.json", [("backup", "R")])

    # Restored TLS/config directories must not inherit other application accounts.
    for folder, account in (("management-wifi", "wifi"), ("sheet-receiver", "receiver")):
        target = root / "secrets" / folder
        if target.is_dir():
            protect(target, [(account, "R"), ("backup", "R")])
            for item in target.rglob("*"):
                protect(item, [(account, "R"), ("backup", "R")])

    native(["icacls.exe", root, "/grant:r", "*S-1-5-32-545:(OI)(CI)RX"])


def wait_postgres_service(root, *, timeout=120):
    from .windows import service_state

    for _ in range(timeout):
        status = service_state(SERVICES["postgres"])
        if status == 4:
            return
        if status in (None, 1):
            from .postgres_process import startup_failure

            raise UnsafeOperation("O serviço PostgreSQL parou: " + startup_failure(root))
        time.sleep(1)
    raise UnsafeOperation("O PostgreSQL não ficou pronto para manutenção.")


def wait_database(root, *, legacy=False):
    for _ in range(60):
        try:
            with connection(root, legacy=legacy):
                return
        except psycopg.OperationalError:
            time.sleep(1)
    raise UnsafeOperation("O PostgreSQL local não ficou disponível.")


def create_cluster(root):
    root = Path(root)
    state = read_state(root)
    owner = credentials.read(root, "owner")
    app = credentials.read(root, "app")
    cluster_password = secrets.token_urlsafe(48)
    if any((root / "cluster").iterdir()):
        raise UnsafeOperation(
            "A inicialização exige um cluster NOVO vazio; nenhum cluster existente é adotado."
        )
    # initdb must run as the low-privilege PostgreSQL identity. Running it as
    # elevated installer would drop admin groups and lose access to the private DACL.
    password_file = credentials.path_for(root, credentials.BOOTSTRAP)
    credentials.write(root, credentials.BOOTSTRAP, cluster_password)
    try:
        native(["sc.exe", "config", SERVICES["postgres"], "start=", "demand"])
        native(["sc.exe", "start", SERVICES["postgres"]])
        wait_postgres_service(root, timeout=240)
        try:
            cluster = psycopg.connect(
                host="127.0.0.1",
                port=state["db_port"],
                dbname="postgres",
                user="gva_cluster",
                password=cluster_password,
                autocommit=True,
                connect_timeout=5,
            )
        except psycopg.OperationalError:
            raise UnsafeOperation(
                "O PostgreSQL não aceitou a credencial temporária de inicialização."
            ) from None
        with cluster:
            cluster.execute(
                sql.SQL(
                    "CREATE ROLE gva_owner LOGIN NOSUPERUSER CREATEDB NOCREATEROLE PASSWORD {}"
                ).format(sql.Literal(cluster.pgconn.encrypt_password(owner["password"].encode(), b"gva_owner", b"scram-sha-256").decode()))
            )
            cluster.execute(
                sql.SQL(
                    "CREATE ROLE gva_web LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD {}"
                ).format(sql.Literal(cluster.pgconn.encrypt_password(app["password"].encode(), b"gva_web", b"scram-sha-256").decode()))
            )
            cluster.execute(
                sql.SQL("CREATE DATABASE {} OWNER gva_owner TEMPLATE template0").format(
                    sql.Identifier(state["database"])
                )
            )
            cluster.execute("ALTER ROLE gva_cluster NOLOGIN PASSWORD NULL")
    finally:
        password_file.unlink(missing_ok=True)
    # No cluster-superuser credential retained in the installed application.


def initial(root, release, manifest, request, trust_path):
    administrator()
    root, release = Path(root), Path(release)
    if manifest["channel"] == "synthetic":
        from .quarantine import quarantine_pending

        if quarantine_pending(root):
            raise UnsafeOperation("Quarentena incompleta. Preserve o registo e contacte a informática.")
    if (root.with_name(root.name + "-RecoveryControl") / "pending.json").exists():
        raise UnsafeOperation("Há uma recuperação interrompida. Preserve os dados e contacte a informática.")
    refuse_reparse(root)
    refuse_reparse(release)
    if root.exists() and any(root.iterdir()):
        raise UnsafeOperation("A pasta privada já existe. Instalação recusada; não foi adotada.")
    run_provision(release, request)
    if manifest["channel"] == "synthetic" and not request["synthetic"]:
        raise UnsafeOperation("O instalador de validação só permite dados fictícios.")
    recovery = Path(request["recovery_key"])
    if (
        not recovery.is_absolute()
        or recovery.exists()
        or root == recovery
        or root in recovery.parents
        or release in recovery.parents
        or not recovery.parent.is_dir()
    ):
        raise UnsafeOperation(
            "Escolha um ficheiro NOVO num suporte empresarial autorizado, fora da instalação."
        )
    phrase = request["recovery_password"]
    if not isinstance(phrase, str) or not 16 <= len(phrase) <= 1024:
        raise UnsafeOperation("A frase de recuperação deve ter entre 16 e 1024 caracteres.")
    private, public = create_recovery_key(phrase)
    for port in (request.get("db_port", 55432), request.get("http_port", 8765)):
        if type(port) is not int or not 1024 <= port <= 65535 or port in (55433, 8100, 8447):
            raise UnsafeOperation("Porta inválida.")
        free_port(port)
    if request.get("db_port", 55432) == request.get("http_port", 8765):
        raise UnsafeOperation("As portas da base e da aplicação devem ser diferentes.")
    from .gateway_lifecycle import assert_reconciled
    from .windows import exists

    assert_reconciled(root)
    if any(exists(name) for name in SERVICES.values()):
        raise UnsafeOperation("Já existem serviços com estes nomes; nenhum foi alterado.")
    root.mkdir(parents=True, exist_ok=True)
    protect(root)
    state = {
        "schema": 1,
        "instance": str(uuid.uuid4()),
        "version": manifest["version"],
        "package_sha256": digest(release.parent / "package.json"),
        "release": str(release),
        "program_dir": str(release.parents[2]),
        "channel": manifest["channel"],
        "postgres_major": 17,
        "database": "gva_native_synthetic" if request["synthetic"] else "gva_native",
        "db_port": request.get("db_port", 55432),
        "http_port": request.get("http_port", 8765),
    }
    write_json(root / "package-policy.json", json.loads(Path(trust_path).read_text()))
    write_json(root / "installation.json", state)
    write_json(root / "maintenance.json", {"phase": "initializing", "version": state["version"]})
    phase = "postgres-binaries"

    def mark(name):
        nonlocal phase
        phase = name
        write_json(root / "maintenance.json", {"phase": name, "version": state["version"]})

    try:
        from .postgres_process import command

        (root / "runtime/postgres").mkdir(parents=True)
        mark("postgres-binaries")
        for tool in ("initdb", "postgres", "pg_ctl"):
            command(root, release, tool, ["--version"], timeout=15)
        mark("register-services")
        configure(root, release, create=True)
        (root / "secrets").mkdir()
        write_json(root / "backup-policy.json", {"retain": 14, "copy_to": None})
        (root / "recovery-public.pem").write_bytes(public)
        with recovery.open("xb") as stream:
            stream.write(private)
        protect(recovery)
        mark("acl")
        prepare_acl(root)
        credentials.initialize(root)
        from .backup_vault import bind_recovered
        from .portable import envelope

        portable = root / "secrets/recovery-envelope.json"
        write_json(portable, envelope(private, phrase, phrase, public))
        protect(portable, [("backup", "R")])
        bind_recovered(root, state["instance"], private, phrase, portable_password=phrase)
        mark("cluster-bootstrap")
        create_cluster(root)
        mark("django-migrations")
        manage(root, "migrate", "--noinput")
        mark("sql-grants")
        grants(root)
        mark("account-provisioning")
        run_provision(release, request, root=root)
        mark("android-identity")
        manage(root, "vertente_setup", "--directory", str(root / "signing"))
        mark("django-check")
        manage(root, "check", "--fail-level", "WARNING")
        (root / "maintenance.json").unlink()
        phase = "service-activation"
        activate(root)
    except Exception as error:
        from .windows import disable_all, stop_all

        try:
            disable_all()
            stop_all()
        finally:
            write_json(
                root / "maintenance.json",
                {"phase": phase, "failed": True, "version": state["version"]},
            )
        raise UnsafeOperation(
            "Instalação interrompida na etapa "
            + phase
            + ": "
            + (str(error) if isinstance(error, UnsafeOperation) else type(error).__name__)
            + (
                ("; ficheiro=" + Path(error.filename).name)
                if isinstance(error, OSError) and error.filename
                else ""
            )
        ) from error


def health_http(root):
    import urllib.request

    port = read_state(root)["http_port"]
    for _ in range(45):
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(f"http://127.0.0.1:{port}/entrar/", timeout=2) as response:
                if response.status == 200:
                    return
        except (OSError, urllib.error.URLError):
            pass
        time.sleep(1)
    raise UnsafeOperation("O servidor não respondeu. Não remova dados; contacte a informática.")
