# WincGists

WincGists 是一个独立的 [Winc](https://github.com/DEEIX-AI/Winc) 插件，用 GitHub 账号浏览、搜索、打开和编辑你的 GitHub Gist。界面受 VS Code GistPad 启发，与原项目没有关联，也不是其官方移植。

> **状态：需要 Winc 0.4.0 或更高版本。** Winc 0.4.0 已正式支持 `type: "code"` 插件；0.3.1030 及更早版本无法运行本插件。

## 插件内容

插件位于 [`plugins/wincgists/`](plugins/wincgists/)，包含：

- [`main.py`](plugins/wincgists/main.py)：code plugin 主进程，仅使用 Python 标准库
- [`plugin.json`](plugins/wincgists/plugin.json)：Winc manifest
- [`README.md`](plugins/wincgists/README.md)：功能、安装、权限和开发说明
- [`tests/`](plugins/wincgists/tests/)：离线单元测试与协议集成测试
- [`scripts/package.py`](scripts/package.py)：确定性运行时包构建、清单生成/校验和解压
- [`.github/workflows/release.yml`](.github/workflows/release.yml)：测试、构建并发布 GitHub Release 资源

## 功能概览

- GitHub OAuth Device Flow 登录，支持 Personal Access Token 备选
- 浏览、搜索自己的 Gist
- 查看文件列表，在 Winc 编辑器中打开缓存副本；`Ctrl+S` 保存后后台自动同步回 GitHub，上传前检查远端是否已变化，冲突时由你选择覆盖、放弃本地或取消；也可关闭自动同步改为手动「立即同步」
- 新建 Gist（公开，或 GitHub 的 Secret Gist：不出现在列表/搜索中、仅知道链接者可访问）、添加/删除文件、Fork、删除 Gist
- 复制当前 OAuth 授权码、复制文件 RAW 链接（详情页直接点，或在展开的列表树里选择文件）
- 快速打开（`Ctrl+Alt+O`）、编辑器/选区右键命令、状态栏 Gist 状态与云端保存结果显示
- 支持 GitHub Enterprise 的 `apiBase`

完整说明见 [插件 README](plugins/wincgists/README.md)。

## 开发与测试

需要 Python 3.10+，不依赖第三方包。在仓库根目录执行：

```powershell
python -m py_compile plugins\wincgists\main.py scripts\package.py
python -W error::ResourceWarning -m unittest discover -s plugins\wincgists\tests -v
python -W error::ResourceWarning -m unittest discover -s tests -v
python scripts/package.py -o dist --verify
```

当前离线结果：插件 **138 tests OK**，发布打包 **5 tests OK**，六个运行时包全部通过清单校验。

## 发布与安装

WincGists 通过 GitHub Releases 分发预构建的纯 Python 运行时包，Winc 0.4.0 会根据当前平台下载并校验 `main.binaries` 后启动。运行时包不包含解释器，目标机器仍需 `python3` 或 `python` 3.10+。

- 推送到 `main`、提交 PR 或手动触发时，CI 运行测试并校验清单；发布任务只在 `v*` 标签或手动触发时运行。
- 推送与 `plugin.json` 版本一致的标签（如 `v0.4.0`）后，CI 从源码重建六个 `wincgists-<platform>-<arch>.zip`，校验后创建一个 GitHub Release，已存在的 Release 不会被覆盖。
- 修改源码或 `plugin.json` 后执行 `python scripts/package.py -o dist --update-manifest` 更新清单中的 URL、大小和 SHA-256；不要手工改摘要。
- 本地就地调试前执行 `python scripts/package.py --extract plugins/wincgists/.winc-bin`；`.winc-bin/` 与 `dist/` 不入库。

通过 Winc Registry 安装需先由仓库发布匹配的 Release，再向上游 `DEEIX-AI/winc-registry` 提交收录条目。详细步骤、权限和隐私说明见 [插件 README](plugins/wincgists/README.md)。

### 本地开发注意：`.winc-bin/` 是安装时生成的运行时目录

- **市场安装用户不受影响**：Winc 会根据 `plugin.json` 的 `main.binaries` 下载 Release 运行时包，并自动解压到插件目录的 `.winc-bin/`。
- **直接加载源码目录不会自动解压**：把 `plugins/wincgists/` 注册为开发插件前，必须先执行 `python scripts/package.py --extract plugins/wincgists/.winc-bin`。缺少 `.winc-bin/main.py` 时，Winc 会报代码插件启动失败，常见提示是“因无法继续按顺序传递消息，Winc 已停止 WincGists”。
- 每次修改 `main.py` 后重新执行上面的 `--extract` 命令刷新 `.winc-bin/main.py`，再在 Winc 里点“重新启动”或重开 Winc。`.winc-bin/` 是已被 `.gitignore` 忽略的构建产物，不要手工编辑或提交。
- 不要为了绕过这个问题把 `main.command` 改成指向源码根目录的 `main.py`：Release ZIP 里的 `main.py` 是供 Winc 解压到 `.winc-bin/` 的运行时资源，改命令会破坏市场安装。

## 许可证

[MIT](LICENSE)
