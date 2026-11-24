# PyInstaller spec: build with `pyinstaller fault-assistant.spec` on the target OS.
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

hidden = (
    collect_submodules("uvicorn")
    + collect_submodules("anyio")
    + ["python_multipart", "multipart"]
    + collect_submodules("ezdxf")  # DXF -> SVG preview of equipment drawings
    + ["segno"]  # QR codes for equipment labels
)

a = Analysis(
    ["run.py"],
    pathex=["."],
    datas=[("app/static", "app/static"), ("data", "data")] + collect_data_files("ezdxf"),
    hiddenimports=hidden,
    excludes=["tkinter", "pytest", "matplotlib"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="fault-assistant",
    console=True,
    upx=False,
)
