#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 patches/ 下的补丁应用到 ZCodium 源码树（只改工作区，不暂存、不提交），或把它们撤销。

┌─ What : 按文件名顺序应用（或反向撤销）patches/*.patch；已应用的自动跳过；直接应用不上时改用三方合并。
│ Why  : 上游更新之后补丁往往不能原样套上，但改动的地方多半并不冲突；三方合并能把这种情况自动处理掉，
│         真冲突时才停下来让人处理。
│ Who  : build_appimage.py 在构建前调用；上游更新后由维护者手工运行。
│ When : 每次构建前；上游更新之后。
│ Where: 只改源码目录的工作区。三方合并期间会临时把涉及的文件放进索引，结束时退回，保证改动仍是“未暂存”。
│ How  : 伪代码：
│         1. 源码里还有上次合并留下的冲突（未合并条目）→ 拒绝继续
│         2. 对每个补丁（撤销时按相反顺序）：
│            a. git apply --check -R 能通过 → 已应用，跳过
│            b. git apply --check 能通过 → 直接应用
│            c. 否则三方合并：先把补丁涉及的现有文件临时 git add，
│               记下合并前的树 → git apply -3 → 能合并的文件退回“未暂存”
│               - 成功：改动留在工作区
│               - 有冲突：停下，冲突文件里留着 <<<<<<< 标记，其余已合并的文件在暂存区
│               - 树没变化：补丁对这些文件不起作用（或源码与基线不一致），没有改动任何文件
│         3. 源码 HEAD 与 patches/BASELINE.json 记录的基线不同时给出提示（三方合并后补丁需要重新生成）
"""

import argparse
import json
import sys
from pathlib import Path

from common import PROJECT_DIR, SOURCE_DIR, die, git, log, require_source

PATCHES_DIR = PROJECT_DIR / "patches"


def list_patches(skip: list) -> list:
    """patches/ 下按文件名排序的补丁路径；skip 里的文件名被排除。"""
    patches = sorted(path for path in PATCHES_DIR.glob("*.patch") if path.name not in skip)
    if not patches:
        die(f"{PATCHES_DIR} 下没有补丁文件")
    return patches


def patch_files(patch_path: Path) -> list:
    """一个补丁涉及的文件路径（取自 git apply --numstat 的第三列）。"""
    return [line.split("\t")[2] for line in git("apply", "--numstat", str(patch_path)).stdout.splitlines() if line]


def unresolved_conflicts() -> list:
    """索引里处于冲突状态（未合并）的文件。"""
    return git("diff", "--name-only", "--diff-filter=U").stdout.split()


def applies(patch_path: Path, *extra: str) -> bool:
    """git apply --check 能否通过。"""
    return git("apply", "--check", *extra, str(patch_path), check=False).returncode == 0


def merge_patch(patch_path: Path, *extra: str) -> int:
    """用三方合并应用（带 -R 时是撤销）一个补丁。

    ┌─ What : git apply -3 应用补丁，并让结果只留在工作区。
    │ Why  : git apply -3 隐含 --index，要求涉及的文件与索引一致；而补丁只改工作区，
    │         所以要先把已有的那些文件临时放进索引，结束后再退出来。
    │ Who  : main 在直接应用失败时调用。
    │ When : 需要三方合并时。
    │ Where: 源码目录。
    │ How  : 返回值——
    │         0 = 已合并，改动在工作区；
    │         1 = 有冲突，已停下（冲突文件带标记，能合并的文件在暂存区）；
    │         2 = 无法合并，没有改动任何文件；
    │         3 = 只合并了一部分，已合并的文件在暂存区（多半是浅克隆缺少补丁的基线提交）。
    """
    files = patch_files(patch_path)
    existing = [name for name in files if (SOURCE_DIR / name).exists()]
    if existing:
        git("add", "--", *existing)
    before = git("write-tree").stdout.strip()
    if git("apply", "-3", *extra, str(patch_path), check=False).returncode == 0:
        if files:
            git("reset", "-q", "--", *files)
        return 0
    if unresolved_conflicts():
        return 1
    after = git("write-tree").stdout.strip()
    if before == after:
        if files:
            git("reset", "-q", "--", *files)
        return 2
    return 3


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="应用或撤销 patches/ 下的补丁（只改工作区）。源码目录默认是 ZCodium/，可用环境变量 ZCODIUM_SOURCE_DIR 指定。"
    )
    parser.add_argument("--reverse", action="store_true", help="撤销全部补丁")
    parser.add_argument("--skip", action="append", default=[], metavar="文件名", help="跳过指定的补丁，可重复")
    args = parser.parse_args(argv)
    require_source()

    baseline_path = PATCHES_DIR / "BASELINE.json"
    if baseline_path.is_file():
        baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
        head = git("rev-parse", "HEAD").stdout.strip()
        if head != baseline.get("commit"):
            log(
                f"提示：源码 HEAD（{head[:12]}）与补丁基线（{str(baseline.get('commit'))[:12]}，"
                f"版本 {baseline.get('version')}）不同，将按需三方合并；合并后请运行 scripts/make_patches.py 重新生成补丁"
            )

    conflicted = unresolved_conflicts()
    if conflicted:
        die(
            "源码里有上次合并留下的冲突：" + "、".join(conflicted)
            + "。先处理这些文件里的冲突标记，对每个文件执行 git add，再执行 git reset。"
        )

    patches = list_patches(args.skip)
    if args.reverse:
        for patch_path in reversed(patches):
            if applies(patch_path, "-R"):
                git("apply", "-R", "--binary", str(patch_path))
                log(f"已撤销 {patch_path.name}")
            else:
                outcome = merge_patch(patch_path, "-R")
                if outcome == 0:
                    log(f"已通过三方合并撤销 {patch_path.name}（源码里另外的改动保留）")
                elif outcome == 1:
                    die(
                        f"{patch_path.name} 撤销时有冲突：冲突标记（<<<<<<<）留在文件里。"
                        "处理后对每个冲突文件执行 git add，再执行 git reset。"
                    )
                else:
                    log(f"未应用，跳过 {patch_path.name}")
        log(f"补丁处理完成：{SOURCE_DIR}（改动只在工作区，未暂存、未提交）")
        return 0

    for patch_path in patches:
        if applies(patch_path, "-R"):
            log(f"已应用，跳过 {patch_path.name}")
        elif applies(patch_path):
            git("apply", "--binary", str(patch_path))
            log(f"已应用 {patch_path.name}")
        else:
            outcome = merge_patch(patch_path)
            if outcome == 0:
                log(f"已通过三方合并应用 {patch_path.name}（源码相对补丁基线有改动，合并无冲突）")
            elif outcome == 1:
                die(
                    f"{patch_path.name} 与当前源码有冲突：冲突标记（<<<<<<<）留在文件里，能合并的文件已合并并进入暂存区。"
                    "处理后对每个冲突文件执行 git add，再执行 git reset，然后运行 scripts/make_patches.py 重新生成补丁。"
                )
            elif outcome == 2:
                die(
                    f"{patch_path.name} 无法应用：源码与补丁基线不一致且三方合并也要改同一处，"
                    "或者浅克隆缺少补丁的基线提交（请完整克隆后重试）。没有改动任何文件。"
                )
            else:
                die(
                    f"{patch_path.name} 只合并了一部分：已合并的文件在暂存区，多半是浅克隆缺少部分补丁的基线提交。"
                    "核对后执行 git reset 放弃，或者完整克隆后重试。"
                )
    log(f"补丁处理完成：{SOURCE_DIR}（改动只在工作区，未暂存、未提交）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
