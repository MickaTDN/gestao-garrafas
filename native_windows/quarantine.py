"""One-way, fail-closed quarantine of an authenticated synthetic first install."""

import csv
import ctypes
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import time
import uuid
from ctypes import wintypes
from pathlib import Path

from .initial_resume import authorize_previous, disabled_services
from .package import UnsafeOperation, digest, refuse_reparse
from .runtime import read_state
from .state import exclusive, write_json
from .windows import DDN_PORTS, SERVICES, assert_service_ownership, free_port, native, service_state

DDN_PATHS = {"program", "data", "certificates", "backups", "runtime"}
FAILED = {"phase": "account-provisioning", "failed": True, "version": "1.0.0"}


class _FindData(ctypes.Structure):
    """WIN32_FIND_DATAW."""

    _fields_ = [
        ("attributes", wintypes.DWORD),
        ("created", wintypes.FILETIME),
        ("accessed", wintypes.FILETIME),
        ("written", wintypes.FILETIME),
        ("size_high", wintypes.DWORD),
        ("size_low", wintypes.DWORD),
        ("reserved", wintypes.DWORD * 2),
        ("name", wintypes.WCHAR * 260),
        ("alternate_name", wintypes.WCHAR * 14),
    ]


def control_path(root):
    return root.with_name(root.name + "-QuarantineControl")


def quarantine_pending(root):
    control = control_path(root)
    refuse_reparse(control)
    return (control / "pending.json").exists() or (control / "pending.json.new").exists()


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def system_tool(name):
    return str(Path(os.environ["SystemRoot"]) / "System32" / name)


def overlap(left, right):
    return left.is_relative_to(right) or right.is_relative_to(left)


def fixed_ntfs_volume(path):
    if not re.fullmatch(r"[A-Za-z]:\\", path.anchor):
        raise UnsafeOperation("A quarentena exige caminhos locais numa unidade fixa NTFS.")
    kernel = ctypes.windll.kernel32
    filesystem = ctypes.create_unicode_buffer(32)
    device = ctypes.create_unicode_buffer(1024)
    if (
        kernel.GetDriveTypeW(path.anchor) != 3
        or not kernel.QueryDosDeviceW(path.drive, device, len(device))
        or not re.fullmatch(r"\\device\\harddiskvolume[0-9]+", device.value.casefold())
        or not kernel.GetVolumeInformationW(
            path.anchor, None, 0, None, None, None, filesystem, len(filesystem)
        )
        or filesystem.value != "NTFS"
    ):
        raise UnsafeOperation("A quarentena exige caminhos locais numa unidade fixa NTFS.")
    return device.value.casefold()


def local_directory(value):
    path = Path(value)
    refuse_reparse(path)
    if (
        not path.is_absolute()
        or path != path.resolve(strict=True)
        or not path.is_dir()
        or path == Path(path.anchor)
    ):
        raise UnsafeOperation(
            "Confirme caminhos absolutos e locais, sem aliases ou redirecionamentos."
        )
    fixed_ntfs_volume(path)
    return path


