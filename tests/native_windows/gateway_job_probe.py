"""Destructive process tests for the disposable, synthetic Windows CI fixture only."""

import ctypes
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes as w
from pathlib import Path

from native_windows.gateway_lifecycle import assert_reconciled, config_for, listeners
from native_windows.package import UnsafeOperation
from native_windows.quarantine import system_tool
from native_windows.runtime import read_state
from native_windows.windows import SERVICES, service_state


def _processes(role):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenJobObjectW.argtypes = [w.DWORD, w.BOOL, w.LPCWSTR]
    kernel.OpenJobObjectW.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.QueryInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD, ctypes.c_void_p]

    class ProcessList(ctypes.Structure):
        _fields_ = [("total", w.DWORD), ("count", w.DWORD), ("pids", ctypes.c_size_t * 64)]

    job = kernel.OpenJobObjectW(4, False, r"Global\GVA.Gateway." + SERVICES[role])
    assert job
    try:
        data = ProcessList()
        assert kernel.QueryInformationJobObject(job, 3, ctypes.byref(data), ctypes.sizeof(data), None)
        assert 1 <= data.count == data.total <= 64
        return set(data.pids[:data.count])
    finally:
        kernel.CloseHandle(job)


def _scm_pid(role):
    output = subprocess.check_output(
        [system_tool(r"WindowsPowerShell\v1.0\powershell.exe"), "-NoProfile", "-NonInteractive", "-Command",
         f"(Get-CimInstance Win32_Service -Filter \"Name='{SERVICES[role]}'\").ProcessId"],
        text=True,
    )
    return int(output.strip())


def _await(role, status):
    for _ in range(120):
        if service_state(SERVICES[role]) == status:
            return
        time.sleep(0.5)
    raise AssertionError("Unexpected gateway SCM status")


def _sc_start(role):
    return subprocess.run(
        [system_tool("sc.exe"), "start", SERVICES[role]],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90,
    ).returncode


def _live_pids():
    output = subprocess.check_output(
        [system_tool(r"WindowsPowerShell\v1.0\powershell.exe"), "-NoProfile", "-NonInteractive",
         "-Command", "(Get-Process).Id"], text=True,
    )
    return {int(pid) for pid in output.split()}


def _token_file(root, role):
    files = list((root / "runtime" / role).glob("gva-nginx-*.conf"))
    assert len(files) == 1
    return files[0]


def _token(root, role):
    line = re.search(rb"proxy_set_header X-GVA-Proxy ([a-f0-9]{64});", _token_file(root, role).read_bytes())
    assert line is not None
    return line.group(1).decode("ascii")


def _readiness(role, config, token):
    endpoint = "/_native_wifi_ready" if role == "wifi" else "/_sheet_receiver_ready"
    request = urllib.request.Request(
        f"http://127.0.0.1:{config['backend_port']}" + endpoint,
        headers={
            "X-GVA-Proxy": token, "X-Forwarded-Proto": "https",
            "Host": f"{config['hostname']}:{config['port']}",
        },
    )
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=5) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


def exercise(root, role):
    from native_windows.gateway_secrets import _check_acl, _sid
    from native_windows.quarantine import security

    root = Path(root)
    if os.name != "nt" or os.getenv("GITHUB_ACTIONS") != "true" or read_state(root)["channel"] != "synthetic":
        raise RuntimeError("Disposable synthetic Windows CI only")
    config = config_for(root, role)
    pg = _scm_pid("postgres")
    assert pg > 0
    runtime = root / "runtime" / role
    killed = []
    targets = ("host", "nginx") if role == "publisher" else ("host", "backend", "nginx")
    for target in targets:
        _await(role, 4)
        _check_acl(security(_token_file(root, role)), _sid(role))
        retired = _token(root, role) if role != "publisher" else None
        if retired:
            assert _readiness(role, config, retired) == 200
        before = _processes(role)
        assert pg not in before
        if target == "host":
            victim = _scm_pid(role)
        elif target == "nginx":
            victim = int((runtime / "nginx.pid").read_text().strip())
        else:
            (victim,) = {pid for port, pid in listeners() if port == config["backend_port"]}
        assert victim in before
        subprocess.run(
            [system_tool("taskkill.exe"), "/F", "/PID", str(victim)],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
        )
        _await(role, 1)
        assert_reconciled(root, (role,))
        assert not before & _live_pids()
        assert _scm_pid("postgres") == pg and service_state(SERVICES["postgres"]) == 4
        if target == "host":
            # The restart must clean the intact, abandoned configuration left by
            # TerminateProcess. A replacement with a hardlink must block it.
            abandoned = _token_file(root, role)
            alias = runtime / "fixture-link"
            os.link(abandoned, alias)
            _sc_start(role)
            _await(role, 1)
            assert abandoned.exists() and alias.exists()
            assert_reconciled(root, (role,))
            alias.unlink()
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(_sc_start, (role, role)))
            assert results.count(0) == 1
            _await(role, 4)
            assert not abandoned.exists()
        else:
            assert _sc_start(role) == 0
            _await(role, 4)
        if retired:
            assert _token(root, role) != retired
            assert _readiness(role, config, retired) in (400, 403)
            assert _readiness(role, config, _token(root, role)) == 200
            for log in runtime.glob("*.log"):
                assert retired.encode() not in log.read_bytes()
        killed.append(target)
    assert not set(killed).difference(targets)
    print(f"PASS: {role} abrupt {', '.join(killed)}, reconciled tree/listeners, PostgreSQL unchanged", flush=True)


def refuse_stale_port(root, role, address, port):
    import socket

    with socket.socket() as stale:
        stale.bind((address, port))
        stale.listen()
        try:
            assert_reconciled(root, (role,))
        except UnsafeOperation:
            return
        raise AssertionError("An unrelated listener was accepted as a stopped gateway")
