from unittest import TestCase

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from native_windows import backup_origin
from native_windows.package import UnsafeOperation


class BackupOriginTests(TestCase):
    def test_source_anchor_is_separate_from_encryption_and_signed_evidence_is_bound(self):
        key = ec.generate_private_key(ec.SECP256R1())
        pem = key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
        )
        manifest = {
            "instance": "fictitious-origin", "version": "1.0.0", "package_sha256": "manifest",
            "files": {"database.dump": {"size": 1, "sha256": "file"}}, "evidence": {"rows": 1},
        }
        self.assertEqual(backup_origin.verify(manifest)["status"], "legacy")
        with self.assertRaises(UnsafeOperation):
            backup_origin.verify(manifest, required=True)
        signed = {**manifest, "producer": backup_origin.sign(manifest, pem)}
        info = backup_origin.verify(signed)
        self.assertEqual(info["status"], "signed-unpinned")
        self.assertEqual(backup_origin.verify(signed, trusted_keys={info["sha256"]})["status"], "verified")
        with self.assertRaises(UnsafeOperation):
            backup_origin.verify(signed, trusted_keys={"an independently known different origin"})
        for field in ("evidence", "instance", "version", "package_sha256", "files"):
            with self.subTest(field=field), self.assertRaises(UnsafeOperation):
                backup_origin.verify({**signed, field: "altered"})
