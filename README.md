# ZCodium for UOS V20

把上游 [ZCodium](https://github.com/ZCodium-project/ZCodium)（ZCode 的独立审计分支，Electron 桌面应用）打成能在 **UOS V20** 上运行的 **AppImage**，再以这个 AppImage 为基础生成 **deb**。

对上游的修改不直接落在源码上，而是保存在 `patches/` 里；上游更新后补丁可以三方合并、继续维护。

> **非官方项目。** 本项目与 ZCode、智谱，以及上游 ZCodium 的开发者都没有隶属关系。ZCodium 是 ZCode 的独立审计分支；本项目只是在它的基础上解决 UOS V20 的运行问题，并把它与官方 ZCode 彻底分开（两者可以在同一台机器上并存、同时运行）。

| 事实 | 值 |
| --- | --- |
| 补丁基线 | 上游标签 `v1.20.0`，提交 `166403ee44e9508d17d50546c67d0e1ea8146378`（`patches/BASELINE.json`） |
| Electron / electron-builder / pnpm | `41.0.3` / `26.8.1` / `10.33.2` |
| 随包内置的 Node | `24.24.0`（官方 linux-x64 发行包，按 SHA-256 校验） |
| 目标系统 | UOS V20：Debian 10 基座，glibc 2.28，libstdc++ 到 `GLIBCXX_3.4.25`，系统里没有 Node |

**与官方 ZCode 完全隔离。** 同一台机器上两者可以并存、同时运行：ZCodium 用自己的应用名（`ZCodium`）、自己的用户数据目录（`~/.config/ZCodium`、`~/.zcodium`）、自己的环境变量前缀（`ZCODIUM_*`）、自己的协议（`zcodium://`）、自己的启动器条目和图标，不读写官方 ZCode 的任何文件，也不认它的任何变量。

## 开发方式

本项目由 **GLM-5.4**（智谱的编程模型）在 **ZCode 桌面端**里以 Agent 的方式编写：构建与打包脚本、对上游的六个补丁、出包后的运行监控脚本、`docs/` 下的全套文档，以及给 Agent 自己看的行为规范 `AGENTS.md`，都由它完成。

AI 生成的代码和文档可能出错，使用前请自行审阅。为了让人能核对它的结论，本项目把“验证了什么、没验证什么”写得很具体，见 [验证范围与结果](#验证范围与结果) 和 [docs/05-验证与常见问题.md](docs/05-验证与常见问题.md)。

## 快速开始

```sh
scripts/build_all.py        # 应用补丁 → 安装依赖 → 类型检查 → 构建 AppImage → 生成 deb → 校验 deb
scripts/launch_check.py dist/zcodium_1.20.0-uos1_amd64.deb   # 出包之后：在虚拟桌面上启动它，监控文件读写与环境变量
```

第一次运行会自动克隆上游源码到 `ZCodium/`、下载并校验 Node、下载依赖和 Electron。完整构建在 4 核 16 GB 的机器上约 16 分钟，需要约 20 GB 磁盘。

构建只需要 `python3`、`git`、`dpkg-deb`。第二步的运行监控另外需要 `apt install xvfb strace xdotool x11-utils`（截图再装 `imagemagick`）；它只用临时目录，不写你的真实家目录。带上 `--upstream-appimage <上游官方 AppImage>` 会多跑一个“带着旧数据升级”的场景：先让上游官方包建一份数据，再用新包打开它——机器上已经有上游 ZCodium 的数据时，这一步是必须的。

只想要其中一个产物：

```sh
scripts/build_appimage.py                                   # 只要 AppImage
scripts/appimage_to_deb.py dist/ZCodium-1.20.0-linux-x86_64.AppImage   # 只要重新生成 deb
```

## 下载

AppImage 和 deb 不放进 git 仓库（单个文件数百 MB），发布在本仓库的 **Releases** 页面，附 `SHA256SUMS`。想自己出包见下面的“快速开始”。

## 产物（`dist/`）

| 文件 | 大小 | 说明 |
| --- | --- | --- |
| `ZCodium-1.20.0-linux-x86_64.AppImage` | 255.8 MB | 内置 Node v24.24.0，21 个 ELF 文件无一超过 glibc 2.28 |
| `zcodium_1.20.0-uos1_amd64.deb` | 204.5 MB | 内容就是这个 AppImage 解压后的文件，原样装在 `/opt/zcodium/`；安装后约 782 MiB |
| `SHA256SUMS` | | 以上两个文件的校验值 |

## 怎么用

**AppImage**（需要系统有 FUSE）：

```sh
chmod +x ZCodium-1.20.0-linux-x86_64.AppImage
./ZCodium-1.20.0-linux-x86_64.AppImage
```

菜单项是 `Exec=AppRun --no-sandbox %U`，上游原样如此，官方 ZCode 的 AppImage 菜单项也是这样写的。命令行直接运行不需要这个参数——沙箱在构建机上可以正常启用，加不加都能启动。

AppImage 有一个已知的偶发问题，见下面的“已知问题”第一条；想完全避开它就用 deb。

**deb**：

```sh
sudo dpkg -i zcodium_1.20.0-uos1_amd64.deb     # 安装；依赖不满足时先 sudo apt -f install
zcodium                                          # 命令行启动，或从应用菜单点 “ZCodium”
sudo dpkg -r zcodium                             # 卸载
```

## 对上游做了什么

| 补丁 | 内容 |
| --- | --- |
| `0001-bundled-node-runtime.patch` | 把官方 Node 打进包内 `resources/node`；桌面端改用它启动 Agent，并把它的 `bin` 目录追加到 PATH。UOS 上没有 Node，这样 MCP 服务、技能脚本和 `npm` / `npx` 才有解释器可用。系统里已有 `node` 时仍优先用系统的 |
| `0002-ssh2-crypto-binding-glibc-2.28.patch` | ssh2 的原生加密模块原本要求 glibc 2.34（上游 CI 在新版系统上现编出来的），补丁把其中 `dlsym` 的引用钉到旧版本号，glibc 2.28 上可以直接加载 |
| `0003-zcodium-runtime-identity.patch` | 运行时身份：应用名、用户数据目录、单实例锁、启动器名字与图标、深链协议全部改成 ZCodium 自己的。上游在运行时仍然“是 ZCode”，会和官方版争抢同一把单实例锁、互相写对方的数据目录 |
| `0004-zcodium-env-var-names.patch` | 环境变量全部由 `ZCODE_*` 改为 `ZCODIUM_*`，不再与官方 ZCode 同名（机械改名，由规则生成） |
| `0005-zcodium-project-config-dir.patch` | 项目内配置目录由 `.zcode/` 改为 `.zcodium/`（机械改名，由规则生成） |
| `0006-zcodium-deep-link-scheme.patch` | 深链协议由 `zcode://` 改为 `zcodium://`（机械改名，由规则生成） |

补丁 0001、0002 是“按需启用”：不设置相关环境变量时，上游行为一字不变。细节见 [docs/04-源码修改说明.md](docs/04-源码修改说明.md)。

## 验证范围与结果

**范围**：依赖检查（符号版本、系统库依赖、包内 Node、deb 结构），加上在虚拟桌面上启动做好的包做运行监控（环境变量、目录和文件的使用情况）。不搭 chroot、容器去模拟 UOS。

本次结果（`scripts/build_all.py` 每次都会重做）：

- 21 个 ELF 文件，glibc / GLIBCXX / CXXABI 需求都在 UOS V20 上限内
- 所需的 42 个系统库都在 UOS V20 桌面的库清单里；另有 4 个库只有托盘/通知辅助库才需要，只作提示
- 包内 Node v24.24.0 可执行，并能直接运行 Agent 程序
- 最终产物里检索不到任何官方 ZCode 的名字：变量名 `ZCODE_XXX`、深链协议 `zcode://`、菜单项与图标 `zcode.desktop` / `zcode.png`、用户数据目录 `.config/ZCode`（构建时自动检查，有则构建失败；旧目录名 `.zcode` 只允许出现在读取官方旧数据的少数文件里）
- deb 八项校验全部通过
- 上游自己的检查：lint、格式、全仓库类型检查、相关单元测试
- 测试与未改动的上游源码逐条对比：改名后独有的失败为 0（上游自身既有的失败原样保留）
- 虚拟桌面运行监控（`scripts/launch_check.py`）：在一个“以假乱真”的隔离家目录里启动包，全程跟踪文件读写与子进程环境变量，并用应用日志确认服务真的起来了。在当前这版包上已通过：干净环境、种下官方变量两个场景，以及带着已有数据升级（用本机真实数据的副本）；把 deb 实际安装后用菜单项里的命令启动、菜单项指向的 AppImage 直接启动，也都确认服务就绪。正向对照、迁移旧数据、上游官方包建数据后再打开这三项在当前这版上还没有拿到完整结果（监控脚本有一处日志目录的缺陷已修正，待重跑）；它们在上一版包上是通过的。细节见 [docs/05](docs/05-验证与常见问题.md)

**没有验证的**：没有在真实的 UOS V20 上安装运行过（虚拟桌面是构建机上的 Xvfb）；没有登录账号发送对话；桌面端的 e2e 测试没有运行；deb 的安装过程只在构建机（Debian 12）上实际做过一次（`dpkg -i` 后用菜单项里的命令启动、日志显示服务就绪），UOS 的软件中心里怎么装没有试过。

## 已知问题

- **AppImage 偶发启动崩溃**（上游 ZCodium 自带的问题）：启动后约 1 秒内进程直接退出或提示窗口加载失败，再运行一次通常就好。构建机上统计：本包 30 次里 3 次，上游官方包 12 次里 1 次；同一个包解压到普通目录运行 20 次全部正常，官方 ZCode 的 AppImage 40 次全部正常。原因是进程从 AppImage 的 FUSE 挂载读取包内库的代码页时偶发失败（SIGBUS），与沙箱、与本项目补丁无关。**deb 不走 FUSE，不受影响。**
- **应用内更新不要点**：更新源指向上游的 GitHub Release，更新后会被换成没有内置 Node 的官方包。升级请用本项目重新出包。
- **首次启动会写两个文件**（只用 AppImage 时）：`~/.local/share/applications/zcodium.desktop` 和图标 `~/.local/share/icons/hicolor/512x512/apps/zcodium.png`，用于注册 `zcodium://` 协议。名字都是 ZCodium 自己的，不影响官方 ZCode。用 deb 安装后菜单项在系统目录里，应用不再往用户目录写这两样。
- **首次启动可能出现“数据存储设置”窗口**：家目录里有官方 ZCode 的旧数据（`~/.zcode`）时出现，问要不要把旧数据迁移过来。它只读 `~/.zcode`，选“迁移旧数据”也是复制到 `~/.zcodium`，不动官方的目录；不想迁移选“全新开始”即可（另一个选项是“退出应用”）。
- **项目里的配置目录是 `.zcodium/`**：用 ZCodium 打开项目时，它读写项目里的 `.zcodium/`（配置、技能、命令、代理定义等），不读写官方 ZCode 的 `.zcode/`。为官方 ZCode 配置过的项目需要另做一份。
- **官方插件市场里带 MCP 服务的插件起不来**：市场里的插件清单用 `${ZCODE_PLUGIN_ROOT}` 这类占位符，新包不认（没有保留任何 `ZCODE_*` 名字）。包内自带的插件不受影响。取舍见 [05 验证与常见问题](docs/05-验证与常见问题.md)。
- 托盘图标和桌面通知依赖 GTK2 等几个库，系统没有时不影响主功能。

详见 [docs/05-验证与常见问题.md](docs/05-验证与常见问题.md)。

## 许可证

上游 [ZCodium](https://github.com/ZCodium-project/ZCodium) 采用 MIT 许可。`patches/` 里的补丁派生自上游源码，继续按 MIT 提供。本仓库自己编写的脚本与文档目前**没有声明许可证**。

## 目录

```
zcodium_uos_deb/
├── AGENTS.md          给 Agent 的行为规范（工作流程、红线、验证范围）
├── README.md          本文件
├── ZCodium/           上游源码镜像，不入库；补丁只改它的工作区
├── patches/           对上游的修改
├── scripts/           构建、补丁、deb、校验、运行监控脚本（Python，只用标准库）
│   └── data/          UOS V20 桌面的库名清单，用于系统库依赖比对
├── docs/              说明书
├── dist/              产物，不入库
└── cache/             下载缓存，不入库
```

| 文档 | 内容 |
| --- | --- |
| [01 环境准备](docs/01-环境准备.md) | 构建机要求、网络与镜像、目录初始化 |
| [02 编译 AppImage](docs/02-编译AppImage.md) | 构建流程、选项、上游更新之后怎么做 |
| [03 生成 deb](docs/03-生成deb.md) | 包的布局、启动脚本、安装卸载、校验项 |
| [04 源码修改说明](docs/04-源码修改说明.md) | 各补丁的来龙去脉与维护方法 |
| [05 验证与常见问题](docs/05-验证与常见问题.md) | 验证范围、检查项、已知问题 |