def ddn_directory(value):
    """Prove each long-name entry from its parent without opening the DDN directory."""
    if not isinstance(value, str):
        raise UnsafeOperation("Indique uma pasta local com caminho absoluto.")
    raw = value.replace("/", "\\").rstrip("\\")
    parts = raw.split("\\")[1:]
    if not parts or any(
        not part or part.endswith((".", " ")) or re.search(r'[<>:"|?*\x00-\x1f]', part)
        for part in parts
    ):
        raise UnsafeOperation("Indique uma pasta local sem componentes ambíguos.")
    path = Path(raw)
    volume = fixed_ntfs_volume(path)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    find = kernel.FindFirstFileW
    find.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(_FindData)]
    find.restype = wintypes.HANDLE
    kernel.FindClose.argtypes = [wintypes.HANDLE]
    current = Path(path.anchor)
    for part in parts:
        entry = _FindData()
        handle = find("\\\\?\\" + str(current / part), ctypes.byref(entry))
        if handle == ctypes.c_void_p(-1).value:
            code = ctypes.get_last_error()
            if code == 5:
                raise UnsafeOperation("Acesso negado à consulta da entrada na pasta superior.")
            if code in {2, 3}:
                raise UnsafeOperation("A entrada não existe na pasta superior.")
            raise UnsafeOperation(f"Falhou a consulta da entrada na pasta superior (Win32 {code}).")
        kernel.FindClose(handle)
        # The search can match an NTFS 8.3 alias. Compare against the long name
        # before using this component, and never descend through a reparse point.
        if kernel.CompareStringOrdinal(part, -1, entry.name, -1, True) != 2:
            raise UnsafeOperation("A entrada usa um alias em vez do nome longo NTFS.")
        # FILE_ATTRIBUTE_REPARSE_POINT, FILE_ATTRIBUTE_DIRECTORY
        if entry.attributes & 0x400 or not (entry.attributes & 0x10):
            raise UnsafeOperation("A entrada não é uma pasta direta ou usa um ponto de reanálise.")
        current /= entry.name
    return current, volume


def volume_overlap(left, right):
    path, volume = left
    target, target_volume = right
    if volume != target_volume:
        return False
    depth = min(len(path.parts), len(target.parts))
    # Compare without the drive letter, since two letters can name one volume.
    prefix = "\\".join(path.parts[1:depth])
    target_prefix = "\\".join(target.parts[1:depth])
    order = ctypes.windll.kernel32.CompareStringOrdinal(prefix, -1, target_prefix, -1, True)
    if not order:
        raise UnsafeOperation("Não foi possível comparar os caminhos DDN e GVA.")
    return order == 2  # CSTR_EQUAL


def security(path):
    """Owner, group and DACL in invariant SDDL, including protection and ACE flags."""
    api = ctypes.windll.advapi32
    size = ctypes.c_uint32()
    api.GetFileSecurityW(str(path), 7, None, 0, ctypes.byref(size))
    if not size.value:
        raise UnsafeOperation("Não foi possível ler a segurança NTFS.")
    descriptor = ctypes.create_string_buffer(size.value)
    sddl = ctypes.c_wchar_p()
    if not api.GetFileSecurityW(
        str(path), 7, descriptor, size, ctypes.byref(size)
    ) or not api.ConvertSecurityDescriptorToStringSecurityDescriptorW(
        descriptor, 1, 7, ctypes.byref(sddl), None
    ):
        raise UnsafeOperation("Não foi possível verificar a segurança NTFS.")
    try:
        value = sddl.value
        if not value or "D:" not in value or "NO_ACCESS_CONTROL" in value:
            raise UnsafeOperation("Foi encontrada uma DACL ausente ou não suportada.")
        return value
    finally:
        ctypes.windll.kernel32.LocalFree(sddl)


def operator_sid():
    who = native([system_tool("whoami.exe"), "/user", "/fo", "csv", "/nh"])
    return next(csv.reader(who.stdout.splitlines()))[1]


def admit_acl(descriptor, operator, *, private=False, service_writers=()):
    owner = descriptor.split("G:", 1)[0].split("D:", 1)[0].removeprefix("O:")
    if owner not in {"BA", "SY", "LA", operator, *service_writers}:
        raise UnsafeOperation("Proprietário NTFS não reconhecido na instalação GVA.")
    # Anchor names and authority must be controlled by administrators/SYSTEM.
    # Check every relevant directory before reading or moving its contents.
    dacl = descriptor.split("D:", 1)[1]
    for ace in re.findall(r"\(([^()]*)\)", dacl):
        kind, flags, rights, _, _, sid, *extra = ace.split(";")
        if kind == "D" or "IO" in flags or sid in {"BA", "SY"}:
            continue
        if kind != "A" or extra:
            raise UnsafeOperation("Foi encontrada uma regra ACL não reconhecida.")
        if rights.startswith("0x"):
            writes = bool(int(rights, 16) & 0xD00D0156)
        else:
            writes = any(
                rights[i : i + 2]
                not in {"FR", "FX", "GR", "GX", "RC", "LC", "LO", "RP", "CC", "SW"}
                for i in range(0, len(rights), 2)
            )
        if private or (writes and sid not in service_writers):
            raise UnsafeOperation(
                "A pasta ou marcador não está protegido contra alterações externas."
            )


