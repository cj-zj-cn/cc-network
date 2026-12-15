"""Build the Windows desktop. A local, verified archive optionally supplies GPU support."""

import argparse
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]


def bundle_runtime(archive: Path, dist: Path):
    from mycellm.cluster.runtime import RUNTIME_SHA256, verify_runtime

    # Verify the same open file used for extraction. Preserve the full distribution,
    # including the upstream LLVM OpenMP license and all CPU variants.
    with archive.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != RUNTIME_SHA256:
            raise ValueError("Invalid llama.cpp b13304 ZIP SHA-256")
        target = dist / "runtime"
        with zipfile.ZipFile(source) as package:
            package.extractall(target)
    verify_runtime(target)
    if not (target / "LICENSE-LLVM-OpenMP").is_file():
        raise ValueError("LLVM OpenMP license missing")
    shutil.copy2(ROOT / "llama-b13304-LICENSE.txt", target)


def main():
    if sys.platform != "win32":
        raise SystemExit("Run this build on Windows.")
    parser = argparse.ArgumentParser()
    parser.add_argument("--runtime-zip", type=Path, help="Official b13304 win-vulkan-x64 ZIP")
    args = parser.parse_args()
    dist = ROOT / "dist"
    if args.runtime_zip:
        sys.path.insert(0, str(ROOT / "src"))
        bundle_runtime(args.runtime_zip, dist)
    # Fresh work files avoid reusing stale PyInstaller manifests across checkouts.
    with tempfile.TemporaryDirectory(prefix="cc-build-") as work:
        subprocess.run([
            sys.executable, "-m", "PyInstaller", "--noconfirm", "--onefile",
            "--windowed", "--noupx", "--name", "CC-Network", "--paths", "src",
            "--specpath", "build", "--workpath", work, "--add-data", f"{ROOT / 'LICENSE'}:.",
            "--add-data", f"{ROOT / 'NOTICE'}:.", "--exclude-module", "numpy",
            "--exclude-module", "pytest", "--exclude-module", "PIL",
            "src/mycellm/cc_windows.py",
        ], cwd=ROOT, check=True)
    for name in ("LICENSE", "NOTICE", "WINDOWS.md"):
        shutil.copy2(ROOT / name, dist)


if __name__ == "__main__":
    main()
