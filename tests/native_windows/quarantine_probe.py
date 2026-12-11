"""Disposable Windows integration: real NTFS, SCM, and four independent listeners."""

import json
import os
import shutil
import socket
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from native_windows import quarantine as q
from native_windows.install import health_http, initial, run_provision
from native_windows.package import UnsafeOperation, digest, verify
from native_windows.runtime import read_state
from native_windows.windows import SERVICES, exists, native, protect
from tests.native_windows.windows_smoke import run


def probe(root, program, directory):
    import winreg

    if (
        sys.platform != "win32"
        or os.environ.get("GITHUB_ACTIONS") != "true"
        or root.name != "GestaoVertenteAveludada-Teste"
    ):
        raise RuntimeError("Disposable Windows CI only")
    registry_path = r"Software\GestaoVertenteAveludada\Program-synthetic"
    if root.exists() or program.exists() or q.control_path(root).exists():
        raise RuntimeError("The quarantine CI probe requires clean fixture paths")
    with winreg.CreateKeyEx(
        winreg.HKEY_LOCAL_MACHINE, registry_path, access=winreg.KEY_WRITE | winreg.KEY_WOW64_64KEY
    ) as key:
        winreg.SetValueEx(key, "Path", 0, winreg.REG_SZ, str(program))
    package = program / "releases/1.0.0"
    package.parent.mkdir(parents=True)
    for folder in (program, package.parent):
        protect(folder)
        native(["icacls.exe", folder, "/setowner", "*S-1-5-32-544"])
        native(["icacls.exe", folder, "/grant:r", "*S-1-5-32-545:(OI)(CI)RX"])
    shutil.copytree(directory / "package-1.0.0", package)
    trust = directory / "policy.json"
    request = {
        "username": "synthetic-ci-admin",
        "password": "Synthetic-only-validation-390127!",
        "synthetic": True,
        "recovery_key": str(directory / "quarantine-old.pem"),
        "recovery_password": "fictional-old-recovery-phrase",
    }

    def fail_provision(release, request, *, root=None):
        if root is not None:
            request = {**request, "password": "12345678901234567890"}
        return run_provision(release, request, root=root)

    with patch("native_windows.install.run_provision", side_effect=fail_provision):
        try:
            initial(root, package / "payload", verify(package, trust), request, trust)
        except UnsafeOperation as error:
            if "account-provisioning" not in str(error):
                raise
        else:
            raise AssertionError("Expected the fixture installation to fail")
    original = read_state(root)
    key = Path(request["recovery_key"])
    key_hash = digest(key)
    ddn_root = directory / "unrelated-DDN-fixture"
    ddn_root.mkdir()
    service = "DDNQuarantineProbeCI"
    paths = {"runtime": str(Path(sys._base_executable).resolve().parent)}
    protected = {}
    for folder in ("program", "data", "certificates", "backups"):
        target = ddn_root / folder
        target.mkdir()
        sentinel = target / "sentinel.txt"
        sentinel.write_text(folder)
        paths[folder] = str(target.resolve())
        protected[sentinel] = digest(sentinel)
    native(
        ["sc.exe", "create", service, "binPath=", str(sys._base_executable), "start=", "disabled"]
    )
    spec = {"ddn": {"paths": paths, "services": [service]}}
    try:
        with ExitStack() as stack:
            for port in q.DDN_PORTS:
                listener = stack.enter_context(socket.socket())
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                listener.bind(("127.0.0.1", port))
                listener.listen()
            summary = q.preview(root, spec, trust)
            assert not q.control_path(root).exists()
            assert all(exists(name) for name in SERVICES.values())
            with patch(
                "native_windows.backup_vault.load",
                side_effect=AssertionError("DPAPI must stay sealed"),
            ):
                result = q.execute(
                    root,
                    {**spec, "token": summary["token"], "confirmed_instance": summary["instance"]},
                    trust,
                )
            control = Path(result["quarantine"])
            assert json.loads((control / "completed.json").read_text())["phase"] == "complete"
            assert read_state(control / "data-original") == original
            assert digest(control / "data-original/secrets/backup-vault.dpapi") == digest(
                control / "data-copy/secrets/backup-vault.dpapi"
            )
            assert digest(key) == key_hash
            descriptors = json.loads((control / "inventory.json").read_text())
            role_file = "secrets/owner.json"
            original_acl = descriptors["data"][role_file]["acl"]
            for tree in ("data-copy", "data-original"):
                sealed_acl = q.security(control / tree / role_file)
                q.admit_acl(sealed_acl, "BA", private=True)
                assert sealed_acl != original_acl
            assert (
                not root.exists()
                and not program.exists()
                and not any(exists(name) for name in SERVICES.values())
            )
            assert q.ddn_observation(spec["ddn"], (root, program, control)) == summary["ddn"]
            assert all(digest(file) == expected for file, expected in protected.items())
            fresh = directory / "quarantine-new-request.json"
            fresh.write_text(
                json.dumps(
                    {
                        **request,
                        "recovery_key": str(directory / "quarantine-new.pem"),
                        "recovery_password": "different-fictional-recovery-phrase",
                    }
                )
            )
            run(
                [
                    directory / "artifacts/GVA-synthetic-1.0.0-win-x64.exe",
                    "/S",
                    "/CITestRequest=" + str(fresh),
                ],
                error_log=directory / "host-error.txt",
                env={**os.environ, "GVA_CI_REQUEST": str(fresh), "GVA_CI_PROGRAM": str(program)},
            )
            health_http(root)
            assert read_state(root)["instance"] != original["instance"]
            assert all(digest(file) == expected for file, expected in protected.items())
            assert q.ddn_observation(spec["ddn"], (control,)) == summary["ddn"]
    finally:
        native(["sc.exe", "delete", service])
    # Release the CI fixture for the existing, uninterrupted regression suite
    # via the actual uninstaller. Keep the fixture trees for diagnostics.
    uninstaller = program / "Uninstall.exe"
    subprocess.run(
        f'"{uninstaller}" /S _?={program}',
        executable=uninstaller,
        cwd=directory,
        timeout=480,
        check=True,
    )
    root.rename(root.with_name(root.name + "-QuarantineSmokeComplete"))
    if program.exists():
        program.rename(program.with_name(program.name + " - Quarantine Smoke Complete"))
    winreg.DeleteKeyEx(winreg.HKEY_LOCAL_MACHINE, registry_path, access=winreg.KEY_WOW64_64KEY)


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    probe(
        Path(os.environ["ProgramData"]) / "GestaoVertenteAveludada-Teste",
        Path(os.environ["ProgramFiles"]) / "GVA Homologacao CI",
        Path(sys.argv[1]),
    )
    print("Verified synthetic quarantine and independent DDN fixture: PASS", flush=True)
