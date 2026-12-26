"""Opt-in management gateway, separate from the offline Stock publisher."""

import json
import shutil
import subprocess
import time
from pathlib import Path

from .package import UnsafeOperation, refuse_reparse
from .runtime import environment, read_state
from .state import exclusive, write_json
from .windows import SERVICES, administrator, configure, native, protect


def owns_listener(port, pid):
    from .gateway_lifecycle import listeners

    return (port, pid) in listeners()


def approved(root):
    from .gateway_lifecycle import approved as scm_approved

    return scm_approved(root, "wifi")


def validate_config(root, release, config):
    # Reuse the reviewed RFC1918/client allowlist checks, without changing Stock.
    from .publisher import validate_network

    validate_network(release, root, config)
    import re

    if not re.fullmatch(
        r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}", config["hostname"]
    ):
        raise UnsafeOperation("Nome DNS inválido.")
    port = config["backend_port"]
    state = read_state(root)
    if (
        type(port) is not int
        or not 1024 <= port <= 65535
        or port in (state["db_port"], state["http_port"], config["port"])
    ):
        raise UnsafeOperation("Portas de gestão inválidas ou sobrepostas.")


def render(root, release, config):
    import re

    validate_config(root, release, config)
    if not re.fullmatch(r"[a-f0-9]{64}", config.get("proxy_token", "")):
        raise UnsafeOperation("Segredo do proxy inválido.")
    runtime = Path(root) / "runtime/wifi"
    tls = Path(root) / "secrets/management-wifi"

    def q(path):
        return '"' + Path(path).as_posix() + '"'

    lines = [
        f"pid {q(runtime / 'nginx.pid')};",
        f"error_log {q(runtime / 'error.log')} warn;",
        "events { worker_connections 128; }",
        "http {",
        "access_log off; server_tokens off;",
        "ssl_protocols TLSv1.2 TLSv1.3; ssl_verify_client on; ssl_verify_depth 2;",
        "ssl_session_tickets off; ssl_session_cache off;",
        f"ssl_certificate {q(tls / 'server-chain.crt')};",
        f"ssl_certificate_key {q(tls / 'server.key')};",
        f"ssl_client_certificate {q(tls / 'device-ca.crt')};",
        f"ssl_crl {q(tls / 'device-ca.crl')};",
    ]
    for kind in ("client_body", "proxy", "fastcgi", "scgi", "uwsgi"):
        lines.append(f"{kind}_temp_path {q(runtime / kind)};")
    listen = f"{config['address']}:{config['port']}"
    lines += [
        f"server {{ listen {listen} ssl default_server; server_name _; return 421; }}",
        f"server {{ listen {listen} ssl; server_name {config['hostname']};",
    ]
    lines += [f"allow {net};" for net in config["clients"]]
    lines += [
        "deny all;",
        "client_max_body_size 12m;",
        'add_header Strict-Transport-Security "max-age=3600" always;',
        "location = /_native_wifi_ready { return 404; }",
        "location / {",
        f"proxy_pass http://127.0.0.1:{config['backend_port']};",
        "proxy_next_upstream off; proxy_cache off;",
        "proxy_connect_timeout 5s; proxy_read_timeout 60s;",
        f'proxy_set_header Host "{config["hostname"]}:{config["port"]}";',
        "proxy_set_header X-Forwarded-Proto https;",
        'proxy_set_header X-Forwarded-For "";',
        'proxy_set_header X-Forwarded-Host "";',
        'proxy_set_header Forwarded "";',
        f"proxy_set_header X-GVA-Proxy {config['proxy_token']};",
        'proxy_set_header Connection "";',
        "}",
        "}",
        "}",
    ]
    return "\n".join(lines)