def check_acl(path, *, private=False):
    admit_acl(security(path), operator_sid(), private=private)


def admit_trees(content):
    """Permit service writes only in the same subtrees used by prepare_acl."""
    operator = operator_sid()
    sids = {}
    for kind, name in SERVICES.items():
        lines = native([system_tool("sc.exe"), "showsid", name]).stdout
        matches = set(re.findall(r"S-1-5-80-(?:\d+-){4}\d+", lines))
        if len(matches) != 1:
            raise UnsafeOperation(
                "Não foi possível autenticar a identidade virtual de um serviço GVA."
            )
        sids[kind] = matches.pop()
    scopes = {"cluster": ("postgres",), "backups": ("backup",), "runtime/web": ("web", "wifi")}
    scopes.update({f"runtime/{role}": (role,) for role in SERVICES if role != "web"})
    for tree, entries in content.items():
        for path, row in entries.items():
            writers = set()
            if tree == "data":
                for prefix, roles in scopes.items():
                    if path == prefix or path.startswith(prefix + "/"):
                        writers.update(sids[role] for role in roles)
            admit_acl(row["acl"], operator, service_writers=writers)


class StreamData(ctypes.Structure):
    _fields_ = [("size", ctypes.c_longlong), ("name", ctypes.c_wchar * 296)]


def check_streams(path):
    # The verified copy protocol supports the unnamed stream. Refuse any ADS
    # rather than silently omitting content. Preserve the originals on refusal.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.FindFirstStreamW.restype = ctypes.c_void_p
    kernel.FindNextStreamW.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    kernel.FindClose.argtypes = [ctypes.c_void_p]
    data = StreamData()
    handle = kernel.FindFirstStreamW(str(path), 0, ctypes.byref(data), 0)
    if handle == ctypes.c_void_p(-1).value:
        if ctypes.get_last_error() == 38:  # no stream, e.g. a directory
            return
        raise UnsafeOperation("Não foi possível verificar os fluxos NTFS.")
    try:
        if data.name != "::$DATA" or kernel.FindNextStreamW(handle, ctypes.byref(data), None):
            raise UnsafeOperation(
                "Foi encontrado um fluxo NTFS adicional. Preserve a instalação e peça assistência."
            )
        if ctypes.get_last_error() != 38:
            raise UnsafeOperation("Não foi possível verificar os fluxos NTFS.")
    finally:
        kernel.FindClose(handle)


def inventory(root):
    entries = {}
    todo = [root]
    while todo:
        path = todo.pop()
        info = path.lstat()
        if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise UnsafeOperation("A quarentena recusa redirecionamentos NTFS.")
        check_streams(path)
        key = path.relative_to(root).as_posix()
        if stat.S_ISDIR(info.st_mode):
            entries[key] = {"acl": security(path)}
            todo.extend(path.iterdir())
        elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            entries[key] = {"size": info.st_size, "sha256": digest(path), "acl": security(path)}
        else:
            raise UnsafeOperation(
                "A quarentena recusa ligações físicas e tipos de ficheiro não suportados."
            )
    return entries


