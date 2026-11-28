"""Assemble the PyInstaller onedir release folder and archive."""
import shutil
import sys
import tarfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: python packaging/make_release.py <platform-name>")
    name = sys.argv[1]
    bundle = ROOT / "dist" / "fault-assistant"
    exe_name = "fault-assistant.exe" if name.startswith("windows") else "fault-assistant"
    if not (bundle / exe_name).is_file() or not (bundle / "_internal").is_dir():
        raise FileNotFoundError("PyInstaller onedir output is incomplete: expected executable and _internal/")
    out = ROOT / "dist" / "release"
    folder = out / f"fault-assistant-{name}"
    shutil.rmtree(out, ignore_errors=True)
    folder.mkdir(parents=True)
    shutil.copytree(bundle, folder, dirs_exist_ok=True)
    (folder / "data").mkdir(exist_ok=True)
    shutil.copytree(ROOT / "data", folder / "data", dirs_exist_ok=True)
    shutil.copy2(ROOT / ".env.example", folder / ".env.example")
    shutil.copy2(ROOT / ".env.example", folder / ".env")
    helpers = ("upgrade.ps1", "ota_apply.ps1") if name.startswith("windows") else ("upgrade.sh", "ota_apply.sh")
    for helper in helpers:
        shutil.copy2(ROOT / helper, folder / helper)
    if name.startswith("windows"):
        archive = out / f"fault-assistant-{name}.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            for p in folder.rglob("*"):
                if p.is_file():
                    z.write(p, p.relative_to(out).as_posix())
    else:
        archive = out / f"fault-assistant-{name}.tar.gz"
        with tarfile.open(archive, "w:gz") as t:
            t.add(folder, arcname=folder.name)
    print(f"built {archive} ({archive.stat().st_size // 1024} KB)")
    print(f"folder {folder}")

if __name__ == "__main__":
    main()
