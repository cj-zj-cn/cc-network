"""Build the Windows desktop. A local, verified archive optionally supplies GPU support."""

import argparse
import hashlib
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
DOCUMENTS = ("LICENSE", "NOTICE", "WINDOWS.md", "UPnP-NOTICE.txt")
SEED_SOURCE = ROOT / "discovery" / "seeds-v1.json"


def check_output(folder: Path, files, directories=()):
    """Allow repeat builds only over ordinary files this build will replace."""

    def check(path, info, is_dir):
        linked = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ordinary = (
            stat.S_ISDIR(info.st_mode)
            if is_dir
            else (path.name in files and stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
        )
        if linked or not ordinary:
            raise ValueError(f"Unexpected entry: {path}. Use a clean distribution directory.")

    try:
        info = folder.lstat()
    except FileNotFoundError:
        return
    check(folder, info, True)
    for path in folder.iterdir():
        check(path, path.lstat(), path.name in directories)


def bundle_seeds(dist: Path):
    """Ship only published, pinned discovery candidates. Runtime probes verify liveness."""
    from mycellm.cluster.pool_discovery import MANIFEST_LIMIT, parse_manifest

    with SEED_SOURCE.open("rb") as source:
        data = source.read(MANIFEST_LIMIT + 1)
    if not parse_manifest(data):
        raise ValueError("The public discovery manifest must include a seed.")
    target = dist / "cc-nodes.json"
    try:
        with target.open("xb") as output:
            output.write(data)
    except FileExistsError:
        with target.open("rb") as existing:
            if existing.read(len(data) + 1) != data:
                raise ValueError(f"Different {target}. Use a clean distribution directory.") from None


def bundle_runtime(archive: Path, dist: Path):
    from mycellm.cluster.runtime import RUNTIME_SHA256, verify_runtime

    # Verify the same open file used for extraction. Preserve the full distribution,
    # including the upstream LLVM OpenMP license and all CPU variants.
    with archive.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != RUNTIME_SHA256:
            raise ValueError("Invalid llama.cpp b13304 ZIP SHA-256")
        target = dist / "runtime"
        with zipfile.ZipFile(source) as package:
            check_output(target, {*package.namelist(), "llama-b13304-LICENSE.txt"})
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
    sources = [
        pinned / name for name in ("ggml.dll", "ggml-base.dll", "ggml-vulkan.dll", "libomp.dll")
    ]
    sources.extend(pinned.glob("ggml-cpu-*.dll"))
    sources.extend((pinned / "LICENSE-LLVM-OpenMP", ROOT / "llama-b13304-LICENSE.txt"))
    allowed = {file.name for file in sources} | {split_runtime.EXE, split_runtime.MANIFEST}
    check_output(target, allowed)
    if not worker.is_file() or worker.is_symlink() or worker.stat().st_size == 0:
        raise ValueError("A locally compiled cc-split.exe is required.")
    target.mkdir(exist_ok=True)
    for file in sources:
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
    parser.add_argument("--dist-dir", type=Path, default=ROOT / "dist")
    args = parser.parse_args()
    if args.split_worker and not args.runtime_zip:
        parser.error("--split-worker requires --runtime-zip")
    dist = args.dist_dir.resolve()
    directories = {"runtime"} if args.runtime_zip else set()
    if args.split_worker:
        directories.add("split")
    check_output(dist, {"CC-Network.exe", "cc-nodes.json", *DOCUMENTS}, directories)
    dist.mkdir(exist_ok=True)
    sys.path.insert(0, str(ROOT / "src"))
    bundle_seeds(dist)
    extras = []
    if args.runtime_zip:
        bundle_runtime(args.runtime_zip, dist)
        if args.split_worker:
            manifest = bundle_split(args.split_worker, dist)
            extras = ["--add-data", f"{manifest}:."]
    # Fresh work files avoid reusing stale PyInstaller manifests across checkouts.
    with tempfile.TemporaryDirectory(prefix="cc-build-") as work:
        subprocess.run([
            sys.executable, "-m", "PyInstaller", "--noconfirm", "--onefile",
            "--windowed", "--noupx", "--name", "CC-Network", "--paths", "src",
            "--specpath", "build", "--distpath", str(dist), "--workpath", work,
            "--add-data", f"{ROOT / 'LICENSE'}:.",
            "--add-data", f"{ROOT / 'src/mycellm/cluster/models-v1.json'}:mycellm/cluster",
            "--add-data", f"{ROOT / 'NOTICE'}:.", "--exclude-module", "numpy",
            "--exclude-module", "pytest", "--exclude-module", "PIL",
            *extras, "src/mycellm/cc_windows.py",
        ], cwd=ROOT, check=True)
    for name in DOCUMENTS:
        shutil.copy2(ROOT / name, dist)


if __name__ == "__main__":
    main()
