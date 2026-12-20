#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把一个 ZCodium AppImage 转成 deb 安装包。

┌─ What : 解压 AppImage，把解压出来的整棵目录树原样放进软件包的 /opt/zcodium/，再加上系统接入点
│         （命令、应用菜单项、图标、版权说明）和维护脚本，用 dpkg-deb 打包。
│ Why  : UOS 上用户习惯双击 deb 安装。deb 装的就是 AppImage 解压后的文件，应用文件一个字节不改，
│         所以装好后的行为和 AppImage 完全一致，启动走的也是同一个 AppRun（只多一个设 APPDIR 的入口脚本）。
│ Who  : 维护者；build_all.py 会在构建 AppImage 之后自动调用。
│ When : 拿到 AppImage 之后。
│ Where: 产物默认写到 dist/；中间文件在系统临时目录，用完即删。
│ How  : 伪代码：
│         1. 用 AppImage 自带的运行时解压它（等同 --appimage-extract）
│         2. 从内嵌的菜单项读版本号（X-AppImage-Version）和注释；图标取 AppDir 里现成的各尺寸 PNG
│         3. 组装软件包根目录：
│            opt/zcodium/            ← 解压出的全部文件（含内置 Node、Electron 及各自的许可文件）
│            usr/bin/zcodium         启动脚本：设好 APPDIR 再执行 opt/zcodium/AppRun，参数原样转交
│                                       （原因见 LAUNCHER）
│            usr/share/applications/zcodium.desktop（Exec 从 AppRun 改写成 zcodium）
│            usr/share/icons/hicolor/<尺寸>/apps/zcodium.png
│            usr/share/doc/zcodium/copyright、LICENSE、LICENSE-APACHE
│            DEBIAN/control、postinst、postrm、md5sums
│            最后把全部目录的权限还原成 755（见 normalize_modes）
│         4. dpkg-deb --root-owner-group -Zxz -z1 打包（xz 级别 1：老机器解压内存占用小）
│         5. 产物在 dist/ 下时重写 dist/SHA256SUMS
"""

import argparse
import hashlib
import os
import shutil
import sys
import tempfile
from pathlib import Path

from common import DIST_DIR, SOURCE_DIR, die, log, write_checksums

NAME = "zcodium"
# 版本号后面的修订号（Debian 版本里最后一个连字符之后的部分）。带 uos 字样便于和上游官方 deb 区分；
# 它比上游同版本号（没有修订号）的 deb “更新”，可以直接覆盖安装。
DEFAULT_REVISION = "uos1"
DEFAULT_MAINTAINER = "ZCodium UOS build <zcodium-uos@localhost>"
# 只声明任何 glibc 系统都有的基础包。libc6 的下限写成 2.28，过老的系统安装时会得到明确提示，
# 而不是装上之后莫名退出。GTK、NSS 等界面库不写进依赖：正常桌面本来就有，写死了反而会在
# 包名不同的系统上装不上（UOS V20 的基座 Debian 10 就没有 libcrypt1 这个包名）。
DEPENDS = "libc6 (>= 2.28), libgcc-s1 | libgcc1, libstdc++6"

COPYRIGHT = f"""ZCodium (UOS V20 build)

ZCodium is an independent audit fork of ZCode. First-party code is licensed under
the MIT license (see LICENSE); upstream code from zai-org/ZCode is licensed under
the Apache License 2.0 (see LICENSE-APACHE). Third-party component notices ship
with the application in /opt/{NAME}/resources/THIRD-PARTY-NOTICES.md.

