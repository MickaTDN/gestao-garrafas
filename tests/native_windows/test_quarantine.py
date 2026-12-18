import json
import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from native_windows import quarantine as q
from native_windows.package import UnsafeOperation


class QuarantineTests(TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "data"
        self.program = self.root.with_name("program")
        self.root.mkdir()
        self.program.mkdir()
        self.control = q.control_path(self.root)
        self.ddn = {"paths": {}}
        self.summary = {"instance": "fictitious", "ddn": "snapshot"}
        self.content = {"program": {}, "data": {}}
        self.plan = (
            self.summary,
            self.content,
            self.program,
            self.program / "releases/1.0.0/payload",
        )
        self.request = {
            "ddn": self.ddn,
            "confirmed_instance": "fictitious",
            "token": q.fingerprint([self.summary, self.ddn]),
        }

    def test_preview_and_wrong_confirmation_leave_no_marker_or_service_change(self):
        with patch.object(q, "inputs", return_value=self.plan), patch.object(q, "native") as native:
            self.assertEqual(
                q.preview(self.root, self.request, None)["token"], self.request["token"]
            )
            with self.assertRaisesRegex(UnsafeOperation, "confirmação"):
                q.execute(self.root, {**self.request, "confirmed_instance": "other"}, None)
        self.assertFalse(self.control.exists())
        native.assert_not_called()

    def test_interruption_copy_leaves_originals_and_a_durable_installation_block(self):
        with (
            patch.object(q, "inputs", return_value=self.plan),
            patch("native_windows.windows.protect"),
            patch.object(q, "check_acl"),
            patch.object(q, "verified_copy", side_effect=OSError("synthetic interruption")),
            patch.object(q, "native") as native,
        ):
            with self.assertRaises(OSError):
                q.execute(self.root, self.request, None)
        self.assertTrue(q.quarantine_pending(self.root))
        self.assertTrue(self.root.is_dir() and self.program.is_dir())
        self.assertEqual(
            json.loads((self.control / "pending.json").read_text())["phase"], "copying"
        )
        native.assert_not_called()

    def test_overlap_with_ddn_refuses_before_reading_any_live_service(self):
        spec = {"services": ["DDNTest"], "paths": {name: str(self.root) for name in q.DDN_PATHS}}
        with (
            patch.object(q, "fixed_ntfs_volume", return_value="volume"),
            patch.object(q, "ddn_directory", return_value=(self.root, "volume")),
            patch.object(q, "volume_overlap", return_value=True),
            patch.object(q.subprocess, "run") as os_query,
        ):
            with self.assertRaisesRegex(UnsafeOperation, "sobreposição"):
                q.ddn_observation(spec, (self.root / "nested",))
        os_query.assert_not_called()

    def test_ddn_unproven_path_reports_category_without_path_and_stops_before_scm(self):
        private_path = "private-ddn-directory"
        spec = {"services": ["DDNTest"], "paths": dict.fromkeys(q.DDN_PATHS, private_path)}
        with (
            patch.object(q, "fixed_ntfs_volume", return_value="volume"),
            patch.object(q, "ddn_directory", side_effect=UnsafeOperation("Acesso negado.")),
            patch.object(q.subprocess, "run") as os_query,
        ):
            with self.assertRaisesRegex(UnsafeOperation, "«backups».+Acesso negado") as error:
                q.ddn_observation(spec, (self.root,))
        self.assertNotIn(private_path, str(error.exception))
        os_query.assert_not_called()

    def test_changed_ddn_blocks_before_service_removal(self):
        with (
            patch.object(q, "inputs", return_value=self.plan),
            patch("native_windows.windows.protect"),
            patch.object(q, "check_acl"),
            patch.object(q, "verified_copy"),
            patch.object(q, "seal_archived_tree"),
            patch.object(q, "ddn_observation", return_value="different"),
            patch.object(q, "native") as native,
        ):
            with self.assertRaisesRegex(UnsafeOperation, "DDN mudou"):
                q.execute(self.root, self.request, None)
        self.assertTrue(q.quarantine_pending(self.root))
        native.assert_not_called()

    def test_old_service_sid_is_refused_on_archived_files_even_for_read(self):
        sid = "S-1-5-80-123-123-123-123-123"
        descriptor = f"O:BAG:SYD:PAI(A;;FA;;;BA)(A;;FR;;;{sid})"
        q.admit_acl(descriptor, "BA", service_writers={sid})
        with self.assertRaisesRegex(UnsafeOperation, "alterações externas"):
            q.admit_acl(descriptor, "BA", private=True)

    def test_interruption_between_directory_moves_leaves_new_install_blocked(self):
        def move(source, target):
            if source == self.root:
                raise OSError("synthetic power loss")
            source.rename(target)

        with (
            patch.object(q, "inputs", return_value=self.plan),
            patch("native_windows.windows.protect"),
            patch.object(q, "check_acl"),
            patch.object(q, "verified_copy"),
            patch.object(q, "seal_archived_tree") as seal,
            patch.object(q, "ddn_observation", return_value="snapshot"),
            patch.object(q, "check_dependants"),
            patch.object(q, "disabled_services"),
            patch.object(q, "assert_service_ownership"),
            patch.object(q, "system_tool", side_effect=str),
            patch.object(q, "native"),
            patch.object(q, "service_state", side_effect=[1] * 6 + [None] * 6),
            patch.object(q, "inventory", return_value={}),
            patch.object(q, "durable_move", side_effect=move),
        ):
            with self.assertRaises(OSError):
                q.execute(self.root, self.request, None)
            seal.assert_any_call(self.root, self.content["data"])
        self.assertTrue(q.quarantine_pending(self.root))
        self.assertTrue(self.root.is_dir())
        self.assertTrue((self.control / "program-original").is_dir())
        self.assertFalse((self.control / "completed.json").exists())
