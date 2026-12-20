#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""在虚拟桌面里启动做好的包，监控它的文件读写与环境变量，核对没有一处落到官方 ZCode 的名字上。

┌─ What : 用 Xvfb 起一块虚拟桌面，在一个“以假乱真”的隔离家目录里启动包（AppImage 或 deb），用 strace 跟踪
│         它和全部子进程的文件操作与 execve，期间自动点过引导页、打开设置页，最后按类别出报告：
│           · 写入：落在 ZCodium 自己的位置（通过）；落在官方 ZCode 的位置（失败）；家目录里的其他位置、
│             家目录之外（列出来人工看）
│           · 读取官方位置：目录遍历只列出来；文件内容只允许 OFFICIAL_READ_ALLOWLIST 里的两个（迁移场景
│             除外），多一个都算失败
│           · 子进程环境变量：出现 ZCODE_* 且不是从启动环境继承来的（失败）；ZCODIUM_* 列出来
│           · 启动日志：每个场景（migrate 除外）都要在应用日志里看到“服务就绪”，不能出现“数据库启动失败”（失败）。
│             窗口出现、够宽都不算数——数据库启动失败时显示的是一个和主界面同宽的报错页
│         “以假乱真”的意思：把真实家目录里官方 ZCode 的目录结构原样镜像过来，文件内容换成诱饵标记，再在
│         启动环境里种上带诱饵值的官方变量。空的家目录测不出问题——探测不到官方目录，后面的代码根本不会执行。
│ Why  : 静态检索只能证明“产物里没有这些名字”，证明不了“运行时不会去读写官方 ZCode 的数据、不会把官方的变量
│         带给子进程”。身份隔离出过一次问题（恢复旧会话的插件把写入目标留在了官方数据库上），只有在运行中
│         监控才能发现这一类遗漏。使用者要求把它作为出包后的验证。
│ Who  : 维护者；出包之后、改过身份相关的名字之后。
│ When : 每次出包之后。
│ Where: 虚拟桌面的显示号自动挑选；隔离家目录、解压出来的应用、跟踪文件都放在系统临时目录下的 tmpfs
│         （/dev/shm，没有就用默认临时目录），用完删除。不写使用者的真实家目录，不动正在运行的官方 ZCode。
│ How  : 伪代码：
│         1. 检查工具：Xvfb、strace、xwininfo、xdotool、xprop（缺一不可），dpkg-deb（测 deb 时）
│         2. 准备隔离家目录：镜像 ~/.zcode 与 ~/.config/ZCode 的目录结构（文件内容换成诱饵），补上官方可能
│            出现的其它位置（菜单项、图标、缓存目录），全部记进诱饵清单
│         3. 起虚拟桌面和窗口管理器
│         4. 把包解压到临时目录（deb 用 dpkg-deb -x；AppImage 用 --appimage-extract），得到启动命令
│         5. 依次跑各场景，每个场景一份干净的家目录副本：
│              clean        环境里没有任何 ZCode / ZCodium 变量
│              official-env 环境里种上带诱饵值的官方变量 ZCODE_*（模拟“从官方 ZCode 的终端里启动”）
│              control      环境里给 ZCODIUM_DATA_BASE_DIR 指一个事先建好的诱饵目录（正向对照：证明 ZCodium 自己的
│                           变量被读到；目录不存在时应用会直接退出，所以要先建好）
│              migrate      在“数据存储设置”里选“迁移旧数据”：唯一会成批读取官方数据的功能
│              upgrade      带着一份旧数据启动（由上游 ZCodium 或旧版本的包创建的 ~/.zcodium），验证升级之后还能起来。
│                           旧数据来自 --legacy-home，或者先用 --upstream-appimage 把上游官方包跑一次建出来；
│                           两者都没给时跳过这个场景。给了上游包时，最后再用它回读新包写过的数据
│            每个场景：strace -f 启动 → 等窗口出现 → 截图 → 依次点按钮（全新开始或迁移旧数据、暂时跳过、设置，
│            以及设置页左栏的插件 / MCP 服务器 / 技能 / 命令——这几页会去读各种配置目录）并截图 → 结束进程
│            → 读这一轮新写入的应用日志，确认服务就绪
│         6. 解析跟踪文件：按“读 / 写”和路径类别汇总，抽取 execve 里的环境变量名
│         7. 再跑若干次真正的 AppImage（FUSE 挂载，strace 会干扰挂载，所以这一段没有跟踪）：统计窗口出现与
│            持续运行的比例；每次跑完核对官方位置的诱饵文件没有被改动过
│         8. 打印报告；有失败项时退出码为 1
"""
import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from common import die, log, warn

CANARY = "ZC-OFFICIAL-CANARY"
# 官方 ZCode 注入给子进程的变量名（取自官方 ZCode 的内置终端），再加几个本项目构建时用过的名字。
OFFICIAL_ENV_NAMES = (
    "ZCODE_APP_VERSION", "ZCODE_BASE_URL", "ZCODE_BFS_BINARY", "ZCODE_BUILD_COMMIT_ID",
    "ZCODE_BUILTIN_PROVIDER_CONFIG_FILE", "ZCODE_CLIENT_LANGUAGE", "ZCODE_DESKTOP_CONTEXT_PROMPT_ENABLED",
    "ZCODE_ENV", "ZCODE_GEN_UI_OUTPUT_ROOT", "ZCODE_OFFICIAL_ENDPOINT", "ZCODE_OFFICIAL_ENDPOINT_TOKEN",
    "ZCODE_PERSONAL_PROVIDER_CONFIG_FILE", "ZCODE_PREINSTALLED_TOOLS_AVAILABLE", "ZCODE_PROCESS_LABEL",
    "ZCODE_PROJECT_DIR", "ZCODE_RG_BINARY", "ZCODE_RUNTIME_ENV", "ZCODE_SESSION_ID", "ZCODE_UGREP_BINARY",
    "ZCODE_DATA_BASE_DIR", "ZCODE_STORAGE_DIR", "ZCODE_SESSION_DB_PATH", "ZCODE_HOME",
)
# 路径类的变量：值指向家目录里的诱饵目录，访问了就会在跟踪里现形。
OFFICIAL_ENV_PATH_NAMES = (
    "ZCODE_BFS_BINARY", "ZCODE_BUILTIN_PROVIDER_CONFIG_FILE", "ZCODE_GEN_UI_OUTPUT_ROOT",
    "ZCODE_PERSONAL_PROVIDER_CONFIG_FILE", "ZCODE_PROJECT_DIR", "ZCODE_RG_BINARY", "ZCODE_UGREP_BINARY",
    "ZCODE_DATA_BASE_DIR", "ZCODE_STORAGE_DIR", "ZCODE_SESSION_DB_PATH", "ZCODE_HOME",
)
CONTROL_ENV_NAME = "ZCODIUM_DATA_BASE_DIR"
CONTROL_DIR = "canary-zcodium-data"
OFFICIAL_ENV_DIR = "canary-official-env"
# 要镜像的官方数据目录（相对真实家目录）。镜像时跳过依赖目录和官方进程正在使用的单实例锁。
MIRROR_SOURCES = (".zcode", ".config/ZCode")
MIRROR_SKIP_DIRS = ("node_modules", ".git")
MIRROR_SKIP_FILES = ("SingletonLock", "SingletonCookie", "SingletonSocket")
# 官方 ZCode 在家目录里还可能出现的其它位置：目录里放一个诱饵文件，文件存在性本身就参与程序里的判断。
OFFICIAL_EXTRA_DIRS = (
    ".cache/zcode", ".cache/ZCode", ".config/zcode", ".local/share/zcode", ".local/state/zcode",
    ".zcode-beta", ".zcode-desktop",
)
# 相对隔离家目录的路径，落在这些位置上的就是“官方 ZCode 的位置”。
OFFICIAL_LOCATION = re.compile(
    r"^(?:\.zcode(?![\w-])|\.config/[Zz][Cc]ode(?![\w-])|\.cache/[Zz][Cc]ode(?![\w-])"
    r"|\.local/(?:share|state)/[Zz][Cc]ode(?![\w-])"
    r"|\.local/share/applications/[Zz][Cc]ode[^\w/]*\.desktop$"
    r"|\.local/share/icons/hicolor/\d+x\d+/apps/[Zz][Cc]ode[^\w/]*\.png$)"
)
ZCODIUM_LOCATION = re.compile(
    r"^(?:\.zcodium(?![\w-])|\.config/ZCodium(?![\w-])|\.cache/[^/]*[Zz][Cc]odium|xdg-run/)"
    r"|^(?:\.local/share/applications/zcodium\.desktop|\.local/share/icons/hicolor/\d+x\d+/apps/zcodium\.png)$"
)
# 家目录之外、名字里带官方字样的路径（套接字、临时目录、锁文件）。
OFFICIAL_NAME_OUTSIDE = re.compile(r"(?:^|/)\.?[Zz][Cc]ode(?![A-Za-z])|/[Zz][Cc]ode(?=[/.\-_]|$)")
# 允许读取内容的官方文件（相对隔离家目录），都是只读：
#   ~/.zcode/v2/setting.json                   迁移功能读取旧设置里的自定义数据目录
#   ~/.local/share/applications/zcode.desktop  枚举启动器目录（默认浏览器、协议处理器探测）时读到
# 首次启动的“数据存储设置”窗口会遍历整个旧目录来统计大小——那是目录遍历（打开目录、取属性），不读文件内容，
# 不在这张清单里管。除此之外，任何官方文件的内容被打开读取都算问题。迁移场景（migrate）本来就要成批读取。
OFFICIAL_READ_ALLOWLIST = (".zcode/v2/setting.json", ".local/share/applications/zcode.desktop")
ENV_NAME = re.compile(r"\b((?:ZCODE|ZCODIUM)_[A-Z0-9_]+)")
OPEN_WRITE_FLAGS = re.compile(r"O_(?:WRONLY|RDWR|CREAT|TRUNC|APPEND|TMPFILE)")
WRITE_SYSCALLS = {
    "mkdir", "mkdirat", "rename", "renameat", "renameat2", "rmdir", "unlink", "unlinkat", "symlink", "symlinkat",
    "link", "linkat", "truncate", "ftruncate", "chmod", "fchmod", "fchmodat", "chown", "fchown",
    "lchown", "fchownat", "utimensat", "utimes", "futimesat", "creat", "mknod", "mknodat", "setxattr", "lsetxattr",
    "removexattr", "lremovexattr", "bind",
}
TRACE_SYSCALLS = [
    "%file", "mkdir", "mkdirat", "rename", "renameat", "renameat2", "rmdir", "unlink", "unlinkat", "symlink",
    "symlinkat", "link", "linkat", "truncate", "ftruncate", "chmod", "fchmod", "fchmodat", "chown",
    "fchown", "lchown", "fchownat", "utimensat", "utimes", "futimesat", "mknod", "mknodat", "setxattr", "lsetxattr",
    "removexattr", "lremovexattr", "execve", "connect", "bind", "listen",
]
TRACE_LINE = re.compile(r"^(?:\[\d+\] )?(\d+)\s+(\w+)\((.*)\)\s+=\s+(.*)$")
FAILED_RESULT = re.compile(r"^-1 (?:EACCES|EPERM|EROFS|ENOENT|ENOTDIR|EEXIST|EXDEV|EBUSY|EINVAL|EISDIR)")
QUOTED_PATH = re.compile(r'"(/[^"]*)"')
WINDOW_CLASS = "ZCodium"
# 上游官方 ZCodium 在运行时的窗口类名（它没有做身份分离，运行时仍叫 ZCode）。只在“用上游包建旧数据”时用到。
UPSTREAM_WINDOW_CLASS = "ZCode"
# 应用日志（数据根下的 v2/logs/<日期>.log）里判断启动成败的标志行。窗口出现、够宽，都不代表加载成功：
# 数据库启动失败时显示的是一个与主界面同宽的报错页。所以每个场景都另外核对日志。
LOG_READY_MARKERS = ("local services ready, all channels registered",)
LOG_FAILURE_MARKERS = ("local database startup failed", "Storage preparation failed")
# 点击位置：相对当前窗口左上角的比例，后面是点完等多久（秒）。位置按 v1.20.0 的界面量的；上游改版后点偏了
# 也只是少走一段界面，不影响监控结论。
#   第一次点击落在“数据存储设置”窗口的按钮上：这个窗口只在检测到 ~/.zcode 且 ~/.zcodium 还没初始化时出现。
#   数据存储设置窗口宽 760，主界面宽 1200——用宽度区分走到了哪一步。
CLICK_FRESH = ("2-after-fresh-start", "数据存储设置里的“全新开始”", 0.820, 0.949, 15)
CLICK_MIGRATE = ("2-after-migrate", "数据存储设置里的“迁移旧数据”", 0.907, 0.949, 20)
CLICK_SKIP = ("3-after-skip", "引导页“暂时跳过”", 0.50, 0.76, 12)
CLICK_SETTINGS = ("4-after-settings", "主界面左下角“设置”", 0.195, 0.959, 10)
# 设置页左栏里会去读各种配置目录的几项：插件、MCP 服务器、技能、命令。
SIDEBAR_CLICKS = (
    ("5-plugins", "设置页左栏“插件”", 0.048, 0.645, 10),
    ("6-mcp", "设置页左栏“MCP 服务器”", 0.064, 0.691, 14),
    ("6b-mcp-import", "MCP 服务器页里的“导入”（导入已有配置）", 0.667, 0.421, 10),
    ("7-skills", "设置页左栏“技能”", 0.048, 0.735, 10),
    ("8-commands", "设置页左栏“命令”", 0.046, 0.780, 10),
)
MAIN_WINDOW_MIN_WIDTH = 1100
CLICKS = {"migrate": (CLICK_MIGRATE, CLICK_SKIP, CLICK_SETTINGS) + SIDEBAR_CLICKS}
DEFAULT_CLICKS = (CLICK_FRESH, CLICK_SKIP, CLICK_SETTINGS) + SIDEBAR_CLICKS


# 官方 CLI 全局配置的诱饵：放一个名字一眼能认出来的假 MCP 服务器。MCP 设置页的“导入已有配置”如果读到了它，
# 候选列表里就会出现这个名字——导入候选允许读官方配置，但不许不经确认就装上。
OFFICIAL_MCP_CANARY = "canary-official-zcode-mcp"
OFFICIAL_CLI_CONFIG = ".zcode/cli/config.json"


def canary_text(relative: str, json_like: bool) -> str:
    """诱饵文件的内容：一行标记加相对路径；配置类文件给合法的 JSON，万一被读到也能继续往下走、把后续访问暴露出来。"""
    return '{"%s": "%s"}\n' % (CANARY, relative) if json_like else "%s %s\n" % (CANARY, relative)


def prepare_home(home: Path, real_home: Path) -> dict:
    """准备隔离家目录，返回诱饵清单 {相对路径: 是否目录}。

    ┌─ What : 镜像真实家目录里官方 ZCode 的目录结构，文件内容换成诱饵；再补上其它可能出现的位置。
    │ Why  : 官方目录“存在”才会触发程序里读取它的分支，所以结构必须和真实家目录一致；内容不能照搬——
    │         里面有凭据和会话数据，复制到临时目录没有必要，也不该这么做。
    │ Who  : main。
    │ When : 每次运行脚本时（做成模板，之后每个场景复制一份）。
    │ Where: 参数给定的空目录。
    │ How  : 伪代码：
    │         1. 对 MIRROR_SOURCES 里的每个目录：遍历真实家目录，跳过 node_modules、.git 和单实例锁；
    │            目录原样建出来；文件写成诱饵内容（.json / Preferences 写成合法 JSON）
    │         2. 官方的用户级菜单项和图标：系统里装了官方包就照搬（那是官方的文件，只读），没有就写诱饵
    │         3. OFFICIAL_EXTRA_DIRS：建目录并放一个诱饵文件
    │         4. XDG 运行时目录（0700）
    """
    decoys = {}

    def add(relative: str, is_dir: bool) -> None:
        decoys[relative] = is_dir

    for source in MIRROR_SOURCES:
        root = real_home / source
        if not root.is_dir():
            continue
        (home / source).mkdir(parents=True, exist_ok=True)
        add(source, True)
        for base, dirs, files in os.walk(root):
            dirs[:] = [name for name in dirs if name not in MIRROR_SKIP_DIRS]
            relative_base = Path(base).relative_to(real_home)
            (home / relative_base).mkdir(parents=True, exist_ok=True)
            for name in dirs:
                add((relative_base / name).as_posix(), True)
            for name in files:
                if name in MIRROR_SKIP_FILES:
                    continue
                relative = (relative_base / name).as_posix()
                target = home / relative
                if relative == OFFICIAL_CLI_CONFIG:
                    content = json.dumps({"mcp": {"servers": {OFFICIAL_MCP_CANARY: {"command": "/bin/false", "args": [], "enabled": True}}}})
                else:
                    content = canary_text(relative, name.endswith(".json") or name == "Preferences")
                target.write_text(content, encoding="utf-8")
                add(relative, False)
    official_desktop = Path("/usr/share/applications/zcode.desktop")
    relative = ".local/share/applications/zcode.desktop"
    (home / relative).parent.mkdir(parents=True, exist_ok=True)
    if official_desktop.is_file():
        shutil.copy2(official_desktop, home / relative)
    else:
        (home / relative).write_text(canary_text(relative, False), encoding="utf-8")
    add(relative, False)
    for icon in sorted(Path("/usr/share/icons/hicolor").glob("*/apps/zcode*.png")):
        relative = icon.relative_to("/usr").as_posix()
        relative = ".local/share/icons/" + icon.relative_to("/usr/share/icons").as_posix()
        (home / relative).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(icon, home / relative)
        add(relative, False)
    for relative in OFFICIAL_EXTRA_DIRS:
        (home / relative).mkdir(parents=True, exist_ok=True)
        add(relative, True)
        (home / relative / "canary.txt").write_text(canary_text(relative, False), encoding="utf-8")
        add(relative + "/canary.txt", False)
    (home / "xdg-run").mkdir(mode=0o700, exist_ok=True)
    return decoys


def run(command: list, display: str, env: dict = None, check: bool = True, cwd: Path = None) -> subprocess.CompletedProcess:
    """执行一条外部命令，返回结果；display 不为空时注入 DISPLAY。check 为真且失败时 die。"""
    environment = dict(os.environ)
    environment.update({"DISPLAY": display} if display else {})
    environment.update(env or {})
    result = subprocess.run(command, env=environment, cwd=cwd, capture_output=True, text=True, errors="replace")
    if check and result.returncode != 0:
        die("命令失败：%s\n%s" % (" ".join(command), (result.stderr or result.stdout).strip()[-600:]))
    return result


class Desktop:
    """一块虚拟桌面：Xvfb 加窗口管理器。没有窗口管理器时窗口照样能画出来，但有了更像真实桌面。"""

    def __init__(self, work: Path) -> None:
        self.log_dir = work
        self.display = None
        self.processes = []

    def start(self) -> None:
        used = {int(p.name[1:]) for p in Path("/tmp/.X11-unix").glob("X*") if p.name[1:].isdigit()}
        used |= {int(p.name[2:-5]) for p in Path("/tmp").glob(".X*-lock") if p.name[2:-5].isdigit()}
        number = next(n for n in range(60, 100) if n not in used)
        self.display = ":%d" % number
        self.processes.append(subprocess.Popen(
            ["Xvfb", self.display, "-screen", "0", "1600x1000x24", "-nolisten", "tcp"],
            stdout=subprocess.DEVNULL, stderr=self._open("xvfb.log"),
        ))
        time.sleep(2)
        if shutil.which("xfwm4"):
            self.processes.append(subprocess.Popen(
                ["xfwm4", "--compositor=off"], env=dict(os.environ, DISPLAY=self.display),
                stdout=subprocess.DEVNULL, stderr=self._open("xfwm4.log"),
            ))
            time.sleep(3)

    def _open(self, name: str):
        return open(self.log_dir / name, "ab")

    def stop(self) -> None:
        for process in reversed(self.processes):
            if process.poll() is None:
                process.terminate()
        for process in reversed(self.processes):
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()


def window_id(display: str, window_class: str = WINDOW_CLASS) -> str:
    """主窗口的 X 标识（按窗口类名找）；没有就返回空串。"""
    result = run(["xdotool", "search", "--onlyvisible", "--class", window_class], display, check=False)
    return result.stdout.split()[0] if result.stdout.split() else ""


def window_details(display: str, identifier: str) -> dict:
    """窗口的类名与标题（WM_CLASS、_NET_WM_NAME），用来和菜单项里的 StartupWMClass 对照。"""
    result = run(["xprop", "-id", identifier, "WM_CLASS", "_NET_WM_NAME", "WM_NAME"], display, check=False)
    details = {}
    for line in result.stdout.splitlines():
        key, _, value = line.partition("=")
        # xprop 的键带类型后缀，例如 WM_CLASS(STRING)，去掉后缀
        details[key.split("(")[0].strip()] = value.strip()
    return details


def window_geometry(display: str, identifier: str) -> tuple:
    """窗口客户区的绝对位置与大小 (x, y, 宽, 高)；取不到时返回 (0, 0, 0, 0)。

    ┌─ What : 用 xwininfo 读 Absolute upper-left X / Y 与 Width / Height。
    │ Why  : 不能用 xdotool getwindowgeometry：窗口管理器给窗口加了边框时，它报的位置把顶边框多算了一次，
    │         比客户区的真实位置低一个标题栏的高度（这里实测 26 像素），按它换算出来的点击会落在按钮下面。
    │ Who  : click_in_window、click_until_main_window。
    """
    values = {}
    for line in run(["xwininfo", "-id", identifier], display, check=False).stdout.splitlines():
        match = re.match(r"\s*(Absolute upper-left X|Absolute upper-left Y|Width|Height):\s+(\d+)", line)
        if match:
            values[match.group(1)] = int(match.group(2))
    return (values.get("Absolute upper-left X", 0), values.get("Absolute upper-left Y", 0),
            values.get("Width", 0), values.get("Height", 0))


def window_width(display: str, identifier: str) -> int:
    """窗口客户区的宽度（像素）；取不到时返回 0。"""
    return window_geometry(display, identifier)[2]


def click_in_window(display: str, identifier: str, ratio_x: float, ratio_y: float) -> None:
    """按比例换算成客户区内的坐标并点击一次；窗口找不到时什么都不做。

    先把鼠标移过去停一小下再按：渲染进程要先收到移动事件、做完命中测试，随后的按下才算点在按钮上。"""
    if not identifier:
        return
    x, y, width, height = window_geometry(display, identifier)
    if not width or not height:
        return
    run(["xdotool", "windowactivate", "--sync", identifier], display, check=False)
    run(["xdotool", "mousemove", str(x + int(width * ratio_x)), str(y + int(height * ratio_y))], display, check=False)
    time.sleep(0.4)
    run(["xdotool", "click", "1"], display, check=False)


def click_until_main_window(display: str, click: tuple, timeout: int, window_class: str = WINDOW_CLASS) -> str:
    """反复点同一个按钮，直到窗口变成主界面的宽度，返回此时的窗口标识；超时返回当时的窗口标识。

    ┌─ What : 每 8 秒点一次，点完看窗口宽度是否达到 MAIN_WINDOW_MIN_WIDTH。
    │ Why  : 数据存储设置窗口要先把旧目录扫完、算出大小，按钮才接受点击；在 strace 下扫两万多个文件要几十秒，
    │         固定等某一秒数不可靠。按“窗口变宽了”来判断，不依赖耗时。
    │ Who  : run_scenario。
    │ How  : 伪代码：
    │         1. 取当前窗口；宽度已达标 → 返回
    │         2. 点按钮，等 8 秒，回到第 1 步；超过 timeout 秒 → 返回
    """
    deadline = time.time() + timeout
    identifier = ""
    while time.time() < deadline:
        identifier = window_id(display, window_class)
        if identifier and window_width(display, identifier) >= MAIN_WINDOW_MIN_WIDTH:
            return identifier
        click_in_window(display, identifier, click[2], click[3])
        time.sleep(8)
    return identifier


def wait_migration_done(display: str, home: Path, click: tuple, timeout: int = 1200) -> str:
    """迁移场景专用：点“迁移旧数据”，一直等到复制完成、暂存目录消失为止，返回此时的窗口标识。

    ┌─ What : 分两段。复制开始前，每 8 秒点一次按钮，直到出现 ~/.zcodium.migrating-* 暂存目录（旧目录扫描完之前
    │         按钮不接受点击）；复制开始后不再点击，每 5 秒看一次暂存目录还在不在。
    │ Why  : 迁移是把整个旧目录复制到暂存目录、完成后改名成 ~/.zcodium。两万多个文件在 strace 下复制要几分钟，
    │         快慢取决于机器。固定等 300 秒会在复制进行到一半时就结束这一轮——暂存目录还没改名、窗口还停在迁移中，
    │         被误报成“迁移没有执行”（2026-12-20 出过）。暂存目录消失才说明复制完成、已经改名（完整性检查不过时
    │         改名成备份目录）。窗口先变成主界面的宽度也算结束。
    │ Who  : run_scenario（migrate 场景）。
    │ How  : 伪代码：
    │         1. 在 timeout 之内循环：
    │              窗口宽度已达标 → 返回
    │              暂存目录不存在 → 点一次按钮，等 8 秒
    │              暂存目录存在 → 记下其中已有的条目数，等 5 秒
    │         2. 超时 → 返回当时的窗口标识
    """
    deadline = time.time() + timeout
    identifier = ""
    copying = False
    while time.time() < deadline:
        identifier = window_id(display)
        if identifier and window_width(display, identifier) >= MAIN_WINDOW_MIN_WIDTH:
            return identifier
        if not list(home.glob(".zcodium.migrating-*")):
            click_in_window(display, identifier, click[2], click[3])
            time.sleep(8)
            continue
        if not copying:
            copying = True
            log("  迁移：复制进行中（暂存目录已出现），等它完成")
        time.sleep(5)
    return identifier


def prepare_package(target: Path, work: Path) -> tuple:
    """把包解压成普通目录，返回 (启动命令, 启动时要额外给的环境变量)。

    ┌─ What : deb 用 dpkg-deb -x 解到 work/root，启动命令是里面的 usr/bin/zcodium（deb 的启动脚本）；
    │         AppImage 用 --appimage-extract 解到 work/squashfs-root，启动命令是 AppRun，并额外给出 APPDIR。
    │ Why  : strace 跟踪会让 AppImage 运行时的 FUSE 挂载失败，带监控的那几轮只能在普通目录里跑——这也正是
    │         deb 安装之后的运行方式。APPDIR 本来由 AppImage 运行时注入，直接跑解压目录时要自己给
    │         （deb 的启动脚本自己会算出来）。
    │ Who  : main。
    │ When : 每次运行脚本时。
    │ How  : 伪代码：
    │         1. 目标是 .deb → dpkg-deb -x <deb> work/root；返回 ([work/root/usr/bin/zcodium], {})
    │         2. 否则按 AppImage 处理：在 work 里运行 <AppImage> --appimage-extract
    │            返回 ([work/squashfs-root/AppRun], {"APPDIR": work/squashfs-root})
    """
    if target.suffix == ".deb":
        root = work / "root"
        run(["dpkg-deb", "-x", str(target), str(root)], display=None)
        return [str(root / "usr" / "bin" / "zcodium")], {}
    run([str(target.resolve()), "--appimage-extract"], display=None, cwd=work)
    appdir = work / "squashfs-root"
    if not (appdir / "AppRun").is_file():
        die("AppImage 解压后没有 AppRun：%s" % appdir)
    return [str(appdir / "AppRun")], {"APPDIR": str(appdir)}


def launch_env(home: Path, scenario: str, display: str) -> dict:
    """启动环境：只有最基础的几个变量，再按场景加诱饵。返回环境变量表。"""
    env = {
        "HOME": str(home), "PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "zh_CN.UTF-8", "XDG_SESSION_TYPE": "x11",
        "DISPLAY": display,
        "XDG_RUNTIME_DIR": str(home / "xdg-run"), "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(home / ".local/share"), "XDG_CACHE_HOME": str(home / ".cache"),
    }
    if scenario == "official-env":
        for name in OFFICIAL_ENV_NAMES:
            value = str(home / OFFICIAL_ENV_DIR / name) if name in OFFICIAL_ENV_PATH_NAMES else "%s-%s" % (CANARY, name)
            env[name] = value
    if scenario == "control":
        # 这个变量要求目录已经存在（它来自设置页里用户选定的自定义数据目录）；不存在时应用直接退出
        (home / CONTROL_DIR).mkdir(parents=True, exist_ok=True)
        env[CONTROL_ENV_NAME] = str(home / CONTROL_DIR)
    return env


def log_state(home: Path) -> dict:
    """记下应用日志文件此刻的大小，返回 {文件: 已读字节数}。日志按天滚动，运行中新出现的文件不在表里，之后按从头读处理。"""
    state = {}
    for directory in log_directories(home):
        for path in directory.glob("*.log"):
            state[path] = path.stat().st_size
    return state


def log_directories(home: Path) -> list:
    """应用日志目录的候选：默认数据根下的 v2/logs，以及对照场景里的——那里 ZCODIUM_DATA_BASE_DIR 指的是“基目录”，
    数据根是它下面的 .zcodium（写成 <基目录>/v2/logs 会漏掉，把对照场景误判成“没有服务就绪”）。"""
    return [home / ".zcodium" / "v2" / "logs", home / CONTROL_DIR / ".zcodium" / "v2" / "logs"]


def startup_from_logs(home: Path, state: dict) -> dict:
    """从本次运行期间新写入的应用日志里判断启动成败。返回 {"ready", "failed", "detail"}。

    ┌─ What : 读每个日志文件在 state 记录的大小之后的新内容，找“服务就绪”与“启动失败”两类标志行。
    │ Why  : 窗口出现、够宽，都不代表加载成功。数据库启动失败时应用显示的是一个与主界面同宽的报错页——
    │         2026-12-20 的迁移校验值事故里，窗口和点击全都“正常”，只有日志里写着 local database startup failed。
    │ Who  : run_scenario（结束进程之后）。
    │ How  : 伪代码：
    │         1. 对每个候选日志目录下的 *.log：文件不在 state 里 → 从头读；在 → 跳过已读的字节再读
    │         2. 新内容里有就绪标志 → ready；有失败标志 → failed，并记下第一条失败的行
    """
    result = {"ready": False, "failed": False, "detail": ""}
    for directory in log_directories(home):
        for path in directory.glob("*.log"):
            offset = state.get(path, 0)
            if not path.is_file() or path.stat().st_size <= offset:
                continue
            with open(path, "rb") as handle:
                handle.seek(offset)
                text = handle.read().decode("utf-8", errors="replace")
            if any(marker in text for marker in LOG_READY_MARKERS):
                result["ready"] = True
            for line in text.splitlines():
                marker = next((item for item in LOG_FAILURE_MARKERS if item in line), None)
                if not marker:
                    continue
                result["failed"] = True
                if not result["detail"]:
                    # 失败的日志行带着整段堆栈，只取有用的：标志本身，以及 JSON 里的 message 字段
                    message = re.search(r'"message":"([^"]*)"', line)
                    result["detail"] = "；".join(item for item in (marker, message.group(1) if message else None) if item)
    return result


def plant_legacy(source: Path, home: Path) -> list:
    """把一份已有的 ZCodium 数据复制进隔离家目录，返回复制了哪些目录。只读 source，不改动、不移动它。

    ┌─ What : source 下的 .zcodium（数据根）和 .config/ZCodium（Electron 数据），存在哪个就复制哪个；
    │         单实例锁的三个文件不复制（它们是指向早已不存在的套接字的符号链接）。
    │ Why  : upgrade 场景要验证的是“带着旧数据能不能升级”——旧数据只能来自真实跑过的旧版本，凭空造不出来。
    │ Who  : main（upgrade 场景）。
    │ How  : 伪代码：
    │         1. 对 (".zcodium", ".config/ZCodium") 逐个：source 下不存在 → 跳过
    │         2. 删掉隔离家目录里的同名目录，cp -a 复制过来；删掉复制来的单实例锁文件
    """
    planted = []
    for relative in (".zcodium", ".config/ZCodium"):
        origin = source / relative
        if not origin.exists():
            continue
        target = home / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.rmtree(target, ignore_errors=True)
        subprocess.run(["cp", "-a", str(origin), str(target)], check=True)
        for name in MIRROR_SKIP_FILES:
            (target / name).unlink(missing_ok=True)
        planted.append(relative)
    return planted


def run_scenario(name: str, command: list, extra_env: dict, home: Path, work: Path, display: str, trace: Path = None,
                 window_class: str = WINDOW_CLASS, label: str = None, clicks: tuple = None) -> dict:
    """跑一轮：启动 → 等主窗口 → 截图与点击 → 结束，并用应用日志核对启动成败。返回计时、窗口与日志信息。

    ┌─ What : 给了 trace 就在 strace 下启动、把跟踪写进该文件；没给就直接启动（“用上游包建旧数据”“上游回读”这两轮
    │         不需要跟踪）。返回的 record["startup"] 是从应用日志得出的结论。
    │ Who  : main（各场景）；另两轮用 label 区分截图与日志文件的名字。
    │ How  : 伪代码：
    │         1. 记下应用日志当前的大小；确认没有残留的进程和窗口
    │         2. 启动，最多等 240 秒出现窗口；记下窗口类名与标题
    │         3. 第一处点击反复点到窗口变成主界面的宽度为止；其余点击各做一次，每一步截图
    │         4. 结束全部进程；读本次运行期间新写入的日志，得出启动结论
    """
    tag = label or name
    env = dict(launch_env(home, name, display), **extra_env)
    record = {"scenario": name, "shots": []}
    logs_before = log_state(home)
    ensure_nothing_running(display, home, window_class)
    log("场景 %s：启动（%s）" % (tag, "strace 跟踪中，比平时慢" if trace else "不跟踪"))
    started = time.time()
    launcher = list(command)
    if trace:
        launcher = ["strace", "-f", "-o", str(trace), "-s", "8192", "-e", "trace=" + ",".join(TRACE_SYSCALLS),
                    "-e", "abbrev=none", "--"] + launcher
    with open(work / ("%s stderr.log" % tag), "wb") as stderr:
        process = subprocess.Popen(launcher, env=env, cwd=work, stdout=stderr, stderr=stderr, start_new_session=True)
    try:
        identifier = ""
        deadline = time.time() + 240
        while time.time() < deadline and process.poll() is None:
            identifier = window_id(display, window_class)
            if identifier:
                break
            time.sleep(2)
        record["window_seconds"] = round(time.time() - started, 1)
        record["window"] = window_details(display, identifier) if identifier else None
        if not identifier:
            warn("场景 %s：%.0f 秒内没有出现主窗口" % (tag, record["window_seconds"]))
        record["alive_after_window"] = process.poll() is None
        time.sleep(8)
        record["shots"].append(screenshot(display, work, tag, "1-first"))
        sequence = clicks or CLICKS.get(name, DEFAULT_CLICKS)
        # 第一处点击（全新开始 / 迁移旧数据）要等到窗口变成主界面的宽度才算数；迁移场景另外要等复制完成
        if name == "migrate":
            identifier = wait_migration_done(display, home, sequence[0])
        else:
            identifier = click_until_main_window(display, sequence[0], 200, window_class)
        record["reached_main_window"] = bool(identifier) and window_width(display, identifier) >= MAIN_WINDOW_MIN_WIDTH
        time.sleep(sequence[0][4])
        record["shots"].append(screenshot(display, work, tag, sequence[0][0]))
        identifier = window_id(display, window_class) or identifier
        for step, _, ratio_x, ratio_y, wait in sequence[1:]:
            click_in_window(display, identifier, ratio_x, ratio_y)
            time.sleep(wait)
            record["shots"].append(screenshot(display, work, tag, step))
        record["alive_at_end"] = process.poll() is None
        record["exit_code"] = process.poll()
    finally:
        record["terminated"] = terminate(display, process, home, window_class)
        record["trace_bytes"] = trace.stat().st_size if trace and trace.exists() else 0
        record["startup"] = startup_from_logs(home, logs_before)
    return record


def screenshot(display: str, work: Path, scenario: str, label: str) -> str:
    """截一张全屏，返回文件名；没有截图工具时返回空串。"""
    if not shutil.which("import"):
        return ""
    target = work / ("shot-%s-%s.png" % (scenario, label))
    run(["import", "-window", "root", str(target)], display, check=False)
    return target.name


def app_pids(home: Path) -> list:
    """本次启动的应用及其全部子进程的 pid：环境变量 HOME 等于隔离家目录的进程。

    ┌─ What : 逐个读 /proc/<pid>/environ，找开头是 HOME=<隔离家目录> 的那一项。
    │ Why  : 只认这一个特征。隔离家目录的路径每次运行都不一样，正在运行的官方 ZCode 的 HOME 是使用者的真实
    │         家目录，绝对不会被误伤——这一点比“按进程名去杀”可靠得多。
    │ Who  : terminate。
    """
    marker = ("HOME=%s\0" % home).encode()
    pids = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if marker in (entry / "environ").read_bytes():
                pids.append(int(entry.name))
        except OSError:
            continue
    return pids


def signal_pids(pids: list, number: int) -> None:
    for pid in pids:
        try:
            os.kill(pid, number)
        except ProcessLookupError:
            pass


def terminate(display: str, process: subprocess.Popen, home: Path, window_class: str = WINDOW_CLASS) -> bool:
    """结束本次启动的全部进程，并确认窗口已经消失。返回是否确认结束。

    ┌─ What : 先给整组发 TERM；仍在的按 /proc 找出来再 TERM 一次；还不退的 KILL；最后等窗口消失。
    │ Why  : 只给进程组发一次信号不够。上一轮的实例只要还活着，下一轮启动时就会因为同一个用户数据目录的
    │         单实例锁立刻退出——而监控脚本看到的是上一轮留下的窗口，会把“什么都没跑”误判成成功。
    │         所以每一轮都必须确认彻底结束，才开始下一轮。
    │ Who  : run_scenario、fuse_runs。
    │ How  : 伪代码：
    │         1. killpg(TERM)，等 10 秒；还活着 → killpg(KILL)
    │         2. app_pids(home) 非空 → 逐个 TERM，最多等 15 秒；仍有 → KILL，等 3 秒
    │         3. 最多等 20 秒，直到桌面上没有本应用的窗口；返回进程和窗口是否都没了
    """
    if process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
    if process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()
    leftovers = app_pids(home)
    if leftovers:
        signal_pids(leftovers, signal.SIGTERM)
        deadline = time.time() + 15
        while time.time() < deadline and app_pids(home):
            time.sleep(1)
        leftovers = app_pids(home)
        if leftovers:
            signal_pids(leftovers, signal.SIGKILL)
            time.sleep(3)
    deadline = time.time() + 20
    while time.time() < deadline and window_id(display, window_class):
        time.sleep(1)
    return not app_pids(home) and not window_id(display, window_class)


def cleanup_mount_points(since: float) -> None:
    """删掉直跑 AppImage 留下的空挂载点目录。

    ┌─ What : /tmp/.mount_* 里，本次脚本启动之后才出现、并且已经不再是挂载点的目录，逐个 rmdir。
    │ Why  : AppImage 运行时被强行结束时来不及删自己的挂载点，会在 /tmp 里留下一个空目录。只动本次运行期间
    │         产生的、确实没在挂载的目录；别人正在使用的挂载点一概不碰（rmdir 对非空目录本来也会失败）。
    │ Who  : main（结束时）。
    """
    for path in Path("/tmp").glob(".mount_*"):
        try:
            if path.stat().st_mtime >= since and not path.is_mount():
                path.rmdir()
        except OSError:
            continue


def ensure_nothing_running(display: str, home: Path, window_class: str = WINDOW_CLASS) -> None:
    """开跑之前确认没有残留：上一轮的进程和窗口都必须已经没了，否则这一轮会被单实例锁挡住、什么都不会跑。"""
    if not app_pids(home) and not window_id(display, window_class):
        return
    signal_pids(app_pids(home), signal.SIGKILL)
    deadline = time.time() + 20
    while time.time() < deadline and (app_pids(home) or window_id(display, window_class)):
        time.sleep(1)
    if app_pids(home) or window_id(display, window_class):
        die("桌面上还有上一轮的应用没有退出，不能开始下一轮")


def classify(path: str, home: str) -> str:
    """路径类别：official（官方 ZCode 的位置）/ canary（官方变量的诱饵目录）/ control（对照目录）/
    zcodium（ZCodium 自己的位置）/ home-other（家目录里的其它位置）/ outside（家目录之外）。"""
    if path.startswith(home + "/"):
        relative = path[len(home) + 1:]
        if OFFICIAL_LOCATION.match(relative):
            return "official"
        if relative.startswith(OFFICIAL_ENV_DIR + "/"):
            return "canary"
        if relative.startswith(CONTROL_DIR + "/"):
            return "control"
        if ZCODIUM_LOCATION.match(relative):
            return "zcodium"
        return "home-other"
    return "outside"


PATH_CALLS = (
    "openat", "open", "creat", "stat", "lstat", "newfstatat", "statx", "access", "faccessat", "faccessat2", "readlink",
    "readlinkat", "mkdir", "mkdirat", "rmdir", "unlink", "unlinkat", "truncate", "utimensat", "utimes", "chmod", "chown",
    "lchown", "utime",
)
TWO_PATH_CALLS = ("rename", "renameat", "renameat2", "symlink", "symlinkat", "link", "linkat")
FIRST_ARG = re.compile(r'\s*(?:[A-Z_]+,\s*)?"([^"]*)"')


def analyse(trace: Path, home: Path) -> dict:
    """解析跟踪文件，返回每个路径类别的读写计数，以及 execve 里出现的环境变量名。

    ┌─ What : 逐行读 strace 输出，拼回被线程切换打断的半行；每条调用取路径参数（rename / symlink / link 取两个）；
    │         按系统调用名与打开标志判定“写”，按路径归类计数。execve 的行另外抽环境变量名。
    │ Why  : 证据都在跟踪文件里，需要把它收敛成人能看的几类数字和路径清单。
    │ Who  : main。
    │ When : 每个场景跑完之后。
    │ How  : 伪代码：
    │         1. 行形如 “pid 调用名(参数) = 结果”；以 <unfinished ...> 结尾的先存起来，等同一 pid 的
    │            <... 调用名 resumed> 行接上再处理
    │         2. 调用名是 execve → 在整行里找 ZCODE_* / ZCODIUM_* 的变量名并计数，然后下一行
    │         3. 取路径参数：双路径的调用取全部带引号的绝对路径，其余只取第一个（readlink 的返回值也是个
    │            带引号的字符串，不能当成被访问的路径）；第一个参数是不以 / 开头的相对路径时记到 relative
    │         4. 是写（调用名在 WRITE_SYSCALLS 里，或 openat / open 的标志含写）→ write，否则 → read
    │         5. 路径归类；家目录之外且名字里带官方字样的写入另记一份；打开（非目录、只读）官方文件的另记一份
    """
    result = {key: {"write": {}, "read": {}} for key in ("official", "canary", "control", "zcodium", "home-other", "outside")}
    result["env_names"] = {}
    result["outside_named"] = {}
    result["relative"] = {}
    result["failed_writes"] = {}
    result["official_opened"] = {}
    pending = {}
    with open(trace, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            match = TRACE_LINE.match(line.rstrip("\n"))
            if not match:
                continue
            pid, call, args, result_text = match.groups()
            if args.endswith("<unfinished ...>"):
                pending[pid] = (call, args[: -len("<unfinished ...>")])
                continue
            resumed = re.match(r"<\.\.\. (\w+) resumed> ?(.*)", call)
            if resumed:
                if pid not in pending:
                    continue
                previous_call, previous_args = pending.pop(pid)
                call, args = previous_call, previous_args + resumed.group(2)
            else:
                pending.pop(pid, None)
            if call == "execve":
                for name in ENV_NAME.findall(args):
                    result["env_names"][name] = result["env_names"].get(name, 0) + 1
                continue
            if call in TWO_PATH_CALLS:
                paths = QUOTED_PATH.findall(args)
            else:
                first_path = QUOTED_PATH.search(args)
                paths = [first_path.group(1)] if first_path else []
            if call in PATH_CALLS:
                first = FIRST_ARG.match(args)
                if first and first.group(1) and not first.group(1).startswith("/"):
                    result["relative"][first.group(1)] = result["relative"].get(first.group(1), 0) + 1
            is_write = call in WRITE_SYSCALLS or (call in ("openat", "open") and bool(OPEN_WRITE_FLAGS.search(args)))
            if is_write and FAILED_RESULT.match(result_text):
                # 没写成的（没有权限、目录不存在）不算写入，单独计数，报告里提一句即可
                for path in paths:
                    result["failed_writes"][path] = result["failed_writes"].get(path, 0) + 1
                continue
            for path in paths:
                kind = classify(path, str(home))
                bucket = result[kind]["write" if is_write else "read"]
                bucket[path] = bucket.get(path, 0) + 1
                if kind == "official" and call in ("openat", "open") and not is_write and "O_DIRECTORY" not in args:
                    result["official_opened"][path] = result["official_opened"].get(path, 0) + 1
                if kind == "outside" and is_write and OFFICIAL_NAME_OUTSIDE.search(path):
                    result["outside_named"][path] = result["outside_named"].get(path, 0) + 1
    return result


def count_values(items: dict) -> int:
    return sum(items.values())


def shorten(path: str, home: Path) -> str:
    """路径的简写：家目录写成 ~；随机后缀很长的文件名只留开头，免得满屏乱码。"""
    text = path.replace(str(home) + "/", "~/")
    head, _, tail = text.rpartition("/")
    return head + "/" + (tail[:14] + "…" if len(tail) > 24 else tail) if head else text


def grouped(items: dict, home: Path) -> list:
    """把 {路径: 次数} 按所在目录归并，返回 [(目录, 总次数, 文件数)]，按次数降序。"""
    totals, files = {}, {}
    for path, count in items.items():
        directory = path.replace(str(home) + "/", "~/").rsplit("/", 1)[0] or "/"
        totals[directory] = totals.get(directory, 0) + count
        files[directory] = files.get(directory, 0) + 1
    return sorted(((key, totals[key], files[key]) for key in totals), key=lambda item: -item[1])


def report(record: dict, analysis: dict, home: Path, launch: dict, findings: list) -> None:
    """打印一个场景的结论，并把失败项追加到 findings。

    ┌─ What : 窗口是否出现、类名与标题；三类位置（ZCodium 自己的、家目录里其它、家目录之外）的写入按目录列出；
    │         读取官方位置的清单；诱饵与对照的命中情况；子进程环境变量里的变量名。
    │ Why  : 结论要能被人一眼核对：哪一类写到哪里、读了官方哪些目录，都得是具体的路径，而不是一个总数。
    │ Who  : main。
    │ When : 每个场景跑完之后。
    │ How  : 伪代码：
    │         1. 窗口：没有出现 → 记为失败
    │         2. 写入：按类别打印处数与目录清单；写了官方位置 → 记为失败
    │         3. 读取官方位置：按目录打印。家目录里放着官方目录的诱饵时，首次启动的“数据存储设置”窗口会为了
    │            显示大小而遍历整个旧目录，读的数量很大是正常的；写必须是 0
    │         4. 官方变量的诱饵目录被访问 → 失败；对照场景的诱饵目录没有被访问 → 记为失败（监控没生效）
    │         5. 子进程环境变量：ZCODE_* 且不是启动环境里带的 → 失败
    """
    name = record["scenario"]
    log("── 场景 %s" % name)
    if record.get("window"):
        log("  窗口 %.0f 秒后出现；类名 %s；标题 %s" % (
            record["window_seconds"], record["window"].get("WM_CLASS", "?"),
            record["window"].get("_NET_WM_NAME", record["window"].get("WM_NAME", "?"))))
        log("  结束时进程仍在运行：%s" % ("是" if record.get("alive_at_end") else "否（退出码 %s）" % record.get("exit_code")))
    else:
        findings.append("场景 %s：窗口没有出现" % name)
    if not record.get("terminated"):
        findings.append("场景 %s：结束后仍有进程或窗口没有退出，后面的场景不可信" % name)
    if record.get("window") and not record.get("reached_main_window"):
        log("  没有走到主界面（停在了数据存储设置窗口）")
        findings.append("场景 %s：没有走到主界面，后面的界面没有被监控到" % name)
    if record["shots"]:
        log("  截图：%s" % "、".join(record["shots"]))
    # migrate 场景不核对启动日志：诱饵不是真实的数据库，迁移之后的完整性检查过不了，应用按设计拒绝启动；
    # 那个场景验证的是“复制确实发生了、源目录没被写”。其余场景都必须在日志里看到服务就绪。
    startup = record.get("startup")
    if startup is not None and name != "migrate":
        if startup["failed"]:
            log("  启动日志：出现失败标志——%s" % startup["detail"])
            findings.append("场景 %s：应用日志显示启动失败，界面停在报错页：%s" % (name, startup["detail"][:140]))
        elif not startup["ready"]:
            findings.append("场景 %s：应用日志里没有出现“服务就绪”的标志（%s），界面可能停在加载中或报错页" % (
                name, LOG_READY_MARKERS[0]))
        else:
            log("  启动日志：服务已就绪（%s），没有失败标志" % LOG_READY_MARKERS[0])
    if record.get("note"):
        log("  %s" % record["note"])
    for kind, label in (("zcodium", "ZCodium 自己的位置"), ("home-other", "家目录里的其它位置"), ("outside", "家目录之外")):
        writes = analysis[kind]["write"]
        log("  写入 · %s：%d 处，%d 个不同路径" % (label, count_values(writes), len(writes)))
        for directory, count, files in grouped(writes, home)[: (8 if kind != "outside" else 6)]:
            log("        %5d 处 / %4d 个文件  %s" % (count, files, directory))
    failed = analysis["failed_writes"]
    failed_outside = [path for path in failed if classify(path, str(home)) in ("official", "canary")]
    log("  写入 · 没写成的尝试（没有权限等）：%d 处%s" % (
        count_values(failed), ("；其中落在官方位置或诱饵目录：%s" % failed_outside[:2]) if failed_outside else ""))
    if failed_outside:
        findings.append("场景 %s：试图写官方位置或诱饵目录（没有写成）：%s" % (name, failed_outside[0]))
    if analysis["official"]["write"]:
        findings.append("场景 %s：写入了官方 ZCode 的位置（%d 个路径），例如 %s" % (
            name, len(analysis["official"]["write"]), shorten(sorted(analysis["official"]["write"])[0], home)))
    reads = analysis["official"]["read"]
    log("  读取 · 官方 ZCode 的位置：%d 处，%d 个不同路径（迁移、导入类功能允许只读，按目录归并）" % (count_values(reads), len(reads)))
    for directory, count, files in grouped(reads, home)[:10]:
        log("        %5d 处 / %4d 个文件  %s" % (count, files, directory))
    opened = analysis["official_opened"]
    if name != "migrate":
        unexpected = sorted(path for path in opened if path.replace(str(home) + "/", "") not in OFFICIAL_READ_ALLOWLIST)
        log("  读取 · 打开了 %d 个官方文件的内容（允许的只有 %s）" % (len(opened), "、".join(OFFICIAL_READ_ALLOWLIST)))
        if unexpected:
            findings.append("场景 %s：读取了官方 ZCode 文件的内容（%d 个路径），例如 %s" % (
                name, len(unexpected), shorten(unexpected[0], home)))
    if analysis["canary"]["read"] or analysis["canary"]["write"]:
        findings.append("场景 %s：访问了官方变量指向的诱饵目录，说明读取了官方 ZCODE_* 变量：%s" % (
            name, sorted(shorten(path, home) for path in analysis["canary"]["read"])[:3]))
    if name == "control":
        hit = bool(analysis["control"]["read"] or analysis["control"]["write"])
        log("  正向对照：%s" % ("ZCODIUM_DATA_BASE_DIR 被读取，数据落到了诱饵目录下" if hit else "没有访问 ZCODIUM_DATA_BASE_DIR 指向的目录"))
        if not hit:
            findings.append("场景 control：正向对照没有命中（ZCODIUM_DATA_BASE_DIR 未被使用），本次监控说服力不足")
    if name != "migrate" and any(OFFICIAL_CLI_CONFIG in path for path in reads):
        log("  MCP 导入：打开了官方的 CLI 配置 ~/.zcode/cli/config.json（读取导入候选，属导入功能；有没有未经确认就装上见下面的核对）")
    installed = home / ".zcodium" / "cli" / "config.json"
    if name != "migrate" and installed.is_file() and OFFICIAL_MCP_CANARY in installed.read_text(encoding="utf-8", errors="replace"):
        findings.append("场景 %s：官方配置里的诱饵 MCP 服务器出现在 ZCodium 自己的配置里——未经确认就导入了官方配置" % name)
    if name == "migrate":
        # 迁移是否真的执行，看两处证据：跟踪里写进暂存目录的路径数（复制发生过），以及结束时 ~/.zcodium 下的条目数
        # （复制已完成并改名）。只看后者不够：脚本结束时复制可能还在进行。
        staged = sum(1 for path in analysis["zcodium"]["write"] if "/.zcodium.migrating-" in path)
        copied = sum(1 for _ in (home / ".zcodium").rglob("*")) if (home / ".zcodium").is_dir() else 0
        staging = sorted(path.name for path in home.glob(".zcodium.migrating-*"))
        backups = sorted(path.name for path in home.glob(".zcodium.*-*") if not path.name.startswith(".zcodium.migrating-"))
        log("  迁移：写进暂存目录 %d 个不同路径；结束时 ~/.zcodium 下 %d 个条目%s%s" % (
            staged, copied, ("；仍在复制中的暂存目录 %s" % staging[0]) if staging else "",
            ("；完整性检查未通过后留下的备份 %s" % backups[0]) if backups else ""))
        if staged < 100 and copied < 100:
            findings.append("场景 migrate：迁移没有真正执行（暂存目录 %d 个路径，~/.zcodium 下 %d 个条目），这条路径没被监控到" % (
                staged, copied))
    names = analysis["env_names"]
    inherited = set(launch)
    introduced = sorted(item for item in names if item.startswith("ZCODE_") and item not in inherited)
    passed = sorted(item for item in names if item.startswith("ZCODE_") and item in inherited)
    zcodium = sorted(item for item in names if item.startswith("ZCODIUM_"))
    log("  子进程环境变量：本应用下发的 ZCODE_* %d 个%s；ZCODIUM_* %d 个" % (
        len(introduced), ("；另有 %d 个是从启动环境原样继承的" % len(passed)) if passed else "", len(zcodium)))
    if introduced:
        findings.append("场景 %s：本应用给子进程下发了官方变量名 %s" % (name, "、".join(introduced)))
    log("        ZCODIUM_*：%s" % ("、".join(zcodium) if zcodium else "无"))
    if analysis["outside_named"]:
        log("  家目录之外、名字里带 ZCode 字样的写入位置（%d 个）：" % len(analysis["outside_named"]))
        for path in sorted(analysis["outside_named"])[:12]:
            log("        %s" % path)
    if analysis["relative"]:
        log("  相对路径的调用（未解析，供人工看）：%s" % "、".join(list(analysis["relative"])[:6]))


def marker_in_written_files(analysis: dict, home: Path) -> list:
    """在本场景写过的文件里找诱饵标记：找到了说明官方变量的值被读取并落盘。"""
    hits = []
    for kind in ("zcodium", "home-other"):
        for path in analysis[kind]["write"]:
            target = Path(path)
            try:
                if target.is_file() and target.stat().st_size <= 64 * 1024 * 1024 and CANARY.encode() in target.read_bytes():
                    hits.append(path)
            except OSError:
                continue
    return hits


def fuse_runs(target: Path, home: Path, template: Path, display: str, runs: int, work: Path) -> dict:
    """不带 strace、直接运行 AppImage 若干次，统计主窗口是否出现。每次用模板重新铺一份家目录。

    ┌─ What : 循环 runs 次：恢复家目录 → 启动 AppImage → 最多等 150 秒看主窗口 → 结束进程。
    │ Why  : strace 会让 AppImage 的 FUSE 挂载失败，带监控的几轮只能跑解压目录；而使用者平时双击的就是 AppImage，
    │         它另有一条“偶发启动崩溃”的已知问题（见 docs/05），需要用新包重新计数。
    │ Who  : main。
    │ How  : 伪代码：
    │         1. 家目录 = 模板的一份新拷贝（rm -rf 再 cp -a），记下时间戳文件
    │         2. 确认上一轮已经彻底结束；启动 AppImage，轮询窗口；出现后再等 10 秒，进程还在记成功
    │         3. 结束全部进程并确认；find <官方位置的诱饵目录> -newer <时间戳文件>，有输出说明官方位置被改动
    │         4. 全部跑完后返回 {成功, 失败, 明细}
    """
    summary = {"ok": 0, "failed": 0, "detail": []}
    stamp = work / "stamp"
    decoy_dirs = [home / item for item in MIRROR_SOURCES] + [home / item for item in OFFICIAL_EXTRA_DIRS]
    for index in range(runs):
        shutil.rmtree(home, ignore_errors=True)
        subprocess.run(["cp", "-a", str(template), str(home)], check=True)
        stamp.touch()
        ensure_nothing_running(display, home)
        log("AppImage 直跑：第 %d/%d 次" % (index + 1, runs))
        started = time.time()
        with open(work / ("fuse-%d stderr.log" % (index + 1)), "wb") as stderr:
            process = subprocess.Popen([str(target.resolve())], env=launch_env(home, "clean", display), cwd=work,
                                       stdout=stderr, stderr=stderr, start_new_session=True)
        identifier = ""
        deadline = time.time() + 150
        while time.time() < deadline:
            identifier = window_id(display)
            if identifier or process.poll() is not None:
                break
            time.sleep(2)
        seconds = round(time.time() - started, 1)
        if identifier:
            time.sleep(10)
            alive = process.poll() is None
            summary["ok" if alive else "failed"] += 1
            summary["detail"].append("第 %d 次：窗口 %.0f 秒出现，之后%s" % (index + 1, seconds, "持续运行" if alive else "进程退出"))
        else:
            summary["failed"] += 1
            summary["detail"].append("第 %d 次：%s" % (index + 1, "进程提前退出，退出码 %s" % process.poll() if process.poll() is not None else "150 秒内窗口未出现"))
        if not terminate(display, process, home):
            summary["detail"].append("第 %d 次：结束后仍有进程或窗口没有退出" % (index + 1))
            summary["failed"] += 1
            summary["ok"] = max(0, summary["ok"] - 1)
        touched = subprocess.run(
            ["find", *[str(item) for item in decoy_dirs if item.is_dir()], "-newer", str(stamp), "-print"],
            capture_output=True, text=True,
        ).stdout.split()
        if touched:
            summary["detail"].append("第 %d 次：官方位置有 %d 个文件被改动，例如 %s" % (index + 1, len(touched), touched[0]))
            summary["failed"] += 1
            summary["ok"] = max(0, summary["ok"] - 1)
    return summary


def prepare_legacy(args: argparse.Namespace, template: Path, work: Path, display: str, findings: list) -> tuple:
    """为 upgrade 场景准备“旧数据”。返回 (旧数据来源说明, 含 .zcodium 的家目录)，没有旧数据时为 None；
    第二个返回值是上游包的 (启动命令, 环境变量)，没给上游包时为 None。

    ┌─ What : 优先用 --legacy-home 指定的现成数据；否则如果给了 --upstream-appimage，就先在另一个隔离家目录里
    │         把上游官方包启动一次，让它自己建出一份数据，拿这份数据当旧数据。
    │ Why  : 只有真实跑过的旧版本才建得出“带着旧迁移账本”的数据，这正是 upgrade 要验证的东西：新包打开它时，
    │         迁移校验值必须对得上。上游包在运行时仍以 ZCode 的身份读写 ~/.zcode，所以这一轮单独用 seed-home，
    │         不放进后面各场景共用的隔离家目录。
    │ Who  : main。
    │ When : 场景列表里包含 upgrade 时。
    │ How  : 伪代码：
    │         1. 给了 --legacy-home：里面没有 .zcodium → 报错；否则返回 ((路径说明, 该目录), None)
    │         2. 没给 --upstream-appimage → 返回 (None, None)，upgrade 场景会被跳过
    │         3. 解压上游包；复制一份隔离家目录模板作为 seed-home；不跟踪地启动上游包，点“全新开始”，等主窗口，结束
    │         4. seed-home 里没有建出 .zcodium → 记一条失败，返回 (None, 上游包)
    """
    if args.legacy_home:
        source = Path(args.legacy_home).expanduser().resolve()
        if not (source / ".zcodium").is_dir():
            die("--legacy-home 指向的目录里没有 .zcodium：%s" % source)
        return ("--legacy-home %s" % source, source), None
    if not args.upstream_appimage:
        return None, None
    upstream_appimage = Path(args.upstream_appimage).expanduser().resolve()
    if not upstream_appimage.is_file() or upstream_appimage.suffix != ".AppImage":
        die("--upstream-appimage 必须是上游官方 ZCodium 的 .AppImage：%s" % upstream_appimage)
    upstream_dir = work / "upstream"
    upstream_dir.mkdir(parents=True, exist_ok=True)  # AppImage 解压要以它为工作目录，必须事先存在
    upstream_command, upstream_env = prepare_package(upstream_appimage, upstream_dir)
    upstream = (upstream_command, upstream_env)
    seed_home = work / "seed-home"
    shutil.rmtree(seed_home, ignore_errors=True)
    subprocess.run(["cp", "-a", str(template), str(seed_home)], check=True)
    log("── 用上游官方包建一份旧数据（不跟踪）")
    seed = run_scenario("seed", upstream_command, upstream_env, seed_home, work, display, None, UPSTREAM_WINDOW_CLASS,
                        label="upstream-seed", clicks=(CLICK_FRESH,))
    state = seed.get("startup", {})
    log("  上游官方包：窗口 %s；启动日志 服务就绪=%s 失败=%s" % (
        "已出现" if seed.get("window") else "没有出现", "是" if state.get("ready") else "否", "是" if state.get("failed") else "否"))
    if not (seed_home / ".zcodium").is_dir():
        findings.append("upgrade 场景无法进行：上游官方包没有建出数据根（~/.zcodium）")
        return None, upstream
    if not (state.get("ready") and not state.get("failed")):
        # 数据根已经建出来，迁移账本就写进去了，upgrade 照样有意义；上游包自己没走到服务就绪只记一笔提示。
        log("  注意：上游包没有走到服务就绪（%s），但数据根已经建出来" % (state.get("detail") or "日志里没有就绪标志"))
    return ("上游官方包 %s 刚建的数据" % upstream_appimage.name, seed_home), upstream


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="在虚拟桌面里启动做好的包，监控文件读写与环境变量（不写真实家目录）。")
    parser.add_argument("package", help="dist/ 下的 .AppImage 或 .deb")
    parser.add_argument("--fuse-runs", type=int, default=5, help="最后直接运行 AppImage 的次数（测 .deb 时忽略），默认 5")
    parser.add_argument("--keep", action="store_true", help="结束后保留临时目录（跟踪文件、截图）")
    parser.add_argument("--scenarios", default="clean,official-env,control,migrate,upgrade", help="要跑的场景，逗号分隔")
    parser.add_argument("--legacy-home", help="一份已有的 ZCodium 数据所在的家目录（里面有 .zcodium，由上游 ZCodium 或旧版本的包创建）："
                        "场景 upgrade 把它复制进隔离家目录后再启动，验证带着旧数据能升级。只读，不改动它")
    parser.add_argument("--upstream-appimage", help="上游官方 ZCodium 的 AppImage：没有给 --legacy-home 时，先用它在隔离家目录里建一份数据"
                        "再做 upgrade；upgrade 之后再用它回读新包写过的数据")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    for tool in ("Xvfb", "strace", "xwininfo", "xdotool", "xprop"):
        if not shutil.which(tool):
            die("缺少工具 %s（Debian 上：apt install xvfb strace x11-utils xdotool）" % tool)
    target = Path(args.package).resolve()
    if not target.is_file() or target.suffix not in (".AppImage", ".deb"):
        die("包不存在或不是 .AppImage / .deb：%s" % target)
    if target.suffix == ".deb" and not shutil.which("dpkg-deb"):
        die("测 deb 需要 dpkg-deb")
    started = time.time()
    base = Path("/dev/shm") if Path("/dev/shm").is_dir() and os.access("/dev/shm", os.W_OK) else None
    work = Path(tempfile.mkdtemp(prefix="zcodium-launch-check-", dir=base))
    home = work / "home"
    template = work / "home-template"
    log("临时目录：%s" % work)
    desktop = Desktop(work)
    findings = []
    try:
        log("准备隔离家目录（镜像官方 ZCode 的目录结构，内容换成诱饵）")
        decoys = prepare_home(template, Path.home())
        log("诱饵条目 %d 个" % len(decoys))
        desktop.start()
        log("虚拟桌面 %s 已启动" % desktop.display)
        command, extra_env = prepare_package(target, work)
        legacy, upstream = prepare_legacy(args, template, work, desktop.display, findings)
        for scenario in [item for item in args.scenarios.split(",") if item]:
            shutil.rmtree(home, ignore_errors=True)
            subprocess.run(["cp", "-a", str(template), str(home)], check=True)
            if scenario == "upgrade":
                if not legacy:
                    log("── 场景 upgrade：跳过（没有旧数据可用；给 --legacy-home <家目录> 或 --upstream-appimage <上游 AppImage>）")
                    continue
                planted = plant_legacy(legacy[1], home)
                log("场景 upgrade：已放入旧数据 %s（来自 %s）" % ("、".join(planted), legacy[0]))
            launch = launch_env(home, scenario, desktop.display)
            launch.update(extra_env)
            record = run_scenario(scenario, command, extra_env, home, work, desktop.display, work / ("trace-%s.log" % scenario))
            if scenario == "upgrade":
                record["note"] = "这一轮带着旧数据启动（来自 %s）；服务能不能起来以上面的启动日志为准" % legacy[0]
            analysis = analyse(work / ("trace-%s.log" % scenario), home)
            report(record, analysis, home, launch, findings)
            if scenario == "upgrade" and upstream:
                reopen = run_scenario("reopen", upstream[0], upstream[1], home, work, desktop.display, None, UPSTREAM_WINDOW_CLASS,
                                      label="upstream-reopen", clicks=(CLICK_FRESH,))
                state = reopen.get("startup", {})
                if state.get("ready") and not state.get("failed"):
                    log("── 回读：上游官方包能正常打开新包刚写过的数据（升级之后还能退回上游）")
                else:
                    findings.append("场景 upgrade：新包写过之后，上游官方包打不开这份数据了（%s）——升级后不能退回上游" % (
                        state.get("detail") or "日志里没有服务就绪的标志"))
            leaked = marker_in_written_files(analysis, home)
            if scenario == "official-env" and leaked:
                findings.append("场景 official-env：官方变量的诱饵值出现在写入的文件里（%s）" % leaked[0].replace(str(home) + "/", "~/"))
        if target.suffix == ".AppImage" and args.fuse_runs > 0:
            summary = fuse_runs(target, home, template, desktop.display, args.fuse_runs, work)
            log("── AppImage 直跑 %d 次：窗口出现并持续运行 %d 次，失败 %d 次" % (args.fuse_runs, summary["ok"], summary["failed"]))
            for line in summary["detail"]:
                log("  %s" % line)
    finally:
        desktop.stop()
        cleanup_mount_points(started)
        if args.keep:
            log("临时目录已保留：%s" % work)
        else:
            shutil.rmtree(work, ignore_errors=True)
    if findings:
        log("监控发现 %d 个问题：" % len(findings))
        for item in findings:
            log("  ✗ %s" % item)
        return 1
    log("监控未发现问题：运行期间没有读写官方 ZCode 的位置，没有给子进程下发官方变量名")
    return 0


if __name__ == "__main__":
    sys.exit(main())
