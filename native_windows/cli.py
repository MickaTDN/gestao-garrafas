"""Private installer/service entry point. Sanitized errors, no secrets on argv."""

import argparse
import json
import os
import sys
from pathlib import Path

from .package import UnsafeOperation


def data_root():
    # The host pins the channel at build time, not from a browser-controlled value.
    channel = os.environ.get("GVA_NATIVE_CHANNEL", "release")
    suffix = (
        "GestaoVertenteAveludada-Teste" if channel == "synthetic" else "GestaoVertenteAveludada"
    )
    if os.name != "nt":
        raise UnsafeOperation("Este instalador exige Windows.")
    # Read the Windows known folder, not an overrideable PROGRAMDATA variable.
    import ctypes
    from ctypes import wintypes

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    import uuid

    folder = GUID.from_buffer_copy(uuid.UUID("62AB5D82-FDC1-4DC3-A9DD-070D1D495D97").bytes_le)
    pointer = ctypes.c_void_p()
    result = ctypes.windll.shell32.SHGetKnownFolderPath(
        ctypes.byref(folder), 0, None, ctypes.byref(pointer)
    )
    if result:
        raise UnsafeOperation("Não foi possível localizar ProgramData de forma segura.")
    try:
        return Path(ctypes.wstring_at(pointer)) / suffix
    finally:
        ctypes.windll.ole32.CoTaskMemFree(pointer)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action",
        choices=(
            "verify",
            "install",
            "validate-account",
            "resume-initial",
            "quarantine-preview",
            "quarantine-execute",
            "update",
            "repair",
            "service",
            "backup",
            "uninstall",
            "publisher",
            "recover",
            "approve-recovery",
            "enable-publisher",
            "configure-sheet-receiver",
            "control-sheet-receiver",
            "portable-backup",
            "backup-status",
            "backup-configure",
            "recovery-preview",
            "recovery-restore",
            "configure-management-wifi",
            "control-management-wifi",
        ),
    )
    parser.add_argument("--package")
    parser.add_argument("--trust")
    parser.add_argument("--request")
    parser.add_argument("--request-stdin", action="store_true")
    parser.add_argument("--kind")
    parser.add_argument("--stop-file")
    parser.add_argument("--cleanup-list")
    args = parser.parse_args()
    root = data_root()
    from .package import refuse_reparse

    refuse_reparse(root)
    if args.action == "service":
        from .runtime import service

        try:
            service(root, args.kind, args.stop_file)
        except Exception as error:
            from .state import write_json

            # Only fixed service runtime, never raw exceptions/SQL/credentials.
            if args.kind in {"postgres", "web", "backup", "publisher", "receiver", "wifi"}:
                record = {"category": type(error).__name__}
                if isinstance(error, OSError):
                    record["file"] = Path(error.filename).name if error.filename else None
                    record["errno"] = error.errno
                try:
                    write_json(root / "runtime" / args.kind / "failure.json", record)
                except OSError:
                    pass
            raise
        return
    from .windows import administrator

    administrator()
    if args.action.startswith("quarantine-"):
        # The installed authority is independently verified by the quarantine
        # against the pinned legacy artifact. Authenticate this controller first.
        from .package import verify
        from .quarantine import execute, preview

        trust = Path(args.trust)
        manifest = verify(args.package, trust)
        if os.environ.get("GVA_NATIVE_CHANNEL") != "synthetic" or manifest["channel"] != "synthetic" or manifest["version"] != "1.0.0" or not args.request_stdin or args.request:
            raise UnsafeOperation("Quarentena disponível apenas no instalador sintético 1.0.0 autorizado.")
        raw = sys.stdin.buffer.read(16385)
        if len(raw) > 16384:
            raise UnsafeOperation("Inventário de isolamento demasiado grande.")
        action = preview if args.action == "quarantine-preview" else execute
        print(json.dumps(action(root, json.loads(raw), trust)))
        return
    if os.environ.get("GVA_NATIVE_CHANNEL") == "synthetic":
        from .quarantine import quarantine_pending

        if quarantine_pending(root):
            raise UnsafeOperation("Quarentena incompleta. Preserve o registo e contacte a informática.")
    if args.action in (
        "verify",
        "install",
        "validate-account",
        "resume-initial",
        "update",
        "repair",
        "recover",
        "recovery-preview",
        "recovery-restore",
    ):
        from .package import verify

        installed = (
            json.loads((root / "installation.json").read_text())
            if (root / "installation.json").exists()
            else None
        )
        trust_path = root / "package-policy.json" if installed and args.action != "resume-initial" else Path(args.trust)
        manifest = verify(
            args.package,
            trust_path,
            installed=installed
            if args.action not in ("recover", "recovery-preview", "recovery-restore", "validate-account", "resume-initial")
            else None,
            allow_repair=args.action == "repair",
        )
        if args.action == "verify":
            return
        release = Path(args.package) / "payload"
    request = {}
    if args.request:
        # GUI writes only an ACL-restricted temporary file, removed even on failure.
        request_path = Path(args.request)
        try:
            request = json.loads(request_path.read_text(encoding="utf-8-sig"))
        finally:
            request_path.unlink(missing_ok=True)
    if args.request_stdin:
        raw = sys.stdin.buffer.read(1024 * 1024 + 1)
        if args.request or len(raw) > 1024 * 1024:
            raise UnsafeOperation("Pedido de manutenção inválido.")
        request = json.loads(raw)
    if args.action in ("backup-status", "backup-configure"):
        from .backup_wizard import configure_credential, credential_status

        print(
            json.dumps(
                credential_status(root)
                if args.action == "backup-status"
                else configure_credential(root, request)
            )
        )
    elif args.action == "portable-backup":
        from .backup_wizard import export_backup

        print(json.dumps(export_backup(root, request)))
    elif args.action in ("recovery-preview", "recovery-restore"):
        from .recovery_wizard import preview, restore

        result = (
            preview(root, release, manifest, request, trust_path)
            if args.action == "recovery-preview"
            else restore(root, release, manifest, request, trust_path)
        )
        print(json.dumps(result))
    elif args.action in ("install", "validate-account", "resume-initial"):
        from .install import initial, run_provision

        if args.action == "validate-account":
            run_provision(release, request)
        elif args.action == "resume-initial":
            from .initial_resume import resume

            resume(root, release, manifest, request, trust_path)
        else:
            initial(root, release, manifest, request, trust_path)
    elif args.action == "repair" or (args.action == "update" and installed.get("uninstalled") is True):
        from .recover import repair_program

        repair_program(root, release, manifest)
    elif args.action == "update":
        from .maintenance import UpdateActions
        from .state import update

        update(
            root,
            manifest,
            UpdateActions(root, release, request.get("recovery_key"), request.get("recovery_password")),
        )
    elif args.action == "recover":
        from .recover import recover

        recover(root, release, manifest, request, trust_path)
    elif args.action == "backup":
        from .maintenance import backup
        from .state import exclusive

        with exclusive(root):
            if (root / "maintenance.json").exists():
                raise UnsafeOperation("Há manutenção por concluir; não inicie outro backup manual.")
            backup(root)
    elif args.action == "uninstall":
        from .uninstall import remove_program

        remove_program(root, args.cleanup_list)
    elif args.action == "approve-recovery":
        from .recover import approve_recovery

        approve_recovery(root, request)
    elif args.action == "enable-publisher":
        from .publisher import enable

        enable(root, request)
    elif args.action == "configure-sheet-receiver":
        from .sheet_receiver import setup

        setup(root, request)
    elif args.action == "control-sheet-receiver":
        from .sheet_receiver import control

        control(root, request)
    elif args.action == "configure-management-wifi":
        from .management_wifi import setup

        setup(root, request)
    elif args.action == "control-management-wifi":
        from .management_wifi import control

        control(root, request)
    elif args.action == "publisher":
        from .publisher import configure_publisher
        from .state import exclusive

        with exclusive(root):
            if (root / "maintenance.json").exists():
                raise UnsafeOperation("Há manutenção por concluir.")
            configure_publisher(root, request["configuration"])


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # No raw SQL, dump errors, request files, credentials or private file contents.
        message = (
            str(error)
            if isinstance(error, UnsafeOperation)
            else "A operação falhou. Preserve os dados e contacte a informática. Categoria: "
            + type(error).__name__
        )
        print(message, file=sys.stderr)
        sys.exit(1)
