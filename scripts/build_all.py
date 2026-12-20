#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一条命令完成全部流程：构建 AppImage → 以它为基础生成 deb → 校验 deb。

┌─ What : 依次调用 build_appimage.py、appimage_to_deb.py、verify_deb.py，任何一步失败即停止。
│ Why  : 三个脚本的参数和前后依赖（deb 要用刚构建出来的那个 AppImage）由这里串起来，
│         使用者不必记住顺序和文件名。
│ Who  : 维护者；日常出包用这一个命令即可。
│ When : 需要出新包时。
│ Where: 产物都在 dist/。
│ How  : 伪代码：
│         1. build_appimage.py <透传的选项>
│         2. 取 dist/ 下最新的 .AppImage
│         3. appimage_to_deb.py <AppImage>
│         4. verify_deb.py <deb> <AppImage>（--no-verify-deb 跳过）
"""

import argparse
import subprocess
import sys
from pathlib import Path

from common import DIST_DIR, die, log

SCRIPTS_DIR = Path(__file__).resolve().parent


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="构建 ZCodium 的 AppImage 和 deb（面向 UOS V20，内置 Node）。")
    parser.add_argument("--skip-typecheck", action="store_true", help="构建时跳过全仓库类型检查")
    parser.add_argument("--no-install", action="store_true", help="构建时不安装依赖")
    parser.add_argument("--no-patch", action="store_true", help="构建时不应用补丁")
    parser.add_argument("--no-scan", action="store_true", help="构建后不解压产物做兼容性扫描")
    parser.add_argument("--allow-elf-over", action="store_true", help="有 ELF 文件超过 glibc 2.28 时只告警")
    parser.add_argument("--no-verify-deb", action="store_true", help="不校验生成的 deb")
    parser.add_argument("--revision", help="deb 版本号后的修订号（默认 uos1）")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    build_command = [sys.executable, str(SCRIPTS_DIR / "build_appimage.py")]
    for flag in ("skip_typecheck", "no_install", "no_patch", "no_scan", "allow_elf_over"):
        if getattr(args, flag):
            build_command.append("--" + flag.replace("_", "-"))
    log("========== 第 1 步：构建 AppImage ==========")
    if subprocess.run(build_command).returncode != 0:
        die("构建 AppImage 失败")

    appimages = sorted(DIST_DIR.glob("*.AppImage"), key=lambda path: path.stat().st_mtime, reverse=True)
    if not appimages:
        die(f"{DIST_DIR} 下没有 AppImage")
    appimage = appimages[0]

    log("========== 第 2 步：以 AppImage 为基础生成 deb ==========")
    deb_command = [sys.executable, str(SCRIPTS_DIR / "appimage_to_deb.py"), str(appimage)]
    if args.revision:
        deb_command += ["--revision", args.revision]
    if subprocess.run(deb_command).returncode != 0:
        die("生成 deb 失败")
    debs = sorted(DIST_DIR.glob("zcodium_*.deb"), key=lambda path: path.stat().st_mtime, reverse=True)
    if not debs or debs[0].stat().st_mtime < appimage.stat().st_mtime:
        die(f"{DIST_DIR} 下找不到刚生成的 deb")
    deb = debs[0]

    if not args.no_verify_deb:
        log("========== 第 3 步：校验 deb ==========")
        if subprocess.run([sys.executable, str(SCRIPTS_DIR / "verify_deb.py"), str(deb), str(appimage)]).returncode != 0:
            die("deb 校验未通过")
    for path in (DIST_DIR / "SHA256SUMS", appimage, deb):
        log(f"产物：{path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
