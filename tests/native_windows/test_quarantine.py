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
            patch.object(q, "local_directory", side_effect=Path),
            patch.object(q.subprocess, "run") as os_query,
        ):
            with self.assertRaisesRegex(UnsafeOperation, "sobreposição"):
                q.ddn_observation(spec, (self.root / "nested",))
        os_query.assert_not_called()

    def test_changed_ddn_blocks_before_service_removal(self):
        with (
            patch.object(q, "inputs", return_value=self.plan),
            patch("native_windows.windows.protect"),
            patch.object(q, "check_acl"),
            patch.object(q, "verified_copy"),
            patch.object(q, "ddn_observation", return_value="different"),
            patch.object(q, "native") as native,
        ):
            with self.assertRaisesRegex(UnsafeOperation, "DDN mudou"):
                q.execute(self.root, self.request, None)
        self.assertTrue(q.quarantine_pending(self.root))
        native.assert_not_called()
