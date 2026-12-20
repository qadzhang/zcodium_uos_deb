#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""公共函数、路径约定与环境变量。其余脚本通过 `from common import ...` 复用。

┌─ What : 项目级的常量（目录位置、要内置的 Node 版本与校验值、镜像地址）和通用函数
│         （日志、子进程、下载校验、解压、工具链准备、构建环境、校验值清单）。
│ Why  : 构建、补丁、deb 转换、校验多个脚本都要用到同一套路径和同一次工具链判断，各写一遍会漂移；
│         内置 Node 的版本和 SHA-256 是本项目的“事实源”，只能有一个地方。
│ Who  : scripts/ 下的全部脚本。
│ When : 被各脚本 import 时加载常量；函数按需调用。
│ Where: 本项目 scripts/common.py。只用 Python 标准库（3.9+），不依赖第三方包。
│ How  : 所有位置都由“本文件所在目录”和环境变量推导，不写死任何机器上的绝对路径：
│         项目目录 = 本文件的上一级；源码目录默认是 项目目录/ZCodium，可用 ZCODIUM_SOURCE_DIR 覆盖；
│         其余同理。内置 Node 默认就是随包打进 AppImage 的那一份，构建和运行用同一个版本。
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request
from pathlib import Path
from typing import Optional

# ── 目录约定 ─────────────────────────────────────────────────────────────────
PROJECT_DIR = Path(__file__).resolve().parent.parent


def _env_path(name: str, default: Path) -> Path:
    """读环境变量指定的目录；没有设置时返回默认值。相对路径按当前工作目录解析成绝对路径。"""
    value = os.environ.get(name, "").strip()
    return Path(value).expanduser().resolve() if value else default


SOURCE_DIR = _env_path("ZCODIUM_SOURCE_DIR", PROJECT_DIR / "ZCodium")
DIST_DIR = _env_path("ZCODIUM_DIST_DIR", PROJECT_DIR / "dist")
CACHE_DIR = _env_path("ZCODIUM_CACHE_DIR", PROJECT_DIR / "cache")
TOOLS_BIN_DIR = PROJECT_DIR / ".tools" / "bin"
SCRIPTS_DIR = PROJECT_DIR / "scripts"

# ── 上游仓库 ─────────────────────────────────────────────────────────────────
UPSTREAM_REPO = "https://github.com/ZCodium-project/ZCodium.git"
# GitHub 直连在国内经常不通。镜像站只负责传输，内容是否可信要用 GitHub 官方 API 核对提交号（见 README）。
UPSTREAM_MIRROR_REPO = "https://gh-proxy.com/https://github.com/ZCodium-project/ZCodium.git"

# ── 随包内置的 Node（同时作为构建用的 Node）─────────────────────────────────────
# Why：目标系统 UOS V20 没有安装 Node，Agent 派生的 MCP 服务、技能脚本和 npm / npx 命令都没有解释器可用。
# 版本与 SHA-256 取自 nodejs.org 官方发布页的 SHASUMS256.txt；升级 Node 时两处一起改。
NODE_VERSION = "24.24.0"
NODE_DIST_NAME = f"node-v{NODE_VERSION}-linux-x64"
NODE_TARBALL_NAME = f"{NODE_DIST_NAME}.tar.xz"
NODE_TARBALL_SHA256 = "e18f625c59096773a08eabc889e41a9b44a265478ca3ad36441b66f8216dde17"
# 下载顺序：官方源 → 国内镜像。两个地址上的文件同名同内容，都要过上面的 SHA-256 才会使用。
NODE_DOWNLOAD_URLS = (
    f"https://nodejs.org/dist/v{NODE_VERSION}/{NODE_TARBALL_NAME}",
    f"https://npmmirror.com/mirrors/node/v{NODE_VERSION}/{NODE_TARBALL_NAME}",
)
NODE_CACHE_DIR = CACHE_DIR / f"node-v{NODE_VERSION}"
NODE_TARBALL_PATH = NODE_CACHE_DIR / NODE_TARBALL_NAME
NODE_EXTRACT_DIR = NODE_CACHE_DIR / "x"
# 解压后的根目录（node-vX.Y.Z-linux-x64/）。打包时整目录交给 electron-builder，落到包内 resources/node。
BUNDLED_NODE_DIR = NODE_EXTRACT_DIR / NODE_DIST_NAME