This package also contains the unmodified contents of the ZCodium AppImage,
including Electron (MIT; see LICENSE.electron.txt and LICENSES.chromium.html) and
Node.js (MIT; see resources/node/LICENSE), all under /opt/{NAME}/.
"""

# deb 的命令入口 /usr/bin/zcodium。不用符号链接直接指向 AppRun：AppRun 是靠“第一个参数”在上级目录里
# 定位应用目录的（-e "$path/$1"），不带参数时恰好能找到，带参数时（菜单项里固定有 --no-sandbox，打开链接
# 时还有 URL）会一路找到根目录之外，得到空的 APPDIR，随后去执行 /zcodium 而失败。AppImage 运行时启动
# AppRun 之前会设好 APPDIR，这里做同样的事，再把参数原样转交——启动路径与 AppImage 完全一致。
# 应用目录相对本脚本自己的位置解析（/usr/bin 的上两级下的 opt/zcodium），不写死绝对路径。
# 参数原样转交：菜单项启动时自带 --no-sandbox（上游如此，官方 ZCode 的 AppImage 菜单项也一样）；
# 命令行里用什么参数由调用方决定，这里不替人加。
LAUNCHER = """#!/bin/sh
set -e

self="$0"
# 有的启动器传入的是不带路径的命令名，这时到 PATH 里找出本脚本的位置。
case "$self" in
  */*) ;;
  *) self="$(command -v "$self")" ;;
esac
APPDIR="$(cd "$(dirname "$(readlink -f "$self")")/../../opt/{name}" && pwd)"
export APPDIR
exec "$APPDIR/AppRun" "$@"
"""

# 安装后、卸载后的脚本：只做一件事——菜单数据库和图标缓存随本包变化，刷新一次。命令不存在时静默跳过。
MAINTAINER_SCRIPT = """#!/bin/sh
set -e

case "$1" in
  {action})
    if command -v update-desktop-database >/dev/null 2>&1; then
      update-desktop-database -q || true
    fi
    if command -v gtk-update-icon-cache >/dev/null 2>&1; then
      gtk-update-icon-cache -f -t /usr/share/icons/hicolor >/dev/null 2>&1 || true
    fi
    ;;
esac
exit 0
"""


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="把 ZCodium AppImage 转成 deb。")
    parser.add_argument("appimage", help="要转换的 .AppImage 文件")
    parser.add_argument("output", nargs="?", help="输出的 .deb 文件（默认 dist/zcodium_<版本>-<修订号>_amd64.deb）")
    parser.add_argument(
        "--revision",
        default=os.environ.get("ZCODIUM_DEB_REVISION", DEFAULT_REVISION),
        help="版本号后的修订号（默认 %(default)s）",
    )
    parser.add_argument(
        "--maintainer",
        default=os.environ.get("ZCODIUM_DEB_MAINTAINER", DEFAULT_MAINTAINER),
        help="维护者，格式“姓名 <邮箱>”",
    )
    return parser.parse_args(argv)


def md5_of(path: Path) -> str:
    """文件内容的 MD5（Debian 的 md5sums 清单用的就是 MD5）。"""
    digest = hashlib.md5()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_desktop_entry(app_dir: Path) -> tuple:
    """读 AppDir 里的菜单项：返回 (菜单项文件, 版本号, 注释)。

    ┌─ What : 找到 AppDir 顶层的 .desktop 文件并解析成键值表。
    │ Why  : deb 的版本号必须与 AppImage 里的一致；从内嵌菜单项的 X-AppImage-Version 读取最可靠。
    │ Who  : main。
    │ When : 解压之后。
    │ Where: AppDir 顶层。
    │ How  : 伪代码：
    │         1. 顶层恰好一个 .desktop 文件，否则报错
    │         2. 逐行按“键=值”解析（忽略节名行）
    │         3. 没有 X-AppImage-Version → 报错
    """
    candidates = sorted(app_dir.glob("*.desktop"))
    if len(candidates) != 1:
        die(f"AppDir 里应当恰好有一个 .desktop 文件，实际找到：{[path.name for path in candidates]}")
    values = {}
    for line in candidates[0].read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.startswith("["):
            key, value = line.split("=", 1)
            values[key] = value
    version = values.get("X-AppImage-Version", "").strip()
    if not version:
        die(f"{candidates[0].name} 里没有 X-AppImage-Version，无法确定版本号")
    return candidates[0], version, values.get("Comment", "").strip()


def install_icons(app_dir: Path, root: Path, icon_name: str) -> int:
    """把 AppDir 里现成的各尺寸图标原样复制进软件包的 hicolor 目录，返回尺寸个数。

    ┌─ What : 复制 usr/share/icons/hicolor/<尺寸>/apps/<图标名>.png，并把文件名改成软件包名。
    │ Why  : electron-builder 已经在 AppDir 里放好了全套尺寸的 PNG，直接用即可，不需要 ImageMagick 再缩放。
    │ Who  : main。
    │ When : 组装软件包根目录时。
    │ Where: 目标是 usr/share/icons/hicolor/<尺寸>/apps/zcodium.png。
    │ How  : 逐个匹配、复制；一个都没找到则由调用方报错。
    """
    installed = 0
    for png in sorted((app_dir / "usr" / "share" / "icons" / "hicolor").glob(f"*/apps/{icon_name}.png")):
        target = root / "usr" / "share" / "icons" / "hicolor" / png.parent.parent.name / "apps" / f"{NAME}.png"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(png, target)
        installed += 1
    return installed


