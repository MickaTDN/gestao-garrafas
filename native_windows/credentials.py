"""Machine-bound operating credentials; portable recovery carries only the Django key."""

import json
import os
import re
import secrets
import tempfile
from functools import lru_cache
from pathlib import Path

from .backup_vault import crypt
from .package import UnsafeOperation, refuse_reparse
from .windows import SERVICES, administrator, native, protect

ROLES = {"owner": "gva_owner", "app": "gva_web"}
READERS = {"owner": ("backup",), "app": ("web", "receiver", "wifi"), "bootstrap": ("postgres",)}
LEGACY = ("owner.json", "app.json", "owner.json.new", "app.json.new")
MIGRATION = "credential-migration"
BOOTSTRAP = "bootstrap"


def path_for(root, kind):
    return Path(root) / "secrets" / (kind + ".dpapi")


def _bytes(path):
    refuse_reparse(path)
    with path.open("rb") as stream:
        value = stream.read(32769)
    if not 0 < len(value) <= 32768:
        raise ValueError
    return value


@lru_cache(maxsize=32)
def _service_sid(service):
    output = native(["sc.exe", "showsid", service]).stdout
    matches = set(re.findall(r"S-1-5-80-(?:\d+-){4}\d+", output))
    if len(matches) != 1:
        raise UnsafeOperation("Identidade virtual GVA não comprovada.")
    return matches.pop()


def _verify_acl(path, kind, *, legacy=False):
    from .quarantine import security

    verify_descriptor(security(path), kind, legacy=legacy)


def verify_descriptor(descriptor, kind, *, legacy=False, directory=False):
    from .quarantine import operator_sid

    # Virtual accounts get only explicit file read rights. The protected
    # parent may grant traverse/read, never writes or ownership to services.
    owner = descriptor.split("G:", 1)[0].split("D:", 1)[0].removeprefix("O:")
    aliases = {"S-1-5-32-544": "BA", "S-1-5-18": "SY"}
    admins = {"BA", "SY"}
    if aliases.get(owner, owner) not in admins and not (legacy and owner in {"LA", operator_sid()}):
        raise UnsafeOperation("Proprietário do segredo GVA não autorizado.")
    flags, _, aces = descriptor.split("D:", 1)[1].partition("(")
    allowed_roles = ("postgres", "web", "backup", "receiver", "wifi") if directory else READERS.get(kind, ())
    if legacy and kind == "app":
        allowed_roles += ("backup",)
    readers = {_service_sid(SERVICES[role]) for role in allowed_roles}
    seen = set()
    for ace in re.findall(r"\(([^()]*)\)", "(" + aces):
        mode, ace_flags, rights, object_type, inherited_type, sid = ace.split(";")
        sid = aliases.get(sid, sid)
        access = rights.casefold()
        if (
            mode != "A" or ace_flags not in ({"", "OICI", "CIOI"} if directory else {""})
            or object_type or inherited_type or sid not in admins | readers
            # Reconfiguring a gateway can leave separate inherited-to-children
            # and self-only read ACEs for its SID on the parent. Both masks are
            # checked individually; credential files still require exact ACEs.
            or (not directory and sid in seen)
            or (sid in admins and access not in {"fa", "0x1f01ff"})
            or (sid in readers and access not in (
                {"fr", "fxfr", "frfx", "0x120089", "0x1200a9"} if directory else {"fr", "0x120089"}
            ))
        ):
            raise UnsafeOperation("ACL do segredo GVA incompatível com a identidade autorizada.")
        seen.add(sid)
    if "P" not in flags or not admins.issubset(seen) or (not directory and not readers.issubset(seen)):
        raise UnsafeOperation("Permissões obrigatórias do segredo GVA em falta.")


def protected_bytes(path, kind):
    from .ntfs_security import handle_sddl, locked_object, read_handle

    refuse_reparse(path)
    with locked_object(path.parent, directory=True) as directory:
        verify_descriptor(handle_sddl(directory), kind, directory=True)
        with locked_object(path) as handle:
            verify_descriptor(handle_sddl(handle), kind)
            data = read_handle(handle, 32769)
            if not 0 < len(data) <= 32768:
                raise ValueError
            return data


