#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""扫描一棵目录树里的全部 ELF 文件，判断它们能否在目标系统上加载。

┌─ What : 读出每个 ELF 文件要求的 GLIBC / GLIBCXX / CXXABI 符号版本上限，以及它依赖的系统库名
│         （DT_NEEDED），和给定的上限比较，列出超限的文件与系统必须提供的库。
│ Why  : 目标系统是 UOS V20（Debian 10 基座：glibc 2.28，libstdc++ 只到 GLIBCXX_3.4.25），
│         而构建机是更新的发行版。在构建机上编译或下载的原生模块可能引用更新的符号版本，
│         在 UOS 上启动时才报 “version `GLIBC_2.34' not found”。这个脚本把问题提前到构建阶段发现。
│ Who  : build_appimage.py 在打包后调用；也可以手工对任何 Linux 目录树（AppImage 解压目录、
│         deb 解包目录）单独运行。
│ When : 生成 AppImage / deb 之后；只读，不改动被扫描的任何文件。
│ Where: 本项目 scripts/ 目录。只用 Python 标准库，不依赖 objdump / readelf。
│ How  : 按 ELF 规范直接解析文件头、程序头、动态段和版本需求段（.gnu.version_r）：
│         ① 用文件头判断 32/64 位与字节序，读程序头；
│         ② 在程序头里找 PT_DYNAMIC，读动态段，得到 DT_NEEDED、DT_SONAME、字符串表地址、
│            版本需求段的地址与条目数；
│         ③ 虚拟地址要借助 PT_LOAD 段换算成文件偏移；
│         ④ 逐条读版本需求：每个“被依赖的库”下面挂着它要求的版本名（如 GLIBC_2.28）；
│         ⑤ 按前缀归类（GLIBC / GLIBCXX / CXXABI），取每个文件在各族里的最高版本；
│         ⑥ 汇总：超限文件、包内自带的库（有 SONAME 的文件）、必须由系统提供的库；
│            给了系统库清单时，再列出清单里也没有的库。
│         符号版本只说明“能不能加载”，不代表功能一定正常。
"""

import argparse
import json
import mmap
import os
import struct
import sys
from dataclasses import dataclass, field
from typing import Optional

# ELF 常量（见 /usr/include/elf.h）。只列出解析用到的几项，便于对照规范。
ELF_MAGIC = b"\x7fELF"
ELFCLASS32, ELFCLASS64 = 1, 2
ELFDATA2LSB, ELFDATA2MSB = 1, 2
PT_LOAD, PT_DYNAMIC = 1, 2
DT_NULL, DT_NEEDED, DT_STRTAB = 0, 1, 5
DT_SONAME, DT_STRSZ = 14, 10
DT_VERNEED = 0x6FFFFFFE
DT_VERNEEDNUM = 0x6FFFFFFF
PN_XNUM = 0xFFFF
EM_NAMES = {0x03: "x86", 0x28: "ARM", 0x3E: "x86-64", 0xB7: "AArch64"}

# 版本族前缀 → 报告里用的短名。顺序即输出顺序。
VERSION_FAMILIES = (("GLIBC", "glibc"), ("GLIBCXX", "glibcxx"), ("CXXABI", "cxxabi"))
# UOS V20（Debian 10 基座）的上限：glibc 2.28；GCC 8 的 libstdc++ 带 GLIBCXX_3.4.25 / CXXABI_1.3.11。
DEFAULT_LIMITS = {"glibc": (2, 28), "glibcxx": (3, 4, 25), "cxxabi": (1, 3, 11)}
# 目标系统（UOS V20 基座，Debian 10 桌面）已提供的库名清单，来源见文件头。默认拿它比对系统库依赖。
DEFAULT_SONAME_LIST = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "uos-v20-desktop-sonames.txt")


class ElfParseError(Exception):
    """文件是 ELF 但结构不完整或无法解析（例如被截断、压缩过、程序头数异常）。"""


@dataclass
class ElfFacts:
    """一个 ELF 文件解析出的事实。version_requirements 记录“被依赖的库名 → 它要求的全部版本名”。"""

    path: str
    bits: int
    machine: str
    soname: Optional[str] = None
    needed: list = field(default_factory=list)
    version_requirements: dict = field(default_factory=dict)
    error: Optional[str] = None

    def highest(self, prefix: str) -> Optional[tuple]:
        """取本文件在某个版本族（GLIBC / GLIBCXX / CXXABI）里的最高版本；没有引用则返回 None。"""
        # 伪代码：
        #   1. 遍历每个被依赖库的版本名列表
        #   2. 只看以 "<前缀>_" 开头、后面是点分数字的版本名
        #   3. 全部转成整数元组，取最大
        best = None
        for versions in self.version_requirements.values():
            for name in versions:
                if not name.startswith(prefix + "_"):
                    continue
                parsed = parse_version(name[len(prefix) + 1 :])
                if parsed is not None and (best is None or parsed > best):
                    best = parsed
        return best


def parse_version(text: str) -> Optional[tuple]:
    """把 "2.28" 这样的点分数字转成整数元组 (2, 28)；不是纯数字段则返回 None（如 GLIBC_PRIVATE）。"""
    # 伪代码：
    #   1. 按点切开，任何一段不是纯数字就判为非版本号
    #   2. 全部转 int，返回元组
    parts = text.split(".")
    if not parts or not all(part.isdigit() for part in parts):
        return None
    return tuple(int(part) for part in parts)


def format_version(version: Optional[tuple]) -> str:
    """整数元组转回 "2.28" 形式；None 显示为 none。"""
    return "none" if version is None else ".".join(str(part) for part in version)


def vaddr_to_offset(load_segments: list, vaddr: int) -> Optional[int]:
    """把虚拟地址换算成文件偏移。

    ┌─ What : 在 PT_LOAD 段里找到包含该虚拟地址的段，返回对应的文件偏移。
    │ Why  : 动态段里记的字符串表、版本需求段的地址都是链接时的虚拟地址，不是文件偏移。
    │ Who  : parse_elf 在读字符串表和版本需求段之前调用。
    │ When : 解析每个 ELF 文件时。
    │ Where: 本文件。
    │ How  : 逐段判断 p_vaddr <= vaddr < p_vaddr + p_filesz；命中则 vaddr - p_vaddr + p_offset。
    """
    for p_offset, p_vaddr, p_filesz in load_segments:
        if p_vaddr <= vaddr < p_vaddr + p_filesz:
            return vaddr - p_vaddr + p_offset
    return None


def parse_elf(path: str) -> Optional[ElfFacts]:
    """解析一个文件。不是 ELF 返回 None；是 ELF 但解析不了时返回带 error 字段的 ElfFacts。

    ┌─ What : 读出位数、架构、SONAME、依赖的库名、各库要求的符号版本。
    │ Why  : 这些信息决定文件能否在目标系统上加载，是整个兼容性判断的依据。
    │ Who  : scan_tree 对目录树里的每个文件调用。
    │ When : 扫描时逐文件调用；用 mmap 读文件，200 MB 的主程序也不会整个读进内存。
    │ Where: 本文件。
    │ How  : 伪代码：
    │         1. 打开文件并 mmap；空文件直接返回 None
    │         2. 校验魔数；读 EI_CLASS / EI_DATA 决定 32/64 位与小端/大端
    │         3. 按 ELF64 或 ELF32 的布局解出 e_phoff / e_phentsize / e_phnum
    │         4. 读全部程序头，收集 PT_LOAD 段（地址换算用）和 PT_DYNAMIC 段的位置
    │         5. 没有动态段（静态链接的可执行文件）→ 直接返回，只带位数与架构
    │         6. 读动态段条目：DT_NEEDED（字符串偏移）、DT_SONAME、DT_STRTAB、DT_STRSZ、
    │            DT_VERNEED、DT_VERNEEDNUM
    │         7. 字符串表地址换算成偏移；逐条读版本需求段，得到 库名 → [版本名]
    │         8. 任何越界或结构异常都抛 ElfParseError，由调用方记成该文件的 error
    """
    size = os.path.getsize(path)
    if size < 64:
        return None
    with open(path, "rb") as handle:
        if handle.read(4) != ELF_MAGIC:
            return None
        handle.seek(0)
        # 空文件无法 mmap，上面已经用长度排除了。
        with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as mm:
            ei_class, ei_data = mm[4], mm[5]
            if ei_class not in (ELFCLASS32, ELFCLASS64) or ei_data not in (
                ELFDATA2LSB,
                ELFDATA2MSB,
            ):
                raise ElfParseError("未知的 ELF 类别或字节序")
            end = "<" if ei_data == ELFDATA2LSB else ">"
            is64 = ei_class == ELFCLASS64
            # 64 位：e_type(H) e_machine(H) e_version(I) e_entry(Q) e_phoff(Q) e_shoff(Q)
            #        e_flags(I) e_ehsize(H) e_phentsize(H) e_phnum(H) e_shentsize(H) e_shnum(H) e_shstrndx(H)
            header = struct.unpack_from(end + ("HHIQQQIHHHHHH" if is64 else "HHIIIIIHHHHHH"), mm, 16)
            e_machine, e_phoff, e_phentsize, e_phnum = header[1], header[4], header[8], header[9]
            facts = ElfFacts(
                path=path,
                bits=64 if is64 else 32,
                machine=EM_NAMES.get(e_machine, f"0x{e_machine:02x}"),
            )
            if e_phnum == PN_XNUM or e_phnum == 0:
                return facts  # 没有程序头，或段数溢出到节头里（极罕见）：不进一步解析

            # 程序头字段顺序：64 位是 type, flags, offset, vaddr, paddr, filesz, memsz, align；
            # 32 位是 type, offset, vaddr, paddr, filesz, memsz, flags, align。
            phdr_fmt = end + ("IIQQQQQQ" if is64 else "IIIIIIII")
            load_segments, dynamic = [], None
            for index in range(e_phnum):
                fields = struct.unpack_from(phdr_fmt, mm, e_phoff + index * e_phentsize)
                if is64:
                    p_type, p_offset, p_vaddr, p_filesz = fields[0], fields[2], fields[3], fields[5]
                else:
                    p_type, p_offset, p_vaddr, p_filesz = fields[0], fields[1], fields[2], fields[4]
                if p_type == PT_LOAD:
                    load_segments.append((p_offset, p_vaddr, p_filesz))
                elif p_type == PT_DYNAMIC:
                    dynamic = (p_offset, p_filesz)
            if dynamic is None:
                return facts

            # 动态段：64 位每条 16 字节（tag 有符号 8 字节 + 值 8 字节），32 位每条 8 字节。
            dyn_fmt, dyn_size = (end + "qQ", 16) if is64 else (end + "iI", 8)
            dyn_offset, dyn_size_total = dynamic
            needed_offsets, strtab_vaddr, strtab_size = [], None, None
            verneed_vaddr, verneed_count = None, 0
            for offset in range(dyn_offset, dyn_offset + dyn_size_total, dyn_size):
                tag, value = struct.unpack_from(dyn_fmt, mm, offset)
                if tag == DT_NULL:
                    break
                if tag == DT_NEEDED:
                    needed_offsets.append(value)
                elif tag == DT_SONAME:
                    facts.soname = value  # 先存偏移，拿到字符串表位置后再转成名字
                elif tag == DT_STRTAB:
                    strtab_vaddr = value
                elif tag == DT_STRSZ:
                    strtab_size = value
                elif tag == DT_VERNEED:
                    verneed_vaddr = value
                elif tag == DT_VERNEEDNUM:
                    verneed_count = value
            if strtab_vaddr is None:
                raise ElfParseError("动态段里没有字符串表地址")
            strtab_offset = vaddr_to_offset(load_segments, strtab_vaddr)
            if strtab_offset is None:
                raise ElfParseError("字符串表地址不在任何可加载段内")
            strtab_end = strtab_offset + (strtab_size or 0)

            def read_cstring(offset: int) -> str:
                # 从字符串表的 offset 处读到下一个 NUL；越界或找不到 NUL 视为损坏。
                start = strtab_offset + offset
                if start < strtab_offset or (strtab_size and start >= strtab_end):
                    raise ElfParseError("字符串偏移越界")
                stop = mm.find(b"\0", start, strtab_end if strtab_size else len(mm))
                if stop < 0:
                    raise ElfParseError("字符串没有结束符")
                return mm[start:stop].decode("utf-8", "replace")

            facts.needed = [read_cstring(offset) for offset in needed_offsets]
            if isinstance(facts.soname, int):
                facts.soname = read_cstring(facts.soname)

            # 版本需求段：每条 Verneed 16 字节（version, cnt, file, aux, next），
            # 描述“依赖哪个库”；其后的 Vernaux 每条也是 16 字节，描述“要求它哪个版本”。
            if verneed_vaddr is not None and verneed_count:
                offset = vaddr_to_offset(load_segments, verneed_vaddr)
                if offset is None:
                    raise ElfParseError("版本需求段的地址不在任何可加载段内")
                for _ in range(verneed_count):
                    _, vn_cnt, vn_file, vn_aux, vn_next = struct.unpack_from(end + "HHIII", mm, offset)
                    library = read_cstring(vn_file)
                    versions = facts.version_requirements.setdefault(library, [])
                    aux = offset + vn_aux
                    for _ in range(vn_cnt):
                        _, _, _, vna_name, vna_next = struct.unpack_from(end + "IHHII", mm, aux)
                        versions.append(read_cstring(vna_name))
                        if vna_next == 0:
                            break
                        aux += vna_next
                    if vn_next == 0:
                        break
                    offset += vn_next
            return facts


def scan_tree(root: str) -> list:
    """递归扫描 root 下的全部 ELF 文件，返回 ElfFacts 列表（按相对路径排序）。

    ┌─ What : 找出目录树里的 ELF 文件并逐个解析。
    │ Why  : AppImage / deb 解开以后原生模块散落在多层目录里，需要一次扫全。
    │ Who  : main 调用。
    │ When : 每次运行。
    │ Where: root 可以是 AppImage 解压目录（squashfs-root）或 deb 解包目录。
    │ How  : 伪代码：
    │         1. os.walk 遍历，符号链接按真实路径去重（同一个库的多个链接只算一次）
    │         2. 读每个文件的前 4 字节，不是 ELF 魔数就跳过
    │         3. parse_elf；抛 ElfParseError 或 struct.error 时记为该文件的 error，不中断扫描
    """
    results, seen = [], set()
    for dirpath, _dirnames, filenames in os.walk(root):
        for filename in filenames:
            path = os.path.join(dirpath, filename)
            if not os.path.isfile(path) or os.path.islink(path):
                continue  # 链接本身不是文件内容；它指向的真实文件会在别处被扫到
            real = os.path.realpath(path)
            if real in seen:
                continue
            seen.add(real)
            try:
                with open(path, "rb") as handle:
                    if handle.read(4) != ELF_MAGIC:
                        continue
                facts = parse_elf(path)
            except (ElfParseError, struct.error, ValueError, OSError) as error:
                facts = ElfFacts(path=path, bits=0, machine="?", error=str(error))
            if facts is not None:
                results.append(facts)
    results.sort(key=lambda item: item.path)
    return results


def load_soname_list(path: str) -> set:
    """读系统库清单文件：每行一个库名，# 开头的是注释。"""
    sonames = set()
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            name = line.split("#", 1)[0].strip()
            if name:
                sonames.add(name)
    return sonames


def load_system_sonames() -> Optional[set]:
    """读默认的 UOS V20 桌面库名清单；清单文件不存在时返回 None（表示不做系统库比对）。"""
    return load_soname_list(DEFAULT_SONAME_LIST) if os.path.isfile(DEFAULT_SONAME_LIST) else None


def build_report(facts_list: list, limits: dict, system_sonames: Optional[set]) -> dict:
    """把逐文件的事实汇总成报告：超限文件、自带库、必须由系统提供的库、系统清单里没有的库。

    ┌─ What : 逐文件比较上限，并从依赖关系推出系统必须提供哪些库。
    │ Why  : 单个文件的需求只是原料；结论要回答两个问题：哪些文件在 UOS 上加载不了、
    │         系统必须装哪些库。后者决定 deb 的依赖声明和文档里的“缺库时装什么”。
    │ Who  : main 调用，结果既用于打印也用于 JSON 输出。
    │ When : scan_tree 之后。
    │ Where: 本文件。
    │ How  : 伪代码：
    │         1. 每个文件取各族最高版本，与上限比较，超过的进 exceeding 列表
    │         2. 包内自带的库 = 目录树里所有带 SONAME 的文件
    │         3. 必须由系统提供的库 = 各文件 DT_NEEDED 里不在“自带库”里的名字，记下谁需要它
    │         4. 给了系统库清单时，“系统清单里也没有的库” = 第 3 步里不在清单中的名字
    """
    bundled = {facts.soname for facts in facts_list if facts.soname}
    provided_by_system = {}
    exceeding, rows = [], []
    for facts in facts_list:
        row = {
            "path": facts.path,
            "bits": facts.bits,
            "machine": facts.machine,
            "soname": facts.soname,
            "needed": facts.needed,
            "error": facts.error,
        }
        over = {}
        for prefix, family in VERSION_FAMILIES:
            highest = facts.highest(prefix)
            row[family] = list(highest) if highest is not None else None
            if highest is not None and highest > limits[family]:
                over[family] = format_version(highest)
        rows.append(row)
        if over:
            exceeding.append({"path": facts.path, "over": over})
        for soname in facts.needed:
            if soname not in bundled:
                provided_by_system.setdefault(soname, []).append(facts.path)
    missing = (
        sorted(name for name in provided_by_system if name not in system_sonames)
        if system_sonames is not None
        else None
    )
    return {
        "limits": {family: format_version(limits[family]) for _prefix, family in VERSION_FAMILIES},
        "files": rows,
        "bundled_sonames": sorted(bundled),
        "system_sonames": {name: sorted(users) for name, users in sorted(provided_by_system.items())},
        "missing_sonames": missing,
        "exceeding": exceeding,
    }


def split_missing(report: dict, root: str) -> tuple:
    """把“系统库清单里没有的库”分成必须的和可选的，返回 (必须, 可选)，各是 {库名: [依赖它的文件, …]}。

    ┌─ What : 缺失的库里，只被 <root>/usr/lib/ 下的文件依赖的算可选，其余都算必须。
    │ Why  : AppImage 在 usr/lib/ 里自带了托盘、通知用的辅助库（libappindicator、libgconf、libindicator 等），
    │         它们靠 dlopen 按需加载，缺了依赖时 Electron 会走别的回退路径，不影响主功能，所以只告警。
    │         主程序、渲染器、内置 Node、原生模块依赖的库缺了就起不来，必须当作失败。
    │ Who  : build_appimage.py、verify_deb.py 和本文件的命令行入口。
    │ When : build_report 给了系统库清单之后。
    │ Where: 只读 report。
    │ How  : 伪代码：对 report["missing_sonames"] 里的每个库名，看依赖它的文件是否都在 root/usr/lib/ 下 → 归类
    """
    helper_prefix = os.path.join(os.path.abspath(root), "usr", "lib") + os.sep
    required, optional = {}, {}
    for soname in report["missing_sonames"] or []:
        users = report["system_sonames"][soname]
        bucket = optional if all(user.startswith(helper_prefix) for user in users) else required
        bucket[soname] = users
    return required, optional


def print_report(root: str, report: dict, verbose: bool) -> None:
    """把报告打印成中文文本。verbose 为假时省略逐文件明细表。"""
    rows = report["files"]
    machines = {}
    for row in rows:
        machines[row["machine"]] = machines.get(row["machine"], 0) + 1
    print(f"扫描目录: {root}")
    print(
        "ELF 文件: {0} 个（{1}）；其中解析失败 {2} 个".format(
            len(rows),
            "、".join(f"{name}: {count}" for name, count in sorted(machines.items())),
            sum(1 for row in rows if row["error"]),
        )
    )
    limits = report["limits"]
    print(f"上限: glibc {limits['glibc']} / GLIBCXX {limits['glibcxx']} / CXXABI {limits['cxxabi']}")

    errors = [row for row in rows if row["error"]]
    if errors:
        print("\n== 无法解析的 ELF 文件 ==")
        for row in errors:
            print(f"  {os.path.relpath(row['path'], root)}  {row['error']}")

    exceeding = report["exceeding"]
    print()
    if exceeding:
        print(f"== 超过上限的文件：{len(exceeding)} 个（在目标系统上无法加载）==")
        for item in exceeding:
            detail = "  ".join(f"{family} {version}" for family, version in item["over"].items())
            print(f"  {detail:<32} {os.path.relpath(item['path'], root)}")
    else:
        print("== 超过上限的文件：无 ==")

    if verbose:
        print("\n== 逐文件最高需求（按 glibc 需求降序）==")
        for row in sorted(rows, key=lambda item: (item["glibc"] or [0], item["glibcxx"] or [0]), reverse=True):
            columns = [
                f"{prefix}_{format_version(tuple(row[family]) if row[family] else None)}"
                for prefix, family in VERSION_FAMILIES
            ]
            print(f"  {columns[0]:<16} {columns[1]:<18} {columns[2]:<16} {os.path.relpath(row['path'], root)}")

    print(f"\n== 包内自带的库：{len(report['bundled_sonames'])} 个 ==")
    print("  " + "  ".join(report["bundled_sonames"]) if report["bundled_sonames"] else "  （无）")
    system_sonames = report["system_sonames"]
    print(f"\n== 必须由系统提供的库：{len(system_sonames)} 个 ==")
    for soname, users in system_sonames.items():
        print(f"  {soname:<32} {len(users)} 个文件依赖")
    if report["missing_sonames"] is not None:
        required, optional = split_missing(report, root)
        print(f"\n== 目标系统清单里没有、必须有的库：{len(required)} 个 ==")
        for soname, users in required.items():
            print(f"  {soname:<32} 被 {os.path.relpath(users[0], root)} 等 {len(users)} 个文件依赖")
        if not required:
            print("  （无）")
        print(f"== 目标系统清单里没有、只有可选辅助库才需要的库：{len(optional)} 个（只告警）==")
        for soname, users in optional.items():
            print(f"  {soname:<32} 被 {os.path.relpath(users[0], root)} 等 {len(users)} 个文件依赖")
        if not optional:
            print("  （无）")


def main(argv: Optional[list] = None) -> int:
    """命令行入口。返回值：0 = 没有超限；1 = 有超限或解析失败；2 = 参数错误。"""
    parser = argparse.ArgumentParser(
        description="扫描目录树里的 ELF 文件，报告 glibc / libstdc++ 版本需求与系统库依赖。"
    )
    parser.add_argument("root", help="要扫描的目录（AppImage 解压目录、deb 解包目录等）")
    parser.add_argument("--glibc-max", default="2.28", help="glibc 上限（默认 2.28，即 UOS V20）")
    parser.add_argument("--glibcxx-max", default="3.4.25", help="GLIBCXX 上限（默认 3.4.25）")
    parser.add_argument("--cxxabi-max", default="1.3.11", help="CXXABI 上限（默认 1.3.11）")
    parser.add_argument(
        "--system-sonames",
        help="系统库清单文件，每行一个库名；给出时列出清单里没有的库（默认用 scripts/data/ 里的 UOS V20 桌面清单）",
    )
    parser.add_argument("--json", dest="json_out", help="把完整报告写成 JSON 文件")
    parser.add_argument("--brief", action="store_true", help="不打印逐文件明细")
    parser.add_argument("--report-only", action="store_true", help="即使有问题也以 0 退出")
    parser.add_argument("--no-sonames", action="store_true", help="不比对系统库清单")
    args = parser.parse_args(argv)

    limits = {}
    for option, (_prefix, family) in zip(
        ("glibc_max", "glibcxx_max", "cxxabi_max"), VERSION_FAMILIES
    ):
        parsed = parse_version(getattr(args, option).replace("-", "."))
        if parsed is None:
            parser.error(f"--{option.replace('_', '-')} 必须是点分数字")
        limits[family] = parsed
    root = os.path.abspath(args.root)
    if not os.path.isdir(root):
        parser.error(f"不是目录: {root}")
    soname_file = None if args.no_sonames else (args.system_sonames or DEFAULT_SONAME_LIST)
    system_sonames = load_soname_list(soname_file) if soname_file and os.path.isfile(soname_file) else None

    report = build_report(scan_tree(root), limits, system_sonames)
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as handle:
            json.dump(report, handle, ensure_ascii=False, indent=2)
    print_report(root, report, verbose=not args.brief)
    required_missing, _ = split_missing(report, root) if system_sonames is not None else ({}, {})
    has_problem = bool(report["exceeding"]) or any(row["error"] for row in report["files"]) or bool(required_missing)
    return 0 if (args.report_only or not has_problem) else 1


if __name__ == "__main__":
    sys.exit(main())
