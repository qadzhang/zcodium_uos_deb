# 03 生成 deb

## 设计

deb 装的就是 AppImage 解压出来的文件，一个字节不改，原样放在 `/opt/zcodium/`。所以装好后的行为和 AppImage 一致，启动走的也是 AppImage 自己的 `AppRun`。本项目只额外加系统接入点（命令、菜单项、图标）和两个修复，见下面“启动脚本”和“目录权限”。

## 包的布局

```
/opt/zcodium/                         AppImage 解压出的全部文件（含 AppRun、主程序、resources/node 等）
/usr/bin/zcodium                      启动脚本（见下）
/usr/share/applications/zcodium.desktop   菜单项：Name=ZCodium，Exec=zcodium --no-sandbox %U，只注册 zcodium:// 协议
/usr/share/icons/hicolor/<尺寸>/apps/zcodium.png     9 个尺寸
/usr/share/doc/zcodium/               copyright、LICENSE、LICENSE-APACHE
```

控制信息：

| 字段 | 值 |
| --- | --- |
| Package | `zcodium` |
| Version | `<应用版本>-uos1`。修订号带 `uos` 字样，比上游同版本的 deb “更新”，可以直接覆盖安装 |
| Architecture | `amd64` |
| Depends | `libc6 (>= 2.28), libgcc-s1 \| libgcc1, libstdc++6` |

依赖只声明任何 glibc 系统都有的基础包。GTK、NSS 等界面库不写进依赖：正常桌面本来就有，写死了反而会在包名不同的系统上装不上（UOS V20 的基座 Debian 10 就没有 `libcrypt1` 这个包名）。

## 两个修复

**目录权限**。AppImage 运行时的 `--appimage-extract` 建目录时一律用 `0700`，不还原 squashfs 里记录的权限（文件权限是对的，只有目录不对）。AppImage 运行时按用户身份挂载，所以 AppImage 本身没事；但 deb 装到系统上后目录属于 root，普通用户进不了 `/opt/zcodium`，应用根本起不来。生成脚本因此把全部目录改回 `755`——用 FUSE 挂载实测过，包内目录在 squashfs 里本来全是 `755`。

**启动脚本**。`/usr/bin/zcodium` 不是指向 `AppRun` 的符号链接，而是一个几行的 shell 脚本：

```sh
APPDIR="$(cd "$(dirname "$(readlink -f "$self")")/../../opt/zcodium" && pwd)"
export APPDIR
exec "$APPDIR/AppRun" "$@"
```

原因：`AppRun` 是靠**第一个参数**在上级目录里定位应用目录的（`-e "$path/$1"`）。不带参数时恰好能找到；带参数时（菜单项固定有 `--no-sandbox`，打开链接时还有 URL）会一路找到根目录之外，得到空的 `APPDIR`，随后去执行 `/zcodium` 而失败。AppImage 运行时启动 `AppRun` 之前会设好 `APPDIR`，脚本做同样的事。之后参数原样转交，不增不减：菜单项启动时自带 `--no-sandbox`（上游如此，官方 ZCode 的 AppImage 菜单项也一样），命令行里用什么参数由调用方决定。脚本相对自己的位置解析应用目录，不写死绝对路径。

顺带一提，这是 ZCodium 所用的 electron-builder 模板里的一个缺陷：官方 ZCode 的 AppImage 用的是修正版 `AppRun`，按 `AppRun` 这个文件名定位应用目录，找不到时明确报错。

## 生成与校验

```sh
scripts/appimage_to_deb.py dist/ZCodium-1.20.0-linux-x86_64.AppImage
scripts/verify_deb.py dist/zcodium_1.20.0-uos1_amd64.deb dist/ZCodium-1.20.0-linux-x86_64.AppImage
```

`scripts/build_all.py` 会在构建之后自动依次调用这两个脚本。`appimage_to_deb.py` 的选项：

| 选项 | 作用 |
| --- | --- |
| 第二个位置参数 | 输出文件，默认 `dist/zcodium_<版本>-<修订号>_amd64.deb` |
| `--revision` | 修订号，默认 `uos1`（也可用 `ZCODIUM_DEB_REVISION`） |
| `--maintainer` | 维护者，默认 `ZCodium UOS build <zcodium-uos@localhost>`（也可用 `ZCODIUM_DEB_MAINTAINER`） |

需要 `dpkg-deb`。打包用 `dpkg-deb --root-owner-group -Zxz -z1`：xz 级别 1，老机器解压时内存占用小。

