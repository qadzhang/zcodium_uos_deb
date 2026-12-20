#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""机械改名规则：把源码里成规模、纯机械的名字替换写成可重复执行的规则。

┌─ What : 定义若干“改写规则”，每个规则是一个纯函数 (相对路径, 文本) → 新文本；提供命令行入口把规则
│         应用到源码工作区。make_patches.py 用同一份规则圈定文件、生成补丁。
│ Why  : ZCodium 与官方 ZCode 必须是系统里完全不同的两个东西：环境变量名、项目内配置目录名、深链协议名
│         都不能与 ZCode 相同。这类改名涉及上千个文件、几千行，手改既做不完也容易漏；更麻烦的是上游每次
│         更新都会带来新的旧名字。写成规则之后：规则本身就是“补丁的完整定义”，上游更新后重新跑一遍规则、
│         重新生成补丁即可，不需要人工合并冲突。
│ Who  : 维护者（上游更新之后）；make_patches.py 生成补丁时。
│ When : 第一次启用某条规则时；之后每次上游更新之后。
│ Where: 只改源码目录里属于源码的文本文件（受版本控制的 + 未跟踪且未被忽略的），不碰依赖、构建产物和二进制文件。
│ How  : 伪代码：
│         1. 列出源码目录里全部源码文件（受版本控制的 + 未跟踪且未被忽略的）
│         2. 逐个读出内容；含 NUL 字节或不是 UTF-8 的（二进制）跳过
│         3. 对文本应用规则；结果有变化的才写回（--check 时只统计不写）
"""

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass
from typing import Callable

from common import SOURCE_DIR, die, log, require_source


@dataclass(frozen=True)
class Rewrite:
    """一条机械改写规则。apply 是纯函数：(相对路径, 文本) → 新文本，不需要改动时原样返回。"""

    key: str
    title: str
    apply: Callable[[str, str], str]


# ── 冻结文件：已发布的数据库迁移 ───────────────────────────────────────────────
# 这些文件里的 SQL 是“迁移校验值”的输入：迁移器把每条已执行迁移的 SQL 做 SHA-256 记进库里的迁移账本
# （schema_migration / tasks_schema_migration），之后每次启动都重新算一遍比对，对不上就拒绝打开这个库。
# 上游的迁移契约写得很明确：历史 SQL 发布后不可修改（packages/shared/src/sqlite-migrations/contract.ts、
# packages/services/src/project-storage/CONTRACT.md）。所以它们必须与上游逐字节一致——改了一个字符，
# 所有由上游 ZCodium（或本项目的旧包）建过数据的机器，装上新包就起不来。
# 2026-12-20 实际出过这个事故：规则二把迁移 0006 里的 '*/.zcode/workspace/default' 改成了 .zcodium，
# 校验值随之变化，带着旧数据启动时报 Storage preparation failed: sql_failed。
# 三条规则对这些文件一律不改动；make_patches.py 另有一道检查，确认它们与上游完全相同。
# 清单覆盖全部三个带校验值的迁移账本：
# · 项目库（tasks-index 的 schema_migration）：project-storage 下的 0005–0007；
# · 任务库（tasks_schema_migration）：tasksDatabase 与 task-groups 下的各条迁移；
# · 会话库（Agent 的 db.sqlite）：session-store 下的 0001–0024。
# 连同它们的测试一起冻结：测试里的路径必须与被测的冻结 SQL 一致，改了测试就测不到真实行为。
_FROZEN_MIGRATION_PREFIXES = (
    "packages/shared/src/sqlite-migrations/",
    "packages/services/src/project-storage/index.ts",
    "packages/services/src/project-storage/schema.ts",
    "packages/services/src/project-storage/schema.baseline.sql",
    "packages/services/src/project-storage/default-workspace/",
    "packages/services/src/project-storage/migration-order/",
    "packages/services/src/session/tasksDatabase/",
    "packages/services/src/task-groups/migration-v6.ts",
    "apps/zcode-cli/packages/adapters/src/storage/session-store/migrations.ts",
    "apps/zcode-cli/packages/adapters/src/storage/session-store/migrations/",
)
_FROZEN_MIGRATION_SUFFIXES = ("schema.baseline.sql",)


def is_frozen_migration(path: str) -> bool:
    """判断一个源码文件是不是“已发布的数据库迁移”定义（见 _FROZEN_MIGRATION_PREFIXES 上方的说明）。"""
    return path.startswith(_FROZEN_MIGRATION_PREFIXES) or path.endswith(_FROZEN_MIGRATION_SUFFIXES)


# ── 规则一：环境变量 ───────────────────────────────────────────────────────────
# 不参与改名的文件：
# · 记录“上游当初把对外变量改名一半”的历史文档：里面的 ZCODE_* 是在叙述历史，不是程序在用的名字；
# · 环境变量的读写函数及其测试、构建产物隔离测试：它们故意写着官方的 ZCODE_* 名字，用来验证
#   “带着官方变量时本应用不读、也不写它”。改掉这些名字，测试就失去了意义。
_ENV_RENAME_EXCLUDED = (
    "docs/specs/p1a-external-env-renames.md",
    "packages/shared/src/env-names.ts",
    "packages/shared/test/env-names.test.ts",
    "packages/desktop/test/tsupChunkIsolation.test.ts",
)


def _rename_env_vars(path: str, text: str) -> str:
    """ZCODE_XXX → ZCODIUM_XXX。

    连同代码里同名的常量、类型成员一起改（例如 ZCODE_AGENT_RUNTIME → ZCODIUM_AGENT_RUNTIME），否则字符串
    改了而标识符没改，反而对不上。ZCODIUM_ 里不含子串 ZCODE_，所以重复执行是幂等的。
    """
    if path.startswith(_ENV_RENAME_EXCLUDED) or is_frozen_migration(path):
        return text
    return text.replace("ZCODE_", "ZCODIUM_")


# ── 规则二：项目内配置目录与配置文件 ─────────────────────────────────────────────
# Markdown 里只改代码片段：带反引号或引号的行，以及围栏代码块里的行；纯正文里提到官方 ZCode 的 ~/.zcode 是在
# 说明“要与它隔离”，不能改。代码文件里则整行都改，注释也在其列：上游注释里的 .zcode 全是在描述本应用自己的目录（工作流草稿目录、
# 凭据文件、远程安装目录……），代码改成 .zcodium 之后注释必须同步，否则就是在误导后来的维护者。
_PROJECT_DIR_QUOTES = ("\"", "'", "`")
_MARKDOWN_SUFFIXES = (".md", ".mdx")
# 整行注释以 # 开头的文件类型。
_HASH_COMMENT_SUFFIXES = (".yml", ".yaml", ".sh", ".py", ".toml")
# 前面不能是标识符字符：window.zcode.xxx（程序内部接口名）、dev.zcode.cua-helper（应用标识）、
# _meta.zcode.xxx（协议字段）都不是目录名。前面也不能是 ) 或 ]：(window as X).zcode、asRecord(x).zcode
# 是成员访问，不是以点开头的目录名。前面也不能是点：...zcode 是对象展开语法。后面还不能紧跟点号：
# mcp.zcode.example 这类域名不受影响。
_PROJECT_DIR_PATTERN = re.compile(r"(?<![\w)\].])\.zcode(?![-.\w])")
_PROJECT_CONFIG_FILE_PATTERN = re.compile(r"(?<![\w./-])zcode\.json(?!\w)")
# ZCodium 自己的内部文件名，一并去掉 zcode 字样。
_MARKER_RENAMES = (
    (".zcode-share", ".zcodium-share"),
    (".zcode-runtime-tool", ".zcodium-runtime-tool"),
    (".zcode-bundled-skills-seed", ".zcodium-bundled-skills-seed"),
    (".zcode-plugin-seed", ".zcodium-plugin-seed"),
)
# 这些文件里的 .zcode / zcode:// 指的就是官方 ZCode 的目录与协议，必须原样保留。分两类：
# · “有意读取官方旧数据”的功能：数据根迁移（从 ~/.zcode 复制到 ~/.zcodium）、旧版配置导入及其文档；
# · 本项目手写的身份文件（运行时身份补丁负责）：它们在断言或说明“与官方的 ~/.zcode、zcode:// 隔离”——
#   里面故意放着官方的名字，用来验证本应用不认它。
# 注意别按文件名里的 legacy 一刀切：名字带 legacy 的测试如果写的是项目内的 .zcode/（如 app-subagent-legacy-init），
# 那是项目配置目录，必须跟着改。
_LEGACY_READER_PREFIXES = (
    "packages/shared/src/data-root.ts",
    "packages/services/src/data-root/",
    "packages/services/src/paths.ts",
    "packages/services/src/storage/adapters/rootsResolver.ts",
    # 项目库迁移里“按历史任务目录建项目”的过滤条件：它排除的是系统对话目录，其中 ~/.zcode/workspace/ 是从官方
    # ZCode 迁移来的旧任务所在的目录（库里存的是绝对路径）。连同解释它的注释、固定迁移校验值的测试一起保留，
    # 由运行时身份补丁手工维护（本应用自己的 ~/.zcodium/workspace/ 是补丁另加的一个条件）。
    "packages/services/src/project-storage/migrate-projects.ts",
    "packages/services/src/project-storage/contract.test.ts",
    "packages/services/test/dataRootMigration.test.ts",
    "packages/services/test/dataRootInitializer.test.ts",
    "packages/services/test/legacy",
    "packages/services/test/zcodiumNamespace.test.ts",
    "packages/desktop/test/desktopZcodiumIdentity.test.ts",
    "packages/desktop/src/main/mcpUserDirectory/legacy.ts",
    "apps/zcode-cli/packages/bootstrap/src/app/legacy-cli-",
    "apps/zcode-cli/packages/bootstrap/tests/legacy-",
    "apps/zcode-cli/packages/bootstrap/tests/helpers/legacy-",
    "docs/migration/legacy-session-restore-skill.md",
    "docs/specs/zcodium-data-root.md",
)


# “恢复旧会话”插件不能整份跳过：它里面只有“旧会话的来源”是官方目录，写入目标却是本应用自己的库。
# 来源：~/.zcode/v2/sessions（文档与命令行里的写法）、join(homedir(), ".zcode", "v2", "sessions")（脚本里的写法）。
# 写入目标：任务索引、会话库。整份跳过的话，这两个目标会留在 ~/.zcode 下——“恢复”就把数据写进官方 ZCode 的
# 数据库了。所以对这几个文件只放过含“来源路径”的行，其余照常改写。
_LEGACY_SESSION_RESTORE_PATHS = (
    "apps/zcode-cli/packages/restore-legacy-sessions-plugin/",
    "docs/restore-legacy-sessions-official-plugin.md",
)
_LEGACY_SESSION_SOURCE = re.compile(r"""\.zcode(?:/|["']\s*,\s*["'])(?:v2(?:/|["']\s*,\s*["']))?sessions""")

# SQL 里按“官方旧工作区路径”过滤已保存数据的匹配模式，例如迁移 0005 的 NOT GLOB '*/.zcode/workspace/*'。
# 库里存的是任务的绝对路径：从官方 ZCode 迁移过来的旧任务，根路径仍在 ~/.zcode/workspace/ 之下，永远不变。
# 这种模式是在“认出旧数据”，改成本应用自己的目录名就再也认不出了。它必须原样保留；本应用自己的工作区
# （~/.zcodium/workspace/）由手工补丁另加一个条件来排除（packages/services/src/project-storage/migrate-projects.ts）。
_LEGACY_WORKSPACE_GLOB = re.compile(r"""\*/\.zcode/workspace/(?:\*|default)(?=["'])""")


def _rename_outside_protected(line: str, protected: "re.Pattern") -> str:
    """把一行里“受保护的片段”之外的部分按规则改名，受保护的片段本身原样保留。

    ┌─ What : 用 protected 找出行内全部受保护片段，只对其间的片段做替换，再拼回一行。
    │ Why  : 不能整行放行。技能说明的描述是一整行，里面既有来源 `~/.zcode/v2/sessions`，又有写入目标
    │         `~/.zcode/cli/db/db.sqlite`；整行放行会把写入目标也留在官方目录下。
    │ Who  : _rename_project_config_dir。
    │ When : 某一行里出现官方旧会话来源路径，或官方旧工作区的匹配模式时。
    │ Where: 纯函数。
    │ How  : 伪代码：
    │         1. 游标从行首开始，逐个找受保护片段
    │         2. 把“游标到本次匹配开头”之间的片段改名，接上原样的受保护片段，游标移到匹配末尾
    │         3. 最后一段（最后一个受保护片段之后到行尾）同样改名
    """
    parts = []
    cursor = 0
    for match in protected.finditer(line):
        parts.append(_rename_dir_names(line[cursor : match.start()]))
        parts.append(match.group(0))
        cursor = match.end()
    parts.append(_rename_dir_names(line[cursor:]))
    return "".join(parts)


def _rename_dir_names(line: str) -> str:
    """对一个片段做规则二的替换：.zcode/ → .zcodium/、zcode.json → zcodium.json、几个内部文件名。"""
    line = _PROJECT_DIR_PATTERN.sub(".zcodium", line)
    line = _PROJECT_CONFIG_FILE_PATTERN.sub("zcodium.json", line)
    for old, new in _MARKER_RENAMES:
        line = line.replace(old, new)
    return line


def _rename_project_config_dir(path: str, text: str) -> str:
    """项目里的 .zcode/ 目录与 zcode.json → .zcodium/ 与 zcodium.json。

    代码文件里整行都改（字符串字面量、正则字面量、注释）；.zcode-plugin（插件包的清单目录，属于插件格式约定）不改，
    否则现有的官方插件包一个都装不上。
    不改的文件：_LEGACY_READER_PREFIXES（有意读取官方旧数据的功能、本项目手写的身份文件）、已发布的数据库迁移
    （is_frozen_migration，它们的 SQL 是迁移校验值的输入）。
    不改的片段（见 _LEGACY_SESSION_SOURCE、_LEGACY_WORKSPACE_GLOB）：官方旧工作区的匹配模式（任何文件）、
    旧会话的来源路径（仅限“恢复旧会话”插件的文件，见 _LEGACY_SESSION_RESTORE_PATHS 上方的说明）——它们是在
    “认出官方的旧数据”，改成本应用的名字就认不出了。"""
    if path.startswith(_LEGACY_READER_PREFIXES) or is_frozen_migration(path):
        return text
    # “旧会话来源路径”只在恢复旧会话的插件里保护，不能放宽到所有文件：很多文档里写的 ~/.zcode/v2/sessions
    # 是本应用自己的会话目录，必须跟着改名。
    patterns = [_LEGACY_WORKSPACE_GLOB.pattern]
    if path.startswith(_LEGACY_SESSION_RESTORE_PATHS):
        patterns.insert(0, _LEGACY_SESSION_SOURCE.pattern)
    protected = re.compile("|".join(patterns))
    lines = []
    for line, hit in zip(text.splitlines(keepends=True), _line_hits(path, text, skip_code_comments=False)):
        if hit:
            # 行里有受保护片段时只改片段之外的部分；没有时整行按规则改名。
            line = _rename_outside_protected(line, protected) if protected.search(line) else _rename_dir_names(line)
        lines.append(line)
    return "".join(lines)


# ── 规则三：深链协议 ────────────────────────────────────────────────────────────
def _rename_deep_link_scheme(path: str, text: str) -> str:
    """深链协议 zcode:// → zcodium://。

    ZCodium 只注册 zcodium://（打包配置与桌面端的解析都在运行时身份补丁里改了），测试与文档里
    直接写死的 zcode:// 链接必须跟着改，否则登录回调、打开工作区这类用例发出去的链接本应用根本不认。
    这一条不改注释：注释里的 zcode:// 是在说明“官方 ZCode 的协议是什么”（例如解释两者为什么不能共用协议），
    改了会把事实写错。zcodium:// 里不含子串 zcode://，重复执行是幂等的。"""
    if path.startswith(_LEGACY_READER_PREFIXES) or is_frozen_migration(path):
        return text
    lines = []
    for line, hit in zip(text.splitlines(keepends=True), _line_hits(path, text, skip_code_comments=True)):
        if hit:
            line = line.replace("zcode://", "zcodium://")
        lines.append(line)
    return "".join(lines)


def _line_hits(path: str, text: str, skip_code_comments: bool) -> list:
    """逐行判断某一行要不要改，返回与行等长的布尔表。

    ┌─ What : Markdown 取“带反引号或引号的行”“围栏代码块里的行”“文件头部元数据（YAML front matter）里的行”，纯正文不动；代码文件在 skip_code_comments
    │         为真时跳过整行注释，为假时整行都取。
    │ Why  : Markdown 的纯正文经常在说明“官方 ZCode 用的目录/协议是什么，本应用要与它隔离”，改了反而把事实
    │         写错；而代码片段（反引号或引号里的、围栏代码块里的）是程序在用的名字，里面的路径必须跟着改。
    │         文件头部的元数据（第一行是 ---、到下一行 --- 为止）是给程序读的结构化内容，不是正文——技能说明的
    │         description 就写在这里，里面同样会出现路径。
    │         代码文件里的注释要不要改，取决于注释里的旧名字说的是谁：目录名（规则二）说的是本应用自己，
    │         要同步；协议名（规则三）说的是官方 ZCode，不能动，所以由调用方决定。
    │         正则字面量（斜杠分隔、点不转义的写法）里既没有引号也没有转义的点，不能靠引号识别，代码文件只能
    │         按整行来取。
    │ Who  : _rename_project_config_dir、_rename_deep_link_scheme。
    │ When : 对每个文件应用规则时。
    │ Where: 纯函数，不读写文件。
    │ How  : 伪代码：
    │         1. Markdown 文件：首行是 --- 时进入“头部元数据”，到下一行 --- 为止，中间的行命中（两条 --- 本身不命中）
    │         2. 以 ``` 或 ~~~ 开头的行切换“在代码块内”的状态（围栏行本身不命中）；
    │            在代码块内 → 命中；否则该行含任一引号或反引号 → 命中
    │         3. 其他文件：skip_code_comments 为假 → 全部命中
    │         4. skip_code_comments 为真：去掉行首空白后以 //、*、/* 开头的是整行注释，不命中；以 # 开头的
    │            注释只对 yml / yaml / sh / py / toml 这类文件成立；其余的行命中
    """
    markdown = path.endswith(_MARKDOWN_SUFFIXES)
    comment_marks = ("//", "*", "/*", "#") if path.endswith(_HASH_COMMENT_SUFFIXES) else ("//", "*", "/*")
    hits = []
    in_fence = False
    front_matter = "closed"
    if markdown and text.startswith("---\n"):
        front_matter = "first"  # 文件的第一行就是 ---：它之后到下一条 --- 之间是头部元数据
    fence = ""
    for line in text.splitlines(keepends=True):
        if markdown:
            stripped = line.lstrip()
            if front_matter == "open" and stripped.rstrip("\r\n") == "---":
                front_matter = "closed"
                hits.append(False)
                continue
            if front_matter == "first":
                front_matter = "open"
                hits.append(False)
                continue
            if front_matter == "open":
                hits.append(True)
                continue
            marker = stripped[:3]
            if marker == "```" or marker == "~~~":
                if not in_fence:
                    in_fence, fence = True, marker
                elif marker == fence:
                    in_fence = False
                hits.append(False)
                continue
            hits.append(in_fence or any(quote in line for quote in _PROJECT_DIR_QUOTES))
        elif skip_code_comments:
            hits.append(not line.lstrip().startswith(comment_marks))
        else:
            hits.append(True)
    return hits


REWRITES = (
    Rewrite(
        key="env-vars",
        title="环境变量与同名常量全部改用 ZCODIUM_ 前缀，不再与官方 ZCode 的 ZCODE_* 同名",
        apply=_rename_env_vars,
    ),
    Rewrite(
        key="project-config-dir",
        title="项目内配置目录 .zcode/ 与配置文件 zcode.json 改为 .zcodium/ 与 zcodium.json",
        apply=_rename_project_config_dir,
    ),
    Rewrite(
        key="deep-link-scheme",
        title="深链协议 zcode:// 改为 zcodium://（登录回调、打开工作区、分享导入等链接）",
        apply=_rename_deep_link_scheme,
    ),
)


def find_rewrite(key: str) -> Rewrite:
    """按 key 找规则；找不到时报错并列出可用的 key。"""
    for rewrite in REWRITES:
        if rewrite.key == key:
            return rewrite
    die(f"没有名为 {key} 的改写规则。可用的规则：" + "、".join(item.key for item in REWRITES))


def is_text(content: bytes) -> bool:
    """判断文件内容是不是 UTF-8 文本：含 NUL 字节或解码失败的都是二进制。"""
    return b"\0" not in content and _decodes(content)


def _decodes(content: bytes) -> bool:
    try:
        content.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


def source_files() -> list:
    """源码目录里属于源码的文件（相对路径）：受版本控制的，加上尚未纳入版本控制、但也没被 .gitignore 忽略的。

    ┌─ What : git ls-files --cached --others --exclude-standard，去重后返回。
    │ Why  : 新增的源码文件在提交之前是“未跟踪”的，git ls-files 默认不列出它们——本项目的两个身份测试就是这样的
    │         新文件，里面故意写着官方的 zcode:// 链接。只看已跟踪文件，--check 会漏掉它们并报告“0 处改动”，
    │         而补丁生成脚本是从补丁叠加后的树出发的，会处理到它们，两边就对不上。依赖和构建产物都被
    │         .gitignore 排除，--exclude-standard 保证它们不会混进来。
    │ Who  : apply_to_worktree。
    │ When : 把规则应用到工作区、或检查还有多少文件会被改动时。
    │ Where: 源码目录。
    │ How  : 伪代码：
    │         1. git ls-files --cached --others --exclude-standard -z
    │         2. 按 NUL 切分、解码、去重（已跟踪又被列出的不重复）
    """
    result = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=str(SOURCE_DIR),
        check=True,
        stdout=subprocess.PIPE,
    )
    return sorted({item.decode("utf-8") for item in result.stdout.split(b"\0") if item})