def ddn_observation(spec, targets):
    paths = spec.get("paths", {})
    services = spec.get("services")
    if set(paths) != DDN_PATHS or not isinstance(services, list) or not services:
        raise UnsafeOperation(
            "Identifique os caminhos e serviços do DDN no inventário de isolamento."
        )
    if any(
        not isinstance(s, str)
        or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", s)
        or s.casefold() in {n.casefold() for n in SERVICES.values()}
        for s in services
    ):
        raise UnsafeOperation("O inventário contém um nome de serviço inválido ou GVA.")
    protected = {}
    target_volumes = [(target, fixed_ntfs_volume(target)) for target in targets]
    for name in sorted(DDN_PATHS):
        value = paths[name]
        declared = value if isinstance(value, list) else [value]
        if not declared:
            raise UnsafeOperation(f"Indique pelo menos uma pasta DDN na categoria «{name}».")
        protected[name] = []
        for entry in declared:
            try:
                path, volume = ddn_directory(entry)
            except UnsafeOperation as error:
                raise UnsafeOperation(f"Caminho DDN «{name}» por comprovar. {error}") from None
            if any(volume_overlap((path, volume), target) for target in target_volumes):
                raise UnsafeOperation(f"Foi detetada sobreposição com um caminho DDN «{name}».")
            protected[name].append((path, volume))
    # Fixed local queries only. Do not query DDN databases, file contents or
    # command lines. Preserve both PID and creation time across the operation.
    script = r"""
$ErrorActionPreference='Stop'
[Console]::InputEncoding=[Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
$spec=ConvertFrom-Json ([Console]::In.ReadToEnd())
$names=$spec.services
$ports=55433,8100,8447,8480
$listeners=@(Get-NetTCPConnection -State Listen | Where-Object LocalPort -In $ports)
$procs=@($listeners.OwningProcess | Sort-Object -Unique | ForEach-Object {
  Get-Process -Id $_ | Select-Object Id,Path,@{n='Started';e={$_.StartTime.ToUniversalTime().Ticks}}
})
$services=@(Get-CimInstance Win32_Service | Where-Object Name -In $names | Select-Object Name,State,ProcessId,StartMode,PathName,StartName)
$activeUnderTarget=$false
foreach ($process in Get-CimInstance Win32_Process) {
  if (!$process.ExecutablePath) { continue }
  foreach ($target in $spec.targets) {
    if ($process.ExecutablePath.StartsWith($target + '\', [StringComparison]::OrdinalIgnoreCase)) { $activeUnderTarget=$true }
  }
}
@{listeners=@($listeners | Select-Object LocalAddress,LocalPort,OwningProcess | Sort-Object LocalPort,LocalAddress,OwningProcess); processes=$procs; services=@($services | Sort-Object Name); activeUnderTarget=$activeUnderTarget} | ConvertTo-Json -Depth 5 -Compress
"""
    result = subprocess.run(
        [
            system_tool(r"WindowsPowerShell\v1.0\powershell.exe"),
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            script,
        ],
        input=json.dumps({"services": services, "targets": [str(path) for path in targets]}),
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )
    if result.returncode:
        raise UnsafeOperation("Não foi possível observar os processos, serviços e portas do DDN.")
    snapshot = json.loads(result.stdout)
    if snapshot["activeUnderTarget"]:
        raise UnsafeOperation("Ainda existe um processo em execução a partir de uma pasta GVA a preservar.")
    if {row["LocalPort"] for row in snapshot["listeners"]} != set(DDN_PORTS) or {
        row["Name"].casefold() for row in snapshot["services"]
    } != {name.casefold() for name in services}:
        raise UnsafeOperation("O DDN não corresponde ao inventário ou às quatro portas esperadas.")
    for row in snapshot["processes"]:
        if (
            not row["Path"]
            or not row["Started"]
            or not any(
                Path(row["Path"]).is_relative_to(path)
                for name in ("runtime", "program")
                for path, _ in protected[name]
            )
        ):
            raise UnsafeOperation(
                "Um titular das portas DDN não pertence ao programa ou runtime declarado."
            )
    if any(
        str(target).casefold() in (row["PathName"] or "").casefold()
        for row in snapshot["services"]
        for target in targets
    ):
        raise UnsafeOperation("Um serviço declarado do DDN referencia o alvo GVA.")
    declared_paths = {
        name: [(str(path), volume) for path, volume in roots] for name, roots in protected.items()
    }
    return fingerprint([snapshot, declared_paths])


