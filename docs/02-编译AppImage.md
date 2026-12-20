# 02 编译 AppImage

## 一条命令

```sh
scripts/build_appimage.py
```

脚本按顺序做这些事，任何一步失败即停止：

1. **应用补丁**：调用 `scripts/apply_patches.py`，已应用的自动跳过（`--no-patch` 可跳过这一步）。
2. **准备内置 Node**：下载官方 Node 24.24.0 压缩包，按 SHA-256 校验，解压到 `cache/`。
3. **安装依赖**：`pnpm install --frozen-lockfile`（`--no-install` 可跳过）。
4. **类型检查**：`pnpm typecheck`，与上游 CI 打包前是同一步，约 2 分钟（`--skip-typecheck` 可跳过）。
5. **打包**：`pnpm bundle:desktop -- --os linux --arch x64`，并通过环境变量告诉补丁：
   - `ZCODIUM_LINUX_TARGETS=AppImage`——只出 AppImage。deb 由本项目以 AppImage 为基础另行生成；rpm 和 pacman 构建机上通常也产出不了。
   - `ZCODIUM_BUNDLED_NODE_DIR=<解压后的 Node 目录>`——把 Node 打进包内 `resources/node`。
6. **收集产物**：把 `packages/desktop/dist` 下的 AppImage 复制到 `dist/`，重写 `SHA256SUMS`。
7. **检查产物**：解压 AppImage，确认包内 Node 版本正确；在产物里检索官方 ZCode 的名字——变量名 `ZCODE_XXX`、深链协议 `zcode://`、菜单项与图标 `zcode.desktop` / `zcode.png`、用户数据目录 `.config/ZCode` 必须一个都没有，旧目录名 `.zcode` 只允许出现在读取官方旧数据的少数文件里（出现即构建失败）；然后做依赖检查（见 [05 验证与常见问题](05-验证与常见问题.md)）。有问题时构建失败；`--allow-elf-over`、`--allow-legacy-names` 把对应的失败降为告警，`--no-scan` 跳过检查。

出包之后运行 `scripts/launch_check.py dist/<包>`：在虚拟桌面上把它启动起来，监控文件读写与环境变量，见 [05 验证与常见问题](05-验证与常见问题.md)。

## 选项

| 选项 | 作用 |
| --- | --- |
| `--no-patch` | 不应用补丁（源码里已经应用过） |
| `--no-install` | 不安装依赖 |
| `--skip-typecheck` | 跳过全仓库类型检查 |
| `--no-scan` | 不解压产物做依赖检查 |
| `--allow-elf-over` | 依赖检查有问题时只告警，不让构建失败 |
| `--allow-legacy-names` | 产物里检出官方 ZCode 的名字，或旧目录名 `.zcode` 出现在不该出现的文件里时只告警 |

## 产物

```
dist/ZCodium-<版本>-linux-x86_64.AppImage
dist/SHA256SUMS
```

版本号取自上游源码根 `package.json` 的 `version`，不从环境继承。

## 内存紧张的机器

```sh
ZCODIUM_NODE_MAX_OLD_SPACE=4096 scripts/build_appimage.py
```

并且不要同时跑别的重任务。

## 修改上游源码

上游源码不直接改了就算，改动必须能由 `patches/` 重现。流程：

1. `scripts/apply_patches.py` 确保补丁已应用。
2. 直接在 `ZCodium/` 里修改，遵守上游自己的规范：行为改动要带测试，lint、格式、类型检查、相关测试都要过。
3. `scripts/make_patches.py` 从工作区重新生成补丁，并验证“基线 + 全部补丁 = 工作区”。

其中“环境变量改名”“项目内配置目录改名”“深链协议改名”三个补丁不是手改的：对源码运行 `scripts/mechanical_rewrites.py` 里的规则（`env-vars`、`project-config-dir`、`deep-link-scheme`），再格式化，补丁由脚本按规则自动圈定文件并生成。

详见 [04 源码修改说明](04-源码修改说明.md)。

## 上游发布新版本之后

1. `scripts/fetch_upstream.py --tag v<新版本> --reverse-patches`——撤销补丁、经镜像站拉取、与 GitHub 官方核对、切到新标签。
2. `scripts/apply_patches.py`——手工补丁照常应用（三方合并，有冲突会停下）；三个机械改名补丁先跳过，它们由下一步重新生成。
3. 重跑三条改名规则（`scripts/mechanical_rewrites.py env-vars`、`project-config-dir`、`deep-link-scheme`）并格式化，把新版本带来的旧名字改掉。
4. 重新审计各补丁的前提（见 04 的“上游更新之后”），尤其是上游是否升级了 ssh2。
5. 跑验证，`scripts/make_patches.py` 重新生成补丁，更新文档里的基线提交号。
6. `scripts/build_all.py` 出包（含全部静态检查）。
7. `scripts/launch_check.py dist/<包>` 做运行监控。新版本可能带来新的“读取官方旧数据”的功能：监控报告里读取的官方文件比 05 文档记录的多出来时，先对照 04 文档的“运行时与官方 ZCode 数据的交界”核实，再决定是修代码还是更新监控脚本的放行清单。

完整步骤见 `AGENTS.md` 第 5.4 节。