def apparent_size_kib(*trees: Path) -> int:
    """目录树里全部普通文件的大小之和（KiB）。

    用文件实际大小而不是磁盘占用：预分配空间的文件系统（XFS）会让刚解压的文件看起来比实际大，
    Installed-Size 就会虚高。"""
    total = 0
    for tree in trees:
        for path in tree.rglob("*"):
            if path.is_file() and not path.is_symlink():
                total += path.stat().st_size
    return total // 1024


def write_md5sums(root: Path) -> int:
    """生成 DEBIAN/md5sums：DEBIAN 目录以外的全部普通文件，每行“<md5>  <相对路径>”。返回条目数。"""
    entries = []
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if "DEBIAN" in relative.parts or path.is_symlink() or not path.is_file():
            continue
        entries.append(f"{md5_of(path)}  {relative.as_posix()}\n")
    (root / "DEBIAN" / "md5sums").write_text("".join(entries), encoding="utf-8")
    return len(entries)


def normalize_modes(root: Path) -> int:
    """把软件包根目录下全部目录改成 755，返回目录个数。

    ┌─ What : 对 root 下的每个目录（含 root 自身）执行 chmod 0o755。
    │ Why  : AppImage 运行时的 --appimage-extract 建目录时一律用 0700，不还原 squashfs 里记录的权限
    │         （文件权限是对的，只有目录不对）。AppImage 运行时按用户身份挂载，所以 AppImage 本身没事；
    │         但 deb 装到系统上后这些目录属于 root，普通用户进不了 /opt/zcodium，应用根本起不来。
    │         用 FUSE 挂载实测过：包内全部目录在 squashfs 里都是 755。统一改回 755 不改变任何原意，
    │         也让结果不取决于调用者的 umask。
    │ Who  : main，组装完软件包根目录之后。
    │ When : 每次生成 deb。
    │ Where: 只动临时目录里的软件包根目录。
    │ How  : 伪代码：遍历全部目录（含根）→ chmod 0o755 → 返回目录个数
    """
    directories = [path for path in root.rglob("*") if path.is_dir() and not path.is_symlink()]
    for directory in [*directories, root]:
        directory.chmod(0o755)
    return len(directories)


