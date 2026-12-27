"""Operation-bound local recovery evidence and offline cutover authorization."""

import base64
import hashlib
import json
import os
import re
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from . import backup_origin
from .package import UnsafeOperation, digest, refuse_reparse
from .state import write_json

CONTEXT = b"gva-windows-recovery-cutover-v1\0"
ISOLATED = "verified-awaiting-IT-cutover"
AWAITING = "recovery-awaiting-approval"
VERIFIED = "recovery-verified.json"
DIGEST_FIELDS = (
    "backup_sha256", "signing_sha256", "source_package_sha256",
    "target_package_sha256", "target_policy_sha256", "target_state_sha256",
)


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode()


def fingerprint(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def control_path(root):
    return root.with_name(root.name + "-RecoveryControl")


def read_record(path, *, private=False):
    from .ntfs_security import handle_sddl, locked_object, read_handle
    from .quarantine import admit_acl, operator_sid

    refuse_reparse(path)
    if os.name == "nt":
        operator = operator_sid()
        with locked_object(path) as handle:
            admit_acl(handle_sddl(handle), operator, private=private)
            raw = read_handle(handle, 32769)
    else:
        raw = path.read_bytes()
    if not 0 < len(raw) <= 32768:
        raise UnsafeOperation("Recibo local de recuperação inválido.")
    return json.loads(raw)


def material_fingerprint(root):
    pem = (root / "signing/signing.pem").read_bytes()
    return backup_origin.key_fingerprint(pem)


def record_isolated(root, control, operation, *, source, origin, backup_sha256, expected, actual,
                    previous_preserved=None):
    from .runtime import read_state

    state = read_state(root)
    signing = material_fingerprint(root)
    if origin.get("sha256") and origin["sha256"] != signing:
        raise UnsafeOperation("A chave que assinou a cópia diverge da identidade restaurada.")
    receipt = {
        "schema": 1,
        "operation": operation,
        "status": ISOLATED,
        "backup_sha256": backup_sha256,
        "instance": state["instance"],
        "version": state["version"],
        "source_package_sha256": source["package_sha256"],
        "source_version": source["version"],
        "producer": origin,
        "signing_sha256": signing,
        "target_package_sha256": state["package_sha256"],
        "target_policy_sha256": digest(root / "package-policy.json"),
        "target_state_sha256": digest(root / "installation.json"),
        "destination": str(root.resolve()),
        "reconciliation": {"source_sha256": fingerprint(expected), "restored_sha256": fingerprint(actual)},
        "previous_preserved": previous_preserved,
    }
    write_json(root / VERIFIED, receipt, durable=True)
    write_json(root / "maintenance.json", {
        "phase": AWAITING, "operation": operation, "receipt_sha256": fingerprint(receipt),
    }, durable=True)
    # This independent ACL boundary is the final durable record. A crash before
    # it exists cannot make a partial reconciliation eligible for cutover.
    write_json(control / (operation + ".json"), receipt, durable=True)
    return receipt


def verified_receipt(root, control):
    from .runtime import read_state

    try:
        journal = read_record(root / "maintenance.json")
        operation = journal["operation"]
        if journal["phase"] != AWAITING or not re.fullmatch(r"[a-f0-9]{32}", operation):
            raise ValueError
        receipt = read_record(control / (operation + ".json"), private=True)
        mirror = read_record(root / VERIFIED)
        state = read_state(root)
        if (
            receipt != mirror or receipt["schema"] != 1 or receipt["operation"] != operation
            or receipt["status"] != ISOLATED or fingerprint(receipt) != journal["receipt_sha256"]
            or any(not re.fullmatch(r"[a-f0-9]{64}", receipt[field]) for field in DIGEST_FIELDS)
            or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", receipt["source_version"])
            or receipt["producer"]["status"] not in {"legacy", "signed-unpinned", "verified"}
            or not re.fullmatch(r"[a-f0-9]{64}", receipt["producer"]["source_digest"])
            or receipt["destination"] != str(root.resolve()) or receipt["instance"] != state["instance"]
            or receipt["version"] != state["version"]
            or receipt["target_state_sha256"] != digest(root / "installation.json")
            or receipt["target_package_sha256"] != state["package_sha256"]
            or receipt["target_package_sha256"] != digest(Path(state["release"]).parent / "package.json")
            or receipt["target_policy_sha256"] != digest(root / "package-policy.json")
        ):
            raise ValueError
        for field in ("source_sha256", "restored_sha256"):
            if not re.fullmatch(r"[a-f0-9]{64}", receipt["reconciliation"][field]):
                raise ValueError
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise UnsafeOperation("Recibo local ausente, alterado ou pertencente a outro restauro. Preserve os dados.") from error
    return journal, receipt


def authorize_origin(root, receipt, request):
    producer = receipt["producer"]
    if producer.get("known_keys") and receipt["signing_sha256"] not in producer["known_keys"]:
        raise UnsafeOperation("A identidade restaurada diverge da origem previamente registada.")
    if "historical_receipt" in request:
        # An authorized release signer may attest out-of-band historical
        # evidence using the existing package trust, with a separate purpose.
        try:
            signature = base64.b64decode(request["historical_receipt"], validate=True)
            policy = json.loads((root / "package-policy.json").read_text())
            key = serialization.load_pem_public_key(policy["public_key"].encode())
            if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
                raise ValueError
            key.verify(signature, CONTEXT + canonical(receipt), ec.ECDSA(hashes.SHA256()))
        except Exception:
            raise UnsafeOperation("Recibo histórico inválido para esta cópia, destino ou operação.") from None
        return "historical-receipt"
    if producer["status"] == "verified":
        return "verified-producer"
    raise UnsafeOperation("Origem sem prova independente suficiente. O restauro permanece isolado.")
