"""Native adaptation of the reviewed static HTTPS/mTLS publisher, disabled by default."""

import ipaddress
import json
import re
import shutil
import subprocess
import time
from pathlib import Path

from .package import UnsafeOperation
from .runtime import read_state
from .state import write_json
from .windows import SERVICES, configure

TLS_FILES = ("server-chain.crt", "server.key", "device-ca.crt", "device-ca.crl")


def validate_network(release, root, config):
    """Shared validation only: no publisher files, policies or private TLS reads."""
    address = ipaddress.IPv4Address(config["address"])
    allowed_private = any(
        address in ipaddress.ip_network(net)
        for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    )
    if (
        not allowed_private
        or not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?", config["hostname"])
        or "." not in config["hostname"]
    ):
        raise UnsafeOperation("Use um endereço RFC1918 e DNS interno aprovados pela informática.")
    clients = [ipaddress.ip_network(item, strict=True) for item in config["clients"]]
    if not clients or any(
        net.version != 4
        or not any(
            net.subnet_of(ipaddress.ip_network(base))
            for base in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
        )
        for net in clients
    ):
        raise UnsafeOperation(
            "A lista autorizada deve conter apenas redes/dispositivos RFC1918 explícitos."
        )
    from .windows import DDN_PORTS

    port = config.get("port", 8444)
    if type(port) is not int or not 1024 <= port <= 65535 or port in DDN_PORTS:
        raise UnsafeOperation("Porta HTTPS inválida.")
    paths = [Path(root), Path(release)]
    if any(any(char in str(path) for char in ('"', "$", "\n", "\r", ";")) for path in paths):
        raise UnsafeOperation("Caminho do publicador contém caracteres não suportados.")
    return clients


def render(release, root, config):
    clients = validate_network(release, root, config)
    address, port = config["address"], config.get("port", 8444)

    def quote(path):
        return '"' + Path(path).as_posix() + '"'

    runtime = Path(root) / "runtime/publisher"
    template = (Path(release) / "app/deploy/vertente/nginx.conf.template").read_text()
    template = template.replace("__HOST__", config["hostname"])
    public_policy = Path(root) / "tls/sheet-transport.public.json"
    if public_policy.is_file():
        import base64

        from .receiver_policy import origin

        policy = json.loads(public_policy.read_text())
        data = json.loads(base64.urlsafe_b64decode(policy["payload"] + "=="))
        if data["stock_origin"] == f"https://{config['hostname']}:{config.get('port', 8444)}":
            target = origin(data["receiver_origin"])
            template = template.replace("connect-src 'self';", f"connect-src 'self' {target};")
    template = template.replace("/dev/stderr", quote(runtime / "error.log"))
    template = template.replace("/tmp/nginx.pid", quote(runtime / "nginx.pid"))
    template = template.replace(
        "include /etc/nginx/mime.types", "include " + quote(Path(release) / "nginx/conf/mime.types")
    )
    template = template.replace(
        "include /etc/nginx/clients.conf;", "\n".join(f"allow {net};" for net in clients)
    )
    template = template.replace("/srv/vertente", quote(Path(release) / "app/vertente"))
    for name in TLS_FILES:
        template = template.replace("/run/tls/" + name, quote(Path(root) / "tls" / name))
    for name in ("client", "proxy", "fastcgi", "scgi", "uwsgi"):
        template = template.replace("/tmp/" + name, quote(runtime / name))
    template = template.replace("listen 8444 ssl", f"listen {address}:{port} ssl")
    return template


def configure_publisher(root, config_file):
    config_file = Path(config_file)
    config = json.loads(config_file.read_text())
    if config.get("it_approved") is not True:
        raise UnsafeOperation(
            "A configuração de rede/certificados exige aprovação explícita da informática."
        )
    root = Path(root)
    release = Path(read_state(root)["release"])
    text = render(release, root, config)
    from .gateway_lifecycle import assert_reconciled

    assert_reconciled(root, ("publisher",))
    if (root / "publisher.json").exists():
        raise UnsafeOperation(
            "O publicador já existe; pare-o e reveja a rotação com a informática."
        )
    for name in TLS_FILES:
        source = config_file.parent / name
        if not source.is_file() or source.is_symlink() or (root / "tls" / name).exists():
            raise UnsafeOperation("Certificados/CRL em falta ou destino existente.")
    for name in TLS_FILES:
        shutil.copyfile(config_file.parent / name, root / "tls" / name)
    for name in ("client", "proxy", "fastcgi", "scgi", "uwsgi"):
        (root / "runtime/publisher" / name).mkdir(exist_ok=True)
    from .gateway_secrets import runtime_config

    runtime = root / "runtime/publisher"
    with runtime_config(runtime, "publisher", config, lambda _: text, token=False, administrative=True) as (_, path):
        subprocess.run(
            [str(release / "nginx/nginx.exe"), "-t", "-p", str(runtime) + "/", "-c", str(path)],
            check=True, timeout=20, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    config["enabled"] = False
    write_json(root / "publisher.json", config)
    from .windows import exists

    configure(root, release, create=not exists(SERVICES["publisher"]), only="publisher")
    # Never creates a firewall exception or activates network access automatically.


def start(root, stop_file):
    from .gateway_lifecycle import admit_start, backend_authorized, wait_frontend
    from .gateway_secrets import runtime_config

    root = Path(root)
    release = Path(read_state(root)["release"])
    config = json.loads((root / "publisher.json").read_text())
    consent = admit_start(root, "publisher", config)
    runtime = root / "runtime/publisher"
    with runtime_config(runtime, "publisher", config, lambda value: render(release, root, value), token=False) as (_, path):
        args = [str(release / "nginx/nginx.exe"), "-p", str(runtime) + "/", "-c", str(path)]
        output = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        subprocess.run([*args, "-t"], check=True, timeout=20, **output)
        process = subprocess.Popen([*args, "-g", "daemon off;"], **output)
        try:
            wait_frontend("publisher", config.get("port", 8444), process)
            Path(str(stop_file) + ".ready").write_text("ready")
            while not Path(stop_file).exists():
                if process.poll() is not None or not backend_authorized("publisher", consent):
                    raise UnsafeOperation("O publicador HTTPS parou ou a aprovação foi revogada.")
                time.sleep(0.5)
        finally:
            if process.poll() is None:
                subprocess.run([*args, "-s", "quit"], check=True, timeout=15, **output)
                process.wait(timeout=45)


def enable(root, request):
    from .gateway_lifecycle import control

    root = Path(root)
    control(
        root, "publisher", {"enable": True, **request},
        lambda config: render(Path(read_state(root)["release"]), root, config),
    )
