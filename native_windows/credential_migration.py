"""Forward-only role rotation while all application services are blocked."""

import os
from pathlib import Path

import psycopg
from psycopg import sql

from . import credentials
from .maintenance import connection
from .package import UnsafeOperation, refuse_reparse
from .runtime import read_state


def refuse_legacy_staging(root):
    # A previous binary may have left decrypted scratch files after a crash.
    # It is unsafe to guess ownership or delete unverified historic material.
    backups = Path(root) / "backups"
    refuse_reparse(backups)
    if any(entry.name.startswith((".building-", ".verify-")) for entry in backups.iterdir()):
        raise UnsafeOperation(
            "Existem temporários antigos de cópia. Isole a instalação e peça à informática uma revisão antes da rotação."
        )


def _connect(root, value):
    conn = connection(root, credential=value)
    try:
        state = read_state(root)
        postmaster = root / "cluster/postmaster.pid"
        refuse_reparse(postmaster)
        pid, directory, started, port, *_ = postmaster.read_text().splitlines()
        identity = conn.execute(
            "SELECT current_user, inet_server_port(), extract(epoch FROM pg_postmaster_start_time())"
        ).fetchone()
        if (
            int(pid) <= 0 or int(port) != state["db_port"]
            or Path(directory).resolve(strict=True) != (root / "cluster").resolve(strict=True)
            or identity[:2] != (value["username"], state["db_port"])
            or not 0 <= identity[2] - int(started) <= 120
        ):
            raise UnsafeOperation("O PostgreSQL não corresponde ao destino autorizado para rotação.")
    except Exception:
        conn.close()
        raise
    return conn


def _reconcile(root, old, target):
    try:
        candidate = _connect(root, target)
    except psycopg.OperationalError:
        # A previous execution may have stopped before this ALTER or after its
        # commit. A connection with a proven credential decides, never the log.
        candidate = None
    if candidate is not None:
        candidate.close()
    else:
        with _connect(root, old) as conn:
            verifier = conn.pgconn.encrypt_password(
                target["password"].encode(), target["username"].encode(), b"scram-sha-256",
            ).decode("ascii")
            conn.execute(sql.SQL("ALTER ROLE {} PASSWORD {}").format(
                sql.Identifier(target["username"]), sql.Literal(verifier),
            ))
        _connect(root, target).close()


def rotate(root, binding):
    credentials.administrator()
    root = Path(root)
    journal = credentials.path_for(root, credentials.MIGRATION)
    if os.path.lexists(journal):
        saved = credentials.read(root, credentials.MIGRATION)
        if saved["binding"] != binding:
            raise UnsafeOperation("O diário cifrado pertence a outra manutenção. Preserve os dados.")
    elif credentials.legacy_present(root):
        if (root / "backups").is_dir():
            refuse_legacy_staging(root)
        if credentials.uses_sealed_roles(root):
            raise UnsafeOperation("Credenciais mistas sem diário cifrado. Preserve a instalação.")
        old = credentials.legacy_roles(root)
        saved = {"binding": binding, "old": old, "target": credentials.new_roles(old["owner"]["django_key"])}
        credentials.write(root, credentials.MIGRATION, saved)
        if credentials.read(root, credentials.MIGRATION) != saved:
            raise UnsafeOperation("Não foi possível verificar o diário cifrado de rotação.")
    else:
        for kind in credentials.ROLES:
            _connect(root, credentials.read(root, kind)).close()
        return
    stage = "validação dos caminhos"
    try:
        for name in credentials.LEGACY:
            refuse_reparse(root / "secrets" / name)
        bootstrap = root / "runtime/postgres/bootstrap-password"
        refuse_reparse(bootstrap)
        if os.path.lexists(bootstrap):
            raise UnsafeOperation("Foi encontrada uma credencial de bootstrap antiga. Preserve o estado para diagnóstico.")
        for kind in credentials.ROLES:
            stage = "rotação PostgreSQL (" + kind + ")"
            _reconcile(root, saved["old"][kind], saved["target"][kind])
        stage = "publicação das credenciais cifradas"
        for kind, value in saved["target"].items():
            credentials.write(root, kind, value)
            if credentials.read(root, kind) != value:
                raise UnsafeOperation("Não foi possível verificar a credencial rodada.")
        stage = "remoção dos ficheiros claros anteriores"
        for name in credentials.LEGACY:
            (root / "secrets" / name).unlink(missing_ok=True)
        stage = "verificação final"
        for kind in credentials.ROLES:
            _connect(root, credentials.read(root, kind)).close()
        journal.unlink()
    except Exception:
        raise UnsafeOperation(
            f"Rotação por concluir na etapa {stage}. Os serviços ficam bloqueados. Repita com o mesmo pacote autenticado."
        ) from None
