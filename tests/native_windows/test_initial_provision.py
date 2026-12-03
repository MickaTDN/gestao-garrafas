import json
import os
import subprocess
import sys
from unittest import TestCase


class InitialProvisionTests(TestCase):
    def test_password_policy_without_installation_or_database(self):
        env = {
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "config.settings",
            "APP_ENV": "development",
            "DJANGO_SECRET_KEY": "synthetic-validation-only",
            "DB_ENGINE": "sqlite",
            "PYTHONUTF8": "1",
        }
        for case, password, allowed in (
            ("numeric", "12345678901234567890", False),
            ("common", "q1w2e3r4t5y6", False),
            ("short", "Va!short123", False),
            ("similar", "ApplicationOperator", False),
            ("valid", "Only-for-a-synthetic-test!390127", True),
        ):
            with self.subTest(case=case):
                result = subprocess.run(
                    [sys.executable, "-B", "-m", "native_windows.provision", "--validate"],
                    input=json.dumps({"username": "ApplicationOperator", "password": password}),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    env=env,
                    timeout=30,
                )
                self.assertEqual(result.returncode, 0 if allowed else 2, result.stderr)
                self.assertNotIn(password, result.stderr)
                self.assertNotIn("Traceback", result.stderr)
