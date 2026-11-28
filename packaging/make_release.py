"""Assemble the PyInstaller onedir release folder and archive."""
import json
import shutil
import sys
import tarfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
README = """设备故障查询— 目录版

1. 必须把整个文件夹放到安装位置；fault-assistant.exe 和 _internal 文件夹必须保持在一起。
2. 编辑本目录 .env，填写 API Key 和 ADMIN_TOKEN；不配置大模型也可使用内置资料查询。
3. Windows 双击 fault-assistant.exe；Linux 执行 chmod +x fault-assistant && ./fault-assistant。
4. 默认端口 8080，可在 .env 中设置 PORT=9000；管理页为 http://地址:8080/admin/。

升级说明
- V1.01 单文件版迁移到目录版，需要先备份 .env、data、local、manuals，再用新版完整安装包迁移一次；旧版程序内置的 OTA 接口不认识 v2 增量包。
- Windows：把新版完整 ZIP 解压到临时目录，从该目录运行 PowerShell：.\\upgrade.ps1 <新版 ZIP 路径> -InstallDir <旧安装目录>。
- Linux：先解压新版 tar.gz，再运行其中的 upgrade.sh <新版 tar.gz 路径> <旧安装目录>。升级脚本只替换程序 EXE 和 _internal，不覆盖用户配置及数据。
- 目录版后续 OTA 为文件级增量更新，只传输变化文件及删除清单。只替换程序文件，不覆盖 .env、外置 data、local、manuals 和本厂资料。
- 增量包要求指定的基准提交；版本不匹配时会拒绝升级。请按顺序升级，或使用完整安装包。
- OTA 升级后程序会在后台启动，没有命令行窗口时，可在“知识库管理 → 设置 → 程序运行控制”中点击“关闭程序”；关闭后需要在服务器上重新启动程序。
- 由 systemd、NSSM、Windows 任务计划程序托管时，请由服务管理器停止和启动程序，不要使用网页关闭或 OTA。
- OTA 失败会回滚程序文件并尝试重新启动旧版本；过程写入安装目录 .ota-update.log。Windows PowerShell 启动器错误另记在 .ota-helper-console.log。

其他
- data 是初始故障码库；local 保存本厂手册、案例、配置和知识库。
- Windows 首次运行请允许专用网络防火墙访问。程序未做代码签名，可能提示未知发布者。
- 查询页没有密码，请只在厂内局域网使用；管理页需要 ADMIN_TOKEN。
"""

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
    for helper in ("upgrade.ps1", "upgrade.sh", "ota_apply.ps1", "ota_apply.sh"):
        shutil.copy2(ROOT / helper, folder / helper)
    (folder / "使用说明.txt").write_text(README, encoding="utf-8")
    info = ROOT / "app" / "build_info.json"
    if info.is_file():
        d = json.loads(info.read_text(encoding="utf-8"))
        (folder / "版本.txt").write_text(
            f"产品版本：{d.get('version')}\n编译版本：build-{d.get('build') or 'unknown'}\n提交：{d.get('commit')}\n日期：{d.get('date')}\n",
            encoding="utf-8",
        )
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
