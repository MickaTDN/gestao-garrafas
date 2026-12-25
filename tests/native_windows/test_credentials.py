import io
import json
import tarfile
import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from native_windows import credential_migration, credentials
from native_windows.crypto_backup import create_recovery_key, wrap_django_key
from native_windows.encrypted_spool import BLOCK, EncryptedSpool
from native_windows.maintenance import add_backup_entry
from native_windows.package import UnsafeOperation


class EncryptedSpoolTests(TestCase):
    def test_seek_across_blocks_and_reject_tampering(self):
        with tempfile.TemporaryDirectory() as directory, EncryptedSpool(directory) as spool:
            secret = b"fictional credentials only"
            plain = b"x" * (BLOCK - 5) + secret + b"y" * BLOCK
            spool.write(plain)
            spool.seek(BLOCK - 5)
            self.assertEqual(spool.read(len(secret)), secret)
            spool._file.seek(0)
            self.assertNotIn(secret, spool._file.read())
            spool._file.seek(BLOCK + 16)
            spool._file.write(b"x" * 64)
            spool.seek(BLOCK * 2)
            spool.read(1)
            spool.seek(BLOCK)
            from cryptography.exceptions import InvalidTag

            with self.assertRaises(InvalidTag):
                spool.read(1)

    def test_portable_and_legacy_archives_preserve_only_django_identity(self):
        pem, public = create_recovery_key("Only a fictional backup passphrase")
        roles = credentials.new_roles()
        for legacy in (False, True):
            with io.BytesIO() as data:
                with tarfile.open(fileobj=data, mode="w") as archive:
                    sources = (
                        {kind + ".json": json.dumps(value).encode() for kind, value in roles.items()}
                        if legacy else {
                            "django-key.portable": wrap_django_key(roles["owner"]["django_key"], public)
                        }
                    )
                    for name, value in sources.items():
                        add_backup_entry(archive, "secrets/" + name, io.BytesIO(value), len(value))
                data.seek(0)
                with tarfile.open(fileobj=data, mode="r:") as archive:
                    self.assertEqual(
                        credentials.portable_key(archive, pem, "Only a fictional backup passphrase"),
                        roles["owner"]["django_key"],
                    )
                    if not legacy:
                        with self.assertRaises(UnsafeOperation):
                            credentials.portable_key(archive, pem, "incorrect")


class RotationTests(TestCase):
    def test_partial_rotation_and_published_credentials_are_reconciled_without_rollback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "secrets").mkdir()
            old = credentials.new_roles()
            for kind, value in old.items():
                (root / "secrets" / (kind + ".json")).write_text(json.dumps(value))
            persisted = {}

            def write(root, kind, value):
                persisted[kind] = value
                credentials.path_for(root, kind).touch()

            with (
                patch.object(credentials, "administrator"),
                patch.object(credentials, "_verify_acl"),
                patch.object(credentials, "write", side_effect=write),
                patch.object(credentials, "read", side_effect=lambda root, kind: persisted[kind]),
                patch.object(credential_migration, "_connect"),
                patch.object(
                    credential_migration, "_reconcile", side_effect=[None, RuntimeError("interrupted")]
                ),
            ):
                with self.assertRaisesRegex(UnsafeOperation, "Rotação por concluir"):
                    credential_migration.rotate(root, "signed-target")
                self.assertTrue(credentials.path_for(root, credentials.MIGRATION).exists())
                self.assertTrue(credentials.legacy_present(root))
                with self.assertRaisesRegex(UnsafeOperation, "outra manutenção"):
                    credential_migration.rotate(root, "different")
            with (
                patch.object(credentials, "administrator"),
                patch.object(credentials, "_verify_acl"),
                patch.object(credentials, "write", side_effect=write),
                patch.object(credentials, "read", side_effect=lambda root, kind: persisted[kind]),
                patch.object(credential_migration, "_connect"),
                patch.object(credential_migration, "_reconcile"),
            ):
                credential_migration.rotate(root, "signed-target")
                credentials.require_clean(root)
                for kind in credentials.ROLES:
                    self.assertNotEqual(persisted[kind]["password"], old[kind]["password"])
                    self.assertEqual(persisted[kind]["django_key"], old[kind]["django_key"])
