"""Machine DPAPI plus administrator-only DACL; never a portable recovery dependency."""

import ctypes
import json
import os
import tempfile
from pathlib import Path

from .package import UnsafeOperation, refuse_reparse
from .windows import administrator, protect

NAME = "backup-vault.dpapi"


def crypt(data, *, decrypt=False):
    if os.name != "nt":
        raise UnsafeOperation("O cofre requer proteção DPAPI do Windows.")
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("length", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    output = Blob()
    api = ctypes.WinDLL("crypt32", use_last_error=True)
    function = api.CryptUnprotectData if decrypt else api.CryptProtectData
    function.restype = wintypes.BOOL
    function.argtypes = [
        ctypes.POINTER(Blob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(Blob),
    ]
    # LocalMachine allows a different explicitly elevated Windows administrator;
    # the file DACL, never DPAPI alone, restricts access. No UI or process secrets.
    if not function(
        ctypes.byref(source), None, None, None, None, 1 if decrypt else 5, ctypes.byref(output)
    ):
        raise UnsafeOperation(
            "Cofre indisponível. Use a frase-passe original; não altere backups anteriores."
        )
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    try:
        return ctypes.string_at(output.data, output.length)
    finally:
        kernel.LocalFree(output.data)


def save(root, value):
    administrator()
    path = Path(root) / "secrets" / NAME
    refuse_reparse(path)
    encrypted = crypt(json.dumps({"schema": 1, **value}).encode())
    # Stage outside secrets/: the unattended backup service may snapshot it
    # concurrently. Only the canonical machine-bound file is in that tree.
    with tempfile.NamedTemporaryFile(dir=Path(root), prefix=".vault-", delete=False) as stream:
        temporary = Path(stream.name)
    try:
        protect(temporary)
        with temporary.open("wb") as stream:
            stream.write(encrypted)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def load(root):
    administrator()
    try:
        path = Path(root) / "secrets" / NAME
        refuse_reparse(path)
        with path.open("rb") as stream:
            data = stream.read(32769)
        if not 0 < len(data) <= 32768:
            raise ValueError
        value = json.loads(crypt(data, decrypt=True))
        if value["schema"] != 1:
            raise ValueError
        return value
    except Exception as error:
        raise UnsafeOperation(
            "Cofre indisponível. Reconfigure com a frase-passe original ou recupere uma cópia portátil."
        ) from error


def recovery_material(root, value=None):
    from .portable import matching_key, unlock
    from .runtime import read_state

    root = Path(root)
    value = load(root) if value is None else value
    if "instance" in value and value["instance"] != read_state(root)["instance"]:
        raise UnsafeOperation("O cofre pertence a outra instalação.")
    if value.get("password"):
        pem, phrase = unlock(
            json.loads((root / "secrets/recovery-envelope.json").read_text()), value["password"]
        )
    else:
        pem, phrase = value["pem"].encode(), value["phrase"]
    matching_key(pem, phrase, (root / "recovery-public.pem").read_bytes())
    return pem, phrase


def bind_recovered(root, instance, pem, phrase, *, portable_password=None):
    """Create and verify a local DPAPI vault, using authenticated recovery material."""
    value = {"instance": instance}
    if portable_password:
        value["password"] = portable_password
    else:
        value.update(pem=pem.decode("ascii"), phrase=phrase)
    checked_pem, checked_phrase = recovery_material(root, value)
    from .portable import matching_key

    public = (Path(root) / "recovery-public.pem").read_bytes()
    matching_key(pem, phrase, public)
    matching_key(checked_pem, checked_phrase, public)
    save(root, value)
    recovery_material(root)
