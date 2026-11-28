"""Assemble the release folder + archive for one platform.

usage: python packaging/make_release.py <platform-name>   (e.g. linux-x64, windows-x64)
Expects the PyInstaller output in dist/. Writes dist/release/fault-assistant-<name>/ and an archive next to it.
"""
import json
import shutil
import sys
import tarfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
README = """设备故障查询— 单文件版
====================================

1. 把本文件夹整个放到任意位置。
2. 用记事本打开本文件夹里的 .env 文件（注意：程序只读 .env，不读 .env.example），
   选择大模型并填写 API Key；要用管理页，就在 ADMIN_TOKEN= 后面填一串字母数字作令牌。
   改完保存，关闭程序窗口再重新启动才会生效。
   （不配置大模型也能用，只显示手册条目原文，不能识别照片。）
   如果文件夹里看不到 .env：在资源管理器“查看”里勾选“隐藏的项目”和“文件扩展名”。
3. 启动：
   - Windows：双击 fault-assistant.exe
   - Linux：  chmod +x fault-assistant && ./fault-assistant
4. 窗口里会显示访问地址，手机和电脑在同一局域网内，浏览器打开该地址即可。
   默认端口 8080，可在 .env 里加一行 PORT=9000 修改。
5. 管理页（录入接线/图纸/案例、导入手册）：浏览器打开 http://地址:8080/admin/ ，输入 .env 里的 ADMIN_TOKEN。
   手册 PDF 可直接复制到 local\\inbox 文件夹，再在管理页点“扫描文件夹”。

说明
- data 文件夹是故障码库，可直接用文本编辑器增删条目，重启程序后生效。格式见在线仓库 README。
- 升级：Windows / Linux 独立版可登录管理页“设置 → 软件升级”，选择对应平台的 OTA 升级包，先校验再确认安装；也可继续使用本目录的 upgrade.ps1 / upgrade.sh 手动升级。Docker 仍按原方式更新。
  独立程序更新只替换程序文件，.env、data、local 和 manuals 保留；Docker 更新只拉新镜像，.env、data 和 local-data 数据卷保留。
- 如果仓库是私有的，自动下载需要 GitHub CLI 并先执行一次 gh auth login；也可以先在浏览器下载 Releases 更新包，再把包路径交给升级脚本。
- 版本号显示为 V1.01：小功能升级只增加末尾数字（V1.02），重大版本升级增加最前面的数字（V2.01）。发布 tag 使用对应的 v1.1.0、v1.2.0、v2.1.0。
- Windows 首次运行会弹出防火墙提示，请选择“允许访问”（专用网络），否则手机连不上。
- Windows 可能提示“未知发布者”（程序没有代码签名），选择“更多信息 → 仍要运行”。
- 查询页没有密码，请只在厂内局域网使用；管理页需要 ADMIN_TOKEN。
- 长期运行可用 systemd（Linux）或“任务计划程序 / NSSM”（Windows）托管。注意：后台 OTA 自升级目前仅适用于直接启动的独立程序，不会控制这些服务管理器；服务托管部署请先由服务管理器停止服务，再运行 upgrade.sh / upgrade.ps1 手动替换，最后由服务管理器启动。
"""


def main() -> None:
    name = sys.argv[1]
    exe = next(p for p in (ROOT / "dist").glob("fault-assistant*") if p.is_file())
    out = ROOT / "dist" / "release"
    folder = out / f"fault-assistant-{name}"
    shutil.rmtree(out, ignore_errors=True)
    (folder / "data").mkdir(parents=True)

    shutil.copy2(exe, folder / exe.name)
    shutil.copytree(ROOT / "data", folder / "data", dirs_exist_ok=True)  # whole tree: psv, expert/, catalog
    shutil.copy2(ROOT / ".env.example", folder / ".env.example")
    shutil.copy2(ROOT / ".env.example", folder / ".env")  # ready to edit; the program reads .env only
    shutil.copy2(ROOT / "upgrade.ps1", folder / "upgrade.ps1")
    shutil.copy2(ROOT / "upgrade.sh", folder / "upgrade.sh")
    shutil.copy2(ROOT / "ota_apply.ps1", folder / "ota_apply.ps1")
    shutil.copy2(ROOT / "ota_apply.sh", folder / "ota_apply.sh")
    (folder / "使用说明.txt").write_text(README, encoding="utf-8")
    info = ROOT / "app" / "build_info.json"
    if info.is_file():
        d = json.loads(info.read_text(encoding="utf-8"))
        (folder / "版本.txt").write_text(f"版本：{d.get('version')}\n提交：{d.get('commit')}\n日期：{d.get('date')}\n", encoding="utf-8")

    if name.startswith("windows"):
        archive = out / f"fault-assistant-{name}.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
            for p in folder.rglob("*"):
                z.write(p, p.relative_to(out))
    else:
        archive = out / f"fault-assistant-{name}.tar.gz"
        with tarfile.open(archive, "w:gz") as t:
            t.add(folder, arcname=folder.name)  # keeps the executable bit
    print(f"built {archive} ({archive.stat().st_size // 1024} KB)")
    print(f"folder {folder}")


if __name__ == "__main__":
    main()