def write(root, kind, value):
    administrator()
    from .runtime import read_state

    path = path_for(root, kind)
    refuse_reparse(path)
    payload = json.dumps({
        "schema": 1, "instance": read_state(root)["instance"], "kind": kind, "value": value,
    }).encode()
    encrypted = crypt(payload)
    if crypt(encrypted, decrypt=True) != payload:
        raise UnsafeOperation("Falha ao verificar a proteção do segredo GVA.")
    # Only ciphertext is written. Set the private DACL and owner before writing
    # even ciphertext, since LocalMachine DPAPI is shared by local identities.
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".credential-", delete=False) as stream:
        temporary = Path(stream.name)
    try:
        protect(temporary)
        for role in READERS.get(kind, ()):
            native(["icacls.exe", temporary, "/grant:r", f"*{_service_sid(SERVICES[role])}:R"])
        native(["icacls.exe", temporary, "/setowner", "*S-1-5-32-544"])
        _verify_acl(temporary, kind)
        with temporary.open("wb") as stream:
            stream.write(encrypted)
            stream.flush()
            os.fsync(stream.fileno())
        from .quarantine import durable_move

        durable_move(temporary, path, replace=True)
    finally:
        temporary.unlink(missing_ok=True)


def read(root, kind):
    from .runtime import read_state

    path = path_for(root, kind)
    try:
        value = json.loads(crypt(protected_bytes(path, kind), decrypt=True))
        if (
            value["schema"] != 1 or value["kind"] != kind
            or value["instance"] != read_state(root)["instance"]
        ):
            raise ValueError
        return _role(value["value"], kind) if kind in ROLES else value["value"]
    except Exception:
        raise UnsafeOperation(
            "Segredo GVA indisponível ou incompatível com a instalação. Preserve os dados e contacte a informática."
        ) from None


def _role(value, kind):
    if value["username"] != ROLES[kind] or any(
        not isinstance(value.get(key), str) or not 1 <= len(value[key]) <= 1024
        for key in ("password", "django_key")
    ):
        raise ValueError
    return value


def new_roles(django_key=None):
    django_key = django_key if django_key is not None else secrets.token_urlsafe(64)
    return {
        kind: {"username": username, "password": secrets.token_urlsafe(48), "django_key": django_key}
        for kind, username in ROLES.items()
    }


def initialize(root, django_key=None):
    for kind, value in new_roles(django_key).items():
        write(root, kind, value)
        if read(root, kind) != value:
            raise UnsafeOperation("Não foi possível verificar as credenciais iniciais GVA.")


def legacy_present(root):
    return any(os.path.lexists(Path(root) / "secrets" / name) for name in LEGACY)


def legacy_roles(root):
    try:
        values = {}
        for kind in ROLES:
            path = Path(root) / "secrets" / (kind + ".json")
            refuse_reparse(path)
            _verify_acl(path, kind, legacy=True)
            values[kind] = _role(json.loads(_bytes(path)), kind)
        if values["owner"]["django_key"] != values["app"]["django_key"]:
            raise ValueError
        return values
    except Exception:
        raise UnsafeOperation("Credenciais antigas inconsistentes. Preserve a instalação e a cópia anterior.") from None


def uses_sealed_roles(root):
    return any(os.path.lexists(path_for(root, kind)) for kind in ROLES)


def require_clean(root):
    if legacy_present(root) or any(
        os.path.lexists(path_for(root, name)) for name in (MIGRATION, BOOTSTRAP)
    ):
        raise UnsafeOperation("Proteção das credenciais por concluir. Contacte a informática.")


def owner_for_backup(root, *, legacy=False):
    if legacy and not uses_sealed_roles(root):
        return legacy_roles(root)["owner"]
    return read(root, "owner")


def portable_key(archive, private_pem, phrase):
    # The legacy format stored two role JSONs in the authenticated outer archive.
    # Read just the Django key without writing either role to the destination.
    from .crypto_backup import recover_django_key

    names = {member.name for member in archive.getmembers()}
    if "secrets/django-key.portable" in names:
        if names.intersection("secrets/" + name for name in LEGACY):
            raise UnsafeOperation("Formatos de credenciais incompatíveis na cópia.")
        with archive.extractfile("secrets/django-key.portable") as stream:
            return recover_django_key(stream.read(1025), private_pem, phrase)
    try:
        keys = set()
        for kind in ROLES:
            with archive.extractfile("secrets/" + kind + ".json") as stream:
                keys.add(_role(json.loads(stream.read(32769)), kind)["django_key"])
        if len(keys) != 1:
            raise ValueError
        return keys.pop()
    except Exception:
        raise UnsafeOperation("Identidade Django em falta ou incompatível na cópia.") from None
