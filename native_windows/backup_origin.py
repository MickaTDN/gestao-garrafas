"""Domain-separated producer proof over the logical backup, not its encryption."""

import base64
import hashlib
import json
import re
import uuid

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from .package import UnsafeOperation

CONTEXT = b"GVA-WINDOWS-BACKUP-PRODUCER-v1\x00"


def _signed_bytes(snapshot):
    return CONTEXT + json.dumps(
        snapshot, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False,
    ).encode()


def _public_bytes(key):
    return key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)


def key_fingerprint(private_pem):
    key = serialization.load_pem_private_key(private_pem, password=None)
    return hashlib.sha256(_public_bytes(key.public_key())).hexdigest()


def sign(snapshot, private_pem):
    key = serialization.load_pem_private_key(private_pem, password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise UnsafeOperation("Chave de origem da cópia inválida.")
    public = _public_bytes(key.public_key())
    return {
        "schema": 1,
        "public": base64.b64encode(public).decode(),
        "signature": base64.b64encode(key.sign(_signed_bytes(snapshot), ec.ECDSA(hashes.SHA256()))).decode(),
    }


def verify(manifest, *, required=False, trusted_keys=(), independent_anchor=None):
    if independent_anchor is not None:
        try:
            if (
                set(independent_anchor) != {"instance", "sha256"}
                or str(uuid.UUID(independent_anchor["instance"])) != independent_anchor["instance"]
                or not re.fullmatch(r"[a-f0-9]{64}", independent_anchor["sha256"])
            ):
                raise ValueError
        except (AttributeError, KeyError, TypeError, ValueError):
            raise UnsafeOperation("Âncora de origem independente inválida.") from None
    proof = manifest.get("producer")
    if proof is None:
        if required or independent_anchor is not None:
            raise UnsafeOperation("Falta a prova de origem da cópia.")
        return {
            "status": "legacy", "sha256": None, "known_keys": sorted(trusted_keys),
            "source_digest": hashlib.sha256(_signed_bytes(manifest)).hexdigest(),
        }
    try:
        if set(proof) != {"schema", "public", "signature"} or proof["schema"] != 1:
            raise ValueError
        public = base64.b64decode(proof["public"], validate=True)
        signature = base64.b64decode(proof["signature"], validate=True)
        key = serialization.load_der_public_key(public)
        if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
            raise ValueError
        source = _signed_bytes(
            {name: value for name, value in manifest.items() if name != "producer"}
        )
        key.verify(signature, source, ec.ECDSA(hashes.SHA256()))
        fingerprint = hashlib.sha256(_public_bytes(key)).hexdigest()
    except Exception:
        raise UnsafeOperation("A prova assinada de origem da cópia é inválida.") from None
    if trusted_keys and fingerprint not in trusted_keys:
        raise UnsafeOperation("A chave de origem da cópia diverge da identidade previamente registada.")
    if independent_anchor is not None and independent_anchor != {
        "instance": manifest.get("instance"), "sha256": fingerprint,
    }:
        raise UnsafeOperation("A instância ou chave da cópia diverge da âncora de origem independente.")
    return {
        "status": "verified" if trusted_keys or independent_anchor is not None else "signed-unpinned",
        "anchor": "operator-supplied" if independent_anchor is not None else "local" if trusted_keys else None,
        "sha256": fingerprint,
        "source_digest": hashlib.sha256(source).hexdigest(),
    }


def verify_recovery(manifest, metadata, request, *, trusted_keys=()):
    """The same origin policy applies to both recovery entry points.

    An omitted anchor retains the documented trust level; explicit invalid
    input (including null) must never be treated as an omitted anchor.
    """
    if "origin_anchor" in request and request["origin_anchor"] is None:
        raise UnsafeOperation("Âncora de origem independente inválida.")
    return verify(
        manifest, required=metadata.get("producer_proof") is not None,
        trusted_keys=trusted_keys, independent_anchor=request.get("origin_anchor"),
    )


def trust_fingerprints(path):
    trust = json.loads(path.read_text(encoding="utf-8"))
    fingerprints = set()
    for entry in trust["keys"]:
        encoded = entry["spki"]
        der = base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True)
        fingerprints.add(hashlib.sha256(der).hexdigest())
    if not fingerprints:
        raise UnsafeOperation("O registo de confiança da origem está vazio.")
    return fingerprints
