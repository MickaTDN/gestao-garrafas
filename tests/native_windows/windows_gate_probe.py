"""Compile and exercise the installer's NSIS gate with synthetic OS inputs."""

import subprocess
import sys
import tempfile
from pathlib import Path


def main(compiler):
    probe = Path(__file__).with_name("WindowsGateProbe.nsi").resolve()
    gate = probe.parents[2] / "deploy/native/WindowsGate.nsh"
    with tempfile.TemporaryDirectory(prefix="gva-gate-") as temp:
        for channel in ("synthetic", "release"):
            output = Path(temp) / f"{channel}.exe"
            subprocess.run(
                [
                    compiler,
                    "/V2",
                    "/INPUTCHARSET",
                    "UTF8",
                    f"/DChannel={channel}",
                    f"/DGate={gate}",
                    f"/DOutput={output}",
                    str(probe),
                ],
                check=True,
                timeout=60,
            )
            cases = (
                (0, 19045, False),
                (0, 26100, False),
                (1, 19044, False),
                (1, 19045, channel == "synthetic"),
                (1, 19046, False),
                (1, 22000, True),
                (1, 26100, True),
            )
            for x64, build, expected in cases:
                result = subprocess.run([output, f"/X64={x64}", f"/Build={build}"], timeout=30)
                if result.returncode != (0 if expected else 1):
                    raise AssertionError(
                        f"{channel} x64={x64} build={build}: exit {result.returncode}"
                    )
                print(f"{channel} x64={x64} build={build}: {'accepted' if expected else 'refused'}")


if __name__ == "__main__":
    main(sys.argv[1])
