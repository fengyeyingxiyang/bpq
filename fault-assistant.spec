# PyInstaller onedir build: only load the server components used by this application.
from PyInstaller.utils.hooks import collect_data_files, collect_submodules
import os

# HTTP/1.1 over asyncio; no WebSocket endpoints or reload functionality.
hidden = [
    "uvicorn.logging",
    "uvicorn.loops.asyncio",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.lifespan.on",
    "anyio._backends._asyncio",
    "python_multipart",
    "multipart",
    "segno",
] + collect_submodules("ezdxf")

a = Analysis(
    ["run.py"],
    pathex=["."],
    datas=[("app/static", "app/static"), ("data", "data")]
    + ([("app/build_info.json", "app")] if os.path.exists("app/build_info.json") else [])
    + collect_data_files("ezdxf"),
    hiddenimports=hidden,
    excludes=["tkinter", "pytest", "matplotlib"],
    noarchive=True,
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