`verify_deb.py` 做八项检查，任何一项不过都以非零状态退出：

1. 全部文件归属 root，没有 setuid、setgid、粘滞位
2. `md5sums` 清单与包内文件全部吻合
3. `/opt/zcodium` 下的应用文件与 AppImage 解压结果逐文件一致（内容和链接目标）
4. 启动脚本能算出正确的应用目录并把参数原样转交给 `AppRun`，不增不减（用一个假的 `AppRun` 验证机制，不启动真正的应用）
5. 菜单项存在，`Exec` 指向命令名；名字、图标、窗口类名都是 ZCodium；只注册 `zcodium://` 协议，不注册官方 ZCode 的 `zcode://`
6. 包内的 Node 可以运行，版本与内置的版本一致
7. 依赖兼容性：没有 ELF 文件超过 glibc 2.28 / GLIBCXX 3.4.25；所需的系统库都在 UOS V20 桌面的库清单里
8. 普通用户可用：目录对其他用户可读可进入，文件可读

第 4、8 项来自实际踩过的坑：前七项都通过时，deb 照样可能点菜单起不来、普通用户进不了目录。前面的检查都以文件所有者身份进行，看不出这类问题。

## 出包之后：运行监控

```sh
scripts/launch_check.py dist/zcodium_1.20.0-uos1_amd64.deb
```

`verify_deb.py` 的八项都是对文件的静态检查；应用真正跑起来之后读写哪些目录、给子进程什么环境变量，由 `launch_check.py` 在虚拟桌面上监控。脚本同样接受 `.deb`，不需要安装到系统里：

- 用 `dpkg-deb -x` 把包解到临时目录（tmpfs 上，用完删除），直接运行解出来的 `usr/bin/zcodium`。启动脚本按自己的位置算出应用目录（解压目录里的 `opt/zcodium`），所以走的正是安装后的启动路径，包括上面“启动脚本”一节修掉的那个 `APPDIR` 问题。
- 不动系统的 `/opt`、`/usr`，不用 sudo；家目录换成一个隔离的假家目录，里面按官方 ZCode 的结构放了诱饵文件，启动环境里另种了带诱饵值的官方 `ZCODE_*` 变量。应用写了官方位置、读了不该读的官方文件、用了诱饵，任何一条都判失败。
- 做法、五个场景（含“带着旧数据升级”）与判定标准见 [05 验证与常见问题](05-验证与常见问题.md)。

之所以在解压目录里跑，而不先 `dpkg -i` 再运行 `/usr/bin/zcodium`：监控不需要、也不应该往构建机上装东西，也不往使用者真实的 `~/.zcodium` 里写。解压出来的应用文件与安装后的逐字节相同（`verify_deb.py` 第 3 项核对过），启动脚本又按自己的位置解析应用目录，所以两条路启动的是同一份文件、同一条启动路径。临时目录放在 tmpfs（`/dev/shm`）上，是为了让 strace 跟踪下对两万多个诱饵文件的扫描不至于太慢。

监控不覆盖的部分：`dpkg -i` 本身的安装过程（属主、权限位由 `verify_deb.py` 检查）、维护脚本（`dpkg -i`、`dpkg -r` 前后刷新菜单数据库）、以及在真实 UOS V20 上的运行。

## 安装、卸载

```sh
sudo dpkg -i zcodium_1.20.0-uos1_amd64.deb    # 安装
sudo apt -f install                            # 依赖不满足时（会从软件源装 libstdc++6 等）
zcodium                                        # 启动；或从应用菜单点 “ZCodium”
sudo dpkg -r zcodium                           # 卸载（保留用户数据 ~/.zcodium）
```

安装和卸载后的脚本只做一件事：刷新菜单数据库和图标缓存（命令不存在时静默跳过）。

**与 AppImage 并存时的菜单项**。只用 AppImage 时，本应用会在用户目录 `~/.local/share/applications/` 下写一份自己的 `zcodium.desktop` 和图标；用 deb 装过之后，菜单项在系统目录里，用户目录那一份会盖住系统级的。上游对此有处理：本应用写的用户级菜单项带一行归属标记（`Comment=ZCodium`），检测到系统目录里已有同名条目时，应用启动后不再往用户目录写菜单项和图标，并会自动清掉自己早先写的那一份。使用者自己手写的、不带这行标记的条目不受影响。

卸载 deb 不会动用户目录下的任何文件：`~/.zcodium`（用户数据）保留，AppImage 运行时写过的 `zcodium.desktop`、`zcodium.png` 也保留，不需要时手动删除。
