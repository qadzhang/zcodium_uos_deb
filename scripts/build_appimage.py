#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""构建 ZCodium 桌面端的 Linux x64 AppImage（随包内置独立 Node）。

┌─ What : 应用补丁 → 准备内置 Node → 安装依赖 → 类型检查 → 上游打包命令（只出 AppImage）→ 收集产物
│         → 解压产物做兼容性扫描。一条命令完成。
│ Why  : 目标系统 UOS V20 没有 Node、glibc 是 2.28。本脚本把“补丁 + 内置 Node + 只出 AppImage”这几件事
│         固定成可重复的流程，任何人拿到本项目都能在干净的机器上得到同一个包。
│ Who  : 维护者；也可以由自动化调用。
│ When : 第一次构建、改了补丁或上游更新之后。
│ Where: 产物在 dist/；下载缓存在 cache/；中间产物在上游默认位置（源码目录 packages/desktop/dist 等）。
│ How  : 伪代码：
│         1. 源码目录、Node、pnpm 就绪（common.toolchain_env）
│         2. 应用 patches/（已应用的会跳过）—— 除非 --no-patch
│         3. 下载并校验 Node 压缩包，解压到 cache/
│         4. pnpm install --frozen-lockfile —— 除非 --no-install（锁文件与补丁一致才装得上）
│         5. pnpm typecheck —— 上游 CI 在打包前的同一步；除非 --skip-typecheck
│         6. pnpm bundle:desktop -- --os linux --arch x64
│            环境变量：ZCODIUM_LINUX_TARGETS=AppImage（不出 deb/rpm/pacman）、
│                      ZCODIUM_BUNDLED_NODE_DIR=<解压后的 Node 目录>
│         7. 把 packages/desktop/dist 下最新的 .AppImage 复制到 dist/，写 SHA256SUMS
│         8. 解压 AppImage：核对包内 Node 的版本，检索官方 ZCode 的名字（有则失败），ELF 兼容性扫描
│            （glibc 2.28 / GLIBCXX 3.4.25）
"""

import argparse
import os
import re
import shutil
import sys
import time
from pathlib import Path

from common import (
    BUNDLED_NODE_DIR,
    CACHE_DIR,
    DIST_DIR,
    NODE_VERSION,
    SOURCE_DIR,
    app_version,
    build_environment,
    die,
    ensure_bundled_node,
    log,
    require_source,
    run,
    warn,
    write_checksums,
)

sys.path.insert(0, str(Path(__file__).resolve().parent))
import scan_elf_compat  # noqa: E402  （同目录模块，便于直接运行脚本）

APPLY_PATCHES = Path(__file__).resolve().parent / "apply_patches.py"
VERIFY_DIR = CACHE_DIR / "verify-appimage"
# UOS V20（Debian 10 基座）的上限。
ELF_LIMITS = {"glibc": (2, 28), "glibcxx": (3, 4, 25), "cxxabi": (1, 3, 11)}
# 官方 ZCode 在系统层面用的名字。ZCodium 与它是系统里完全不同的两个产品，自己的名字全部带 zcodium；产物里只要
# 出现下面这些，就会和官方 ZCode 共用名字——说明有一块没有按改名后的源码重新构建，或者改名有遗漏。
# 每项是（类别, 匹配的正则），出现即判失败。
OFFICIAL_NAME_PATTERNS = (
    ("环境变量名 ZCODE_XXX", re.compile(rb"\bZCODE_[A-Z0-9_]{2,}")),
    ("深链协议 zcode://", re.compile(rb"\bzcode://")),
    ("菜单项与图标文件名 zcode.desktop / zcode.png", re.compile(rb"\bzcode\.(?:desktop|png)\b")),
    ("用户数据目录 .config/ZCode", re.compile(rb"\.config[/\\]ZCode(?![\w-])")),
)
# 目录名 .zcode（项目级配置目录、用户级数据目录）。本应用自己的目录已全部改名为 .zcodium，产物里它只应该出现在
# “有意读取官方旧数据”的少数文件里：数据根迁移（主程序里的旧目录名常量）和恢复旧会话的插件。出现在别的文件里就是
# 一处遗漏——曾经因此让“恢复旧会话”的写入目标留在了官方 ZCode 的数据库上。
LEGACY_DIR_PATTERN = re.compile(rb"(?<![\w)\].])\.zcode(?![-.\w])")
LEGACY_DIR_ALLOWED_FILES = ("resources/app.asar", "resources/glm/zcode.cjs")
LEGACY_DIR_ALLOWED_PREFIXES = ("resources/glm/packages/restore-legacy-sessions-plugin/",)
# 不参与检索的文件：Chromium 资源包、图片、字体、source map 不可能承载应用自己的名字，而且体积很大。
NAME_SCAN_SKIPPED_SUFFIXES = (
    ".pak", ".bin", ".png", ".jpg", ".gif", ".ico", ".icns", ".woff", ".woff2", ".ttf", ".map", ".dat", ".wasm",
)


def scan_official_names(root: Path) -> tuple:
    """在解压后的产物里查找官方 ZCode 的名字，返回 (硬性命中, 遗漏的旧目录名, 允许的旧目录名)。

    ┌─ What : 逐个读取产物里的文本类文件，按 OFFICIAL_NAME_PATTERNS 找官方的名字，按 LEGACY_DIR_PATTERN 找旧目录名 .zcode。
    │         硬性命中是 [(类别, 相对路径, [出现的名字, …]), …]；两类旧目录名命中都是 [(相对路径, 出现次数), …]。
    │ Why  : “ZCodium 不与官方 ZCode 同名”不能只靠人读源码来保证：这次改名涉及上千个文件、跨越桌面包和 Agent 包
    │         两条构建链，任何一处沿用了旧的处理产物、任何一处改名有遗漏，都会让官方的名字悄悄回到包里。在最终
    │         产物上检索，是不依赖“构建过程是否正确”的证据。旧目录名不能一刀切地判失败（读取官方旧数据的功能
    │         确实需要它），所以改成“只允许出现在已知的几个文件里”，别的文件一出现就是遗漏。
    │ Who  : verify_appimage。
    │ When : 每次构建结束、解压产物之后。
    │ Where: 解压目录（squashfs-root）下的全部普通文件；符号链接不跟。
    │ How  : 伪代码：
    │         1. 遍历全部普通文件，跳过 NAME_SCAN_SKIPPED_SUFFIXES 列出的二进制资源
    │         2. 读入字节；对每个官方名字模式找匹配，有就记一条硬性命中
    │         3. 找旧目录名 .zcode；有命中时看文件是否在允许清单里：不在 → 记为遗漏，在 → 记为允许
    """
    hard, leaked, allowed = [], [], []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink() or path.suffix.lower() in NAME_SCAN_SKIPPED_SUFFIXES:
            continue
        data = path.read_bytes()
        relative = path.relative_to(root).as_posix()
        for label, pattern in OFFICIAL_NAME_PATTERNS:
            found = sorted({match.group(0).decode("ascii", "replace") for match in pattern.finditer(data)})
            if found:
                hard.append((label, relative, found))
        legacy_count = len(LEGACY_DIR_PATTERN.findall(data))
        if legacy_count:
            if relative.startswith(LEGACY_DIR_ALLOWED_FILES + LEGACY_DIR_ALLOWED_PREFIXES):
                allowed.append((relative, legacy_count))
            else:
                leaked.append((relative, legacy_count))
    return hard, leaked, allowed


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="构建 ZCodium 的 Linux x64 AppImage（内置 Node）。")
    parser.add_argument("--no-patch", action="store_true", help="不应用补丁（源码里已经应用过）")
    parser.add_argument("--no-install", action="store_true", help="不安装依赖（依赖已经装好时节省时间）")
    parser.add_argument("--skip-typecheck", action="store_true", help="跳过全仓库类型检查")
    parser.add_argument("--no-scan", action="store_true", help="不做产物解压与兼容性扫描")
    parser.add_argument("--allow-elf-over", action="store_true", help="有 ELF 文件超过上限时也只警告，不让构建失败")
    parser.add_argument("--allow-legacy-names", action="store_true", help="产物里检出官方 ZCode 的名字时也只警告")
    return parser.parse_args(argv)


def find_appimage() -> Path:
    """上游打包命令的产物：packages/desktop/dist 下最新的 .AppImage。"""
    dist_dir = SOURCE_DIR / "packages" / "desktop" / "dist"
    candidates = sorted(dist_dir.glob("*.AppImage"), key=lambda path: path.stat().st_mtime, reverse=True)
    if not candidates:
        die(f"打包命令结束后 {dist_dir} 下没有 .AppImage")
    return candidates[0]


def verify_appimage(appimage: Path, allow_over: bool, allow_legacy_names: bool = False) -> None:
    """解压产物，核对内置 Node，检查变量名，并做依赖兼容性扫描。

    ┌─ What : 用 AppImage 自带的运行时把它解压到 cache/verify-appimage，然后
    │         ① 运行 resources/node/bin/node --version；② 在产物里检索官方 ZCode 的名字；③ 扫描全部 ELF 文件的
    │         符号版本需求与系统库依赖。
    │ Why  : 打包成功只说明包生成了。内置 Node 是否真的进了包、包里有没有 glibc 2.28 加载不了的文件、
    │         有没有残留的官方名字，都要在构建机上机械地核对，而不是等装到 UOS 上才发现。
    │ Who  : main 在打包之后调用。
    │ When : 每次构建结束。
    │ Where: 解压目录用完即删（约 1 GB）。
    │ How  : 伪代码：
    │         1. 清掉旧的解压目录；AppImage --appimage-extract
    │         2. node --version 必须等于 NODE_VERSION
    │         3. scan_official_names：有官方名字，或旧目录名出现在允许清单之外的文件里 → allow_legacy_names
    │            为假时 die；允许清单之内的旧目录名只打印出来供人工复核
    │         4. scan_elf_compat.scan_tree → build_report；超限或缺必须的系统库 → allow_over 为假时 die
    │         5. 打印摘要
    """
    if VERIFY_DIR.exists():
        shutil.rmtree(VERIFY_DIR)
    VERIFY_DIR.mkdir(parents=True)
    appimage.chmod(0o755)
    log("解压 AppImage 做兼容性扫描")
    run([appimage, "--appimage-extract"], cwd=VERIFY_DIR, check=False, capture=True)
    root = VERIFY_DIR / "squashfs-root"
    if not root.is_dir():
        die("AppImage 解压失败（没有生成 squashfs-root）")
    node_binary = root / "resources" / "node" / "bin" / "node"
    if not node_binary.is_file():
        shutil.rmtree(VERIFY_DIR, ignore_errors=True)
        die(f"包里没有内置的 Node：{node_binary}")
    version = run([node_binary, "--version"], check=False, capture=True).stdout.strip()
    if version != f"v{NODE_VERSION}":
        shutil.rmtree(VERIFY_DIR, ignore_errors=True)
        die(f"包内 Node 版本不对：{version}（应为 v{NODE_VERSION}）")
    log(f"包内 Node：{version}")

    # 官方 ZCode 的名字：必须一个都没有；旧目录名只允许出现在读取官方旧数据的文件里。
    log("在产物里检索官方 ZCode 的名字（变量名、深链协议、菜单项与图标、用户数据目录、旧目录名）")
    hard_hits, leaked_dirs, allowed_dirs = scan_official_names(root)
    problems = []
    if hard_hits:
        by_label = {}
        for label, relative, found in hard_hits:
            by_label.setdefault(label, []).append(f"{relative}（{'、'.join(found[:3])}{'…' if len(found) > 3 else ''}）")
        for label, items in by_label.items():
            problems.append(f"{label}：{len(items)} 个文件，例如 {items[0]}")
    if leaked_dirs:
        problems.append(
            "旧目录名 .zcode 出现在读取官方旧数据的文件之外："
            + "、".join(f"{relative}（{count} 处）" for relative, count in leaked_dirs[:6])
        )
    if problems:
        message = "产物里有与官方 ZCode 相同的名字，发出去会和它共用这些名字：\n  " + "\n  ".join(problems)
        if allow_legacy_names:
            warn(message)
        else:
            shutil.rmtree(VERIFY_DIR, ignore_errors=True)
            die(message + "\n先在源码里把它改成 ZCodium 自己的名字（机械改名见 scripts/mechanical_rewrites.py）；确认不影响时用 --allow-legacy-names 只告警。")
    log("产物里没有与官方 ZCode 相同的变量名、深链协议、菜单项与图标、用户数据目录")
    if allowed_dirs:
        log("旧目录名 .zcode 只出现在读取官方旧数据的文件里（供人工复核）：" + "、".join(f"{p}（{n} 处）" for p, n in allowed_dirs))

    report = scan_elf_compat.build_report(scan_elf_compat.scan_tree(str(root)), ELF_LIMITS, scan_elf_compat.load_system_sonames())
    scan_elf_compat.print_report(str(root), report, verbose=False)
    exceeding = report["exceeding"]
    required_missing, optional_missing = scan_elf_compat.split_missing(report, str(root))
    shutil.rmtree(VERIFY_DIR, ignore_errors=True)
    if optional_missing:
        # 只有包内自带的托盘/通知辅助库需要的库：目标桌面不一定有，Electron 会走别的回退路径，不影响主功能。
        warn(
            f"以下系统库不在 UOS V20 桌面清单里，只影响托盘/通知辅助库（不影响启动）："
            + "、".join(optional_missing)
        )
    if required_missing:
        names = "、".join(required_missing)
        message = f"有 {len(required_missing)} 个系统库不在 UOS V20 桌面的库清单里，应用会因缺库起不来：{names}"
        if allow_over:
            warn(message)
        else:
            die(message + "\n目标系统确实有这些库时，把它们加进 scripts/data/uos-v20-desktop-sonames.txt。")
    if exceeding:
        names = "\n  ".join(
            f"{item['path'].split('squashfs-root/')[-1]}（{'、'.join(f'{k} {v}' for k, v in item['over'].items())}）"
            for item in exceeding
        )
        message = f"有 {len(exceeding)} 个文件在 UOS V20（glibc 2.28）上无法加载：\n  {names}"
        if allow_over:
            warn(message)
        else:
            die(message + "\n这是 UOS 兼容性的硬性问题；确认可以接受时用 --allow-elf-over 只告警。")


def main(argv=None) -> int:
    args = parse_args(argv)
    started = time.time()
    require_source()
    DIST_DIR.mkdir(parents=True, exist_ok=True)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    env = build_environment()
    log(f"模式：应用补丁={not args.no_patch} 安装依赖={not args.no_install} 类型检查={not args.skip_typecheck} 扫描={not args.no_scan}")

    # 1. 补丁
    if not args.no_patch:
        run([sys.executable, APPLY_PATCHES], env=env)

    # 2. 内置 Node
    ensure_bundled_node()
    log(f"内置 Node v{NODE_VERSION}：{BUNDLED_NODE_DIR}")

    # 3. 依赖
    if not args.no_install:
        log("阶段：安装依赖（首次需要下载依赖与 Electron，之后走缓存）")
        run(["pnpm", "install", "--frozen-lockfile", "--registry", env["npm_config_registry"]], cwd=SOURCE_DIR, env=env)

    # 4. 类型检查（与上游 CI 相同：打包前的全仓库 tsc -b）
    if not args.skip_typecheck:
        log("阶段：类型检查")
        run(["pnpm", "typecheck"], cwd=SOURCE_DIR, env=env)

    # 5. 打包
    log("阶段：打包（pnpm bundle:desktop -- --os linux --arch x64，只出 AppImage）")
    packaging_env = dict(env)
    packaging_env.update(
        {
            "ZCODIUM_TARGET_OS": "linux",
            "ZCODIUM_TARGET_ARCH": "x64",
            # 构建机没有 rpmbuild / bsdtar 时 rpm 与 pacman 无法产出；deb 由本项目以 AppImage 为基础另行生成。
            "ZCODIUM_LINUX_TARGETS": "AppImage",
            "ZCODIUM_BUNDLED_NODE_DIR": str(BUNDLED_NODE_DIR),
        }
    )
    run(["pnpm", "bundle:desktop", "--", "--os", "linux", "--arch", "x64"], cwd=SOURCE_DIR, env=packaging_env)

    # 6. 收集
    appimage = find_appimage()
    target = DIST_DIR / appimage.name
    shutil.copy2(appimage, target)
    checksum_file = write_checksums()
    log(f"产物：{target}（{target.stat().st_size:,} 字节）")
    log(f"校验值：{checksum_file}")

    # 7. 验证
    if not args.no_scan:
        verify_appimage(target, args.allow_elf_over, args.allow_legacy_names)
    log(f"完成，用时 {time.time() - started:.0f} 秒")
    return 0


if __name__ == "__main__":
    sys.exit(main())