# ── 依赖与运行时资源的下载源（全部可用环境变量覆盖）─────────────────────────────
NPM_REGISTRY = os.environ.get("ZCODIUM_NPM_REGISTRY", "https://registry.npmmirror.com")
COREPACK_NPM_REGISTRY = os.environ.get("COREPACK_NPM_REGISTRY", NPM_REGISTRY)
# 上游 electron-builder 配置里 Electron 的默认镜像就是 npmmirror；这里显式给出，便于一处修改。
ELECTRON_MIRROR = os.environ.get("ELECTRON_MIRROR", "https://npmmirror.com/mirrors/electron/")
# electron-builder 自己的辅助工具（AppImage 打包器、mksquashfs 等）默认从 GitHub Releases 下载。
ELECTRON_BUILDER_BINARIES_MIRROR = os.environ.get(
    "ELECTRON_BUILDER_BINARIES_MIRROR",
    "https://registry.npmmirror.com/-/binary/electron-builder-binaries/",
)
# 上游要求的 Node 主版本（根 package.json 的 engines.node 是 >=24.0.0）。
REQUIRED_NODE_MAJOR = 24
# 全量类型检查（tsc -b）单个进程要好几 GB 内存；上游 CI 用 6144。内存小的机器用环境变量调低。
NODE_MAX_OLD_SPACE_MB = os.environ.get("ZCODIUM_NODE_MAX_OLD_SPACE", "6144")

# 本项目自己的开关：允许从外层环境带进来覆盖默认值。其余 ZCODE_* / ZCODIUM_* 一律不继承（见 sanitized_environment）。
PROJECT_ENV_KNOBS = {
    "ZCODIUM_SOURCE_DIR",
    "ZCODIUM_DIST_DIR",
    "ZCODIUM_CACHE_DIR",
    "ZCODIUM_NPM_REGISTRY",
    "ZCODIUM_BUILD_NODE_DIR",
    "ZCODIUM_NODE_MAX_OLD_SPACE",
    "ZCODIUM_DEB_REVISION",
    "ZCODIUM_DEB_MAINTAINER",
    "ZCODIUM_REMOTE_ASSET_CDN_BASE_URL",
}


def sanitized_environment() -> dict:
    """返回一份去掉 ZCode 运行时变量的环境副本。

    ┌─ What : 从当前进程的环境里剔除所有 ZCODE_*、ZAI_*、GLM_* 变量，以及不在 PROJECT_ENV_KNOBS 里的 ZCODIUM_* 变量。
    │ Why  : 本项目经常是在 ZCode 桌面端里让 Agent 来构建的。ZCode 会给自己的子进程注入一批运行时变量
    │         （ZCODE_APP_VERSION、ZCODE_BUILD_COMMIT_ID、ZCODE_BFS_BINARY、ZCODE_RUNTIME_ENV 等），
    │         而上游的构建脚本恰恰会读其中一些：曾因此把宿主 ZCode 的版本号 4.2.1 当成了应用版本写进产物。
    │         构建结果必须只取决于源码和本项目的开关，不能取决于“从哪里启动的构建”。
    │ Who  : toolchain_env。
    │ When : 每次为子进程准备环境时。
    │ Where: 只影响传给子进程的环境，不修改当前进程。
    │ How  : 伪代码：
    │         1. 逐个变量判断：以 ZCODE_ / ZAI_ / GLM_ 开头 → 丢弃
    │         2. 以 ZCODIUM_ 开头且不是本项目的开关 → 丢弃
    │         3. 其余原样保留
    """
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("ZCODE_", "ZAI_", "GLM_"))
        and not (key.startswith("ZCODIUM_") and key not in PROJECT_ENV_KNOBS)
    }


# ── 日志与错误 ───────────────────────────────────────────────────────────────
def log(message: str) -> None:
    """普通进度信息。"""
    print(f"\033[1;34m[{time.strftime('%H:%M:%S')}]\033[0m {message}", flush=True)


def warn(message: str) -> None:
    """警告：不影响继续执行，但需要人看一眼。"""
    print(f"\033[1;33m[警告]\033[0m {message}", file=sys.stderr, flush=True)


def die(message: str, code: int = 1) -> None:
    """致命错误：打印原因并以非零状态结束进程。"""
    print(f"\033[1;31m[错误]\033[0m {message}", file=sys.stderr, flush=True)
    sys.exit(code)


