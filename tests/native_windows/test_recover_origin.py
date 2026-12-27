"""Real encrypted synthetic archives; only Windows/SQL boundaries are mocked."""

import base64
import io
import json
import tarfile
import tempfile
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from native_windows import backup_origin
from native_windows.crypto_backup import create_recovery_key, encrypt, wrap_django_key
from native_windows.package import UnsafeOperation, digest, regular_tree
from native_windows.recover import approve_recovery, recover
from native_windows.recovery_cutover import CONTEXT, canonical, control_path
from native_windows.recovery_wizard import preview, restore


class RecoverOriginTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.phrase = "fictional recovery phrase for tests"
        cls.pem, cls.public = create_recovery_key(cls.phrase)
        cls.signing = ec.generate_private_key(ec.SECP256R1()).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.parent = Path(tmp.name)
        self.release = self.parent / "program/releases/1.0.0/payload"
        self.release.mkdir(parents=True)
        package = self.release.parent / "package.json"
        package.write_text(json.dumps({"version": "1.0.0", "channel": "synthetic"}))
        self.trust = self.parent / "trusted-policy.json"
        self.authority = ec.generate_private_key(ec.SECP256R1())
        self.trust.write_text(json.dumps({"public_key": self.authority.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode()}))
        self.key = self.parent / "recovery.pem"
        self.key.write_bytes(self.pem)
        self.state = {
            "instance": str(uuid.uuid4()), "version": "1.0.0", "channel": "synthetic",
            "package_sha256": digest(package), "schema": 1, "postgres_major": 17,
            "database": "gva_native_synthetic", "db_port": 55432, "http_port": 8765,
        }
        self.manifest = {"version": "1.0.0", "minimum_version": "1.0.0", "channel": "synthetic"}
        self.data = self.parent / "data"
        self.data.mkdir()
        for folder in ("signing", "secrets"):
            (self.data / folder).mkdir()
        for name, value in {
            "installation.json": json.dumps(self.state).encode(),
            "database.dump": b"synthetic-dump",
            "backup-policy.json": b"{}",
            "package-policy.json": b"{}",
            "recovery-public.pem": self.public,
            "signing/signing.pem": self.signing,
            "signing/origin.vatrust.json": b"{}",
            "secrets/django-key.portable": wrap_django_key("synthetic Django identity", self.public),
        }.items():
            (self.data / name).write_bytes(value)
        self.snapshot = {
            "schema": 1, **{k: self.state[k] for k in ("instance", "version", "channel", "package_sha256")},
            "files": regular_tree(self.data), "evidence": {"rows": {"rows": 1}, "__sequences__": []},
        }
        signed = {**self.snapshot, "producer": backup_origin.sign(self.snapshot, self.signing)}
        proof = backup_origin.verify(signed)
        self.anchor = {"instance": self.state["instance"], "sha256": proof["sha256"]}
        self.signed = signed

    def archive(self, snapshot, *, signed=True):
        ident = uuid.uuid4().hex
        plain = self.parent / (ident + ".tar")
        with tarfile.open(plain, "w") as tar:
            for name in snapshot["files"]:
                tar.add(self.data / name, arcname=name)
            raw = json.dumps(snapshot).encode()
            info = tarfile.TarInfo("manifest.json")
            info.size = len(raw)
            tar.addfile(info, io.BytesIO(raw))
        target = self.parent / (ident + ".gvabackup")
        metadata = {k: self.state[k] for k in ("instance", "version", "channel", "package_sha256")}
        if signed:
            metadata["producer_proof"] = 1
        encrypt(plain, target, self.public, metadata)
        return target

    def call(self, archive, extra, *, expected=None, interrupt=False):
        root = self.parent / uuid.uuid4().hex
        request = {
            "archive": str(archive), "recovery_key": str(self.key),
            "recovery_password": self.phrase, **extra,
        }
        with ExitStack() as stack:
            for target in (
                "native_windows.recover.administrator", "native_windows.recover.protect",
                "native_windows.quarantine.check_acl",
                "native_windows.gateway_lifecycle.assert_reconciled",
                "native_windows.recovery_wizard.check_other_archives",
                "native_windows.windows.exists", "native_windows.windows.free_port",
                "native_windows.recover.configure", "native_windows.recover.prepare_acl",
                "native_windows.credentials.initialize", "native_windows.recover.create_cluster",
                "native_windows.recover.pg_tool", "native_windows.recover.grants",
                "native_windows.backup_vault.bind_recovered", "native_windows.maintenance.connection",
                "native_windows.recover.evidence", "native_windows.windows.disable_all",
                "native_windows.windows.stop_all",
            ):
                fake = stack.enter_context(patch(target))
                if target.endswith(".exists"):
                    fake.return_value = False
                elif target.endswith(".configure"):
                    configure = fake
                elif target.endswith(".evidence"):
                    fake.return_value = self.snapshot["evidence"]
                elif target.endswith(".pg_tool") and interrupt:
                    fake.side_effect = RuntimeError("synthetic interrupted database restore")
                elif target.endswith(".disable_all"):
                    disable = fake
                elif target.endswith(".stop_all"):
                    stop = fake
            if interrupt:
                with self.assertRaises(RuntimeError):
                    recover(root, self.release, self.manifest, request, self.trust)
                configure.assert_called_once()
                disable.assert_called_once()
                stop.assert_called_once()
                self.assertTrue((root / "maintenance.json").is_file())
                self.assertFalse((root / "activation-permit").exists())
                self.assertFalse((root / "recovery-verified.json").exists())
                self.assertEqual((root / "signing/signing.pem").read_bytes(), self.signing)
            elif expected is None:
                with self.assertRaises(UnsafeOperation):
                    recover(root, self.release, self.manifest, request, self.trust)
                configure.assert_not_called()
                self.assertFalse((root / "installation.json").exists())
                self.assertFalse((root / "secrets").exists())
                self.assertFalse((root / "recovery-verified.json").exists())
            else:
                result = recover(root, self.release, self.manifest, request, self.trust)
                self.assertEqual(result["producer"]["status"], expected)
                self.assertEqual(json.loads((root / "recovery-verified.json").read_text())["producer"], result["producer"])
                self.assertTrue((root / "maintenance.json").is_file())
                self.assertFalse((root / "activation-permit").exists())
            return root

    def test_correct_anchor_and_omitted_anchor_explicitly_distinguished(self):
        archive = self.archive(self.signed)
        self.call(archive, {"origin_anchor": self.anchor}, expected="verified")
        self.call(archive, {}, expected="signed-unpinned")

    def test_preview_identifies_isolation_and_separate_operational_approval(self):
        root = self.parent / "unused-destination"
        request = {
            "archive": str(self.archive(self.signed)),
            "recovery_key": str(self.key), "recovery_password": self.phrase,
            "origin_anchor": self.anchor,
        }
        with patch("native_windows.recovery_wizard.administrator"), patch("native_windows.recovery_wizard.protect"):
            result = preview(root, self.release, self.manifest, request, self.trust)
        self.assertEqual(result["producer"]["status"], "verified")
        self.assertEqual(result["recovery_mode"], "isolated")
        self.assertEqual(result["operational_activation"], "requires-separate-approval")
        self.assertFalse(root.exists())

    def test_assisted_fresh_restore_binds_the_independent_anchor_to_confirmation(self):
        root = self.parent / "fresh-assisted-destination"
        request = {
            "archive": str(self.archive(self.signed)),
            "recovery_key": str(self.key), "recovery_password": self.phrase,
            "origin_anchor": self.anchor,
        }
        with ExitStack() as stack:
            for name in (
                "administrator", "protect", "free_port", "create_cluster", "prepare_acl",
                "configure", "pg_tool", "connection", "evidence", "manage", "grants",
                "activate", "exists",
            ):
                mocked = stack.enter_context(patch(f"native_windows.recovery_wizard.{name}"))
                if name == "exists":
                    mocked.return_value = False
                elif name == "evidence":
                    mocked.return_value = self.snapshot["evidence"]
                elif name == "configure":
                    configure = mocked
                elif name == "activate":
                    activate = mocked
            for target in (
                "quarantine.check_acl", "gateway_lifecycle.assert_reconciled",
                "maintenance.validate_material", "credentials.initialize", "backup_vault.bind_recovered",
            ):
                stack.enter_context(patch(f"native_windows.{target}"))
            view = preview(root, self.release, self.manifest, request, self.trust)
            self.assertEqual(view["producer"]["anchor"], "operator-supplied")
            confirmed = {
                **request, "token": view["token"], "confirmed": True,
                "source_offline": True, "confirmed_identity_history": True,
            }
            for wrong_anchor in (None, {}, {**self.anchor, "sha256": "0" * 64},
                                 {**self.anchor, "instance": str(uuid.uuid4())}):
                with self.subTest(anchor=wrong_anchor), self.assertRaises(UnsafeOperation):
                    restore(root, self.release, self.manifest, {**confirmed, "origin_anchor": wrong_anchor}, self.trust)
            unpinned = {k: v for k, v in confirmed.items() if k != "origin_anchor"}
            with self.assertRaises(UnsafeOperation):
                restore(root, self.release, self.manifest, unpinned, self.trust)
            configure.assert_not_called()
            self.assertFalse(root.exists())
            restored = restore(root, self.release, self.manifest, confirmed, self.trust)
            self.assertEqual(restored["status"], "verified-awaiting-IT-cutover")
            configure.assert_called_once()
            activate.assert_not_called()
        receipt = json.loads((root / "recovery-verified.json").read_text())
        self.assertEqual(receipt["producer"], view["producer"])
        self.assertEqual(receipt["instance"], self.state["instance"])
        self.assertEqual((root / "signing/signing.pem").read_bytes(), self.signing)

    def test_invalid_fingerprint_malformed_null_and_other_instance_fail_before_restore(self):
        archive = self.archive(self.signed)
        for anchor in (None, {}, "", {**self.anchor, "sha256": "0" * 64},
                       {**self.anchor, "instance": str(uuid.uuid4())}):
            with self.subTest(anchor=anchor):
                self.call(archive, {"origin_anchor": anchor})

    def test_legitimate_backup_of_another_installation_refuses_original_anchor(self):
        other = ec.generate_private_key(ec.SECP256R1()).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        self.state["instance"] = str(uuid.uuid4())
        (self.data / "installation.json").write_text(json.dumps(self.state))
        (self.data / "signing/signing.pem").write_bytes(other)
        self.snapshot = {**self.snapshot, "instance": self.state["instance"], "files": regular_tree(self.data)}
        signed = {**self.snapshot, "producer": backup_origin.sign(self.snapshot, other)}
        archive = self.archive(signed)
        self.call(archive, {"origin_anchor": self.anchor})
        self.call(archive, {}, expected="signed-unpinned")

    def test_adulterated_producer_and_missing_required_proof(self):
        invalid = {**self.signed, "evidence": {"rows": {"rows": 2}}}
        self.call(self.archive(invalid), {"origin_anchor": self.anchor})
        self.call(self.archive(self.snapshot), {})

    def test_interrupted_restore_preserves_source_and_blocks_activation(self):
        archive = self.archive(self.signed)
        original_hash = digest(archive)
        self.call(archive, {"origin_anchor": self.anchor}, interrupt=True)
        self.assertEqual(digest(archive), original_hash)

    def test_legacy_is_explicit_and_never_accepted_as_anchored(self):
        archive = self.archive(self.snapshot, signed=False)
        self.call(archive, {}, expected="legacy")
        self.call(archive, {"origin_anchor": self.anchor})

    @contextmanager
    def approval_boundaries(self):
        with ExitStack() as stack:
            operations = {}
            for name in (
                "recover.administrator", "quarantine.check_acl", "gateway_lifecycle.assert_reconciled",
                "gateway_lifecycle.revoke_all", "install.wait_database", "install.health_http",
                "runtime.manage", "maintenance.connection", "maintenance.validate_material",
                "package.verify",
                "windows.assert_service_ownership", "windows.native", "windows.service_state",
                "windows.activate", "windows.enable_autostart", "windows.disable_all", "windows.stop_all",
            ):
                operations[name] = stack.enter_context(patch("native_windows." + name))
            stack.enter_context(patch(
                "native_windows.ntfs_security.handle_sddl", return_value="O:BAD:P(A;;FA;;;BA)(A;;FA;;;SY)",
            ))
            stack.enter_context(patch("native_windows.quarantine.operator_sid", return_value="TEST-OPERATOR"))
            operations["package.verify"].return_value = self.manifest
            yield operations

    def historical_signature(self, root, **changes):
        receipt = {**json.loads((root / "recovery-verified.json").read_text()), **changes}
        return base64.b64encode(self.authority.sign(CONTEXT + canonical(receipt), ec.ECDSA(hashes.SHA256()))).decode()

    def test_only_separate_authenticated_cutover_releases_services_and_consumes_operation(self):
        root = self.call(self.archive(self.signed), {"origin_anchor": self.anchor}, expected="verified")
        with (
            self.approval_boundaries() as calls,
            patch("native_windows.recover.evidence", return_value=self.snapshot["evidence"]),
        ):
            approve_recovery(root, {"confirmed_identity_history": True})
            calls["windows.activate"].assert_called_once_with(root, demand=True)
            self.assertFalse((root / "maintenance.json").exists())
            self.assertFalse((root / "activation-permit").exists())
            with self.assertRaises(UnsafeOperation):
                approve_recovery(root, {"confirmed_identity_history": True})
            self.assertEqual(calls["windows.activate"].call_count, 1)

    def test_legacy_and_unpinned_need_independent_receipt_and_cannot_replay_it(self):
        first = self.call(self.archive(self.snapshot, signed=False), {}, expected="legacy")
        second = self.call(self.archive(self.signed), {}, expected="signed-unpinned")
        receipt = self.historical_signature(first)
        with self.approval_boundaries() as calls:
            for root, values in ((first, {}), (second, {}), (second, {"historical_receipt": receipt}),
                                 (first, {"historical_receipt": base64.b64encode(bytes(64)).decode()})):
                with self.subTest(root=root.name, values=bool(values)), self.assertRaises(UnsafeOperation):
                    approve_recovery(root, {"confirmed_identity_history": True, **values})
            calls["windows.activate"].assert_not_called()
        with (
            self.approval_boundaries() as calls,
            patch("native_windows.recover.evidence", return_value=self.snapshot["evidence"]),
        ):
            approve_recovery(first, {"confirmed_identity_history": True, "historical_receipt": receipt})
            calls["windows.activate"].assert_called_once_with(first, demand=True)
            approval = json.loads((first / "recovery-approved.json").read_text())
            self.assertEqual(approval["authorization"], "historical-receipt")

    def test_cutover_refuses_modified_receipt_missing_reconciliation_and_changed_database(self):
        root = self.call(self.archive(self.signed), {"origin_anchor": self.anchor}, expected="verified")
        path = root / "recovery-verified.json"
        original = path.read_bytes()
        receipt = json.loads(original)
        private = control_path(root) / (receipt["operation"] + ".json")
        with self.approval_boundaries() as calls:
            path.write_text(json.dumps({**receipt, "backup_sha256": "0" * 64}))
            with self.assertRaises(UnsafeOperation):
                approve_recovery(root, {"confirmed_identity_history": True})
            path.write_bytes(original)
            private.unlink()
            with self.assertRaises(UnsafeOperation):
                approve_recovery(root, {"confirmed_identity_history": True})
            private.write_bytes(original)
            with (
                patch("native_windows.recover.evidence", return_value={"different": 1}),
                self.assertRaisesRegex(UnsafeOperation, "mudaram após a reconciliação"),
            ):
                approve_recovery(root, {"confirmed_identity_history": True})
            calls["windows.activate"].assert_not_called()
            self.assertTrue((root / "maintenance.json").exists())

    def test_signed_historical_receipt_for_other_archive_destination_or_operation_is_refused(self):
        root = self.call(self.archive(self.snapshot, signed=False), {}, expected="legacy")
        with self.approval_boundaries() as calls:
            for field, value in (
                ("backup_sha256", "0" * 64), ("destination", str(self.parent / "other")),
                ("operation", uuid.uuid4().hex),
            ):
                with self.subTest(field=field), self.assertRaisesRegex(UnsafeOperation, "Recibo histórico inválido"):
                    approve_recovery(root, {
                        "confirmed_identity_history": True,
                        "historical_receipt": self.historical_signature(root, **{field: value}),
                    })
            calls["windows.native"].assert_not_called()
            calls["windows.activate"].assert_not_called()

    def test_unconfirmed_approval_preserves_restored_data_and_evidence(self):
        root = self.call(self.archive(self.snapshot, signed=False), {}, expected="legacy")
        paths = [root / name for name in (
            "maintenance.json", "recovery-verified.json", "installation.json", "signing/signing.pem",
        )]
        paths.extend(control_path(root).glob("*.json"))
        original = {path: path.read_bytes() for path in paths}
        with self.approval_boundaries() as calls, self.assertRaises(UnsafeOperation):
            approve_recovery(root, {
                "confirmed_identity_history": False, "historical_receipt": self.historical_signature(root),
            })
        calls["windows.native"].assert_not_called()
        calls["windows.activate"].assert_not_called()
        self.assertEqual({path: path.read_bytes() for path in paths}, original)

    def test_interruption_before_releasing_services_can_retry_without_restoring_again(self):
        class Interruption(BaseException):
            pass

        root = self.call(self.archive(self.snapshot, signed=False), {}, expected="legacy")
        receipt = root / "recovery-verified.json"
        original = receipt.read_bytes()
        request = {"confirmed_identity_history": True, "historical_receipt": self.historical_signature(root)}
        with (
            self.approval_boundaries() as calls,
            patch("native_windows.recover.evidence", return_value=self.snapshot["evidence"]),
            patch("native_windows.recover.pg_tool") as pg_restore,
        ):
            calls["install.wait_database"].side_effect = [Interruption(), None]
            with self.assertRaises(Interruption):
                approve_recovery(root, request)
            self.assertTrue((root / "maintenance.json").is_file())
            self.assertFalse((root / "activation-permit").exists())
            calls["windows.activate"].assert_not_called()
            approve_recovery(root, request)
            calls["windows.activate"].assert_called_once_with(root, demand=True)
            calls["install.health_http"].assert_called_once_with(root)
            pg_restore.assert_not_called()
        self.assertEqual(receipt.read_bytes(), original)
        self.assertFalse((root / "maintenance.json").exists())

    def test_interruption_during_operational_start_restores_the_gate(self):
        root = self.call(self.archive(self.signed), {"origin_anchor": self.anchor}, expected="verified")
        with (
            self.approval_boundaries() as calls,
            patch("native_windows.recover.evidence", return_value=self.snapshot["evidence"]),
        ):
            calls["windows.activate"].side_effect = [RuntimeError("interrupted startup"), None]
            with self.assertRaises(RuntimeError):
                approve_recovery(root, {"confirmed_identity_history": True})
            calls["windows.disable_all"].assert_called()
            calls["windows.stop_all"].assert_called()
            self.assertTrue((root / "maintenance.json").is_file())
            self.assertFalse((root / "activation-permit").exists())
            approve_recovery(root, {"confirmed_identity_history": True})
            calls["install.health_http"].assert_called_once_with(root)
            self.assertFalse((root / "maintenance.json").is_file())

    def test_isolated_service_refuses_an_old_activation_permit(self):
        from native_windows.runtime import service

        root = self.call(self.archive(self.signed), {"origin_anchor": self.anchor}, expected="verified")
        (root / "activation-permit").write_text(str(self.release))
        with (
            patch("native_windows.runtime.__file__", str(self.release / "app/native_windows/runtime.py")),
            self.assertRaisesRegex(UnsafeOperation, "recuperação incompleta"),
        ):
            service(root, "web", root / "synthetic-stop")
