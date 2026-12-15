"""Build from the checked-out source using the active Windows Python."""
from pathlib import Path
import subprocess
import sys

if sys.platform != "win32":
    raise SystemExit("Run this build on Windows.")

root = Path(__file__).resolve().parents[1]
subprocess.run([
    sys.executable, "-m", "PyInstaller", "--clean", "--noconfirm", "--onefile",
    "--windowed", "--noupx", "--name", "CC-Network", "--paths", "src",
    "--specpath", "build", "--add-data", f"{root / 'LICENSE'}:.",
    "--add-data", f"{root / 'NOTICE'}:.", "--exclude-module", "numpy",
    "--exclude-module", "pytest", "--exclude-module", "PIL",
    "src/mycellm/cc_windows.py",
], cwd=root, check=True)