# ── 子进程 ───────────────────────────────────────────────────────────────────
def run(
    command: list,
    cwd: Optional[Path] = None,
    env: Optional[dict] = None,
    check: bool = True,
    capture: bool = False,
) -> subprocess.CompletedProcess:
    """执行一条外部命令。

    ┌─ What : 运行 command，按需替换环境变量，按需收集输出。
    │ Why  : 各脚本都要调用 git / pnpm / dpkg-deb 等外部程序，统一在这里处理编码和出错时的信息。
    │ Who  : 所有需要调用外部程序的脚本。
    │ When : 随时。
    │ Where: cwd 是工作目录；不传则沿用当前目录。
    │ How  : 伪代码：
    │         1. 统一按 UTF-8 解码输出，避免中文输出被按系统 locale 解码失败
    │         2. capture=True 时收集 stdout/stderr
    │         3. check=True 且退出码非 0 → die，并把收集到的输出一并打印
    │         4. check=False 时把退出码交给调用方判断
    """
    command_text = " ".join(str(part) for part in command)
    try:
        result = subprocess.run(
            [str(part) for part in command],
            cwd=str(cwd) if cwd else None,
            env=env,
            check=False,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
        )
    except FileNotFoundError:
        if check:
            die(f"找不到命令：{command[0]}")
        raise
    if check and result.returncode != 0:
        detail = ""
        if capture:
            detail = f"\n--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}"
        die(f"命令失败（退出码 {result.returncode}）：{command_text}{detail}", result.returncode or 1)
    return result


def git(*args: str, cwd: Optional[Path] = None, check: bool = True) -> subprocess.CompletedProcess:
    """在源码目录（或指定目录）执行 git 子命令的简写；默认收集输出。"""
    return run(["git", *args], cwd=cwd or SOURCE_DIR, check=check, capture=True)


