#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""校验一个由 appimage_to_deb.py 生成的 deb。

┌─ What : 解包 deb、重新解压生成它的 AppImage，然后做八项检查，任何一项不过都以非零状态退出：
│           1. 包内全部文件归属 root，没有 setuid、setgid、粘滞位
│           2. md5sums 校验清单与包内文件全部吻合
│           3. /opt/zcodium 下的应用文件与 AppImage 解压结果逐文件一致（内容和链接目标）
│           4. 命令入口 /usr/bin/zcodium 是启动脚本：能算出正确的应用目录并把参数原样转交给 AppRun
│              （用假的 AppRun 验证机制，不启动真正的应用）│           5. 菜单项存在，Exec 指向命令名；名字、图标、窗口类名都是 ZCodium；只注册 zcodium:// 协议
│           6. 包内的 Node 可以运行，版本与本项目内置的版本一致
│           7. 依赖兼容性：没有文件超过 UOS V20 的 glibc 2.28 / GLIBCXX 3.4.25；所需的系统库都在
│              UOS V20 桌面的库清单里（只有托盘/通知辅助库才需要的库不算）
│           8. 普通用户可用：目录对其他用户可读可进入，文件可读，可执行文件对其他用户也可执行
│ Why  : deb 是最终交付物。“应用文件与 AppImage 一个字节不差”“在 glibc 2.28 上加载得了”是本项目的两条承诺，
│         必须由脚本机械地核对，不能靠人看。第 8 项针对的是另一类问题：装到系统上后文件属于 root，
│         而应用是普通用户启动的；前面的检查都以文件所有者身份进行，看不出“其他用户进不了目录”这种错。
│ Who  : 维护者；build_all.py 在生成 deb 之后自动调用。
│ When : 生成 deb 之后。
│ Where: 工作目录默认 cache/verify-deb（约 3 GB 临时空间），结束时删除。
│ How  : 伪代码：
│         1. dpkg-deb -x / -e 解包；AppImage --appimage-extract 解压
│         2. 逐项检查，打印 通过 / 失败
│         3. 汇总失败数，决定退出码
"""

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from common import CACHE_DIR, NODE_VERSION, die, log

sys.path.insert(0, str(Path(__file__).resolve().parent))
import scan_elf_compat  # noqa: E402  （同目录模块，便于直接运行脚本）

NAME = "zcodium"
ELF_LIMITS = {"glibc": (2, 28), "glibcxx": (3, 4, 25), "cxxabi": (1, 3, 11)}
LISTING_PATTERN = re.compile(r"^(?P<mode>\S+)\s+(?P<owner>\S+)\s+(?P<size>\d+)\s+\S+\s+\S+\s+(?P<path>.*)$")


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="校验 ZCodium 的 deb。")
    parser.add_argument("deb", help="要校验的 .deb")
    parser.add_argument("appimage", help="生成它的 .AppImage")
    parser.add_argument("--work", help="工作目录（默认 cache/verify-deb，会先清空）")
    return parser.parse_args(argv)


def capture(command: list, cwd: Path = None, env: dict = None) -> subprocess.CompletedProcess:
    """执行命令并收集合并后的输出；编码错误按“替换”处理。给了 env 时用替换后的环境变量（只给 PATH 时也是）。"""
    return subprocess.run(
        [str(part) for part in command],
        cwd=str(cwd) if cwd else None,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def hash_tree(root: Path) -> tuple:
    """目录树的摘要：全部普通文件和符号链接，按路径排序，逐项记录类型、内容摘要（或链接目标）、相对路径。

    ┌─ What : 把“这棵树里有什么”压缩成一个 SHA-256 摘要，返回 (摘要, 条目数)。
    │ Why  : 要证明 deb 里的应用文件与 AppImage 解压结果完全一致，逐文件比对最可靠；
    │         摘要相同即一致，摘要不同时还能列出差异。
    │ Who  : 第 3 项检查。
    │ When : 校验时对两棵树各算一次。
    │ Where: 只读。
    │ How  : 伪代码：
    │         1. 收集 root 下全部符号链接和普通文件，按相对路径排序
    │         2. 每项生成一行“类型  摘要或目标  相对路径”；符号链接按目标路径记录，不跟进去
    │         3. 对全部行再取 SHA-256
    """
    lines = []
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            lines.append(f"link  {os.readlink(path)}  {relative}")
        elif path.is_file():
            digest = hashlib.sha256()
            with open(path, "rb") as handle:
                for chunk in iter(lambda: handle.read(1 << 20), b""):
                    digest.update(chunk)
            lines.append(f"file  {digest.hexdigest()}  {relative}")
    combined = hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()
    return combined, len(lines)


def accessible_by_others(mode: str) -> bool:
    """按 dpkg-deb -c 输出的权限串（如 drwxr-xr-x、-rwx------）判断“其他用户”能否使用这个条目。

    ┌─ What : 只看属主、属组之外的最后一组权限位。
    │ Why  : 装到系统上后包里的文件属于 root，启动应用的是普通用户，它落在“其他用户”这一组。
    │ Who  : 第 8 项检查。
    │ When : 校验 deb 时，对包内每个条目调用一次。
    │ Where: 只读。
    │ How  : 伪代码：
    │         目录   → 其他用户必须可读、可进入（r-x）
    │         普通文件 → 其他用户必须可读；只要属主或属组有执行位，其他用户也必须有
    │         符号链接 → 不看权限位，视为可用
    """
    kind, owner, group, others = mode[0], mode[1:4], mode[4:7], mode[7:10]
    if kind == "d":
        return others[0] == "r" and others[2] == "x"
    if kind == "-":
        return others[0] == "r" and (("x" not in owner and "x" not in group) or others[2] == "x")
    return True


def main(argv=None) -> int:
    args = parse_args(argv)
    deb = Path(args.deb).expanduser().resolve()
    appimage = Path(args.appimage).expanduser().resolve()
    if not deb.is_file():
        die(f"找不到 deb：{deb}")
    if not appimage.is_file():
        die(f"找不到 AppImage：{appimage}")
    work = Path(args.work).expanduser().resolve() if args.work else CACHE_DIR / "verify-deb"
    shutil.rmtree(work, ignore_errors=True)
    (work / "deb").mkdir(parents=True)
    (work / "app").mkdir(parents=True)
    failures = 0

    def pass_check(message: str) -> None:
        print(f"  通过  {message}")

    def fail_check(message: str) -> None:
        nonlocal failures
        failures += 1
        print(f"  失败  {message}")

    if capture(["dpkg-deb", "-x", deb, work / "deb"]).returncode != 0:
        die(f"无法解包 {deb}")
    if capture(["dpkg-deb", "-e", deb, work / "deb" / "DEBIAN"]).returncode != 0:
        die(f"无法解出控制信息 {deb}")
    appimage.chmod(0o755)
    if capture([appimage, "--appimage-extract"], work / "app").returncode != 0:
        die(f"无法解压 {appimage}")

    deb_root = work / "deb"
    print("== 控制信息")
    print("  " + "  ".join(
        line.strip() for line in capture(["dpkg-deb", "--field", deb, "Package", "Version", "Architecture", "Installed-Size", "Depends"]).stdout.splitlines() if line.strip()
    ))

    print("== 1. 文件归属与特殊权限位")
    entries = []
    for line in capture(["dpkg-deb", "-c", deb]).stdout.splitlines():
        match = LISTING_PATTERN.match(line)
        if match:
            entries.append(match.groupdict())
    owners = sorted({entry["owner"] for entry in entries})
    # mode 形如 -rwxr-xr-x：第 0 位是类型，后 9 位是权限；其中出现 s/S（setuid、setgid）或 t/T（粘滞位）即为特殊权限位。
    special = [entry for entry in entries if re.search(r"[sStT]", entry["mode"][1:10])]
    (pass_check if owners == ["root/root"] else fail_check)("全部文件归属 root" if owners == ["root/root"] else f"存在其他归属：{' '.join(owners)}")
    (pass_check if not special else fail_check)("没有 setuid、setgid、粘滞位" if not special else f"存在特殊权限位：{special[0]['mode']} {special[0]['path']}")

    print("== 2. 校验清单")
    md5 = capture(["md5sum", "--quiet", "-c", "DEBIAN/md5sums"], deb_root)
    md5_count = len((deb_root / "DEBIAN" / "md5sums").read_text(encoding="utf-8").splitlines())
    (pass_check if md5.returncode == 0 else fail_check)(f"md5sums 全部吻合，共 {md5_count} 个文件" if md5.returncode == 0 else f"md5sums 不吻合：{md5.stdout.strip()[:300]}")

    print("== 3. 应用文件与 AppImage 解压结果比对")
    deb_tree = deb_root / "opt" / NAME
    app_tree = work / "app" / "squashfs-root"
    deb_digest, deb_count = hash_tree(deb_tree)
    app_digest, app_count = hash_tree(app_tree)
    if deb_digest == app_digest and deb_count == app_count:
        pass_check(f"逐文件一致，共 {deb_count} 个文件和链接")
    else:
        fail_check(f"与 AppImage 解压结果不一致（deb {deb_count} 项，AppImage {app_count} 项）")

    print("== 4. 命令入口（启动脚本）")
    # 用一个假的 AppRun 验证启动脚本的机制：它算出来的应用目录对不对、参数有没有原样转交。
    # 不在这里启动真正的应用：没有显示器时它会直接崩溃，真正的启动放到 Debian 10 模拟环境里验证。
    launcher = deb_root / "usr" / "bin" / NAME
    stage = work / "launch"
    (stage / "usr" / "bin").mkdir(parents=True)
    (stage / "opt" / NAME).mkdir(parents=True)
    stub = stage / "opt" / NAME / "AppRun"
    stub.write_text(
        "#!/bin/sh\n"
        'printf "APPDIR=%s\\n" "$APPDIR"\n'
        'printf "ARG=%s\\n" "$@"\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    if launcher.is_file():
        shutil.copy2(launcher, stage / "usr" / "bin" / NAME)
    # 以不带路径的命令名、通过 PATH 调用：桌面环境的启动器就是这样传入 argv[0] 的。
    # 环境里不带 APPDIR，与菜单启动时的情形一致。
    env = {"PATH": os.pathsep.join([str(stage / "usr" / "bin"), os.defpath])}
    expected_dir = (stage / "opt" / NAME).resolve()
    # 探针一：与菜单项相同的参数 → 应用目录正确，参数原样转交。
    probe = capture([NAME, "--no-sandbox", "zcode://open/project"], cwd=work, env=env)
    first = [f"APPDIR={expected_dir}", "ARG=--no-sandbox", "ARG=zcode://open/project"]
    # 探针二：不带参数（命令行里直接敲 zcodium）→ 不替调用方添加任何参数。
    bare = capture([NAME], cwd=work, env=env)
    second = [f"APPDIR={expected_dir}", "ARG="]
    if probe.returncode == 0 and probe.stdout.split("\n")[:3] == first and bare.stdout.split("\n")[:2] == second:
        pass_check(f"/usr/bin/{NAME} 设好应用目录后转交 AppRun，参数原样转交、不增不减")
    else:
        fail_check(
            "启动脚本工作不正常\n"
            f"    带 --no-sandbox 和 URL（退出码 {probe.returncode}），期望：{' | '.join(first)}\n"
            f"      实际：{probe.stdout.strip()[:160] or probe.stderr.strip()[:160]}\n"
            f"    不带参数（退出码 {bare.returncode}），期望：{' | '.join(second)}\n"
            f"      实际：{bare.stdout.strip()[:160] or bare.stderr.strip()[:160]}"
        )

    print("== 5. 菜单项")
    desktop = deb_root / "usr" / "share" / "applications" / f"{NAME}.desktop"
    desktop_text = desktop.read_text(encoding="utf-8") if desktop.is_file() else ""
    exec_line = next((line for line in desktop_text.splitlines() if line.startswith("Exec=")), "")
    # ZCodium 只注册自己的 zcodium:// 协议：声明了 zcode:// 就会和官方 ZCode 争抢它的登录回调链接。
    names_ok = "Name=ZCodium\n" in desktop_text and "Icon=zcodium\n" in desktop_text
    mime_ok = "MimeType=x-scheme-handler/zcodium;" in desktop_text and "x-scheme-handler/zcode;" not in desktop_text
    if exec_line.startswith(f"Exec={NAME} ") and "StartupWMClass=ZCodium" in desktop_text and names_ok and mime_ok:
        pass_check(f"菜单项存在：{exec_line}，StartupWMClass=ZCodium，只注册 zcodium:// 协议")
    else:
        fail_check(f"菜单项缺失或内容不对：{exec_line or '（无）'}（名字/图标须为 ZCodium，协议须为 zcodium://）")
    icon_count = len(list((deb_root / "usr" / "share" / "icons" / "hicolor").glob(f"*/apps/{NAME}.png")))
    print(f"  图标：{icon_count} 个尺寸")

    print("== 6. 包内 Node")
    node = deb_tree / "resources" / "node" / "bin" / "node"
    version = capture([node, "--version"]).stdout.strip() if node.is_file() else ""
    (pass_check if version == f"v{NODE_VERSION}" else fail_check)(f"resources/node/bin/node 可运行：{version}" if version else "包里没有可运行的 Node")

    print("== 7. 依赖兼容性（UOS V20：glibc 2.28 / GLIBCXX 3.4.25；系统库对照桌面清单）")
    report = scan_elf_compat.build_report(
        scan_elf_compat.scan_tree(str(deb_tree)), ELF_LIMITS, scan_elf_compat.load_system_sonames()
    )
    errors = [row for row in report["files"] if row["error"]]
    exceeding = report["exceeding"]
    required_missing, optional_missing = scan_elf_compat.split_missing(report, str(deb_tree))
    if optional_missing:
        print(f"  提示  只有托盘/通知辅助库需要、桌面清单里没有的库（不影响启动）：{'、'.join(optional_missing)}")
    if not exceeding and not errors and not required_missing:
        pass_check(f"{len(report['files'])} 个 ELF 文件，glibc 需求都不超过 2.28，所需的系统库都在桌面清单里")
    else:
        names = "; ".join(f"{item['path'].split(f'/opt/{NAME}/')[-1]}（{'、'.join(item['over'].values())}）" for item in exceeding)
        missing = "、".join(required_missing)
        fail_check(
            f"有 {len(exceeding)} 个文件超限：{names or '（见下）'}；解析失败 {len(errors)} 个；"
            f"桌面清单里没有的系统库：{missing or '无'}"
        )

    print("== 8. 普通用户可用（目录可读可进入、文件可读）")
    blocked = [entry for entry in entries if not accessible_by_others(entry["mode"])]
    if not blocked:
        directory_count = sum(1 for entry in entries if entry["mode"].startswith("d"))
        pass_check(f"包内 {directory_count} 个目录对其他用户都是 r-x，全部文件可读")
    else:
        sample = "；".join(f"{entry['mode']} {entry['path']}" for entry in blocked[:5])
        fail_check(f"{len(blocked)} 个条目普通用户用不了，例如：{sample}")

    shutil.rmtree(work, ignore_errors=True)
    print("全部通过" if failures == 0 else f"有 {failures} 项未通过")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
