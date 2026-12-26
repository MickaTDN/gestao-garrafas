import os
import tempfile
from contextlib import nullcontext
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from native_windows import gateway_secrets
from native_windows.package import UnsafeOperation
from native_windows.state import write_json


class GatewaySecretsTests(TestCase):
    def test_legacy_hardlink_refuses_migration_and_preserves_both_originals(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "secrets/management-wifi/config.json"
            path.parent.mkdir(parents=True)
            original_config = b'{"proxy_token":"synthetic-retired-token"}'
            path.write_bytes(original_config)
            protected = root / "original.txt"
            protected.write_bytes(b"other original bytes")
            stage = path.with_name("config.json.new")
            os.link(protected, stage)
            with self.assertRaisesRegex(UnsafeOperation, "temporária inesperada"):
                gateway_secrets.retire_legacy_tokens(root)
            self.assertEqual(protected.read_bytes(), b"other original bytes")
            self.assertTrue(stage.samefile(protected))
            self.assertEqual(path.read_bytes(), original_config)
            # Other write_json users also cannot truncate a pre-existing link.
            write_json(path, {"replacement": 1})
            self.assertEqual(protected.read_bytes(), b"other original bytes")
            self.assertTrue(stage.samefile(protected))

    def test_each_gateway_start_gets_an_independent_token_and_cleans_up_on_failure(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(gateway_secrets, "_sid", return_value="synthetic-sid"),
            patch.object(gateway_secrets, "_runtime", side_effect=lambda path, sid: nullcontext()),
            patch.object(gateway_secrets, "_create", side_effect=lambda path, sid, data, owner: path.write_bytes(data)),
            patch.object(gateway_secrets, "_remove", side_effect=lambda path, sid, owner: path.unlink()),
        ):
            runtime = Path(directory)
            tokens = set()
            for _ in range(2):
                with self.assertRaisesRegex(RuntimeError, "synthetic unclean stop"):
                    with gateway_secrets.runtime_config(runtime, "wifi", {"proxy_token": "retired"}, lambda conf: conf["proxy_token"]) as (config, path):
                        token = config["proxy_token"]
                        self.assertRegex(token, r"^[0-9a-f]{64}$")
                        self.assertNotIn(token, tokens)
                        self.assertEqual(path.read_text(), token)
                        tokens.add(token)
                        raise RuntimeError("synthetic unclean stop")
                self.assertEqual(list(runtime.iterdir()), [])

    def test_child_consumes_the_environment_credential_once(self):
        token = "1" * 64
        with patch.dict(os.environ, GVA_GATEWAY_TOKEN=token):
            self.assertEqual(gateway_secrets.backend_token(), token)
            self.assertNotIn("GVA_GATEWAY_TOKEN", os.environ)
            with self.assertRaises(UnsafeOperation):
                gateway_secrets.backend_token()
