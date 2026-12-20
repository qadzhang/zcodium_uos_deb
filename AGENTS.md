# Agent 行为规范（本目录专用）

本文件定义 Agent 在本目录及其子目录中工作时的强制行为规范。所有规则按以下章节执行，遇到冲突时以本文件为准。

> 本文件由一份通用 Python 规范裁剪而来。与本项目无关的内容（技能商店 Skill 开发标准、过细的 pip 安装细则）已删除；
> 其中“零本机绑定”的原则保留为第 7 章。**在 `ZCodium/` 源码树内部改上游代码时，同时要遵守上游自己的 `ZCodium/AGENTS.md`。**

---

## 0. 这个项目是什么（开工前先读）

本项目把上游 [ZCodium](https://github.com/ZCodium-project/ZCodium)（ZCode 的独立审计分支，Electron 桌面应用）打成能在 **UOS V20** 上运行的 **AppImage**，再以这个 AppImage 为基础生成 **deb**。

| 事实 | 值 |
| --- | --- |
| 上游仓库 | `https://github.com/ZCodium-project/ZCodium`（国内经 `gh-proxy.com` 镜像） |
| 补丁基线 | 标签 `v1.20.0`，提交 `166403ee44e9508d17d50546c67d0e1ea8146378`（见 `patches/BASELINE.json`） |
| 技术栈 | TypeScript monorepo；Electron `41.0.3`；electron-builder `26.8.1`；pnpm `10.33.2` |
| 随包内置的 Node | `24.24.0`（官方 linux-x64 发行包，SHA-256 见 `scripts/common.py`） |
| 目标系统 | UOS V20：Debian 10 基座，glibc **2.28**，libstdc++ 只到 `GLIBCXX_3.4.25`，系统里**没有** Node |
| 与官方 ZCode 的关系 | **完全隔离**：应用名、用户数据目录、环境变量前缀（`ZCODIUM_*`）、协议（`zcodium://`）、启动器条目与图标全部用自己的；不读写官方 ZCode 的任何文件 |

```
zcodium_uos_deb/
├── AGENTS.md          本文件
├── README.md          项目说明、快速开始
├── ZCodium/           上游源码镜像（git 克隆）。只在补丁的允许下改动，见第 6 章
├── patches/           对上游的修改（.patch 文件 + BASELINE.json）
├── scripts/           本项目的全部脚本（Python，只用标准库）；data/ 是目标系统的库名清单；launch_check.py 是出包后的运行监控
├── docs/              说明书：环境、编译、deb、源码修改说明、验证
├── dist/              最终产物（AppImage、deb、SHA256SUMS），不入库
├── cache/             下载缓存与中间产物，不入库
└── .tools/bin/        pnpm 垫片，不入库
```

四句话记住本项目的工作方式：

1. **上游源码不改，改的是补丁。** `ZCodium/` 里出现的任何改动都必须能由 `patches/*.patch` 重现（`git -C ZCodium status` 里只允许出现补丁清单里的文件）。
2. **镜像站只负责传输，可信性靠官方来源核对。** git 提交号对 `api.github.com`，文件对官方 `SHASUMS`。
3. **产物只进 `dist/`，缓存只进 `cache/`。** 两者都不提交到 git。
4. **ZCodium 就是 ZCodium。** 不与官方 ZCode 共用任何名字——环境变量、目录、配置、应用标识、协议、启动器条目。见第 6 章第 8 条。

---

## 1. 编程语言与运行环境

### 1.1 本项目脚本首选 Python；上游代码遵循上游
- 本项目自己编写的脚本（`scripts/` 下）**首选 Python**，后缀 `.py`，**只用标准库**——换一台干净的开发机也能直接跑。
- `ZCodium/` 是 TypeScript / Electron 工程。在上游里写代码、写测试、写注释，**按上游的语言和规范来**（`ZCodium/AGENTS.md`、`.oxlintrc.json`、`.oxfmtrc.json`），不要把本章的 Python 写法套到上游代码上。
- 一次性命令可用 Shell，但应优先 Python。**默认禁止**把 Java 当通用脚本语言。

### 1.2 使用系统自带的 Python 与 Node
- 直接用本机已安装的 `python3`，**不自行编译、不切换主版本**；调用时写 `python3`（不要写 `python`）。
- 构建用的 Node 与 pnpm 由 `scripts/common.py` 统一准备：默认用随包内置的 Node `24.24.0`（缓存在 `cache/node-v24.24.0/`），pnpm 垫片用 corepack 生成到本项目的 `.tools/bin/`。**不要**手改 Node 的安装目录，**不要**全局安装 pnpm。
- 需要换一个 Node 24+ 时用环境变量 `ZCODIUM_BUILD_NODE_DIR` 指定，不要改脚本里的路径。

### 1.3 脚本直接执行
```bash
python3 scripts/build_all.py            # 直接运行
./scripts/scan_elf_compat.py <目录>     # 脚本带 shebang 并有可执行权限
```
- 首行加 shebang，并 `chmod +x`：
  ```python
  #!/usr/bin/env python3
  # -*- coding: utf-8 -*-
  ```
- 脚本之间通过 `from common import ...` 共用路径、日志、工具链等公共函数；公共逻辑只写在 `scripts/common.py` 一处。
- 简单脚本一律单文件，避免过度工程。

---

## 2. 依赖与下载源

### 2.1 本项目脚本不引入第三方 Python 包
- 先用标准库解决问题（`subprocess`、`tarfile`、`urllib`、`hashlib`、`struct`……）。
- 确实需要第三方包时按序选择：①系统包管理器（`apt install python3-<包名>`）→ ②当前在 conda 环境内则 `conda install` → ③`pip3 install --break-system-packages -i https://mirrors.aliyun.com/pypi/simple/ <包>` → ④**仅当用户明确要求建虚拟环境时**才 `python3 -m venv`。
- 不手动下载 `.whl` / `.tar.gz` 解压使用。唯一的例外是随包内置的 Node 官方压缩包——它是产品的一部分，由 `scripts/common.py` 下载并按 SHA-256 校验。

### 2.2 下载源（全部可用环境变量覆盖，见 `scripts/common.py`）

| 用途 | 官方源 | 本项目使用的源 | 怎么生效 |
| --- | --- | --- | --- |
| 上游源码 | `github.com/ZCodium-project/ZCodium` | `gh-proxy.com` 镜像（远程名 `origin`；官方地址保留为远程 `official`） | `scripts/fetch_upstream.py` |
| npm 包 | `registry.npmjs.org` | 阿里云 npmmirror | `ZCODIUM_NPM_REGISTRY` |
| pnpm 本体（corepack 下载） | `registry.npmjs.org` | 阿里云 npmmirror | `COREPACK_NPM_REGISTRY` |
| Electron | GitHub Releases | `npmmirror.com/mirrors/electron/` | `ELECTRON_MIRROR` |
| electron-builder 辅助工具 | GitHub Releases | `registry.npmmirror.com/-/binary/electron-builder-binaries/` | `ELECTRON_BUILDER_BINARIES_MIRROR` |
| 内置 Node | `nodejs.org/dist` | 官方源优先，失败回退 npmmirror；两者都要过 SHA-256 | 自动 |

### 2.3 镜像站内容必须核对（强制）
- **git**：克隆或拉取之后，用 GitHub 官方 API（`api.github.com`，直连）核对 `main` 与全部标签的提交号。提交号覆盖整段历史，一致即可信。`scripts/fetch_upstream.py` 会自动做，不要用 `--no-verify` 绕过，除非用户明确要求。
- **文件**：下载的 Node、上游发行包等，按官方公布的校验值核对后才使用。
- 镜像站不可用时按“镜像 → 官方”的顺序回退，不要换成来路不明的第三方地址。

### 2.4 不锁定无关版本
- 依赖版本以上游锁文件为准（`pnpm install --frozen-lockfile`），不要顺手升级上游依赖。
- 需要升级内置 Node 时，同时修改 `scripts/common.py` 里的 `NODE_VERSION` 和 `NODE_TARBALL_SHA256`（后者取自 nodejs.org 的 `SHASUMS256.txt`）。

---

## 3. 编码、注释与文档

### 3.1 统一中文 UTF-8
- 所有源码、配置、脚本、文档一律 **UTF-8** 保存；Python 源文件显式声明 `# -*- coding: utf-8 -*-`。
- **注释、日志输出、报错信息、提交说明**均使用**中文**。
- 进度信息用带时间前缀的 `log()`，警告用 `warn()`，致命错误用 `die()`（都在 `scripts/common.py`）；不要用 `print` 散落各处。

### 3.2 注释用 5W1H + 伪代码（强制）
- 文件头、类/函数块、复杂逻辑段的注释必须写清：**What**（做什么）、**Why**（为什么这样做）、**Who**（谁调用）、**When**（何时）、**Where**（在哪）、**How**（怎么做）。
- **非平凡**的函数、算法、流程（多步逻辑、分支、外部命令调用、异常处理）**必须先写中文伪代码再写代码**；伪代码**保留在最终代码里**。
- 简单的一行赋值、getter 不强制，但也不能零注释。上游代码里的 bugfix 要用中文注释写明原因和依据（这也是上游的要求）。

合规示例（取自 `scripts/apply_patches.py`）：

```python
def merge_patch(patch_path: Path, *extra: str) -> int:
    """用三方合并应用（带 -R 时是撤销）一个补丁。

    ┌─ What : git apply -3 应用补丁，并让结果只留在工作区。
    │ Why  : git apply -3 隐含 --index，要求涉及的文件与索引一致；而补丁只改工作区，
    │         所以要先把已有的那些文件临时放进索引，结束时再退出来。
    │ Who  : main 在直接应用失败时调用。
    │ When : 需要三方合并时。
    │ Where: 源码目录。
    │ How  : 返回值——0 = 已合并；1 = 有冲突；2 = 无法合并；3 = 只合并了一部分。
    """
```

反例：只写 `# 应用补丁`——看不出为什么临时 `git add`、冲突时留下什么状态。

### 3.3 多行文本用三引号块（强制）
- 多行字符串、SQL、生成的脚本内容一律用 `"""..."""`，不要用 `+` 一行行拼，不要塞大量转义引号。
- 三引号块会原样保留缩进和换行，写完要确认输出符合预期；不要前导缩进时用 `textwrap.dedent()`。

### 3.4 注释与代码同步
- **改动代码而不更新注释，等同于误导**，比没注释更糟。
- 临时调试用的注释、注释掉的旧代码、`TODO 调试用` 之类，交付前必须清理。

---

## 4. 产物、缓存与临时文件

### 4.1 各类文件的归宿

| 类型 | 位置 | 是否入库 |
| --- | --- | --- |
| 交付物（AppImage、deb、`SHA256SUMS`） | `dist/` | 否（单个文件数百 MB） |
| 下载缓存（Node、上游发行包）、构建日志 | `cache/` | 否 |
| pnpm 垫片 | `.tools/bin/` | 否 |
| 补丁与基线记录 | `patches/` | 是 |
| 脚本、说明书 | `scripts/`、`docs/`、`README.md` | 是 |
| 上游源码镜像 | `ZCodium/` | 否（按需重新克隆） |
| 上游构建的中间产物（`ZCodium/**/node_modules`、`dist`、`out`） | 上游默认位置 | 否（上游 `.gitignore` 已忽略） |

- 不要把产物写进 `ZCodium/` 的受版本控制路径，也不要写到当前目录或系统临时目录之外的地方。

### 4.2 清理范围
任务收尾时主动清理：一次性的 `.py` / `.txt` / `.log`、`__pycache__/`、`.pyc`、调试用的解压目录（`cache/verify-*`、`cache/pnpm-patch` 等）。

### 4.3 清理原则
- **删除前先看目标**。不是自己创建的、或内容与预期不符的，先向用户确认。
- **保留交付物**：`dist/` 的产物、补丁、脚本、文档、`patches/BASELINE.json` 不清理。
- **不要在即将删除的目录里留下 shell 的当前工作目录**：执行 shell 命令时始终从项目根目录出发（`cd <项目根> && ...`），不要 `cd` 进临时目录再删它——否则下一条命令会因工作目录不存在而启动失败。
- 清理完成后简要说明删了什么。

---

## 5. 工作流程（按序执行）

### 5.1 环境确认
```bash
python3 --version && git --version && command -v dpkg-deb   # 生成 deb 需要 dpkg-deb
command -v Xvfb strace xdotool xwininfo xprop import        # 出包后的运行监控需要这些（见 5.5）
df -h .                                                    # 完整构建至少 20 GB 可用
```

### 5.2 日常出包
```bash
scripts/build_all.py        # 应用补丁 → 安装依赖 → 类型检查 → 构建 AppImage → 生成 deb → 校验 deb
scripts/launch_check.py dist/<包>   # 出包之后：在虚拟桌面上启动做好的包，监控文件读写与环境变量（AppImage 或 deb）
```
- 只要 AppImage：`scripts/build_appimage.py`；只要重新生成 deb：`scripts/appimage_to_deb.py dist/<某个>.AppImage`。
- 内存紧张的机器：`ZCODIUM_NODE_MAX_OLD_SPACE=4096`，并且不要同时跑别的重任务。

### 5.3 修改上游源码（补丁工作流）
1. `scripts/apply_patches.py`——确保补丁已应用（已应用的会跳过）。
2. 直接在 `ZCodium/` 里修改，遵守上游规范：行为改动要带测试；bugfix 用中文注释写原因；跨包导入走公开入口。**新增的环境变量、目录名、配置名一律用 ZCodium 自己的名字**（`ZCODIUM_*`、`.zcodium/`），不得与官方 ZCode 相同。**已发布的数据库迁移一个字符都不能改**：它们的 SQL 是迁移校验值的输入，改了之后带着旧数据的机器升级完就起不来（2026-12-20 出过）。要改表结构就另加一条新迁移。改名规则已把这些文件冻结，清单见 `scripts/mechanical_rewrites.py` 的 `_FROZEN_MIGRATION_PREFIXES`。
3. 验证（都在 `ZCodium/` 里执行，先 `export PATH=<项目>/cache/node-v24.24.0/x/node-v24.24.0-linux-x64/bin:<项目>/.tools/bin:$PATH`）：
   ```bash
   pnpm exec oxlint <改动的文件> && pnpm exec oxfmt --check <改动的文件>
   pnpm typecheck                                  # 桌面端与各共享包，约 2 分钟，内存 6 GB
   (cd apps/zcode-cli && ../../node_modules/.bin/turbo run build typecheck)   # Agent 本体单独检查；它的包通过 dist/ 互相引用，测试前必须先 build
   pnpm exec vitest run <相关的测试文件>
   pnpm architecture:check --changed               # 改了导入关系时
   ```
4. `scripts/make_patches.py`——从工作区重新生成补丁。它会验证“HEAD + 全部补丁 = 工作区”，并更新 `patches/BASELINE.json`。新文件要登记到脚本顶部的 `PATCH_DEFINITIONS`。
5. 更新 `docs/04-源码修改说明.md` 和 `README.md` 里的补丁清单。
6. 改动涉及身份（名字、路径、环境变量），或者涉及读取官方旧数据的迁移、导入功能时，出包之后跑 `scripts/launch_check.py dist/<包>` 复测运行监控（第 5.5 节）。静态检查证明不了运行时不读写官方的位置。

### 5.4 上游发布新版本之后
1. `scripts/fetch_upstream.py --tag v<新版本> --reverse-patches`——撤销补丁、经镜像站拉取、与 GitHub 官方核对、切到新标签。
2. `scripts/apply_patches.py --skip 0004-zcodium-env-var-names.patch --skip 0005-zcodium-project-config-dir.patch --skip 0006-zcodium-deep-link-scheme.patch`——手工补丁按需三方合并。**有冲突时会停下**：冲突文件里留着 `<<<<<<<` 标记，能合并的文件在暂存区。手工处理完，对每个冲突文件 `git add`，再 `git reset`，让改动回到未暂存状态。
3. 重跑三条改名规则，把上游新版本带来的旧名字改掉，再对改动的文件运行 `pnpm exec oxfmt`。规则是幂等的：
   `python3 scripts/mechanical_rewrites.py env-vars`、`python3 scripts/mechanical_rewrites.py project-config-dir`、`python3 scripts/mechanical_rewrites.py deep-link-scheme`。上游若新增了“有意读取官方 ZCode 数据”的文件，把它的路径加进该脚本的保留清单——只保留真正指向官方目录的行，写入本应用数据的路径不能保留。
4. 重新审计各补丁的前提是否还成立（见 `docs/04-源码修改说明.md` 的“上游更新之后”）：
   - 补丁 0001：Agent 的启动方式（`resolveElectronRuntimeZCodeAgentCommand`）、运行时环境（`buildRuntimeProcessEnvPatch`）、打包配置是否被上游改动。
   - 补丁 0002：上游是否升级了 ssh2。版本变了要重做：`pnpm patch ssh2@<新版本>` → 加 `.symver` → `pnpm patch-commit` → `pnpm install --no-frozen-lockfile`，并把补丁文件名、`PATCH_DEFINITIONS` 一起改。
   - 补丁 0003：上游是否又引入了与官方 ZCode 相同的名字。在源码里搜 `"ZCode"`、`"zcode"`、`.zcode`、`~/.zcode`、`zcode://`，逐个确认不是新的身份或路径泄漏。
5. 跑 5.3 第 3 步的全部验证，然后 `scripts/make_patches.py`，更新文档里的基线提交号。
6. `scripts/build_all.py` 出包并做第 5.5 节的验证。
7. 运行监控里“读取的官方文件”比 `docs/05` 记录的多出来时，先对照 `docs/04-源码修改说明.md` 的“运行时与官方 ZCode 数据的交界”核实：是上游新增的迁移/导入功能，还是新的泄漏。确认是有意保留的，才改监控脚本的 `OFFICIAL_READ_ALLOWLIST`；是泄漏就回到第 2–4 步修代码或规则，再重新出包。

### 5.5 兼容性、依赖与运行监控的验证
- **依赖检查的范围是“包依赖没问题”，到此为止**：不搭 chroot、容器、虚拟根文件系统去模拟 UOS——这类尝试费时费力、收益低。
- **运行监控用虚拟桌面做，是使用者明确要求的**（2026-12-20）：启动做好的包，监控它的环境变量和目录、文件的使用情况。只做这一项，不要扩展成别的模拟环境。
- **每次构建自动做的检查**（都在构建机上静态完成，不需要任何额外环境）：
  1. **符号版本**：`scripts/scan_elf_compat.py <解压目录>`——包里每个 ELF 文件要求的 glibc / GLIBCXX / CXXABI 版本不得超过 UOS V20 上限（2.28 / 3.4.25 / 1.3.11）。
  2. **系统库依赖**：同一个脚本把各文件依赖的系统库名与 `scripts/data/uos-v20-desktop-sonames.txt`（Debian 10 桌面提供的库名清单）比对。主程序、内置 Node、原生模块需要的库缺一个即失败；只有 `usr/lib/` 下托盘/通知辅助库才需要的库，只告警。
  3. **包内 Node**：版本正确、可执行。
  4. **deb 结构**：`scripts/verify_deb.py` 的八项——归属与权限位、md5 清单、与 AppImage 逐文件一致、启动脚本机制、菜单项（名字是 ZCodium，只注册 `zcodium://`）、Node、依赖、普通用户可用。
  5. **名字**：在最终产物里检索官方 ZCode 的名字（`scripts/build_appimage.py` 自动做）：变量名 `ZCODE_XXX`、深链协议 `zcode://`、菜单项与图标 `zcode.desktop` / `zcode.png`、用户数据目录 `.config/ZCode` 必须一个都没有；旧目录名 `.zcode` 只允许出现在读取官方旧数据的少数文件里，出现在别的文件里同样算失败。
- **出包之后做运行监控**：`scripts/launch_check.py dist/<包> --upstream-appimage <上游官方 AppImage>`（AppImage 或 deb）。它在 Xvfb 虚拟桌面里、在一个“以假乱真”的隔离家目录中启动包，用 strace 跟踪全部进程的文件读写和子进程的环境变量：
  - 隔离家目录镜像了官方 ZCode 的目录结构（内容是诱饵），启动环境里另种了带诱饵值的官方变量 `ZCODE_*`。空家目录测不出问题：探测不到官方目录，后面的代码根本不会执行。
  - 判定：写了官方 ZCode 的位置 → 失败；访问了官方变量指向的诱饵路径，或把诱饵值写进了文件 → 失败；给子进程下发了不是从启动环境继承来的 `ZCODE_*` → 失败；窗口没有出现 → 失败；应用日志里没有“服务就绪”或出现“数据库启动失败” → 失败（窗口够宽不算加载成功，报错页也一样宽）。
  - `upgrade` 场景带着一份旧数据启动，验证升级之后还能起来，最后再用上游包回读新包写过的数据。旧数据用 `--upstream-appimage` 让脚本拿上游官方包自己建（`cache/upstream-release/` 里有为依赖检查下载的那一份），或用 `--legacy-home <家目录>` 指定现成的。两者都没给时这个场景被跳过，**不算通过**——出包之后的监控要带上其中一个。
  - 读取官方位置：目录遍历（打开目录、取属性）只列出来——首次启动的“数据存储设置”窗口为了显示旧数据的大小会遍历整个 `~/.zcode`，属于“有意读取官方旧数据来迁移”的功能。文件**内容**只允许读 `~/.zcode/v2/setting.json`（迁移功能读旧设置里的自定义数据目录）和 `~/.local/share/applications/zcode.desktop`（枚举启动器目录时读到），多一个都判失败；迁移场景本身要成批读取，不在此限。
  - 工具：`xvfb strace x11-utils xdotool imagemagick`（imagemagick 只用于截图，可选）；测 deb 另需 `dpkg-deb`。临时目录放在 tmpfs 上，用完删除；不写使用者的真实家目录，不动正在运行的官方 ZCode。
- **判断标准**：自动检查与运行监控全部通过，才视为“包没问题”；任何一项失败都不能出包。`--allow-elf-over` 只在明确知道并接受问题时使用。
- **汇报**：写明“未在真实 UOS V20 上实测”，不要把静态检查和虚拟桌面上的运行写成实机验证。

### 5.6 如实汇报
报告执行结果时要写清：做了什么、验证了什么（附输出要点）、**没有验证什么**（例如“没有在真实 UOS V20 上实测”）、依赖版本、清理情况。失败就说失败，不要把“应当通过”写成“通过”。

排查“包跑不起来”这类问题时：
- **先拿官方同类包做对照，再下结论**（上游 ZCodium 官方 AppImage；官方 ZCode 的 AppImage 在 `https://cdn-zcode.z.ai/zcode/electron/releases/<版本>/linux-x64/`，同目录的 `latest.yml` 里有 SHA-512）。只凭“在我这台机器上跑不起来”不能归因于环境、沙箱或系统配置。
- **区分启动期故障与退出期噪音**：用 `timeout` 等方式结束应用时，退出瞬间出现的 `GPU process isn't usable. Goodbye.`、`GPU process launch failed` 是关闭过程产生的，不是故障；只有应用启动完成之前出现的才算。
- **偶发问题要重复运行并统计**（开/关可疑开关各跑十几次），一次成功或失败都不足以说明问题。

---

## 6. 本项目红线

1. **不在 `ZCodium/` 里提交、改写历史、推送。** 补丁只改工作区（`git apply`），不暂存、不提交。`git -C ZCodium status --porcelain` 出现补丁清单之外的文件就是违规，要么归入补丁，要么还原。
2. **不绕过补丁直接改上游源码来“先跑通再说”。** 临时试验在副本目录里做，做完删除。
3. **不硬编码凭据。** API Key、Token、内网地址不写进任何文件；需要时走环境变量或 `.env`（不入库）。上游的 `.env*` 文件里只有公开的 OAuth client id，也不要去改。
4. **不关闭或放宽上游的检查来让构建通过。** 类型检查、lint、测试失败时修代码，不改配置放行。
5. **产物与缓存不入库。** `dist/`、`cache/`、`.tools/`、`ZCodium/` 都在 `.gitignore` 里。
6. **构建机与目标系统不同，不要凭“在我这台机器上能跑”下结论。** 构建机是 Debian 12，目标是 glibc 2.28 的 UOS V20；任何新加进包里的原生文件（`.node`、`.so`、可执行文件）都要过 `scan_elf_compat.py`。
7. **不搭模拟环境做运行验证。** 验证范围见 5.5：静态的符号版本与系统库依赖检查、deb 结构校验，加上在虚拟桌面（Xvfb）上启动做好的包做运行监控。不搭 chroot、容器、虚拟根文件系统去模拟 UOS。
8. **ZCodium 不得与官方 ZCode 同名。** 程序、变量、配置里都不得出现与 ZCode 相同的变量名或设置项：环境变量一律 `ZCODIUM_*`，目录一律 `.zcodium/`、`~/.config/ZCodium`，协议一律 `zcodium://`。两者要能在同一台机器上并存、同时运行，互不读写对方的文件。上游代码里凡是用 `ZCODE_`、`.zcode`、`"ZCode"`、`zcode://` 作为身份或路径的地方都要改；只有“有意读取官方旧数据来迁移/导入”的功能和插件包格式约定（`.zcode-plugin`）保留原样。依据见 `docs/04-源码修改说明.md`。

---

## 7. 跨平台与零本机绑定（脚本）

本项目脚本要能在**任意一台没做特殊准备的开发机**上运行：

- ❌ 不写死绝对路径（`/home/<用户>/…`、`C:\Users\…`）、用户名、盘符、具体软件的安装位置、CPU 架构。
- ✅ 路径由 `Path(__file__).resolve()` 和环境变量推导（见 `scripts/common.py` 开头）；外部程序用 `shutil.which()` 探测，缺失时给出安装提示而不是崩溃；平台差异用 `os.pathsep`、`tempfile`、`platform` 等内置能力处理。
- ✅ 可配置项（镜像地址、修订号、维护者）走环境变量 + 公共默认值；默认值本身不含具体机器的信息。
- 说明：deb 相关脚本需要 `dpkg-deb`，构建目标是 Linux x64——这些是任务本身的性质，不是对某台机器的绑定；脚本在条件不满足时应报出明确的原因。

**提交前自查清单：**
- [ ] 脚本里没有本机的绝对路径、用户名、盘符。
- [ ] 外部程序和文件都经探测，不假设存在。
- [ ] 凭据没有硬编码。
- [ ] 改动能由 `patches/` 重现，`scripts/make_patches.py` 验证通过。
- [ ] 没有新增与官方 ZCode 同名的变量、目录、配置、协议；产物里检索不到 `ZCODE_XXX`、`zcode://`、`zcode.desktop`、`zcode.png`、`.config/ZCode`。
- [ ] 产物只在 `dist/`，临时文件已清理。
- [ ] 出包之后用 `scripts/launch_check.py` 做过运行监控并全部通过。
- [ ] 汇报给出了真实验证结果与未验证范围。