def inputs(root, request, trust):
    root = local_directory(root)
    for name in ("installation.json", "maintenance.json", "package-policy.json"):
        refuse_reparse(root / name)
        check_acl(root / name)
    state = read_state(root)
    program = local_directory(state.get("program_dir", ""))
    release = Path(state["release"])
    instance = state.get("instance", "")
    if (
        root.name != "GestaoVertenteAveludada-Teste"
        or state.get("channel") != "synthetic"
        or state.get("schema") != 1
        or state.get("database") != "gva_native_synthetic"
        or state.get("postgres_major") != 17
        or state.get("version") != "1.0.0"
        or str(uuid.UUID(instance)) != instance
        or state.get("uninstalled")
        or (state.get("db_port"), state.get("http_port")) != (55432, 8765)
        or root.drive != program.drive
        or overlap(root, program)
        or release.name != "payload"
        or release.parent.parent != program / "releases"
        or json.loads((root / "maintenance.json").read_text()) != FAILED
        or (root / "activation-permit").exists()
        or (root / "cluster/postmaster.pid").exists()
        or (root / "cluster/PG_VERSION").read_text().strip() != "17"
        or not all(
            (root / name).is_file()
            for name in (
                "secrets/backup-vault.dpapi",
                "recovery-public.pem",
                "secrets/recovery-envelope.json",
            )
        )
        or not any(
            all((root / "secrets" / (role + suffix)).is_file() for role in ("owner", "app"))
            for suffix in (".dpapi", ".json")
        )
        or {entry.name for entry in program.iterdir()} != {"releases"}
        or any(
            not re.fullmatch(r"1\.0\.0(?:-attempt-[0-9a-f]{32})?", entry.name)
            for entry in (program / "releases").iterdir()
        )
    ):
        raise UnsafeOperation(
            "O alvo não corresponde à instalação sintética interrompida autorizada."
        )
    if quarantine_pending(root):
        raise UnsafeOperation(
            "Quarentena incompleta. Preserve as duas cópias e contacte a informática."
        )
    for folder in (root, program, program / "releases", release.parent):
        refuse_reparse(folder)
        check_acl(folder)
    check_acl(root / "secrets/backup-vault.dpapi", private=True)
    authorize_previous(root, release.parent, state, trust)
    disabled_services(release)
    check_dependants()
    for port in (55432, 8765):
        free_port(port)
    control = control_path(root)
    refuse_reparse(control)
    # The entire quarantine is contained under a separate, fixed sibling root.
    if control.exists() and any(control.iterdir()):
        raise UnsafeOperation("Já existe uma operação de quarentena. Preserve o respetivo registo.")
    registered_program(program)
    ddn = ddn_observation(request["ddn"], (root, program, control))
    # The expired phrase and external PEM are intentionally never read.
    content = {"data": inventory(root), "program": inventory(program)}
    admit_trees(content)
    total = sum(row.get("size", 0) for tree in content.values() for row in tree.values())
    if shutil.disk_usage(root.parent).free < total + 256 * 1024**2:
        raise UnsafeOperation("Espaço insuficiente para concluir e verificar a cópia integral.")
    summary = {
        "instance": instance,
        "manifest": state["package_sha256"],
        "bytes": total,
        "ddn": ddn,
        "files_and_acls": fingerprint(content),
        "paths": [str(root), str(program)],
    }
    return summary, content, program, release


def registered_program(program):
    import winreg

    with winreg.OpenKey(
        winreg.HKEY_LOCAL_MACHINE,
        r"Software\GestaoVertenteAveludada\Program-synthetic",
        access=winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
    ) as key:
        if Path(winreg.QueryValueEx(key, "Path")[0]) != program:
            raise UnsafeOperation("O caminho do programa diverge do registo protegido.")
    for subkey in (
        r"Software\Microsoft\Windows\CurrentVersion\Uninstall\GVA-synthetic",
        r"Software\Classes\gva-backup-synthetic",
        r"Software\Classes\gva-recover-synthetic",
    ):
        try:
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE, subkey, access=winreg.KEY_READ | winreg.KEY_WOW64_64KEY
            ):
                raise UnsafeOperation(
                    "Existem registos de uma instalação já concluída. A quarentena foi bloqueada."
                )
        except FileNotFoundError:
            pass


