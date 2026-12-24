# WincGists

一个受 VS Code GistPad 启发的 **Winc 独立插件**：在 Winc 侧栏里通过 GitHub 登录，浏览、搜索、打开和编辑你的 GitHub Gist。与 VS Code GistPad 原项目没有关联，也不是其官方移植。

## 功能

- 侧栏 **WincGists** 页面：通过 **GitHub OAuth Device Flow** 登录（推荐），也支持 Personal Access Token 备选
- 列出你的 GitHub Gist（描述、公开/私密、文件数、更新时间）
- 搜索：按 Gist 描述或文件名本地筛选
- 详情：查看 Gist 的全部文件，一键在 Winc 编辑器标签中打开某个文件；每个文件旁有「复制 RAW 链接」，一键把 GitHub API 返回的该文件 `raw_url` 写入剪贴板
- 编辑：打开的是本地缓存副本；修改并保存后，回到 WincGists 点「保存当前编辑器」把全文 PATCH 回去
- 新建：用当前编辑器的内容创建新 Gist（可填描述、选公开/私密、文件名）
- 管理：向 Gist 添加当前编辑器为新文件、删除文件、Fork、删除 Gist
- 支持 GitHub Enterprise：把设置 `apiBase` 改成 `https://HOSTNAME/api/v3`

## 登录与凭据

### GitHub OAuth（推荐）

1. 在 WincGists 页面点「通过 GitHub 登录」。
2. 插件向 GitHub 申请设备码，显示一次性用户码，并尝试打开 GitHub 授权页；Windows 下通过系统 WinRT `Launcher.LaunchUriAsync` 调起默认浏览器（由系统 broker 完成，Winc 以低完整性级别运行时也不会触发 Edge 的“提升权限实例”拦截）。若浏览器没有自动打开，点页面里的授权链接或复制页面显示的手动链接。授权码旁有「复制授权码」按钮，可一键写入系统剪贴板，直接到 GitHub 页面粘贴。
3. 在 GitHub 页面输入用户码并授权。插件在后台按 GitHub 返回的 `interval` 轮询；成功后自动加载 Gist 列表。

OAuth App 的公开 Client ID 已内置在 `main.py` 的 `GITHUB_CLIENT_ID` 中（公开客户端标识，不是密钥；本插件不保存也不使用 Client Secret）。申请 scope 为 `gist offline_access`。需要在 GitHub OAuth App 设置中勾选 **Enable Device Flow**，否则会收到 `device_flow_disabled` 错误。

- 如果 OAuth App 开启了 token 过期，GitHub 会返回 `refresh_token`；插件在 access token 临近过期或 API 返回 401 时自动刷新一次并重试请求。
- 如果没有返回 `refresh_token`，access token 过期后需要重新点击登录。
- 登录凭据只用于访问 GitHub API。点「退出 GitHub 登录」会删除**本机**保存的 OAuth 凭据并清空内存状态；不会在 GitHub 端撤销已授权的 token。需要撤销时请到 GitHub Settings → Applications 中操作。

### 凭据存储

- Windows：`%USERPROFILE%\AppData\LocalLow\WincGists\oauth.json`，使用当前 Windows 用户的 **DPAPI**（`CryptProtectData`，`CRYPTPROTECT_UI_FORBIDDEN`）加密后保存；文件中不出现明文 access/refresh token。只有同一 Windows 用户能解密。
- Winc 以 **Low integrity（低完整性）** 令牌启动 code plugin 进程。普通 `%LOCALAPPDATA%` 对该进程不可写（会报 `[WinError 5] 拒绝访问`），因此凭据和缓存放在专门允许低完整性进程写入的 `AppData\LocalLow\WincGists`。这也意味着同一 Windows 用户下的低完整性进程可以访问该目录；DPAPI 保护的是静态存储和跨用户读取，不能隔离同一用户的恶意低完整性进程。
- 其他系统：`~/.config/winc-gists/oauth.json`（或 `$XDG_CONFIG_HOME/winc-gists/oauth.json`），目录 0700、文件 0600，内容为仅当前用户可读的文件（非系统钥匙串加密）。
- 设置环境变量 `WINC_GISTS_CONFIG_DIR` 可覆盖凭据目录（主要用于测试）。

