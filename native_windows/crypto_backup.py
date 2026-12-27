"""Streaming authenticated backup encryption with a separate RSA recovery key.

No recovery private key is stored by the automatic backup service. Decryption
publishes nothing until authentication succeeds. Metadata is authenticated too.
"""

import base64
import hashlib
import json
import os
import struct
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .package import UnsafeOperation

MAGIC = b"GVABACKUP1\n"
LIMIT = 100 * 1024**3
DJANGO_KEY_LABEL = b"gva-portable-django-key-v1"


def _padding(label):
    return padding.OAEP(
        mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=label
    )


def wrap_django_key(django_key, public_pem):
    key = serialization.load_pem_public_key(public_pem)
    if not isinstance(key, rsa.RSAPublicKey) or key.key_size < 3072:
        raise UnsafeOperation("Chave pública de recuperação inválida.")
    try:
        return key.encrypt(django_key.encode(), _padding(DJANGO_KEY_LABEL))
    except ValueError:
        raise UnsafeOperation("A chave Django não cabe no formato portátil autorizado.") from None


def recover_django_key(wrapped, private_pem, password):
    try:
        key = serialization.load_pem_private_key(private_pem, password=password.encode())
        value = key.decrypt(wrapped, _padding(DJANGO_KEY_LABEL)).decode()
        if not value:
            raise ValueError
        return value
    except Exception:
        raise UnsafeOperation("Chave Django portátil inválida ou credencial de recuperação incorreta.") from None


def stream_digest(source):
    source.seek(0)
    value = hashlib.sha256()
    for block in iter(lambda: source.read(1024 * 1024), b""):
        value.update(block)
    size = source.tell()
    source.seek(0)
    return value.hexdigest(), size



def create_recovery_key(password):
    if len(password) < 16:
        raise UnsafeOperation("A frase de recuperação deve ter pelo menos 16 caracteres.")
    key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    return (
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.BestAvailableEncryption(password.encode()),
        ),
        key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        ),
    )


def encrypt(source, destination, public_pem, metadata, *, recovery_envelope=None):
    if not hasattr(source, "read"):
        with Path(source).open("rb") as stream:
            return encrypt(stream, destination, public_pem, metadata, recovery_envelope=recovery_envelope)
    source_hash, source_size = stream_digest(source)
    key = serialization.load_pem_public_key(public_pem)
    if not isinstance(key, rsa.RSAPublicKey) or key.key_size < 3072:
        raise UnsafeOperation("Chave pública de recuperação inválida.")
    content_key = os.urandom(32)
    nonce = os.urandom(12)
    header = json.dumps(
        {
            "schema": 1,
            **({"recovery": recovery_envelope} if recovery_envelope else {}),
            "metadata": metadata,
            "sha256": source_hash,
            "size": source_size,
            "nonce": base64.b64encode(nonce).decode(),
            "key": base64.b64encode(
                key.encrypt(
                    content_key,
                    padding.OAEP(
                        mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=MAGIC
                    ),
                )
            ).decode(),
        },
        sort_keys=True,
    ).encode()
    cipher = Cipher(algorithms.AES(content_key), modes.GCM(nonce)).encryptor()
    cipher.authenticate_additional_data(MAGIC + header)
    destination = Path(destination)
    partial = destination.with_suffix(destination.suffix + ".partial")
    created = False
    try:
        with partial.open("xb") as out:
            created = True
            out.write(MAGIC + struct.pack(">I", len(header)) + header)
            for block in iter(lambda: source.read(1024 * 1024), b""):
                out.write(cipher.update(block))
            out.write(cipher.finalize())
            out.write(cipher.tag)
            out.flush()
            os.fsync(out.fileno())
        # Authenticate the completed encrypted bytes before publishing or pruning.
        # The ephemeral content key is never persisted or given to the backup service.
        _verify_ciphertext(partial, content_key, header)
        if destination.exists():
            raise UnsafeOperation("O backup de destino já existe.")
        os.replace(partial, destination)
    finally:
        if created:
            partial.unlink(missing_ok=True)


def _decrypt(source, output, private_pem, password):
    private = serialization.load_pem_private_key(private_pem, password=password.encode())
    with Path(source).open("rb") as inp:
        if inp.read(len(MAGIC)) != MAGIC:
            raise ValueError
        length = struct.unpack(">I", inp.read(4))[0]
        if not 1 <= length <= 16384:
            raise ValueError
        header = inp.read(length)
        data = json.loads(header)
        if data["schema"] != 1 or not 0 <= data["size"] <= LIMIT:
            raise ValueError
        key = private.decrypt(base64.b64decode(data["key"], validate=True), _padding(MAGIC))
        if inp.seek(0, 2) != len(MAGIC) + 4 + length + data["size"] + 16:
            raise ValueError
        inp.seek(-16, 2)
        tag = inp.read(16)
        inp.seek(len(MAGIC) + 4 + length)
        cipher = Cipher(
            algorithms.AES(key), modes.GCM(base64.b64decode(data["nonce"], validate=True), tag)
        ).decryptor()
        cipher.authenticate_additional_data(MAGIC + header)
        remaining = data["size"]
        checksum = hashlib.sha256()
        while remaining:
            block = inp.read(min(1024 * 1024, remaining))
            if not block:
                raise ValueError
            remaining -= len(block)
            clear = cipher.update(block)
            checksum.update(clear)
            output.write(clear)
        clear = cipher.finalize()
        checksum.update(clear)
        output.write(clear)
        if checksum.hexdigest() != data["sha256"]:
            raise ValueError
        return data["metadata"]


def decrypt(source, destination, private_pem, password):
    if hasattr(destination, "write"):
        try:
            return _decrypt(source, destination, private_pem, password)
        except Exception:
            raise UnsafeOperation(
                "Backup inválido, alterado ou chave/frase de recuperação incorreta."
            ) from None
    destination = Path(destination)
    if destination.exists():
        raise UnsafeOperation("O destino de recuperação já existe.")
    temporary = destination.with_suffix(destination.suffix + ".partial")
    created = False
    try:
        with temporary.open("xb") as out:
            created = True
            metadata = _decrypt(source, out, private_pem, password)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, destination)
        return metadata
    except Exception:
        raise UnsafeOperation(
            "Backup inválido, alterado ou chave/frase de recuperação incorreta."
        ) from None
    finally:
        if created:
            temporary.unlink(missing_ok=True)


def _verify_ciphertext(path, key, raw_header):
    data = json.loads(raw_header)
    with Path(path).open("rb") as stream:
        prefix = MAGIC + struct.pack(">I", len(raw_header)) + raw_header
        if stream.read(len(prefix)) != prefix:
            raise UnsafeOperation("Falha na verificação do backup cifrado.")
        stream.seek(-16, 2)
        tag = stream.read(16)
        stream.seek(len(prefix))
        cipher = Cipher(
            algorithms.AES(key), modes.GCM(base64.b64decode(data["nonce"]), tag)
        ).decryptor()
        cipher.authenticate_additional_data(MAGIC + raw_header)
        h = hashlib.sha256()
        remaining = data["size"]
        while remaining:
            block = stream.read(min(1024 * 1024, remaining))
            if not block:
                raise UnsafeOperation("Backup cifrado incompleto.")
            remaining -= len(block)
            h.update(cipher.update(block))
        h.update(cipher.finalize())
        if h.hexdigest() != data["sha256"]:
            raise UnsafeOperation("O backup cifrado não corresponde ao original.")
