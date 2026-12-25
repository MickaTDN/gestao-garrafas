"""Fast real NTFS check before the expensive build. Disposable Windows CI only."""

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


def main():
    if os.name != "nt" or os.getenv("GITHUB_ACTIONS") != "true":
        raise RuntimeError("Disposable Windows CI only")
    from native_windows import credentials, windows
    from native_windows.bootstrap_pipe import password_pipe
    from native_windows.install import prepare_acl
    from native_windows.quarantine import operator_sid

    with password_pipe("fictional-pipe-credential", operator_sid()) as endpoint:
        with open(endpoint, "rb") as stream:
            assert stream.readline() == b"fictional-pipe-credential\n"

    windows.administrator()
    token = uuid.uuid4().hex[:10]
    root = Path(os.environ["RUNNER_TEMP"]) / ("gva-acl-probe-" + token)
    root.mkdir()
    (root / "secrets").mkdir()
    (root / "installation.json").write_text(json.dumps({"instance": token}))
    names = []
    for kind in windows.SERVICES:
        windows.SERVICES[kind] = "GVAProbe" + token + kind
    try:
        for name in windows.SERVICES.values():
            windows.native(
                [
                    "sc.exe",
                    "create",
                    name,
                    "binPath=",
                    str(Path(os.environ["SystemRoot"]) / "System32/cmd.exe"),
                    "start=",
                    "disabled",
                    "obj=",
                    "NT SERVICE\\" + name,
                ]
            )
            names.append(name)
            assert windows.service_state(name) == 1
            windows.native(["sc.exe", "sidtype", name, "unrestricted"])
        prepare_acl(root)
        credentials.initialize(root, "synthetic-identity-for-acl-test")
        for role in credentials.ROLES:
            path = credentials.path_for(root, role)
            ciphertext = path.read_bytes()
            value = credentials.read(root, role)
            assert value["password"].encode() not in ciphertext
            assert value["django_key"].encode() not in ciphertext
        credentials.write(root, "bootstrap", "synthetic-bootstrap-fixture")
        bootstrap = credentials.path_for(root, "bootstrap")
        assert credentials.read(root, "bootstrap") == "synthetic-bootstrap-fixture"
        assert b"synthetic-bootstrap-fixture" not in bootstrap.read_bytes()
        from native_windows.package import UnsafeOperation

        for kind in ("tamper", "unexpected-reader"):
            path = credentials.path_for(root, "owner")
            if kind == "tamper":
                path.write_bytes(path.read_bytes()[:-4] + b"fake")
            else:
                credentials.write(root, "owner", credentials.new_roles()["owner"])
                windows.native(["icacls.exe", path, "/grant:r", "*S-1-5-32-545:R"])
            try:
                credentials.read(root, "owner")
            except UnsafeOperation:
                pass
            else:
                raise AssertionError("Invalid secret was accepted: " + kind)
        original = credentials.path_for(root, "app")
        alias = original.with_name("probe-hardlink")
        os.link(original, alias)
        try:
            credentials.read(root, "app")
        except UnsafeOperation:
            pass
        else:
            raise AssertionError("Hardlinked credential was accepted")
        finally:
            alias.unlink()
        secret_parent = original.parent
        windows.native(["icacls.exe", secret_parent, "/grant:r", "*S-1-5-32-545:W"])
        try:
            credentials.read(root, "app")
        except UnsafeOperation:
            pass
        else:
            raise AssertionError("Writable credential parent was accepted")
        finally:
            windows.native(["icacls.exe", secret_parent, "/remove:g", "*S-1-5-32-545"])
        assert credentials.read(root, "app")["django_key"] == "synthetic-identity-for-acl-test"
        for service in ("receiver", "wifi"):
            windows.native([
                "icacls.exe", secret_parent, "/grant:r",
                f"NT SERVICE\\{windows.SERVICES[service]}:RX",
            ])
        assert credentials.read(root, "owner")["django_key"] == "synthetic-identity-for-acl-test"
        from native_windows.quarantine import (
            _effective_descriptor,
            durable_move,
            inventory,
            restore_archived_tree,
        )
        from native_windows.recovery_wizard import archive_installation

        sample = root / "rollback-source"
        sample.mkdir()
        windows.protect(sample, [("web", "RX")])
        (sample / "fixture.bin").write_bytes(b"synthetic rollback fixture")
        archived = root / "rollback-archived"
        expected = inventory(sample)
        assert archive_installation(sample, archived, root, token, "preserved") == expected
        durable_move(archived, sample)
        try:
            restore_archived_tree(sample, expected)
        except UnsafeOperation:
            received = inventory(sample)
            for name in sorted(expected.keys() & received.keys()):
                # Fixed names and synthetic ACLs only, never inspect file contents here.
                if received[name]["acl"] != expected[name]["acl"]:
                    print("Restored synthetic descriptor:", name, expected[name]["acl"], received[name]["acl"], flush=True)
            raise
        restored = inventory(sample)
        assert restored.keys() == expected.keys()
        for name, row in restored.items():
            assert _effective_descriptor(row["acl"]) == _effective_descriptor(expected[name]["acl"])
            assert row.get("sha256") == expected[name].get("sha256")
        assert not any((root / "cluster").iterdir())
        print(
            "::notice::PASS: native NTFS service accounts, administrator credential access and private bootstrap directory",
            flush=True,
        )
    except Exception as error:
        label = (
            Path(error.filename).name if isinstance(error, OSError) and error.filename else "none"
        )
        print("::error::NTFS probe: " + type(error).__name__ + "; file=" + label, flush=True)
        # ACL metadata only, never credential contents.
        for path in (
            root,
            root / "secrets",
            root / "secrets/owner.dpapi",
            root / "cluster",
            root / "runtime/postgres",
        ):
            report = subprocess.run(["icacls.exe", str(path)], capture_output=True, text=True)
            print(
                "::notice::ACL " + path.name + ": " + report.stdout.replace("\n", " "), flush=True
            )
        raise
    finally:
        for name in names:
            windows.native(["sc.exe", "delete", name])


if __name__ == "__main__":
    main()
