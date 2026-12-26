import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from native_windows import gateway_lifecycle
from native_windows.gateway_secrets import _check_acl
from native_windows.package import UnsafeOperation


class GatewayLifecycleTests(TestCase):
    def test_marker_cannot_replace_scm_consent(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = root / gateway_lifecycle.CONFIG["wifi"]
            settings.parent.mkdir(parents=True)
            settings.write_text("{}")
            marker = root / "runtime/wifi/approved"
            marker.parent.mkdir(parents=True)
            marker.touch()
            with patch.object(gateway_lifecycle, "_consent", return_value=(None, 2)):
                self.assertFalse(gateway_lifecycle.approved(root, "wifi"))
                self.assertFalse(gateway_lifecycle.backend_authorized("wifi", "old"))

    def test_epoch_and_service_mode_are_required_on_every_backend_request(self):
        for value, expected in (("current", 2), ("current", 3), ("current", 4), ("new", 2), (None, 2)):
            with self.subTest(value=value, start=expected):
                with patch.object(gateway_lifecycle, "_consent", return_value=(value, expected)):
                    self.assertEqual(
                        gateway_lifecycle.backend_authorized("receiver", "current"),
                        value == "current" and expected in (2, 3),
                    )

    def test_runtime_acl_rejects_extra_ace_duplicate_and_wrong_owner(self):
        sid = "S-1-5-80-1234"
        acl = f"O:{sid}D:P(A;;FA;;;BA)(A;;FA;;;SY)(A;;0x1301bf;;;{sid})"
        _check_acl(acl, sid)
        for altered in (acl + "(A;;FR;;;BU)", acl + "(A;;FA;;;BA)", acl.replace(f"O:{sid}", "O:BA")):
            with self.subTest(acl=altered), self.assertRaises(UnsafeOperation):
                _check_acl(altered, sid)