def main(argv=None) -> int:
    args = parse_args(argv)
    if not shutil.which("dpkg-deb"):
        die("需要 dpkg-deb（Debian/Ubuntu 系的 dpkg 包），当前系统上没有安装")
    appimage = Path(args.appimage).expanduser().resolve()
    if not appimage.is_file() or appimage.suffix != ".AppImage":
        die(f"不是 AppImage 文件：{appimage}")
    appimage.chmod(0o755)
    # 本脚本自己建的文件用固定权限，不随调用者的 umask 变化。
    os.umask(0o022)

    work = Path(tempfile.mkdtemp(prefix="zcodium-appimage-to-deb-"))
    try:
        # 1. 解压。
        run_quiet([appimage, "--appimage-extract"], work)
        app_dir = work / "squashfs-root"
        if not (app_dir / "AppRun").is_file():
            die("AppImage 解压失败（没有 AppRun）")
        desktop, version, comment = read_desktop_entry(app_dir)
        output = (
            Path(args.output).expanduser().resolve()
            if args.output
            else DIST_DIR / f"{NAME}_{version}-{args.revision}_amd64.deb"
        )

        # 2. 组装软件包根目录。
        root = work / "root"
        for relative in ("opt", "usr/bin", "usr/share/applications", f"usr/share/doc/{NAME}", "DEBIAN"):
            (root / relative).mkdir(parents=True, exist_ok=True)
        shutil.move(str(app_dir), str(root / "opt" / NAME))
        app_root = root / "opt" / NAME
        launcher = root / "usr" / "bin" / NAME
        launcher.write_text(LAUNCHER.format(name=NAME), encoding="utf-8")
        launcher.chmod(0o755)

        desktop_lines = []
        for line in (app_root / desktop.name).read_text(encoding="utf-8").splitlines():
            if line.startswith("X-AppImage-Version="):
                continue
            if line.startswith("Exec=AppRun"):
                line = line.replace("Exec=AppRun", f"Exec={NAME}", 1)
            if line.startswith("Icon="):
                line = f"Icon={NAME}"
            desktop_lines.append(line)
        (root / "usr" / "share" / "applications" / f"{NAME}.desktop").write_text(
            "\n".join(desktop_lines) + "\n", encoding="utf-8"
        )
        icon_count = install_icons(app_root, root, desktop.stem)
        if icon_count == 0:
            die(f"AppDir 里没有找到图标（{desktop.stem}.png）")

        doc_dir = root / "usr" / "share" / "doc" / NAME
        doc_dir.joinpath("copyright").write_text(COPYRIGHT, encoding="utf-8")
        # 项目自身的两份许可证原文不在 AppImage 里，从源码目录复制。
        for license_name in ("LICENSE", "LICENSE-APACHE"):
            license_path = SOURCE_DIR / license_name
            if license_path.is_file():
                shutil.copy2(license_path, doc_dir / license_name)

        # 3. 控制信息与维护脚本。
        installed_kib = apparent_size_kib(root / "opt", root / "usr")
        control = f"""Package: {NAME}
Version: {version}-{args.revision}
Architecture: amd64
Maintainer: {args.maintainer}
Installed-Size: {installed_kib}
Depends: {DEPENDS}
Section: devel
Priority: optional
Description: {comment or "ZCodium desktop application"}
 The contents of the ZCodium AppImage with a bundled Node.js runtime, installed
 unchanged under /opt/{NAME}. Built for UOS V20 (glibc 2.28).
"""
        (root / "DEBIAN" / "control").write_text(control, encoding="utf-8")
        for script, action in (("postinst", "configure"), ("postrm", "remove|purge")):
            path = root / "DEBIAN" / script
            path.write_text(MAINTAINER_SCRIPT.format(action=action), encoding="utf-8")
            path.chmod(0o755)
        md5_count = write_md5sums(root)
        directory_count = normalize_modes(root)

        # 4. 打包。
        output.parent.mkdir(parents=True, exist_ok=True)
        run_quiet(["dpkg-deb", "--root-owner-group", "-Zxz", "-z1", "--uniform-compression", "-b", str(root), str(output)])
        log(
            f"已生成 {output}（{output.stat().st_size:,} 字节；安装后 {installed_kib:,} KiB；"
            f"校验清单 {md5_count} 条；图标 {icon_count} 个尺寸；目录 {directory_count} 个均为 755）"
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)

    if output.parent == DIST_DIR:
        log(f"校验值清单已更新：{write_checksums()}")
    return 0


def run_quiet(command: list, cwd: Path = None) -> None:
    """执行一条外部命令，失败时带着输出报错。输出不逐行转发（解压命令会打印上千行）。"""
    import subprocess

    result = subprocess.run(
        [str(part) for part in command],
        cwd=str(cwd) if cwd else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        tail = "\n".join(result.stdout.splitlines()[-20:])
        die(f"命令失败（退出码 {result.returncode}）：{' '.join(str(part) for part in command)}\n{tail}")


if __name__ == "__main__":
    sys.exit(main())
