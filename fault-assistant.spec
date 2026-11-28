# PyInstaller onedir build: dependencies live in _internal and can be updated separately.
from PyInstaller.utils.hooks import collect_data_files, collect_submodules
import os

hidden = (
    collect_submodules("uvicorn")
    + collect_submodules("anyio")
    + ["python_multipart", "multipart"]
    + collect_submodules("ezdxf")
    + ["segno"]
)
a = Analysis(
    ["run.py"],
    pathex=["."],
    datas=[("app/static", "app/static"), ("data", "data")]
    + ([("app/build_info.json", "app")] if os.path.exists("app/build_info.json") else [])
    + collect_data_files("ezdxf"),
    hiddenimports=hidden,
    excludes=["tkinter", "pytest", "matplotlib"],
    noarchive=True,  # collect each Python module as its own .pyc file for smaller OTA deltas
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [], exclude_binaries=True,
    name="fault-assistant", console=True, upx=False,
)
coll = COLLECT(
    exe, a.binaries, a.datas, strip=False, upx=False, upx_exclude=[],
    name="fault-assistant",
)
