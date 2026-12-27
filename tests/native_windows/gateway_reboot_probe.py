"""Two-phase synthetic gateway test for an explicitly disposable Windows VM."""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

from native_windows.gateway_lifecycle import (
    CONFIG,
    approved,
    assert_reconciled,
    config_for,
    listeners,
)
from native_windows.install import health_http
from native_windows.package import refuse_reparse
from native_windows.quarantine import operator_sid, system_tool
from native_windows.runtime import read_state
from native_windows.state import write_json
from native_windows.windows import SERVICES, administrator, protect, service_state
from tests.native_windows.gateway_job_probe import _await, _processes, _scm_pid, _token, _token_file


def windows_state():
    command = r"""
$ErrorActionPreference='Stop'
$system=Get-CimInstance Win32_ComputerSystem
@{
    machine=(Get-CimInstance Win32_ComputerSystemProduct).UUID
    boot=(Get-CimInstance Win32_OperatingSystem).LastBootUpTime.ToUniversalTime().ToString('o')
    model=$system.Model
    signedIn=[bool]$system.UserName -or [bool](Get-Process explorer -ErrorAction SilentlyContinue)
} | ConvertTo-Json -Compress
"""
    return json.loads(subprocess.check_output(
        [system_tool(r"WindowsPowerShell\v1.0\powershell.exe"), "-NoProfile", "-NonInteractive",
         "-Command", command], text=True, timeout=30,
    ))


def main(root, evidence, phase):
    administrator()
    refuse_reparse(root)
    refuse_reparse(evidence)
    installed = read_state(root)
    host = windows_state()
    if (
        os.getenv("GVA_DISPOSABLE_REBOOT_VM") != "1" or installed["channel"] != "synthetic"
        or installed["database"] != "gva_native_synthetic"
        or not any(name in host["model"].lower() for name in ("virtual machine", "vmware", "virtualbox", "kvm"))
        or phase not in {"before", "after"}
    ):
        raise RuntimeError("Explicitly disposable Windows VM with synthetic fixture required")
    if phase == "before":
        evidence.mkdir()
        protect(evidence)
    else:
        assert operator_sid() == "S-1-5-18" and not host["signedIn"]
        before = json.loads((evidence / "before.json").read_text())
        assert before["boot"] != host["boot"] and before["machine"] == host["machine"]
        assert before["instance"] == installed["instance"]
    result = {"boot": host["boot"], "machine": host["machine"], "instance": installed["instance"], "gateways": {}}
    _await("postgres", 4)
    pg = _scm_pid("postgres")
    import winreg

    for role in CONFIG:
        active = approved(root, role)
        if phase == "after":
            assert before["gateways"][role]["approved"] == active
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, rf"SYSTEM\CurrentControlSet\Services\{SERVICES[role]}",
        ) as service_key:
            mode = winreg.QueryValueEx(service_key, "Start")[0]
        if not active:
            assert mode == 4 and service_state(SERVICES[role]) == 1
            assert_reconciled(root, (role,))
            runtime = root / "runtime" / role
            assert not any(runtime.glob("gva-nginx-*.conf"))
            assert not any(runtime.glob("nginx-*.conf"))
            assert not (runtime / "nginx.conf").exists()
            result["gateways"][role] = {"approved": False, "mode": mode}
            continue
        assert mode == 2  # SCM delayed-auto services also report Start=2.
        _await(role, 4)
        pids = _processes(role)
        assert _scm_pid(role) in pids and pg not in pids
        config = config_for(root, role)
        expected = [config.get("port", 8444)]
        if "backend_port" in config:
            expected.append(config["backend_port"])
        current = listeners() | listeners(23)
        for port in expected:
            owners = {pid for bound, pid in current if bound == port}
            assert owners and owners <= pids
        material = _token_file(root, role)
        proof = {
            "approved": True, "mode": mode, "pids": sorted(pids), "ports": expected,
            "config": material.name, "config_sha256": hashlib.sha256(material.read_bytes()).hexdigest(),
        }
        if role != "publisher":
            proof["token_sha256"] = hashlib.sha256(_token(root, role).encode()).hexdigest()
        if phase == "after":
            previous = before["gateways"][role]
            assert not material.with_name(previous["config"]).exists()
            if role != "publisher":
                assert previous["token_sha256"] != proof["token_sha256"]
        result["gateways"][role] = proof
    # Exercise both enabled and explicitly disabled gateways in two runs.
    assert any(gateway["approved"] for gateway in result["gateways"].values())
    for role in ("web", "backup"):
        _await(role, 4)
    health_http(root)
    write_json(evidence / f"{phase}.json", result, durable=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])