### Personal Access Token（备选）

在 Winc 设置 → 插件 → WincGists 里填写 `githubToken`（Winc 的 secret 设置，通过 `winc/getSecret` 读取，不会出现在 `settings` 事件中）。到 <https://github.com/settings/tokens> 创建带 **gist** 权限的 token。只读浏览也可只给 `gists: read`。

凭据优先级：已保存的 OAuth 凭据（可自动刷新）→ `githubToken` secret → 环境变量 `WINC_GISTS_TOKEN` / `GISTPAD_TOKEN`（仅本地测试用）。OAuth 登录存在时优先使用 OAuth；需要回到 PAT 时先点「退出 GitHub 登录」。

## 安装与兼容性

> **预发布状态：等待 Winc 正式版支持 `type: "code"` 插件。** 当前稳定版 Winc 0.3.1030 只接受声明式（`declarative`）插件，无法运行 WincGists。Winc `dev` 分支已包含 code plugin 支持；待该能力进入正式版本后，本插件才会更新兼容版本下限并正式发布。

在包含 code plugin 支持的 Winc 构建上：

1. 从本仓库获取插件：Git 安装时选择仓库的 `plugins/wincgists/` 目录，或下载 Release ZIP 后在 Winc 的「Add Plugin」中导入。
2. 确认系统 `PATH` 中有 `python3` 或 `python`（3.10+），因为 `main.command` 由 Winc 直接启动进程。
3. 按 Winc 的插件授权提示确认进程和文件权限。
4. 在 Winc 侧栏点 **WincGists** 图标，再点「通过 GitHub 登录」，在浏览器里用 GitHub 账号授权。

`apiBase` 默认为 `https://api.github.com`。自签企业版请自行确保系统信任其证书。非 GitHub.com 的 apiBase 默认把 OAuth 端点推导为同源的根地址（如 `https://HOSTNAME/login/device/code`）。

## 操作

| 场景 | 操作 |
| --- | --- |
| 登录 | 「通过 GitHub 登录」→ 在 GitHub 输入页面显示的一次性用户码 |
| 取消登录 | 登录等待页面的「取消登录」 |
| 退出 OAuth | 已登录后点「退出 GitHub 登录」 |
| 刷新列表 | 列表页「刷新」 |
| 搜索 | 列表页「搜索」→ 输入描述/文件名片段；留空清除 |
| 看 Gist 文件 | 点 Gist 卡片进入详情 |
| 打开文件编辑 | 直接点文件卡片在 Winc 中打开 → 在编辑器里编辑并 Ctrl+S → 回 WincGists 点「保存当前编辑器」 |
| 新建 Gist | 列表页「新建 Gist」→ 描述 → 可见性 → 文件名 → 创建 |
| 添加文件 | 详情页「更多操作」→「添加当前编辑器为新文件」 |
| 删除文件 | 详情页「更多操作」→ 对应文件的「删除」→ 确认 |
| Fork / 删除 Gist | 详情页「更多操作」→ 对应按钮（删除不可恢复） |

文件在打开前写入 `%USERPROFILE%\AppData\LocalLow\WincGists\cache\<gist-id>\<文件名>`（其他系统为 `$XDG_CACHE_HOME/winc-gists/cache` 或 `~/.cache/winc-gists/cache`）。如果缓存已存在且内容与 GitHub 上不同，插件会保留本地内容并提示有未写回 Gist 的修改，不会用远端版本静默覆盖；只有缓存不存在或内容一致时才写入远端内容。

## 权限与设置

`plugin.json` 的 `permissions` 申请：

```json
{"kind": "process", "command": "python3"}
{"kind": "process", "command": "python"}
{"kind": "file", "scope": "all"}
```

`main.command` 按平台启动：Windows 用 `python ${plugin:dir}/main.py`，其他平台默认 `python3 ${plugin:dir}/main.py`。`winc/openFile` 要求 `file` 权限；Gist 缓存位于工作区之外，所以申请 `{"kind": "file", "scope": "all"}`。代码只写 `AppData\LocalLow\WincGists` 下的缓存与凭据目录，但该 Winc 权限本身允许插件请求读写工作区外文件，属于较宽的授权；不申请 `edit` 权限，也不修改工作区文件。若不接受该权限范围，需要改成工作区内缓存方案（当前未实现）。

