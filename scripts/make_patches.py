#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从源码工作区的未提交改动，重新生成 patches/ 下的补丁。

┌─ What : 把 ZCodium/ 工作区里相对 HEAD 的改动，拆成若干个 .patch 文件，并验证“干净的 HEAD + 全部补丁”
│         与工作区逐树一致，最后把基线提交号写进 patches/BASELINE.json。补丁分两种：
│           · 手工补丁：PATCH_DEFINITIONS 里列出它负责的源码文件；
│           · 机械改名补丁：只给出一条改写规则（见 mechanical_rewrites.py），文件清单由规则自动圈定——
│             “参照树里规则会改动的文件”就是它的清单。
│ Why  : 本项目不直接改上游仓库，所有修改都以补丁形式保存在 patches/，上游更新后才能三方合并、继续维护。
│         补丁必须从工作区机械地生成，手工编辑补丁很容易和源码脱节。机械改名（上千个文件）若靠人工合并
│         冲突来维护是不可行的，所以让它由规则生成：上游更新后重跑规则、重新生成就行。
│ Who  : 改了源码之后的维护者。
│ When : 在 ZCodium/ 里改完源码并通过测试、lint、类型检查之后。
│ Where: 只读工作区；使用临时的 git 索引文件，不触碰源码仓库真正的索引（不暂存、不提交）。
│ How  : 伪代码：
│         1. 取 HEAD 作为补丁基线；手工补丁清单里的同一个文件不得出现在两个补丁中
│         2. 对每个补丁 N：
│            a. 临时索引 ← HEAD；依次把第 1..N-1 个补丁应用到临时索引，得到“参照树”
│            b. 手工补丁：把清单里的文件换成工作区里的版本（新增、修改、删除都算）
│               机械改名补丁：读出参照树里全部文本文件，规则会改动哪些文件，就把哪些文件换成工作区版本
│            c. 得到“目标树”；git diff-tree 参照树 目标树 → patches/<文件名>
│         3. 验证：临时索引 ← HEAD，按顺序应用全部补丁得到树 A；
│            另一份临时索引 ← HEAD 再 git add -A 整个工作区得到树 B；A 必须等于 B
│         4. 手工补丁必须全部排在机械改名补丁之前；patches/ 下不得有清单之外的补丁文件 → 否则报错
│         5. 工作区里有改动、但既不在任何手工清单里、也没被任何规则改动的文件 → 警告
│         6. 写 patches/BASELINE.json（基线提交号、版本、补丁列表）
"""

import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import mechanical_rewrites
from common import PROJECT_DIR, SOURCE_DIR, UPSTREAM_REPO, app_version, die, git, log, require_source, run, warn

PATCHES_DIR = PROJECT_DIR / "patches"
BASELINE_FILE = PATCHES_DIR / "BASELINE.json"


@dataclass
class PatchDefinition:
    """一个补丁：输出文件名、一句话标题，以及它的来源——手工补丁给源码文件清单（files），
    机械改名补丁给改写规则的名字（rewrite，见 mechanical_rewrites.REWRITES）。二者给其一。"""

    filename: str
    title: str
    files: list = field(default_factory=list)
    rewrite: Optional[str] = None


# 每个补丁负责哪些文件。手工补丁新增文件直接写进对应清单；同一个文件只能属于一个手工补丁——
# 补丁是从工作区生成的，一个文件的全部改动会整体记在第一个列出它的补丁名下。
#
# 顺序有硬性要求：手工补丁（0001、0002、0003）必须排在机械改名补丁（0004、0005、0006）之前。
# 原因在上游更新的流程里：那时机械改名补丁被跳过、改由重新跑规则来生成，只有手工补丁会被应用。
# 如果机械改名补丁排在前面，它会把同一文件里手工做的修改一并吸进去（它取的是工作区的整份文件），
# 等到重新生成时手工补丁里就没有这些改动了——身份隔离会在不知不觉中丢失。手工补丁在前，反过来则没有
# 问题：手工补丁吸进规则改过的内容，规则重跑一遍是幂等的。
#
# 补丁 0003（运行时身份）负责的文件。electron-builder.config.js 与 zcode-agent-runtime.ts 已由 0001 负责，
# 其中的身份修正（打包协议 scheme、Agent 配置目录名）因此记在 0001 名下。
RUNTIME_IDENTITY_FILES = [
    "docs/specs/p1a-external-env-renames.md",
    "packages/desktop/package.json",
    "packages/desktop/src/host/remotePromptAttachments.ts",
    "packages/desktop/src/host/sourceServerDirectory.ts",
    "packages/desktop/src/main/desktopDeepLinkUrl.ts",
    "packages/desktop/src/main/desktopLinuxAppImageIcon.ts",
    "packages/desktop/src/main/desktopLinuxDeepLinkRegistration.ts",
    "packages/desktop/src/main/desktopRuntimeEnv.ts",
    "packages/desktop/src/main/exportLogs.ts",
    "packages/desktop/test/desktopDeepLinkUrl.test.pending.ts",
    "packages/desktop/test/desktopProductIdentity.test.pending.ts",
    "packages/desktop/test/desktopZcodiumIdentity.test.ts",
    "packages/desktop/tsup.config.ts",
    "packages/services/src/node.ts",
    "packages/services/src/onboarding/localUsageEvidence.ts",
    "packages/services/src/paths.ts",
    "packages/services/src/storage/adapters/rootsResolver.ts",
    "packages/services/src/zcode-agent/zcodeAgentService.ts",
    # 项目库迁移 0005 里“按历史任务目录建项目”的过滤条件：新旧两种系统对话目录都要排除（库里存的是绝对路径，
    # 从官方 ZCode 迁移来的旧任务仍在 ~/.zcode/workspace/ 下）。连同固定三条已发布迁移校验值的测试一起手工维护。
    "packages/services/src/project-storage/migrate-projects.ts",
    "packages/services/src/project-storage/contract.test.ts",
    "packages/services/test/zcodiumNamespace.test.ts",
    "packages/shared/src/env-names.ts",
    "packages/shared/src/intranetDefaults.ts",
    "packages/shared/src/platform.ts",
    "packages/shared/test/env-names.test.ts",
    "packages/desktop/test/desktopRuntimeEnv.test.ts",
    "packages/desktop/test/tsupChunkIsolation.test.ts",
    "packages/ui/test/windowsFileLinkEscapeRemarkPlugin.test.ts",
    "apps/zcode-cli/packages/bootstrap/tests/plugins.test.ts",
]

PATCH_DEFINITIONS = [
    PatchDefinition(
        filename="0001-bundled-node-runtime.patch",
        title=(
            "内置 Node 运行时：打包时把官方 Node 的运行部分放进 resources/node，"
            "Agent 改用它启动并把其目录追加到 PATH；Linux 打包目标可用环境变量收窄。"
            "同一批文件里的身份修正也在这里：打包协议 scheme 改为 zcodium、Agent 全局配置目录改为 .zcodium/cli"
        ),
        files=[
            "docs/desktop-ci-cd.md",
            "docs/zcode-agent-app-integration.md",
            "packages/desktop/electron-builder.config.js",
            "packages/desktop/test/electronBuilderLinuxPackageTargets.test.ts",
            "packages/services/src/runtime-tools/runtimeCommandEnv.ts",
            "packages/services/src/runtime-tools/runtimeToolResolver.ts",
            "packages/services/src/zcode-agent/zcodeAgentProcessManager.ts",
            "packages/services/test/providerRuntimeResolver.test.ts",
            "packages/services/test/runtimeCommandEnv.test.ts",
            "packages/shared/src/zcode-agent-runtime.ts",
        ],
    ),
    PatchDefinition(
        filename="0002-ssh2-crypto-binding-glibc-2.28.patch",
        title="ssh2 原生加密模块兼容 glibc 2.28：用 .symver 把 dlsym 钉到 GLIBC_2.2.5",
        files=[
            "package.json",
            "patches/ssh2@1.17.0.patch",
            "pnpm-lock.yaml",
        ],
    ),
    PatchDefinition(
        filename="0003-zcodium-runtime-identity.patch",
        title=(
            "ZCodium 运行时身份：应用名、用户数据目录、单实例锁、启动器名字与图标、深链协议、"
            "用户级数据路径全部与官方 ZCode 分开；已发布的数据库迁移保持与上游一致，带着旧数据可以直接升级"
        ),
        files=RUNTIME_IDENTITY_FILES,
    ),
    PatchDefinition(
        filename="0004-zcodium-env-var-names.patch",
        title=mechanical_rewrites.REWRITES[0].title,
        rewrite=mechanical_rewrites.REWRITES[0].key,
    ),
    PatchDefinition(
        filename="0005-zcodium-project-config-dir.patch",
        title=mechanical_rewrites.REWRITES[1].title,
        rewrite=mechanical_rewrites.REWRITES[1].key,
    ),
    PatchDefinition(
        filename="0006-zcodium-deep-link-scheme.patch",
        title=mechanical_rewrites.REWRITES[2].title,
        rewrite=mechanical_rewrites.REWRITES[2].key,
    ),
]


def git_with_index(index_file: Path, *args: str) -> str:
    """用指定的临时索引文件执行 git 子命令，返回 stdout（去首尾空白）。只用于提交号、树号、文件清单这类输出。"""
    env = dict(os.environ, GIT_INDEX_FILE=str(index_file))
    result = run(["git", *args], cwd=SOURCE_DIR, env=env, check=True, capture=True)
    return result.stdout.strip()


def git_diff_with_index(index_file: Path, base: str, target: str) -> bytes:
    """用指定的临时索引文件执行 git diff-tree，按原始字节返回补丁内容。

    ┌─ What : git diff-tree -p --binary <参照树> <目标树>，stdout 不做任何文本处理，原样返回。
    │ Why  : 补丁正文的首尾空白和换行符都是有意义的。差异块的最后一行如果是“空行的上下文行”，整行只有
    │         一个空格——按文本去首尾空白会把它吃掉，补丁就少一行、应用时报“补丁损坏”；按文本读取还会把
    │         CRLF 换行改写成 LF，含 CRLF 的上下文行就对不上了。所以这里不走 run() 的文本解码。
    │ Who  : generate_one。
    │ When : 每个补丁生成时。
    │ Where: 源码目录；索引文件在系统临时目录。
    │ How  : 伪代码：
    │         1. GIT_INDEX_FILE 指向临时索引，运行 git diff-tree -p --binary --no-commit-id --no-color
    │         2. 命令失败时 die；成功时返回原始 stdout 字节
    """
    env = dict(os.environ, GIT_INDEX_FILE=str(index_file))
    result = subprocess.run(
        ["git", "diff-tree", "-p", "--binary", "--no-commit-id", "--no-color", base, target],
        cwd=str(SOURCE_DIR),
        env=env,
        stdout=subprocess.PIPE,
    )
    if result.returncode != 0:
        die(f"git diff-tree 失败（退出码 {result.returncode}）：{result.stderr.decode('utf-8', 'replace').strip()}")
    return result.stdout


def working_tree_paths(definition: PatchDefinition) -> list:
    """清单里的文件在源码目录中对应的路径字符串；一个都不存在的文件视为清单写错。"""
    paths = []
    for relative in definition.files:
        if not (SOURCE_DIR / relative).exists():
            die(f"{definition.filename} 的清单里有工作区不存在的文件：{relative}")
        paths.append(relative)
    return paths


def check_order_and_stale_files() -> None:
    """两条结构检查，不满足时报错退出。

    ┌─ What : ① 手工补丁必须全部排在机械改名补丁之前；② patches/ 下不能有 PATCH_DEFINITIONS 之外的 .patch 文件。
    │ Why  : ① 上游更新时机械改名补丁被跳过、由重跑规则重新生成，只有手工补丁会被应用。若机械改名补丁排在
    │           手工补丁前面，它会把同一文件里手工做的修改吸走，重新生成后手工补丁里就没有这些改动了。
    │         ② apply_patches.py 按文件名顺序应用 patches/ 下全部 .patch；改名或删除某个补丁后如果旧文件还在，
    │           它会被一起应用——轻则重复改动，重则把已经被取代的旧内容重新打回去。
    │ Who  : main。
    │ When : 生成补丁之前。
    │ Where: 只读 patches/ 目录。
    │ How  : 伪代码：
    │         1. 找到第一个机械改名补丁的下标；它之后若还有手工补丁 → 报错
    │         2. 列出 patches/*.patch；不在清单里的 → 报错并列出文件名
    """
    first_rewrite = next((i for i, d in enumerate(PATCH_DEFINITIONS) if d.rewrite), len(PATCH_DEFINITIONS))
    late_manual = [d.filename for d in PATCH_DEFINITIONS[first_rewrite:] if not d.rewrite]
    if late_manual:
        die("手工补丁必须排在机械改名补丁之前，下面这些手工补丁排在了后面：\n  " + "\n  ".join(late_manual))
    known = {d.filename for d in PATCH_DEFINITIONS}
    stale = sorted(p.name for p in PATCHES_DIR.glob("*.patch") if p.name not in known)
    if stale:
        die(
            "patches/ 下有不在 PATCH_DEFINITIONS 里的补丁文件，apply_patches.py 会把它们一起应用。"
            "确认已经不需要后删除：\n  " + "\n  ".join(stale)
        )


def check_no_shared_files() -> None:
    """同一个文件出现在两个手工补丁里时停下：补丁从工作区整体生成，后一个补丁对这个文件不会再有改动，
    清单重叠只会让人误以为改动被拆开了。遇到时请把它归到一个补丁中。"""
    owner: dict = {}
    for definition in PATCH_DEFINITIONS:
        for relative in definition.files:
            if relative in owner:
                die(f"文件 {relative} 同时出现在 {owner[relative]} 和 {definition.filename} 里；请把它归到一个补丁中")
            owner[relative] = definition.filename


def check_frozen_migrations() -> None:
    """已发布的数据库迁移必须与上游完全相同，否则报错退出。

    ┌─ What : 取源码目录里属于“冻结清单”的文件（mechanical_rewrites.is_frozen_migration），逐个确认工作区内容与 HEAD 一致。
    │ Why  : 这些文件里的 SQL 是迁移校验值的输入，用户库里记着上游已发布版本算出的值。改了一个字符，用上游 ZCodium
    │         （或本项目的旧包）建过数据的机器升级后就起不来——2026-12-20 出过这个事故：Storage preparation failed:
    │         sql_failed。改名规则已经跳过这些文件，但手工补丁的文件清单是人工维护的，仍可能有人把某个文件列进去，
    │         所以生成补丁之前再核对一次。
    │ Who  : main。
    │ When : 生成补丁之前。
    │ Where: 只读源码目录（git diff HEAD -- <文件…>）。
    │ How  : 伪代码：
    │         1. 冻结文件 = 源码文件里满足 is_frozen_migration 的那些
    │         2. 一个都没有 → 报错（清单的路径与上游对不上了，需要核对）
    │         3. git diff --name-only HEAD -- 这些文件；有输出 → 报错并列出文件
    """
    frozen = [item for item in mechanical_rewrites.source_files() if mechanical_rewrites.is_frozen_migration(item)]
    if not frozen:
        die(
            "没有找到任何已发布的数据库迁移文件：mechanical_rewrites._FROZEN_MIGRATION_PREFIXES 里的路径与上游对不上，"
            "请核对后再生成补丁。"
        )
    changed = git("diff", "--name-only", "HEAD", "--", *frozen).stdout.split()
    if changed:
        die(
            "已发布的数据库迁移被改动了，带着旧数据的机器升级后会起不来（迁移校验值对不上）：\n  "
            + "\n  ".join(changed)
            + "\n这些文件的 SQL 是校验值的输入，必须与上游逐字节一致。新增字段请另加一条新迁移，不要改已有的。"
        )
    log(f"已发布的数据库迁移：{len(frozen)} 个文件与上游完全一致")


def rewrite_paths(rewrite: mechanical_rewrites.Rewrite, base_tree: str) -> list:
    """读出参照树里的全部文本文件，返回规则会改动的文件（相对路径）。

    ┌─ What : 用 git cat-file --batch 一次进程读完整棵树，对每个文本文件试应用规则，收集结果有变化的路径。
    │ Why  : 机械改名补丁的文件清单不能手写（上千个），也不该靠记忆；“规则作用于参照树会改到谁”
    │         就是它唯一正确的定义，每次生成都重新算。
    │ Who  : generate_one。
    │ When : 生成机械改名补丁时。
    │ Where: 只读 git 对象库，不读工作区。
    │ How  : 伪代码：
    │         1. git ls-tree -r -z <参照树> → 每个条目（模式、类型、对象号、路径）
    │         2. 启动一个 git cat-file --batch，逐个送入对象号，读回“对象号 类型 大小”和正文
    │         3. 符号链接、二进制（含 NUL 或非 UTF-8）跳过；规则改写后内容有变化的记入结果
    """
    listing = run(["git", "ls-tree", "-r", "-z", base_tree], cwd=SOURCE_DIR, check=True, capture=True).stdout
    entries = []
    for item in listing.split("\0"):
        if not item:
            continue
        meta, _, path = item.partition("\t")
        mode, kind, sha = meta.split()
        if kind == "blob" and mode != "120000":
            entries.append((sha, path))
    changed = []
    process = subprocess.Popen(
        ["git", "cat-file", "--batch"], cwd=str(SOURCE_DIR), stdin=subprocess.PIPE, stdout=subprocess.PIPE
    )
    try:
        for sha, path in entries:
            process.stdin.write(f"{sha}\n".encode("ascii"))
            process.stdin.flush()
            header = process.stdout.readline().decode("ascii").split()
            size = int(header[2])
            content = process.stdout.read(size)
            process.stdout.read(1)
            if not mechanical_rewrites.is_text(content):
                continue
            original = content.decode("utf-8")
            if rewrite.apply(path, original) != original:
                changed.append(path)
    finally:
        process.stdin.close()
        process.wait()
    return changed


def generate_one(definition: PatchDefinition, previous: list) -> tuple:
    """生成一个层叠补丁，返回 (补丁文件的字节数, 它处理的文件清单)。

    ┌─ What : 以“HEAD + 前面所有补丁”为参照，按补丁的来源确定目标树，差异即本补丁。
    │ Why  : 工作区里是全部补丁改动的合集。要让每个补丁只含自己的改动，参照树必须已含前面的补丁；
    │         这样即使上游更新后某个补丁被改写，后面的补丁仍然以正确的前态生成。
    │ Who  : main 按顺序调用。
    │ When : 生成每个补丁时。
    │ Where: 临时索引放在系统临时目录，用完即删。
    │ How  : 伪代码：
    │         1. 临时索引 ← git read-tree HEAD
    │         2. 对前面每个补丁：git apply --cached <补丁>
    │         3. base ← git write-tree
    │         4. 确定文件清单：手工补丁用 PATCH_DEFINITIONS 的清单；
    │            机械改名补丁用 rewrite_paths(规则, base)
    │         5. git add -A -- <清单文件>（新增/修改/删除都会反映到临时索引）
    │         6. target ← git write-tree
    │         7. git diff-tree -p --binary base target 写入 patches/<文件名>（按原始字节写出）
    """
    with tempfile.TemporaryDirectory(prefix="zcodium-make-patches-") as temp:
        index_file = Path(temp) / "index"
        git_with_index(index_file, "read-tree", "HEAD")
        for patch_path in previous:
            git_with_index(index_file, "apply", "--cached", "--binary", str(patch_path))
        base = git_with_index(index_file, "write-tree")
        if definition.rewrite:
            paths = rewrite_paths(mechanical_rewrites.find_rewrite(definition.rewrite), base)
        else:
            paths = working_tree_paths(definition)
        if not paths:
            die(f"{definition.filename}：规则在当前源码上没有任何可改动的文件，补丁已无存在必要，请从 PATCH_DEFINITIONS 中删除它")
        git_with_index(index_file, "add", "-A", "--", *paths)
        target = git_with_index(index_file, "write-tree")
        diff = git_diff_with_index(index_file, base, target)
    output = PATCHES_DIR / definition.filename
    output.write_bytes(diff)
    return len(diff), paths


def verify_stacked_patches() -> None:
    """验证：HEAD 依次应用全部补丁得到的树，必须与“HEAD + 工作区全部改动”得到的树相同。"""
    with tempfile.TemporaryDirectory(prefix="zcodium-verify-patches-") as temp:
        patched_index = Path(temp) / "patched"
        worktree_index = Path(temp) / "worktree"
        git_with_index(patched_index, "read-tree", "HEAD")
        for definition in PATCH_DEFINITIONS:
            git_with_index(patched_index, "apply", "--cached", "--binary", str(PATCHES_DIR / definition.filename))
        patched_tree = git_with_index(patched_index, "write-tree")
        git_with_index(worktree_index, "read-tree", "HEAD")
        git_with_index(worktree_index, "add", "-A", "--", ".")
        worktree_tree = git_with_index(worktree_index, "write-tree")
    if patched_tree == worktree_tree:
        log(f"验证通过：全部补丁叠加后的树与工作区一致（{patched_tree[:12]}）")
        return
    names = run(
        ["git", "diff-tree", "-r", "--name-only", "--no-commit-id", patched_tree, worktree_tree],
        cwd=SOURCE_DIR,
        check=True,
        capture=True,
    ).stdout.split()
    die(
        "验证失败：全部补丁叠加后的树与工作区不一致。下面这些文件有改动但不在任何补丁的清单里"
        "（把它们加进 PATCH_DEFINITIONS，或者从工作区删掉）：\n  " + "\n  ".join(names)
    )


def main() -> int:
    require_source()
    PATCHES_DIR.mkdir(parents=True, exist_ok=True)
    head = git("rev-parse", "HEAD").stdout.strip()
    check_order_and_stale_files()
    check_no_shared_files()
    check_frozen_migrations()
    log(f"补丁基线：HEAD {head[:12]}（{app_version()}）")

    generated: list = []
    rewrite_touched: set = set()
    for definition in PATCH_DEFINITIONS:
        size, paths = generate_one(definition, generated)
        if definition.rewrite:
            rewrite_touched.update(paths)
        if size == 0:
            warn(f"{definition.filename} 是空的：这些文件相对前面的补丁没有改动")
        generated.append(PATCHES_DIR / definition.filename)
        log(f"已生成 {definition.filename}（{size:,} 字节，{len(paths)} 个文件）")

    verify_stacked_patches()

    # 工作区里有改动、但既不在任何手工清单里、也没有被任何规则改动的文件：只警告，由维护者决定归到哪个补丁。
    covered = {relative for definition in PATCH_DEFINITIONS for relative in definition.files} | rewrite_touched
    status_lines = git("status", "--porcelain").stdout.splitlines()
    uncovered = [line[3:] for line in status_lines if line[3:] not in covered]
    if uncovered:
        warn("以下改动没有写进任何补丁：\n  " + "\n  ".join(uncovered))

    BASELINE_FILE.write_text(
        json.dumps(
            {
                "upstream": UPSTREAM_REPO,
                "commit": head,
                "version": app_version(),
                "patches": [definition.filename for definition in PATCH_DEFINITIONS],
                "titles": {definition.filename: definition.title for definition in PATCH_DEFINITIONS},
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    log(f"基线信息已写入 {BASELINE_FILE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
