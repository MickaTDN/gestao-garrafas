import json
import tempfile
from contextlib import contextmanager
from pathlib import Path
from unittest import TestCase
from unittest.mock import MagicMock, patch

from native_windows.package import UnsafeOperation
from native_windows.recovery_wizard import restore, validate_snapshot


class RecoveryWizardTests(TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.parent = Path(self.temp.name)
        self.root = self.parent / "data"
        self.root.mkdir()
        self.release = self.parent / "release/payload"
        self.release.mkdir(parents=True)
        (self.release.parent / "package.json").write_text("signed-test-package")
        self.old = {
            "instance": "48b6fa36-c939-4028-b92d-c3fa028d1573",
            "schema": 1,
            "postgres_major": 17,
            "database": "gva_native_synthetic",
            "channel": "synthetic",
            "version": "1.1.0",
            "release": str(self.release),
            "package_sha256": "test",
            "db_port": 55432,
            "http_port": 8765,
        }
        (self.root / "installation.json").write_text(json.dumps(self.old))
        (self.root / "cluster").mkdir()
        (self.root / "cluster/precious").write_bytes(b"confirmed-data-and-history")
        (self.root / "package-policy.json").write_text('{"test":"trusted-policy"}')
        self.data = self.parent / "decrypted"
        self.data.mkdir()
        (self.data / "installation.json").write_text(json.dumps(self.old))
        (self.data / "database.dump").write_bytes(b"synthetic")
        (self.data / "backup-policy.json").write_text('{"retain":14,"copy_to":"machine-dependent"}')
        (self.data / "publisher.json").write_text('{"enabled":true}')
        for kind in ("wifi", "receiver"):
            marker = self.root / "runtime" / kind / "approved"
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text("approved on previous machine")
        for name in ("secrets", "signing", "tls"):
            (self.data / name).mkdir()
        for name, user in (("owner", "gva_owner"), ("app", "gva_web")):
            (self.data / f"secrets/{name}.json").write_text(
                json.dumps({"username": user, "password": "synthetic", "django_key": "synthetic"})
            )
        for name in (
            "recovery-public.pem",
            "package-policy.json",
            "signing/signing.pem",
            "signing/origin.vatrust.json",
        ):
            (self.data / name).write_text("synthetic")
        self.manifest = {"version": "1.1.0", "minimum_version": "1.0.0", "channel": "synthetic"}
        self.metadata = {
            key: self.old[key] for key in ("instance", "version", "channel", "package_sha256")
        }
        self.saved = {
            **self.metadata,
            "evidence": {"table": {"rows": 1, "sha256": "synthetic"}, "__sequences__": []},
        }
        self.summary = {
            "token": "test-token",
            "sha256": "test-hash",
            "instance": self.old["instance"],
            "version": self.old["version"],
            "source_package_sha256": self.old["package_sha256"],
            "package_sha256": "target-manifest-hash",
            "producer": {"status": "legacy", "sha256": None},
        }
        self.request = {
            "confirmed": True,
            "source_offline": True,
            "confirmed_identity_history": True,
            "token": "test-token",
        }

    @contextmanager
    def boundaries(self, failing=None):
        from contextlib import ExitStack

        with ExitStack() as stack:

            @contextmanager
            def prepared(*args):
                journal_hash = self.summary.get("journal")
                yield self.data, self.saved, self.old, self.summary, self.release, self.manifest, (b"dummy", "dummy", None, "synthetic", None), journal_hash

            stack.enter_context(patch("native_windows.recovery_wizard.prepared", prepared))
            calls = {}
            for name in ("assert_reconciled", "suspend", "restore_intent"):
                calls[name] = stack.enter_context(patch("native_windows.gateway_lifecycle." + name))
            calls["suspend"].return_value = []
            stack.enter_context(patch("native_windows.gateway_secrets.cleanup_stopped"))
            for name in (
                "administrator",
                "assert_service_ownership",
                "protect",
                "disable_all",
                "stop_all",
                "configure",
                "prepare_acl",
                "create_cluster",
                "pg_tool",
                "manage",
                "grants",
                "activate",
                "enable_autostart",
                "health_http",
                "free_port",
                "native",
                "wait_database",
            ):
                calls[name] = stack.enter_context(patch("native_windows.recovery_wizard." + name))
            for name in ("check_acl", "admit_trees", "verify_sealed_tree", "restore_archived_tree"):
                calls[name] = stack.enter_context(patch("native_windows.quarantine." + name))
            stack.enter_context(patch("native_windows.recovery_cutover.material_fingerprint", return_value="b" * 64))
            calls["seal_archived_tree"] = stack.enter_context(patch("native_windows.quarantine.seal_archived_tree"))
            stack.enter_context(patch("native_windows.quarantine.inventory", return_value={}))
            stack.enter_context(patch("native_windows.quarantine.durable_move", side_effect=lambda old, new, replace=False: old.replace(new) if replace else old.rename(new)))
            stack.enter_context(patch("native_windows.maintenance.validate_material"))
            stack.enter_context(patch("native_windows.credentials.initialize"))
            calls["bind_recovered"] = stack.enter_context(patch("native_windows.backup_vault.bind_recovered"))
            stack.enter_context(patch("native_windows.recovery_wizard.exists", return_value=True))
            stack.enter_context(
                patch("native_windows.recovery_wizard.connection", return_value=MagicMock())
            )
            stack.enter_context(
                patch(
                    "native_windows.recovery_wizard.evidence", return_value=self.saved["evidence"]
                )
            )
            if failing:
                # First activation/check fails; rollback's second invocation succeeds.
                calls[failing].side_effect = [RuntimeError("PRIVATE SENTINEL"), None]
            yield calls

    def test_replacement_preserves_old_cluster_and_disables_machine_specific_publication(self):
        (self.data / "secrets/backup-vault.dpapi").write_bytes(b"synthetic machine-bound vault")
        with self.boundaries() as calls:
            result = restore(
                self.root,
                self.release,
                self.manifest,
                self.request,
                self.root / "package-policy.json",
            )
        self.assertEqual(result["status"], "verified-awaiting-IT-cutover")
        calls["activate"].assert_not_called()
        calls["enable_autostart"].assert_not_called()
        self.assertEqual(
            (self.parent / result["previous_preserved"] / "cluster/precious").read_bytes(),
            b"confirmed-data-and-history",
        )
        self.assertFalse(json.loads((self.root / "publisher.json").read_text())["enabled"])
        self.assertIsNone(json.loads((self.root / "backup-policy.json").read_text())["copy_to"])
        self.assertEqual(json.loads((self.root / "maintenance.json").read_text())["phase"], "recovery-awaiting-approval")
        self.assertFalse((self.root / "activation-permit").exists())
        self.assertFalse((self.root / "runtime/wifi/approved").exists())
        self.assertFalse((self.root / "runtime/receiver/approved").exists())
        self.assertFalse((self.root / "secrets/backup-vault.dpapi").exists())

    def test_interrupted_migration_is_preserved_if_new_recovery_fails(self):
        from native_windows.package import digest

        journal = self.root / "maintenance.json"
        journal.write_text('{"phase":"migration-started"}')
        self.summary["journal"] = digest(journal)
        with self.boundaries(failing="pg_tool") as calls, self.assertRaises(UnsafeOperation):
            restore(self.root, self.release, self.manifest, self.request, self.root / "package-policy.json")
        calls["activate"].assert_not_called()
        original = next(self.parent.glob("data-Preserved-*"))
        self.assertEqual((original / "maintenance.json").read_text(), '{"phase":"migration-started"}')
        self.assertTrue((original / "cluster/precious").is_file())
        self.assertTrue(journal.is_file())

    def test_interrupted_update_uses_only_the_pinned_verified_receipt(self):
        from native_windows.recovery_wizard import interrupted_update, update_backup

        backups = self.root / "backups"
        backups.mkdir()
        older = backups / "gva-previous.gvabackup"
        newer = backups / "gva-unrelated.gvabackup"
        for path, checksum in ((older, "a" * 64), (newer, "b" * 64)):
            path.write_bytes(b"mock ciphertext")
            path.with_suffix(".sha256.json").write_text(json.dumps({
                "sha256": checksum, "authenticated": True, "restore_verified": True,
            }))
        journal = self.root / "maintenance.json"
        journal.write_text(json.dumps({
            "schema": 2, "phase": "migration-started", "from": "1.0.0", "to": "1.1.0",
            "backup": {"name": older.name, "sha256": "a" * 64},
        }))
        record = interrupted_update(self.root)
        self.assertEqual(update_backup(self.root, record, None), (older, "a" * 64))
        older.unlink()
        with self.assertRaises(UnsafeOperation):
            update_backup(self.root, record, None)

    def test_vault_failure_keeps_both_clusters_and_blocks_activation(self):
        with self.boundaries() as calls:
            calls["bind_recovered"].side_effect = PermissionError("private detail")
            with self.assertRaisesRegex(UnsafeOperation, "configurar o cofre local"):
                restore(self.root, self.release, self.manifest, self.request, self.root / "package-policy.json")
        calls["activate"].assert_not_called()
        self.assertTrue((self.root / "maintenance.json").is_file())
        self.assertTrue(next(self.parent.glob("data-Preserved-*"), None).is_dir())

    def test_preview_refuses_inadequate_space_before_touching_live_data(self):
        from types import SimpleNamespace

        from native_windows.recovery_wizard import preview

        archive = self.parent / "backup.gvabackup"
        archive.write_bytes(b"mock ciphertext")
        with (
            patch("native_windows.recovery_wizard.administrator"),
            patch("native_windows.recovery_wizard.shutil.disk_usage", return_value=SimpleNamespace(free=0)),
            self.assertRaisesRegex(UnsafeOperation, "Espaço insuficiente"),
        ):
            preview(self.root, self.release, self.manifest, {"archive": str(archive)})
        self.assertFalse((self.root / "maintenance.json").exists())
        self.assertTrue((self.root / "cluster/precious").is_file())

    def test_restore_failure_restores_original_cluster_without_secret_diagnostics(
        self,
    ):
        for point in ("pg_tool", "create_cluster", "grants"):
            with self.subTest(point=point), self.boundaries(failing=point):
                with self.assertRaises(UnsafeOperation) as caught:
                    restore(
                        self.root,
                        self.release,
                        self.manifest,
                        self.request,
                        self.root / "package-policy.json",
                    )
                self.assertNotIn("PRIVATE SENTINEL", str(caught.exception))
                self.assertEqual(
                    (self.root / "cluster/precious").read_bytes(), b"confirmed-data-and-history"
                )
                self.assertFalse((self.root / "maintenance.json").exists())
        self.assertEqual(len(list(self.parent.glob("data-Failed-*"))), 3)

    def test_unconfirmed_or_stale_preview_does_not_stop_services(self):
        for change in (
            {"confirmed": False},
            {"source_offline": False},
            {"confirmed_identity_history": False},
            {"token": "other"},
        ):
            with self.boundaries() as calls, self.assertRaises(UnsafeOperation):
                restore(
                    self.root,
                    self.release,
                    self.manifest,
                    {**self.request, **change},
                    self.root / "package-policy.json",
                )
            calls["stop_all"].assert_not_called()
            self.assertTrue((self.root / "cluster/precious").exists())

    def test_concurrent_journal_and_activation_permit_are_never_removed(self):
        journal = self.root / "maintenance.json"
        permit = self.root / "activation-permit"
        journal.write_text('{"id":"another-operation"}')
        permit.write_text("another-approved-release")
        with self.boundaries() as calls, self.assertRaises(UnsafeOperation):
            restore(
                self.root,
                self.release,
                self.manifest,
                self.request,
                self.root / "package-policy.json",
            )
        calls["disable_all"].assert_not_called()
        calls["stop_all"].assert_not_called()
        self.assertEqual(journal.read_text(), '{"id":"another-operation"}')
        self.assertEqual(permit.read_text(), "another-approved-release")
        self.assertTrue((self.root / "cluster/precious").exists())

    def test_older_backup_is_rejected_early_with_recover_then_update_guidance(self):
        state = {**self.old, "version": "1.0.0"}
        (self.data / "installation.json").write_text(json.dumps(state))
        metadata = {**self.metadata, "version": "1.0.0"}
        saved = {**self.saved, "version": "1.0.0"}
        with self.assertRaisesRegex(UnsafeOperation, "Recupere primeiro.*depois atualize"):
            validate_snapshot(self.data, metadata, saved, self.manifest)
        self.assertTrue((self.root / "cluster/precious").exists())

    def test_version_channel_and_internal_identity_are_checked(self):
        self.assertEqual(
            validate_snapshot(self.data, self.metadata, self.saved, self.manifest), self.old
        )
        for field, value in (("version", "0.9.0"), ("channel", "release")):
            with self.assertRaises(UnsafeOperation):
                validate_snapshot(
                    self.data, self.metadata, self.saved, {**self.manifest, field: value}
                )
        with self.assertRaises(UnsafeOperation):
            validate_snapshot(
                self.data, {**self.metadata, "instance": "another"}, self.saved, self.manifest
            )

    def test_failed_rollback_keeps_maintenance_gate(self):
        with self.boundaries() as calls:
            calls["pg_tool"].side_effect = RuntimeError("restore fails first")
            calls["health_http"].side_effect = RuntimeError("private")
            with self.assertRaisesRegex(UnsafeOperation, "necessária assistência"):
                restore(
                    self.root,
                    self.release,
                    self.manifest,
                    self.request,
                    self.root / "package-policy.json",
                )
        self.assertTrue((self.root / "maintenance.json").exists())
        self.assertEqual(
            (self.root / "cluster/precious").read_bytes(), b"confirmed-data-and-history"
        )
        self.assertFalse((self.root / "activation-permit").exists())

    def test_failed_seal_blocks_all_activation_and_keeps_original_and_receipt(self):
        with self.boundaries() as calls:
            calls["seal_archived_tree"].side_effect = UnsafeOperation("synthetic ACL failure")
            with self.assertRaises(UnsafeOperation):
                restore(self.root, self.release, self.manifest, self.request, self.root / "package-policy.json")
            calls["activate"].assert_not_called()
            calls["configure"].assert_not_called()
        control = self.root.with_name(self.root.name + "-RecoveryControl")
        self.assertTrue((control / "pending.json").is_file())
        self.assertEqual(len(list(control.glob("*-preserved-inventory.json"))), 1)
        self.assertEqual((self.root / "cluster/precious").read_bytes(), b"confirmed-data-and-history")

    def test_failed_tree_is_sealed_before_original_acl_is_restored(self):
        with self.boundaries(failing="grants") as calls:
            with self.assertRaises(UnsafeOperation):
                restore(self.root, self.release, self.manifest, self.request, self.root / "package-policy.json")
            self.assertEqual(calls["seal_archived_tree"].call_count, 2)
            calls["restore_archived_tree"].assert_called_once_with(self.root, {})
        self.assertEqual((self.root / "cluster/precious").read_bytes(), b"confirmed-data-and-history")
        self.assertEqual(len(list(self.parent.glob("data-Failed-*"))), 1)


class ExternalBackupDestinationTests(TestCase):
    def test_program_root_data_root_and_normalized_parent_paths_are_rejected(self):
        from native_windows.backup_wizard import external_destination

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / "data"
            data.mkdir()
            release = root / "program/releases/1.1.0/payload"
            release.mkdir(parents=True)
            (data / "installation.json").write_text(json.dumps({"release": str(release)}))
            outside = root / "external"
            outside.mkdir()
            expected = outside / "copy.gvabackup"
            self.assertEqual(external_destination(data, str(expected)), expected.resolve())
            for path in (
                data / "copy.gvabackup",
                root / "program/copy.gvabackup",
                outside / "../data/copy.gvabackup",
            ):
                with self.assertRaises(UnsafeOperation):
                    external_destination(data, str(path))
            self.assertFalse(expected.exists())