def setup(root, request):
    administrator()
    root = Path(root)
    with exclusive(root):
        if (root / "maintenance.json").exists():
            raise UnsafeOperation("Há manutenção por concluir.")
        target = root / "secrets/management-wifi"
        if target.exists():
            raise UnsafeOperation(
                "Configuração existente: desative e reveja a rotação com a informática."
            )
        source = Path(request["configuration"])
        refuse_reparse(source)
        config = json.loads(source.read_text())
        if config.get("it_approved") is not True:
            raise UnsafeOperation("Configuração exige aprovação da informática.")
        config["enabled"] = False
        release = Path(read_state(root)["release"])
        validate_config(root, release, config)
        from .gateway_network import validate_gateway_ports

        validate_gateway_ports(root, config, sibling="sheet-receiver")
        for name in ("server-chain.crt", "server.key", "device-ca.crt", "device-ca.crl"):
            refuse_reparse(source.parent / name)
            if not (source.parent / name).is_file():
                raise UnsafeOperation("Certificado/chave/CRL em falta.")
        from .gateway_lifecycle import assert_reconciled

        assert_reconciled(root, ("wifi",))
        configure(
            root,
            release,
            create=not __import__("native_windows.windows", fromlist=["exists"]).exists(
                SERVICES["wifi"]
            ),
            only="wifi",
        )
        target.mkdir()
        protect(target, [("wifi", "R"), ("backup", "R")])
        for name in ("server-chain.crt", "server.key", "device-ca.crt", "device-ca.crl"):
            shutil.copyfile(source.parent / name, target / name)
        config.pop("proxy_token", None)
        write_json(target / "config.json", config)
        runtime = root / "runtime/wifi"
        runtime.mkdir(exist_ok=True)
        protect(runtime, [("wifi", "M")])
        native(["icacls.exe", runtime, "/setowner", "*S-1-5-32-544"])
        for kind in ("client_body", "proxy", "fastcgi", "scgi", "uwsgi"):
            (runtime / kind).mkdir(exist_ok=True)
        # Add only this account's exact grants; preserve sibling receiver ACLs.
        for path, access in [
            (root, "RX"),
            (root / "runtime", "RX"),
            (root / "secrets", "RX"),
            (root / "installation.json", "R"),
            (root / "signing", "RX"),
            (root / "signing/signing.pem", "R"),
            (root / "signing/pending-reception.pem", "R"),
            (root / "runtime/web", "(OI)(CI)M"),
        ]:
            if path.exists():
                native(
                    [
                        "icacls.exe",
                        str(path),
                        "/grant:r",
                        f"NT SERVICE\\{SERVICES['wifi']}:{access}",
                    ]
                )


def control(root, request):
    from .gateway_lifecycle import control as scm_control

    root = Path(root)
    scm_control(root, "wifi", request, lambda config: validate_config(root, Path(read_state(root)["release"]), config))


def start(root, stop_file):
    from .gateway_lifecycle import admit_start, backend_authorized, wait_frontend
    from .gateway_secrets import runtime_config

    root = Path(root)
    if not approved(root):
        raise UnsafeOperation("Wi-Fi desativado; exige aprovação no destino.")
    state = read_state(root)
    release = Path(state["release"])
    config = json.loads((root / "secrets/management-wifi/config.json").read_text())
    consent = admit_start(root, "wifi", config)
    runtime = root / "runtime/wifi"
    with runtime_config(runtime, "wifi", config, lambda value: render(root, release, value)) as (config, path):
        args = [str(release / "nginx/nginx.exe"), "-p", str(runtime) + "/", "-c", str(path)]
        subprocess.run(
            [*args, "-t"], check=True, timeout=20, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        env = environment(root)
        env["DJANGO_SETTINGS_MODULE"] = "config.native_wifi"
        env["GVA_GATEWAY_TOKEN"] = config["proxy_token"]
        env["GVA_GATEWAY_CONSENT"] = consent
        processes = []
        try:
            backend = subprocess.Popen(
                [str(release / "python/python.exe"), "-B", "-m", "native_windows.wifi_backend"],
                env=env,
                cwd=release / "app",
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            processes.append(backend)
            import urllib.request

            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            for _ in range(60):
                if backend.poll() is not None:
                    raise UnsafeOperation("Backend HTTPS terminou durante o arranque.")
                if not owns_listener(config["backend_port"], backend.pid):
                    time.sleep(0.5)
                    continue
                try:
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{config['backend_port']}/_native_wifi_ready",
                        headers={
                            "Host": f"{config['hostname']}:{config['port']}",
                            "X-Forwarded-Proto": "https",
                            "X-GVA-Proxy": config["proxy_token"],
                        },
                    )
                    with opener.open(req, timeout=1) as response:
                        if response.status == 200:
                            break
                except OSError:
                    time.sleep(0.5)
            else:
                raise UnsafeOperation("Backend HTTPS indisponível.")
            if backend.poll() is not None or not owns_listener(config["backend_port"], backend.pid):
                raise UnsafeOperation("O listener não pertence ao backend autorizado.")
            proxy = subprocess.Popen(
                [*args, "-g", "daemon off;"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            processes.append(proxy)
            wait_frontend("wifi", config["port"], proxy)
            Path(str(stop_file) + ".ready").write_text("ready")
            while not Path(stop_file).exists():
                if not backend_authorized("wifi", consent) or any(p.poll() is not None for p in processes):
                    raise UnsafeOperation("O acesso Wi-Fi parou.")
                time.sleep(0.5)
        finally:
            try:
                if len(processes) == 2 and processes[1].poll() is None:
                    subprocess.run(
                        [*args, "-s", "quit"],
                        timeout=15,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    processes[1].wait(timeout=45)
            finally:
                # Only our HTTP/proxy children, never PostgreSQL. Roll back any
                # interrupted request instead of leaving an old backend orphaned.
                for process in processes:
                    if process.poll() is None:
                        process.terminate()
                        process.wait(timeout=10)
