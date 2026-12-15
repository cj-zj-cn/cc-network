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


def bundle_split(worker: Path, dist: Path) -> Path:
    """Package one compiled worker with DLLs from the verified upstream archive."""
    from mycellm.cluster import runtime, split_runtime

    pinned = dist / "runtime"
    runtime.verify_runtime(pinned)
    target = dist / "split"
    target.mkdir(exist_ok=True)
    sources = [pinned / name for name in ("ggml.dll", "ggml-base.dll", "ggml-vulkan.dll", "libomp.dll")]
    sources.extend(pinned.glob("ggml-cpu-*.dll"))
    allowed = {file.name for file in sources} | {split_runtime.EXE}
    if target.is_symlink() or any(
        file.is_symlink() or file.name not in allowed for file in runtime._binaries(target)
    ):
        raise ValueError("Unexpected binary in split output. Use a clean distribution directory.")
    if not worker.is_file() or worker.is_symlink() or worker.stat().st_size == 0:
        raise ValueError("A locally compiled cc-split.exe is required.")
    for file in (*sources, pinned / "LICENSE-LLVM-OpenMP", ROOT / "llama-b13304-LICENSE.txt"):
        shutil.copy2(file, target / file.name)
    shutil.copy2(worker, target / split_runtime.EXE)
    manifest = target / split_runtime.MANIFEST
    manifest.write_text(split_runtime.digest(target), encoding="ascii")
    return manifest


def main():
    if sys.platform != "win32":
        raise SystemExit("Run this build on Windows.")
    parser = argparse.ArgumentParser()
    parser.add_argument("--runtime-zip", type=Path, help="Official b13304 win-vulkan-x64 ZIP")
    parser.add_argument("--split-worker", type=Path, help="Trusted local build of cc-split.exe")
    args = parser.parse_args()
    if args.split_worker and not args.runtime_zip:
        parser.error("--split-worker requires --runtime-zip")
    dist = ROOT / "dist"
    extras = []
    if args.runtime_zip:
        sys.path.insert(0, str(ROOT / "src"))
        bundle_runtime(args.runtime_zip, dist)
        if args.split_worker:
            manifest = bundle_split(args.split_worker, dist)
            extras = ["--add-data", f"{manifest}:."]
    # Fresh work files avoid reusing stale PyInstaller manifests across checkouts.
    with tempfile.TemporaryDirectory(prefix="cc-build-") as work:
        subprocess.run([
            sys.executable, "-m", "PyInstaller", "--noconfirm", "--onefile",
            "--windowed", "--noupx", "--name", "CC-Network", "--paths", "src",
            "--specpath", "build", "--workpath", work, "--add-data", f"{ROOT / 'LICENSE'}:.",
            "--add-data", f"{ROOT / 'NOTICE'}:.", "--exclude-module", "numpy",
            "--exclude-module", "pytest", "--exclude-module", "PIL",
            *extras, "src/mycellm/cc_windows.py",
        ], cwd=ROOT, check=True)
    for name in ("LICENSE", "NOTICE", "WINDOWS.md"):
        shutil.copy2(ROOT / name, dist)


if __name__ == "__main__":
    main()
