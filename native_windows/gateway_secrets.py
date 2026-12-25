"""One-start proxy credentials and portable, non-secret gateway settings."""

import json
import os
import re
import secrets
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from .package import UnsafeOperation, refuse_reparse
from .state import write_json

CONFIGS = {"secrets/management-wifi/config.json", "secrets/sheet-receiver/config.json"}


def public_config(stream):
    config = json.load(stream)
    config.pop("proxy_token", None)
    return config


def backend_token():
    token = os.environ.pop("GVA_GATEWAY_TOKEN", "")
    if not re.fullmatch(r"[a-f0-9]{64}", token):
        raise UnsafeOperation("Segredo transitório do proxy indisponível.")
    return token


@contextmanager
def runtime_config(runtime, config, render):
    config = {**config, "proxy_token": secrets.token_hex(32)}
    path = runtime / ("nginx-" + uuid4().hex + ".conf")
    refuse_reparse(path)
    created = False
    try:
        with path.open("x", encoding="utf-8") as file:
            created = True
            file.write(render(config))
        yield config, path
    finally:
        if created:
            path.unlink(missing_ok=True)


def retire_legacy_tokens(root):
    # Call only while all gateway services are stopped during guarded update.
    for name in sorted(CONFIGS):
        path = Path(root) / name
        refuse_reparse(path)
        if path.exists():
            refuse_reparse(path.with_suffix(".json.new"))
            config = json.loads(path.read_text(encoding="utf-8"))
            if "proxy_token" in config:
                config.pop("proxy_token")
                write_json(path, config, durable=True)
    for service in ("wifi", "receiver"):
        path = Path(root) / "runtime" / service / "nginx.conf"
        refuse_reparse(path)
        path.unlink(missing_ok=True)
