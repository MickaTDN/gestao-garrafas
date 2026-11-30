"""Inventory authenticated program files for deletion after the Host exits."""

import re
from pathlib import Path

from .package import UnsafeOperation, refuse_reparse, verify
from .runtime import read_state
from .state import exclusive, write_json
from .windows import assert_service_ownership, uninstall


def cleanup_entries(program, trust):
    releases = program / "releases"
    refuse_reparse(releases)
    directories = {releases}
    files = []
    for package in releases.iterdir():
        if not re.fullmatch(r"\d+\.\d+\.\d+(?:-attempt-[0-9a-f]{32})?", package.name):
            continue
        try:
            refuse_reparse(package)
            for name in ("package.json", "package.sig", "payload"):
                refuse_reparse(package / name)
            bundle = verify(package, trust)
        except (UnsafeOperation, OSError):
            continue  # Incomplete, altered and unrelated trees are preserved.
        paths = [package / "payload" / name for name in bundle["files"]]
        paths += [package / "package.json", package / "package.sig"]
        for path in paths:
            relative = path.relative_to(program)
            if not str(relative).isascii() or any(char in str(relative) for char in "\r\n*?"):
                continue
            files.append(relative)
            directories.update(parent for parent in path.parents if releases in parent.parents)
    return [
        *(f"F{path}" for path in files),
        *(
            f"D{path.relative_to(program)}"
            for path in sorted(directories, key=lambda path: (-len(path.parts), str(path)))
        ),
    ]


def remove_program(root, cleanup_list):
    if not cleanup_list:
        raise UnsafeOperation("Execute o desinstalador autorizado para conservar os dados.")
    with exclusive(root):
        if (root / "maintenance.json").exists():
            raise UnsafeOperation("Manutenção pendente; desinstalação bloqueada.")
        state = read_state(root)
        release = Path(state["release"])
        program = release.parents[2]
        if program != Path(state.get("program_dir", program)):
            raise UnsafeOperation("Pasta de programa inconsistente com a instalação registada.")
        assert_service_ownership(release)
        entries = cleanup_entries(program, root / "package-policy.json")
        uninstall()
        write_json(
            root / "installation.json", {**state, "program_dir": str(program), "uninstalled": True}
        )
        with Path(cleanup_list).open("x", encoding="ascii", newline="\n") as stream:
            stream.write("\n".join(entries) + "\n")