# ── 文件工具 ─────────────────────────────────────────────────────────────────
def sha256_of(path: Path, chunk_size: int = 1 << 20) -> str:
    """计算文件的 SHA-256。分块读取，几百 MB 的产物也不会占满内存。"""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def read_json(path: Path) -> dict:
    """读一个 JSON 文件（UTF-8）。"""
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def download(url: str, destination: Path, sha256: Optional[str] = None, timeout: int = 120) -> None:
    """下载一个文件到 destination；给了 sha256 时校验，不符则删除并报错。

    ┌─ What : 用标准库下载 url，落盘为 destination，可选做内容校验。
    │ Why  : 下载缓存可能因网络中断而损坏；只有校验通过的文件才会被后续步骤使用。
    │ Who  : ensure_bundled_node。
    │ When : 缓存里没有该文件，或缓存文件的校验值不对时。
    │ Where: destination 的父目录不存在时自动创建。
    │ How  : 伪代码：
    │         1. 目标已存在、给了 sha256 且吻合 → 直接返回（复用缓存）
    │         2. 下载到临时文件（.part）
    │         3. 给了 sha256 则比对；不符 → 删除临时文件并 die
    │         4. 临时文件改名为 destination（同目录内改名是原子的，不会留下半个文件）
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    if sha256 and destination.is_file() and sha256_of(destination) == sha256:
        return
    partial = destination.with_name(destination.name + ".part")
    log(f"下载 {url}")
    request = urllib.request.Request(url, headers={"User-Agent": "zcodium-uos-deb/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response, open(partial, "wb") as out:
            shutil.copyfileobj(response, out, length=1 << 20)
    except OSError as error:
        partial.unlink(missing_ok=True)
        die(f"下载失败：{url}（{error}）")
    if sha256:
        actual = sha256_of(partial)
        if actual != sha256:
            partial.unlink(missing_ok=True)
            die(f"校验失败：{url}\n  期望 {sha256}\n  实际 {actual}")
    partial.replace(destination)
    log(f"已保存 {destination}")


def extract_tar_xz(tarball: Path, destination: Path) -> None:
    """把 .tar.xz 解压到 destination（同名内容覆盖）。

    ┌─ What : 解压，并做安全检查：成员路径不得是绝对路径、不得含 “..”。
    │ Why  : 压缩包已过 SHA-256 校验，但解压前仍检查路径，养成习惯，也防止被调包的包把文件写到目标目录之外。
    │ Who  : ensure_bundled_node。
    │ When : 缓存里没有解压结果，或解压结果不可用时。
    │ Where: destination 不存在时自动创建。
    │ How  : 伪代码：
    │         1. 以 r:xz 打开 tar，逐个成员检查路径
    │         2. Python 3.12+ 带 filter="data"（由标准库再过滤一遍）；更早的版本直接解压
    """
    destination.mkdir(parents=True, exist_ok=True)
    with tarfile.open(tarball, "r:xz") as archive:
        for member in archive.getmembers():
            if member.name.startswith("/") or ".." in Path(member.name).parts:
                die(f"压缩包里有不安全的路径，拒绝解压：{member.name}")
        if hasattr(tarfile, "data_filter"):
            archive.extractall(destination, filter="data")
        else:
            archive.extractall(destination)


# ── 源码目录的事实 ────────────────────────────────────────────────────────────
def require_source() -> None:
    """确认源码目录存在且是 ZCodium 仓库；不是就报错并提示怎么取得。"""
    if not (SOURCE_DIR / "packages" / "desktop" / "package.json").is_file():
        die(
            f"找不到源码目录 {SOURCE_DIR}（应包含 packages/desktop/package.json）。\n"
            "取得源码：git clone <镜像站或官方地址>/ZCodium-project/ZCodium.git 到该目录，或用 ZCODIUM_SOURCE_DIR 指定。"
        )
    if not (SOURCE_DIR / "pnpm-lock.yaml").is_file():
        die(f"{SOURCE_DIR} 不是 ZCodium 仓库（缺少 pnpm-lock.yaml）")


def app_version() -> str:
    """应用版本号：源码根 package.json 的 version。"""
    return str(read_json(SOURCE_DIR / "package.json")["version"])


def required_pnpm_version() -> str:
    """上游要求的 pnpm 版本：源码根 package.json 的 packageManager 字段（形如 pnpm@10.33.2）。"""
    match = re.match(r"pnpm@(\S+)", str(read_json(SOURCE_DIR / "package.json").get("packageManager", "")))
    if not match:
        die("源码根 package.json 里没有 packageManager 字段，无法确定 pnpm 版本")
    return match.group(1)


# ── Node 与 pnpm ─────────────────────────────────────────────────────────────
def _node_version_of(node_dir: Path) -> Optional[str]:
    """执行某个目录下的 bin/node --version；不可执行时返回 None。"""
    node_binary = node_dir / "bin" / "node"
    if not node_binary.is_file():
        return None
    result = run([node_binary, "--version"], check=False, capture=True)
    return result.stdout.strip() if result.returncode == 0 else None


def ensure_bundled_node() -> Path:
    """确保缓存里有已解压、已校验的 Node 发行包，返回解压后的根目录。

    ┌─ What : 按需下载并校验 Node 压缩包，解压到 cache/node-v<版本>/x/。
    │ Why  : 构建 AppImage 时要把这份 Node 打进包里，构建本身默认也用它来跑；版本和校验值见文件头常量。
    │ Who  : build_appimage.py；也可以直接运行本文件预置缓存。
    │ When : 构建开始时。重复调用安全：已就绪时只做版本核对。
    │ Where: 落在项目 cache/ 目录；不进源码目录，也不进 dist/。
    │ How  : 伪代码：
    │         1. 解压结果已存在且 bin/node --version 正确 → 直接返回
    │         2. 压缩包缺失或校验值不符 → 删掉坏文件，按 NODE_DOWNLOAD_URLS 的顺序逐个地址尝试下载
    │            （每个地址都按 SHA-256 校验）；全部失败才报错
    │         3. 清掉旧的解压结果，重新解压；解压后版本仍不对 → 报错
    """
    expected = f"v{NODE_VERSION}"
    if _node_version_of(BUNDLED_NODE_DIR) == expected:
        return BUNDLED_NODE_DIR
    if not NODE_TARBALL_PATH.is_file() or sha256_of(NODE_TARBALL_PATH) != NODE_TARBALL_SHA256:
        NODE_TARBALL_PATH.unlink(missing_ok=True)
        failed: list[str] = []
        for url in NODE_DOWNLOAD_URLS:
            try:
                download(url, NODE_TARBALL_PATH, NODE_TARBALL_SHA256)
                break
            except SystemExit:
                # download() 失败时会 die（抛 SystemExit）；这里换成“试下一个地址”。
                failed.append(url)
                NODE_TARBALL_PATH.unlink(missing_ok=True)
        else:
            die("Node 压缩包无法从任何地址下载，请检查网络后重试：\n  " + "\n  ".join(failed))
    shutil.rmtree(BUNDLED_NODE_DIR, ignore_errors=True)
    extract_tar_xz(NODE_TARBALL_PATH, NODE_EXTRACT_DIR)
    if _node_version_of(BUNDLED_NODE_DIR) != expected:
        die(f"解压后的 Node 不可用或版本不对：{BUNDLED_NODE_DIR}（应为 {expected}）")
    return BUNDLED_NODE_DIR


def find_build_node_dir() -> Path:
    """确定构建用的 Node 目录（其下有 bin/node），并核对主版本。

    ┌─ What : 按优先级挑一个满足上游要求的 Node：环境变量 ZCODIUM_BUILD_NODE_DIR → 缓存里已解压的内置 Node
    │         → PATH 上现有的 node。
    │ Why  : 默认用与随包内置相同的 Node 来构建，行为与上游 CI（“Node 24 的最新版”）最接近；
    │         也允许换别的 Node 24+。
    │ Who  : toolchain_env。
    │ When : 每次需要跑 pnpm / node 之前。
    │ Where: 只读判断，不安装任何东西。
    │ How  : 伪代码：
    │         1. 得到候选目录
    │         2. 执行 bin/node -p "process.versions.node"，主版本 < REQUIRED_NODE_MAJOR 或执行失败 → die
    """
    override = os.environ.get("ZCODIUM_BUILD_NODE_DIR", "").strip()
    if override:
        candidate: Optional[Path] = Path(override).expanduser().resolve()
    elif (BUNDLED_NODE_DIR / "bin" / "node").is_file():
        candidate = BUNDLED_NODE_DIR
    else:
        which = shutil.which("node")
        # PATH 上的 node 通常是 <目录>/bin/node 的符号链接；取真实文件所在的 bin 再上一级。
        candidate = Path(which).resolve().parent.parent if which else None
    if candidate is None:
        die("找不到 Node。先运行 scripts/build_appimage.py 下载内置 Node，或用 ZCODIUM_BUILD_NODE_DIR 指定一个 Node 目录")
    version = _node_version_of(candidate)
    if version is None or int(version.lstrip("v").split(".")[0]) < REQUIRED_NODE_MAJOR:
        die(f"Node 版本不符合要求（需要 {REQUIRED_NODE_MAJOR} 以上）：{candidate}（实际 {version or '不可执行'}）")
    return candidate


def toolchain_env(base: Optional[dict] = None) -> dict:
    """返回一份把 Node 和 pnpm 垫片放进 PATH 的环境变量。

    ┌─ What : 准备 PATH（Node 的 bin 在前），必要时用 corepack 在本项目 .tools/bin 里生成 pnpm 垫片，
    │         并核对 pnpm 版本等于源码要求的版本。
    │ Why  : 上游用 packageManager 字段锁定 pnpm 版本；corepack 垫片会按所在工程的这个字段自动选版本，
    │         所以垫片放在项目里、命令在源码目录里执行即可，不动 Node 的安装目录，也不动系统。
    │ Who  : build_appimage.py 等需要跑 pnpm 的脚本。
    │ When : 每次运行脚本时。
    │ Where: 垫片落在 项目/.tools/bin/（相对链接指向 Node 目录，整个项目目录可搬移）。
    │ How  : 伪代码：
    │         1. 复制一份环境变量；PATH = <Node>/bin : .tools/bin : 原 PATH
    │         2. .tools/bin/pnpm 不存在 → corepack enable --install-directory .tools/bin pnpm
    │         3. 在源码目录执行 pnpm --version，不等于 packageManager 指定的版本 → die
    """
    env = dict(sanitized_environment() if base is None else base)
    node_dir = find_build_node_dir()
    env["PATH"] = os.pathsep.join([str(node_dir / "bin"), str(TOOLS_BIN_DIR), env.get("PATH", "")])
    env.setdefault("COREPACK_ENABLE_DOWNLOAD_PROMPT", "0")
    env.setdefault("COREPACK_NPM_REGISTRY", COREPACK_NPM_REGISTRY)
    if not (TOOLS_BIN_DIR / "pnpm").exists():
        TOOLS_BIN_DIR.mkdir(parents=True, exist_ok=True)
        run([node_dir / "bin" / "corepack", "enable", "--install-directory", TOOLS_BIN_DIR, "pnpm"], env=env)
    expected = required_pnpm_version()
    actual = run(["pnpm", "--version"], cwd=SOURCE_DIR, env=env, check=False, capture=True)
    if actual.returncode != 0 or actual.stdout.strip() != expected:
        die(f"需要 pnpm {expected}，当前探测结果：{actual.stdout.strip() or actual.stderr.strip()}")
    log(f"Node {_node_version_of(node_dir)}，pnpm {expected}，源码 {SOURCE_DIR}")
    return env


def build_environment() -> dict:
    """打包阶段共用的环境变量：在 toolchain_env 之上加上镜像、内存上限和与上游 CI 一致的构建参数。

    ┌─ What : 返回 pnpm install / pnpm bundle:desktop 需要的环境变量。
    │ Why  : 上游 CI 的 release 流程设置了 ZCODIUM_ENV、ZCODIUM_APP_VERSION、ZCODIUM_REMOTE_ASSET_CDN_BASE_URL、
    │         CSC_IDENTITY_AUTO_DISCOVERY；本地构建要得到同等的包就要带同样的参数。镜像用于依赖和
    │         Electron / electron-builder 工具的下载。
    │ Who  : build_appimage.py。
    │ When : 安装依赖、类型检查、打包之前。
    │ Where: 只影响传给子进程的环境，不修改任何配置文件。
    │ How  : 伪代码：
    │         1. toolchain_env()
    │         2. CI=true（上游 postinstall 据此跳过 git 钩子安装、pnpm 不进入交互）
    │         3. NODE_OPTIONS=--max-old-space-size=<MB>
    │         4. npm / Electron / electron-builder 三个镜像
    │         5. 未签名本地构建：CSC_IDENTITY_AUTO_DISCOVERY=false；生产后端：ZCODIUM_ENV=production
    │         6. 版本号取自源码；内置远程资源的默认源与上游 CI 相同（指向该版本的 GitHub Release）
    """
    env = toolchain_env()
    version = app_version()
    env.update(
        {
            "CI": "true",
            "NODE_OPTIONS": f"--max-old-space-size={NODE_MAX_OLD_SPACE_MB}",
            "npm_config_registry": NPM_REGISTRY,
            "ELECTRON_MIRROR": ELECTRON_MIRROR,
            "ELECTRON_BUILDER_BINARIES_MIRROR": ELECTRON_BUILDER_BINARIES_MIRROR,
            "CSC_IDENTITY_AUTO_DISCOVERY": "false",
            "ZCODIUM_ENV": "production",
            # 版本号只取自源码，不从环境继承：外层环境里可能带着别的版本的 ZCODIUM_APP_VERSION。
            "ZCODIUM_APP_VERSION": version,
            "ZCODIUM_REMOTE_ASSET_CDN_BASE_URL": os.environ.get(
                "ZCODIUM_REMOTE_ASSET_CDN_BASE_URL",
                f"https://github.com/ZCodium-project/ZCodium/releases/download/v{version}",
            ),
        }
    )
    return env


# ── 产物 ─────────────────────────────────────────────────────────────────────
def write_checksums() -> Path:
    """重写 dist/SHA256SUMS，覆盖 dist 下的全部产物（占位的 .gitkeep 不计入）。返回该文件路径。"""
    DIST_DIR.mkdir(parents=True, exist_ok=True)
    lines = []
    for path in sorted(DIST_DIR.iterdir(), key=lambda item: item.name):
        if path.is_file() and path.name not in ("SHA256SUMS", ".gitkeep"):
            lines.append(f"{sha256_of(path)}  {path.name}\n")
    checksum_file = DIST_DIR / "SHA256SUMS"
    checksum_file.write_text("".join(lines), encoding="utf-8")
    return checksum_file


if __name__ == "__main__":
    # 直接运行时只做一件事：把内置 Node 下载并解压到缓存，方便提前准备。
    ensure_bundled_node()
    log(f"Node v{NODE_VERSION} 已就绪：{BUNDLED_NODE_DIR}")