设置项：

- `githubToken` — secret 类型，备选 PAT，通过 `winc/getSecret` 读取。
- `apiBase` — 字符串，默认 `https://api.github.com`。

## 实现要点

- 纯声明插件无法执行实际网络操作；本插件是 Winc 当前的 **code plugin**（`type: "code"`, `main.command`）。
- 协议：stdin/stdout，LSP 风格的 `Content-Length: N\r\n\r\n` 分帧，JSON-RPC 2.0。
  - Winc → 插件：`winc/initialize`、`winc/settingsChanged`、`winc/pageOpened`、`winc/pageClosed`、`winc/click`、`winc/action` 等通知。
  - 插件 → Winc 通知：`winc/render`（发到 page 的全部 tab）、`winc/openUrl`（打开 GitHub 授权页）、`winc/openFile`（在编辑器打开缓存文件）。这三类都是不带 `id` 的 notification；`winc/openFile` 若误发成带 `id` 的 request，Winc 会返回 `-32601 Method not found`。
  - 插件 → Winc 请求（带 `id`）：`winc/getSecret`、`winc/getEditor`、`winc/showInput`、`winc/showPick`。
- OAuth 在后台线程轮询，RPC 写出用锁串行化完整帧；主线程继续处理 Winc 事件和取消操作。
- 只用 Python 标准库（`urllib.request`、`ctypes`/Windows DPAPI、`threading`），无第三方依赖。
- 页面由节点组成：`heading`、`text`、`separator`、`button`、`link`、`code`、`box`（卡片/行）。

## 开发与自检

```powershell
cd plugins\wincgists
python -m py_compile main.py
python -W error::ResourceWarning -m unittest discover -s tests -v
```

测试全部离线，不访问真实 GitHub：覆盖节点构造、缓存文件名清理、列表搜索/详情页简洁布局与「更多操作」展开、打开文件时保留未上传的本地缓存修改、事件分发、RPC 分帧与请求等待、`winc/openFile` 通知路径、回写时拒绝无关编辑器/其他 Gist；OAuth 部分使用本地假 HTTP 服务器验证 Device Flow 请求字段、`authorization_pending` / `slow_down` / 成功 / HTTP 5xx、DPAPI 加密落盘与清除、刷新、401 自动刷新重试一次、拒绝授权、取消轮询、低完整性可写目录选择与保存失败时保留会话内 token，以及子进程真实驱动 `main.py` stdin/stdout 的集成用例。浏览器启动部分验证 WinRT 启动脚本的编码与 URL 转义、非 Windows 平台不调用子进程、失败时回退 `winc/openUrl`，登录动作成功调起系统浏览器时不重复发送 `winc/openUrl`。复制相关用例验证授权码与「复制授权码」按钮相邻渲染、复制当前一次性用户码、失败提示；详情页为每个含 `raw_url` 的文件显示「复制 RAW 链接」，按文件名排序后的索引复制对应 `raw_url`，缺链接/剪贴板失败/索引失效时给出错误提示。当前结果：66 tests OK。

## 限制

- GitHub Gist API 的列表分页固定取第一页前 100 个。
- 内容被 GitHub 截断（`truncated: true`）的文件只能看到截断内容。
- 「保存当前编辑器」只接受路径确实由本进程通过 WincGists 打开、且属于当前详情页 Gist 的缓存文件；普通工作区文件、未保存的新文件或其他 Gist 的编辑器会被拒绝上传，不会回退到「最近打开」。
- 删除 Gist / 文件不可恢复。
- Gist 列表、当前详情和编辑草稿仅在进程内保留；持久化的只有 OAuth 凭据（PAT 由 Winc secret 存储管理）。
- 「退出 GitHub 登录」不会调用 GitHub token 撤销端点；需要撤销请到 GitHub 设置中操作。
- 仅在 Windows 上使用 DPAPI 加密凭据；其他系统使用 0600 文件作为标准库限制下的折中。
- 未实现 Gist 历史版本、评论、多选批量操作等 VS Code GistPad 的完整功能。
- 需要带 code plugin 支持的 Winc 构建（dev 分支源码），当前已发布的 0.3.1030 不可用。