def check_dependants():
    import winreg

    names = {name.casefold() for name in SERVICES.values()}
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Services") as catalog:
        for i in range(winreg.QueryInfoKey(catalog)[0]):
            name = winreg.EnumKey(catalog, i)
            if name.casefold() in names:
                continue
            with winreg.OpenKey(catalog, name) as key:
                try:
                    dependencies, _ = winreg.QueryValueEx(key, "DependOnService")
                except FileNotFoundError:
                    continue
                if isinstance(dependencies, str):
                    dependencies = [dependencies]
                if any(dep.casefold() in names for dep in dependencies):
                    raise UnsafeOperation(
                        "Outro serviço depende de uma matrícula GVA. Quarentena bloqueada."
                    )


def verified_copy(source, target, expected):
    if target.exists():
        raise UnsafeOperation("O destino de cópia já existe.")
    result = subprocess.run(
        [
            system_tool("robocopy.exe"),
            str(source),
            str(target),
            "/E",
            "/B",
            "/COPYALL",
            "/DCOPY:DAT",
            "/R:0",
            "/W:0",
            "/XJ",
            "/SL",
            "/NFL",
            "/NDL",
            "/NJH",
            "/NJS",
            "/NP",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=1800,
    )
    if result.returncode >= 8 or inventory(target) != expected or inventory(source) != expected:
        raise UnsafeOperation("A cópia difere da origem em conteúdo ou ACL. Quarentena bloqueada.")


def seal_archived_tree(tree, expected):
    # Windows reuses the virtual service SIDs when a service name is registered
    # again. A private parent alone does not stop traverse-bypass. Keep the
    # original security descriptors in inventory.json, and seal each archived
    # object against the new service identities before allowing a fresh install.
    if inventory(tree) != expected:
        raise UnsafeOperation("A árvore mudou antes de aplicar o isolamento da quarentena.")
    # Protect the root explicitly so even the original canonical data path can
    # be sealed before it is vacated. The old installers do not know our marker.
    descriptor = ctypes.c_void_p()
    api = ctypes.windll.advapi32
    if not api.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        "D:P(A;OICI;FA;;;BA)(A;OICI;FA;;;SY)", 1, ctypes.byref(descriptor), None
    ):
        raise UnsafeOperation("Não foi possível preparar a DACL de quarentena.")
    try:
        if not api.SetFileSecurityW(str(tree), 0x80000004, descriptor):
            raise UnsafeOperation("Não foi possível proteger o diretório de quarentena.")
    finally:
        ctypes.windll.kernel32.LocalFree(descriptor)
    for path, options in ((tree / "*", ("/reset",)), (tree, ("/setowner", "*S-1-5-32-544"))):
        result = subprocess.run(
            [system_tool("icacls.exe"), str(path), *options, "/T", "/Q"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=900,
        )
        if result.returncode:
            raise UnsafeOperation("Não foi possível restringir o acesso a toda a árvore arquivada.")
    verify_sealed_tree(tree, expected)


def verify_sealed_tree(tree, expected):
    actual = inventory(tree)
    if actual.keys() != expected.keys():
        raise UnsafeOperation("A árvore arquivada mudou durante a proteção.")
    for name, row in actual.items():
        admit_acl(row["acl"], "BA", private=True)
        if any(row.get(field) != expected[name].get(field) for field in ("size", "sha256")):
            raise UnsafeOperation("Os bytes arquivados mudaram durante a proteção.")


def _effective_descriptor(sddl):
    # NTFS may recalculate the automatic inheritance bookkeeping flags after
    # a SetFileSecurity call. Keep protection, owner/group and every ACE flag.
    identity, dacl = sddl.split("D:", 1)
    flags, opener, aces = dacl.partition("(")
    return identity, flags.replace("AI", "").replace("AR", ""), opener + aces


def restore_archived_tree(tree, expected):
    from .ntfs_security import restore_privilege, set_sddl

    verify_sealed_tree(tree, expected)
    admit_trees({"data": expected})
    with restore_privilege():
        # Restore parents before children so inheritable ACE propagation cannot
        # overwrite the descriptors already restored on child objects.
        for name in sorted(expected, key=lambda value: (value.count("/"), value != ".", value)):
            set_sddl(tree / name, expected[name]["acl"])
    actual = inventory(tree)
    if actual.keys() != expected.keys():
        raise UnsafeOperation("A árvore mudou durante a reposição das permissões.")
    for name, row in actual.items():
        before = expected[name]
        if (
            _effective_descriptor(row["acl"]) != _effective_descriptor(before["acl"])
            or any(row.get(field) != before.get(field) for field in ("size", "sha256"))
        ):
            raise UnsafeOperation("As permissões ou os bytes originais não foram repostos.")


def preview(root, request, trust):
    summary, _, _, _ = inputs(root, request, trust)
    return {**summary, "token": fingerprint([summary, request["ddn"]])}


def durable_move(source, target, *, replace=False):
    # Same volume. Wait for the filesystem move to finish.
    if not ctypes.windll.kernel32.MoveFileExW(
        str(source), str(target), 8 | int(replace)
    ):  # MOVEFILE_WRITE_THROUGH | optional MOVEFILE_REPLACE_EXISTING
        raise UnsafeOperation(
            "Não foi possível efetuar a mudança de pasta sem substituir outro destino."
        )


def execute(root, request, trust):
    # The installer holds its channel mutex. Revalidate consent against a fresh
    # read-only snapshot before writing a durable one-way operation marker.
    summary, content, program, release = inputs(root, request, trust)
    if request.get("confirmed_instance") != summary["instance"] or request.get(
        "token"
    ) != fingerprint([summary, request["ddn"]]):
        raise UnsafeOperation(
            "A confirmação ou a pré-visualização não corresponde ao estado atual."
        )
    control = control_path(root)
    control.mkdir(exist_ok=False)
    from .windows import protect

    protect(control)
    check_acl(control, private=True)
    with exclusive(control):
        journal = control / "pending.json"
        record = {**summary, "operation": str(uuid.uuid4()), "phase": "copying"}
        write_json(journal, record)
        write_json(control / "inventory.json", content)
        verified_copy(root, control / "data-copy", content["data"])
        verified_copy(program, control / "program-copy", content["program"])
        seal_archived_tree(control / "data-copy", content["data"])
        seal_archived_tree(control / "program-copy", content["program"])
        if ddn_observation(request["ddn"], (root, program, control)) != summary["ddn"]:
            raise UnsafeOperation(
                "A observação do DDN mudou desde a pré-visualização. Nenhum serviço GVA foi removido."
            )
        disabled_services(release)
        check_dependants()
        record["phase"] = "copies-verified"
        write_json(journal, record)
        for name in reversed(tuple(SERVICES.values())):
            assert_service_ownership(release)
            if service_state(name) != 1:
                raise UnsafeOperation("O estado de um serviço GVA mudou durante a quarentena.")
            native([system_tool("sc.exe"), "delete", name])
        for _ in range(30):
            if all(service_state(name) is None for name in SERVICES.values()):
                break
            time.sleep(1)
        else:
            raise UnsafeOperation(
                "Ainda existem matrículas GVA. A instalação nova ficou bloqueada."
            )
        # Move the original trees on the same volume, retaining their NTFS
        # metadata. ProgramData is released last, so old installers still see
        # the failed journal until both services and program are out of use.
        if inventory(program) != content["program"] or inventory(root) != content["data"]:
            raise UnsafeOperation(
                "A instalação mudou depois de verificar a cópia. Preserve o registo."
            )
        durable_move(program, control / "program-original")
        seal_archived_tree(control / "program-original", content["program"])
        seal_archived_tree(root, content["data"])
        durable_move(root, control / "data-original")
        verify_sealed_tree(control / "data-original", content["data"])
        if ddn_observation(request["ddn"], (root, program, control)) != summary["ddn"]:
            raise UnsafeOperation(
                "A verificação final divergiu. A instalação nova ficou bloqueada."
            )
        record["phase"] = "complete"
        write_json(journal, record)
        durable_move(journal, control / "completed.json")
    return {"quarantine": str(control), "instance": summary["instance"]}