def apply_to_worktree(rewrite: Rewrite, check_only: bool) -> int:
    """把规则应用到源码工作区，返回内容发生变化的文件数。check_only 为真时只统计，不写任何文件。"""
    changed = []
    for relative in source_files():
        path = SOURCE_DIR / relative
        if not path.is_file() or path.is_symlink():
            continue
        content = path.read_bytes()
        if not is_text(content):
            continue
        original = content.decode("utf-8")
        rewritten = rewrite.apply(relative, original)
        if rewritten != original:
            changed.append((path, rewritten))
    if not check_only:
        for path, rewritten in changed:
            path.write_text(rewritten, encoding="utf-8", newline="")
    return len(changed)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="把机械改名规则应用到源码工作区。")
    parser.add_argument("rewrite", help="规则名：" + "、".join(item.key for item in REWRITES))
    parser.add_argument("--check", action="store_true", help="只报告会改动多少个文件，不写入")
    args = parser.parse_args(argv)
    require_source()
    rewrite = find_rewrite(args.rewrite)
    count = apply_to_worktree(rewrite, args.check)
    verb = "会被改动" if args.check else "已改动"
    log(f"规则 {rewrite.key}：{verb} {count} 个文件")
    return 0


if __name__ == "__main__":
    sys.exit(main())
