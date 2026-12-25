import os
import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from native_windows import gateway_secrets
from native_windows.package import UnsafeOperation


class GatewaySecretsTests(TestCase):
    def test_each_gateway_start_gets_an_independent_token_and_cleans_up_on_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory)
            tokens = set()
            for _ in range(2):
                with self.assertRaisesRegex(RuntimeError, "synthetic unclean stop"):
                    with gateway_secrets.runtime_config(runtime, {"proxy_token": "retired"}, lambda conf: conf["proxy_token"]) as (config, path):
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
