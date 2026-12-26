import hashlib
import json
import tempfile
from contextlib import ExitStack
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from native_windows import initial_resume
from native_windows.package import UnsafeOperation, digest


class InitialResumeTests(TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        parent = Path(temp.name)
        self.root = parent / "data"
        self.root.mkdir()
        self.package = parent / "old"
        self.package.mkdir()
        (self.package / "package.json").write_text("synthetic original manifesto")
        self.old = {
            "channel": "synthetic",
            "authenticode_sha256": None,
            "public_key": "fixture-old",
        }
        (self.root / "package-policy.json").write_text(json.dumps(self.old, sort_keys=True))
        self.current = parent / "new-policy.json"
        self.current.write_text(json.dumps({**self.old, "public_key": "fixture-new"}))
        self.state = {"package_sha256": digest(self.package / "package.json")}

    def test_authenticated_bridge_is_pinned_to_both_legacy_manifest_and_policy(self):
        with (
            patch.object(initial_resume, "LEGACY_MANIFEST", self.state["package_sha256"]),
            patch.object(
                initial_resume,
                "LEGACY_POLICY",
                hashlib.sha256(json.dumps(self.old).encode()).hexdigest(),
            ),
            patch.object(
                initial_resume, "verify", return_value={"channel": "synthetic", "version": "1.0.0"}
            ) as verify,
        ):
            result = initial_resume.authorize_previous(
                self.root, self.package, self.state, self.current
            )
            self.assertEqual(result["public_key"], "fixture-new")
            verify.assert_called_once_with(self.package, self.root / "package-policy.json")
            (self.root / "package-policy.json").write_text(
                json.dumps({**self.old, "public_key": "other"})
            )
            with self.assertRaisesRegex(UnsafeOperation, "Autoridade anterior"):
                initial_resume.authorize_previous(self.root, self.package, self.state, self.current)
            (self.package / "package.json").write_text("altered")
            with self.assertRaisesRegex(UnsafeOperation, "manifesto original"):
                initial_resume.authorize_previous(self.root, self.package, self.state, self.current)

    def test_unrelated_journal_blocks_before_starting_any_service(self):
        release = self.package / "payload"
        (self.root / "maintenance.json").write_text('{"phase":"migrated"}')
        (self.root / "installation.json").write_text(json.dumps({"release": str(release)}))
        with (
            patch.object(initial_resume, "run_provision"),
            patch.object(initial_resume, "verify", return_value={"version": "1.0.0", "channel": "synthetic"}),
            patch.object(initial_resume, "native") as native,
        ):
            with self.assertRaisesRegex(UnsafeOperation, "diário"):
                initial_resume.resume(
                    self.root,
                    release,
                    {"version": "1.0.0", "channel": "synthetic"},
                    {"confirmed": True},
                    self.current,
                )
            native.assert_not_called()

    def test_interruption_after_provisioning_keeps_finalization_blocked(self):
        program = self.root.parent / "program"
        previous = program / "releases/1.0.0/payload"
        release = program / "releases/1.0.0-attempt/payload"
        instance = "00000000-0000-4000-8000-000000000001"
        journal = self.root / "maintenance.json"
        journal.write_text(
            json.dumps({"phase": "account-provisioning", "failed": True, "version": "1.0.0"})
        )
        (self.root / "installation.json").write_text(
            json.dumps(
                {
                    "schema": 1,
                    "channel": "synthetic",
                    "version": "1.0.0",
                    "postgres_major": 17,
                    "database": "gva_native_synthetic",
                    "instance": instance,
                    "release": str(previous),
                    "program_dir": str(program),
                    "db_port": 55432,
                    "http_port": 8765,
                }
            )
        )
        (self.root / "cluster").mkdir()
        (self.root / "cluster/PG_VERSION").write_text("17")
        (self.root / "recovery-public.pem").write_text("fixture-public")
        key = self.root.parent / "original.pem"
        key.write_text("fixture-private")
        with ExitStack() as stack:
            stack.enter_context(patch("native_windows.gateway_lifecycle.assert_reconciled"))
            mocks = {
                name: stack.enter_context(patch.object(initial_resume, name))
                for name in (
                    "run_provision",
                    "authorize_previous",
                    "load",
                    "recovery_material",
                    "matching_key",
                    "disabled_services",
                    "free_port",
                    "native",
                    "wait_database",
                    "verify",
                    "reconcile_credentials",
                    "manage",
                    "verify_empty_database",
                    "stop_all",
                    "disable_all",
                    "activate",
                )
            }
            mocks["verify"].return_value = {"version": "1.0.0", "channel": "synthetic"}
            mocks["load"].return_value = {"instance": instance}
            mocks["stop_all"].side_effect = [OSError("synthetic interruption"), None]
            with self.assertRaises(OSError):
                initial_resume.resume(
                    self.root,
                    release,
                    {"version": "1.0.0", "channel": "synthetic"},
                    {
                        "confirmed": True,
                        "recovery_key": str(key),
                        "recovery_password": "fixture",
                    },
                    self.current,
                )
            mocks["disable_all"].assert_called_once()
            mocks["activate"].assert_not_called()
        self.assertEqual(json.loads(journal.read_text())["phase"], "initial-resume-finalizing")
        self.assertFalse((self.root / "activation-permit").exists())

    def test_completed_rotation_retries_only_with_authenticated_incoming_django(self):
        from unittest.mock import MagicMock

        from native_windows import credential_migration, credentials

        (self.root / "secrets").mkdir()
        for role in credentials.ROLES:
            credentials.path_for(self.root, role).touch()
        release = self.package / "payload"
        profile = (True, False, True, False, False, False, False)
        conn = MagicMock()
        conn.__enter__.return_value = conn
        conn.execute.return_value.fetchone.side_effect = [
            profile, (True, False, False, False, False, False, False),
        ] * 2
        roles = credentials.new_roles()
        with (
            patch.object(credentials, "read", side_effect=lambda root, role: roles[role]),
            patch.object(credential_migration, "_connect", return_value=conn),
            patch.object(credential_migration, "rotate") as rotate,
            patch.object(initial_resume, "wait_postgres_service"),
            patch.object(initial_resume, "manage") as manage,
            patch.object(initial_resume, "verify_empty_database") as empty,
        ):
            for _ in range(2):
                initial_resume.reconcile_credentials(self.root, release, self.state)
            rotate.assert_not_called()
            self.assertEqual(empty.call_count, 2)
            self.assertEqual([call.kwargs["release"] for call in manage.call_args_list], [release] * 2)
