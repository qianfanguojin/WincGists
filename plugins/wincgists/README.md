# WincGists

一个受 VS Code GistPad 启发的 **Winc 独立插件**：在 Winc 侧栏里通过 GitHub 登录，浏览、搜索、打开和编辑你的 GitHub Gist。与 VS Code GistPad 原项目没有关联，也不是其官方移植。

## 功能

- 侧栏 **WincGists** 页面：通过 **GitHub OAuth Device Flow** 登录（推荐），也支持 Personal Access Token 备选
- 树形 Gist 列表：点击顶层展开/收起文件，顶层显示描述与文件数/更新时间；列表里的更新时间参考 GitHub 列表做短格式（本地时区）：当天 `今天 23:13:05`、昨天 `昨天 23:58:00`、最近一周 `上周日 20:48:00`，更早只显示日期 `2026-12-13`；详情页仍显示完整的 `更新于 2026-12-25 09:02:03`。在编辑器中保存并同步到 GitHub 后，列表与详情页的更新时间会立即采用 PATCH 响应里新的 `updated_at`，无需手动刷新。子项可直接打开文件、选择文件复制 RAW 链接或进入详情
- 快速打开：列表加载后由 4 个后台线程预取各 Gist 详情；展开某个 Gist 时优先预取它，单击文件直接使用内存缓存，不再在主线程等待 GitHub API。详情页「刷新」始终绕过缓存
- 树形列表支持键盘：↑/↓ 选择，←/→ 收起/展开，Enter 打开选中的文件或详情入口
- 搜索：按 Gist 描述或文件名本地筛选
- 复制 RAW 链接：展开列表后点「复制 RAW 链接…」，用原生选择框选文件即可复制，不必进入详情；详情页的每个文件旁也保留「复制 RAW 链接」按钮。复制的是 GitHub API 返回的该文件 `raw_url`
- 编辑与自动同步：打开的是本地缓存副本；在 Winc 编辑器里按 `Ctrl+S` 保存后，插件在后台把全文 PATCH 回 GitHub。上传前先比对远端：远端未变直接上传；远端在你上次同步后也被修改时不覆盖，而是在列表/详情页显示冲突，由你选择「覆盖远端」「放弃本地」或「取消」。网络失败、401 等错误保留本地修改并可「重试同步」。可在设置里关闭 `autoSyncOnSave`；关闭后保存只留在本地，状态行会出现「立即同步」按钮
- 新建：用当前编辑器的内容创建新 Gist（可填描述、选公开或 Secret、文件名）
- 快速操作：`Ctrl+Alt+O`（或点击状态栏 `WinGists N`）打开原生快速选择，筛选并进入 Gist；编辑器右键可「用当前文件新建 Gist」，选中文本后用 `Ctrl+Alt+Shift+N` 把选区另存为新的 Gist；`Ctrl+Alt+G` 打开侧栏页面
- 状态反馈：编辑器底部状态栏显示 `WinGists N` / `WinGists !` / `WinGists …`；保存或同步后优先显示该文件的最新结果，例如 `WinGists ✓ 已保存到云端 · notes.md · 22:55`、`WinGists … 正在保存 · notes.md`、`WinGists ✗ 保存失败 · notes.md`、`WinGists ! 云端有冲突 · notes.md`，悬停可看完整文件名、时间与原因（Winc 宿主会自动给 tooltip 加 `WincGists: ` 前缀，插件文本不再重复插件名；普通成功保存也不再重复「已同步到 GitHub。」）；即使侧栏页面关闭也会更新。侧栏图标仅在出错时显示提醒徽标，不把 Gist 数量当作未读角标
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

> **升级到 0.3.2：**OAuth 凭据和 PAT 现在绑定首次使用的 API 主机。旧版本保存的 OAuth 凭据没有主机绑定信息，会被拒绝并要求重新登录；这是为了防止修改 `apiBase` 后把 github.com 的令牌发送到其他服务器。

## 安装与兼容性

> **兼容性：需要 Winc 0.4.0 或更高版本。** Winc 0.4.0 已正式支持 `type: "code"` 插件；0.3.1030 及更早版本无法运行 WincGists。

WincGists 只用 Python 标准库，没有编译产物。GitHub Release 中为每个支持的系统和架构提供 `wincgists-<platform>-<arch>.zip`（`macos`、`linux`、`windows` × `arm64`、`x64`）；六个包内容相同，都是可复现构建的 `main.py`。这些 ZIP 是交给 Winc 的运行时包，不是包含 `plugin.json` 的完整插件包，也不是自带解释器的独立可执行文件。

### 通过 Winc Registry 安装

收录到 Winc Registry 后，可在 Winc 的插件页面搜索 **WincGists** 安装。Winc 读取 `plugin.json` 的 `main.binaries`，下载当前系统和架构的 ZIP，核对字节数与 SHA-256 后解压到插件目录的 `.winc-bin/`，再按 `main.command` 启动 `.winc-bin/main.py`。

### 从 Git、ZIP 或本地源码运行

1. **系统 Python：**确认 `PATH` 中有 `python3` 或 `python`（3.10+）。Release 运行时包仍由该解释器执行，插件不会下载或捆绑 Python。
2. **从 Git / ZIP 安装：**Winc 0.4.0 会从 `main.binaries` 下载对应的 GitHub Release 运行时包，因此仓库必须先发布与 `plugin.json` 版本一致的 Release（如 `v0.4.0`）。
3. **本地就地调试：**就地加载文件夹时 Winc 不会下载 `main.binaries`。先在仓库根目录执行 `python scripts/package.py --extract plugins/wincgists/.winc-bin`，再把 `plugins/wincgists/` 加载到 Winc；`.winc-bin/` 是已忽略的构建产物。
4. **授权：**按 Winc 的插件授权提示确认进程和文件权限。Winc 0.4.0 还会单独请求一次 **代码插件启动权限**（`codeActivation`，绑定启动命令和自动打开规则）：在通知里点「允许」。若设置页只显示插件“已开启”，但诊断仍提示 `main: 权限未覆盖`、菜单命令“既不是内置命令，也不是已开启插件的命令”，通常就是这一步尚未批准；关闭再开启 WincGists，或重新打开 Winc，让授权通知再次出现后点「允许」。这些诊断在授权前可能具有误导性，不代表清单语法或启动命令有误。
5. **登录：**授权完成后，在 Winc 侧栏点 **WincGists** 图标，再点「通过 GitHub 登录」，在浏览器里用 GitHub 账号授权。

> **本地开发必读（`.winc-bin/`）：** 通过 Winc Registry 安装时，Winc 会下载 `main.binaries` 对应的 Release 包并自动解压到 `.winc-bin/`，普通用户不需要手动创建该目录。直接把 `plugins/wincgists/` 作为开发目录加载则不会触发下载和解压；若未先执行 `python scripts/package.py --extract plugins/wincgists/.winc-bin`，插件启动时会因找不到 `.winc-bin/main.py` 而失败，Winc 常见提示为“因无法继续按顺序传递消息，Winc 已停止 WincGists”。每次修改 `main.py` 后要重新执行 `--extract` 刷新 `.winc-bin/main.py`，再点侧栏“重新启动”或重开 Winc。`.winc-bin/` 是已忽略的构建产物，不要手工编辑或提交，也不要把 `main.command` 改到源码根目录来绕过——Release ZIP 中的 `main.py` 是供 Winc 解压到 `.winc-bin/` 的运行时资源，改命令会导致市场安装失效。

`apiBase` 默认为 `https://api.github.com`。自签企业版请自行确保系统信任其证书。非 GitHub.com 的 apiBase 默认把 OAuth 端点推导为同源的根地址（如 `https://HOSTNAME/login/device/code`）。

## 操作

| 场景 | 操作 |
| --- | --- |
| 登录 | 「通过 GitHub 登录」→ 在 GitHub 输入页面显示的一次性用户码 |
| 取消登录 | 登录等待页面的「取消登录」 |
| 退出 OAuth | 已登录后点「退出 GitHub 登录」 |
| 刷新列表 | 列表页「刷新」 |
| 搜索 | 列表页「搜索」→ 输入描述/文件名片段；留空清除 |
| 看 Gist 文件 | 点 Gist 条目进入详情；详情页会标注公开或 `Secret · 仅链接可访问` |
| 打开文件编辑 | 直接点文件卡片或列表树里的文件在 Winc 中打开 → 编辑并 `Ctrl+S` → 自动同步回 GitHub；关闭自动同步或同步失败时，状态行会出现「立即同步 / 重试同步」 |
| 处理同步冲突 | 远端也修改过时页面显示「远端已修改，等待处理」→ 选「覆盖远端」「放弃本地」或「取消」 |
| 同步失败重试 | 页面显示「同步失败」原因 → 点「重试同步」；401 需先重新登录 |
| 新建 Gist | 列表页「新建 Gist」或编辑器菜单「用当前文件新建 Gist」→ 描述 → 可见性 → 文件名 → 创建；选中文字后可用选区菜单/快捷键另存 |
| 快速打开 | `Ctrl+Alt+O`，或点击状态栏/侧栏图标上的 Gists 状态 |
| 添加文件 | 详情页「更多操作」→「添加当前编辑器为新文件」 |
| 删除文件 | 详情页「更多操作」→ 对应文件的「删除」→ 确认 |
| Fork / 删除 Gist | 详情页「更多操作」→ 对应按钮（删除不可恢复） |

文件在打开前写入 `%USERPROFILE%\AppData\LocalLow\WincGists\cache\<gist-id>\<文件名>`（其他系统为 `$XDG_CACHE_HOME/winc-gists/cache` 或 `~/.cache/winc-gists/cache`）。缓存记录上次同步时的内容摘要：

- 只有远端变化时，自动刷新本地缓存并打开最新版本。
- 只有本地变化时，保留本地内容，并提示尚未写回 Gist。
- 两边都变化时，让你选择取消、打开本地版本或用远端覆盖；无论选哪种，写回前都会再检查一次远端。

保存时自动同步的规则（`winc/documentSaved` → 后台单 worker 队列）：

- 只处理本进程通过 WincGists 打开并写入缓存的 Gist 文件路径；普通工作区文件、其他 Gist 的文件不会被上传。
- 每次上传前先读取远端当前内容并与「上次同步基线」比对；远端一致才 PATCH，且 PATCH 只包含你保存的那个文件。
- 远端不一致时进入冲突状态，不修改本地缓存也不上传；「覆盖远端」会再取一次远端并在仍冲突时强制上传本地版本；「放弃本地」把本地缓存恢复为远端内容（编辑器里已打开的旧缓冲区需关闭标签后重新打开）；「取消」保留本地修改但不覆盖远端，之后可点「重试同步」重新比对。
- 只读文件（截断且无法从 `raw_url` 取回完整内容）永不自动上传。
- 同步进行中再次保存不会并发上传，当前一轮结束后自动用最新保存内容再跑一轮；过期的后台结果会被丢弃。
- 关闭 `autoSyncOnSave` 后，保存只留在本地并显示「仅保存到本地」，可点状态行的「立即同步」手动上传。手动重试上传的是最近一次 `Ctrl+S` 写入缓存的内容；编辑器里尚未保存的修改不会被上传。
- 同步状态、冲突时保留的远端内容只保存在进程内存中；重启 Winc 后状态清空，本地缓存仍在，可重新打开文件后点「立即同步」。

## 权限与设置

`plugin.json` 的 `permissions` 申请：

```json
{"kind": "process", "command": "python3"}
{"kind": "process", "command": "python"}
{"kind": "file", "scope": "all"}
```

`main.command` 按平台启动：Windows 用 `python ${plugin:dir}/.winc-bin/main.py`，其他平台默认 `python3 ${plugin:dir}/.winc-bin/main.py`。`winc/openFile` 要求 `file` 权限；Gist 缓存位于工作区之外，所以申请 `{"kind": "file", "scope": "all"}`。代码只写 `AppData\LocalLow\WincGists` 下的缓存与凭据目录，但该 Winc 权限本身允许插件请求读写工作区外文件，属于较宽的授权；不申请 `edit` 权限，也不修改工作区文件。若不接受该权限范围，需要改成工作区内缓存方案（当前未实现）。

设置项：

- `githubToken` — secret 类型，备选 PAT，通过 `winc/getSecret` 读取。
- `apiBase` — 字符串，默认 `https://api.github.com`。
- `autoSyncOnSave` — 布尔，默认 `true`。开启后在编辑器保存由 WincGists 打开的 Gist 文件时自动同步；关闭后仅保留本地缓存，需手动点「立即同步」。切换该开关不会退出登录或清空列表。

## 数据与隐私

- **读取：**仅从 `apiBase`（默认 GitHub REST API）读取当前登录账号的 Gist 列表、描述、文件内容和 `raw_url`；读取本机保存的 OAuth 凭据和插件缓存；只有在你主动执行「用当前文件新建 Gist」「将选区保存为新 Gist」「添加当前编辑器为新文件」或「立即同步」时，才通过 `winc/getEditor` 读取对应的编辑器内容。开启 `autoSyncOnSave` 时，在编辑器保存由本插件打开的缓存文件会触发自动同步：插件读取的是该缓存文件已落盘的内容，并把该文件全文 PATCH 回对应的 Gist。
- **发送：**OAuth Device Flow 请求、Gist 查询、创建、编辑、删除、Fork 请求以及 `Authorization` 凭据只发送到 `apiBase` 对应的主机；企业版地址由你配置。OAuth 凭据与 PAT 都会绑定首次使用的 API 主机，修改 `apiBase` 后必须重新登录或重新配置 token，插件不会把凭据转发到新主机。打开授权页只接受 `https://` 地址，且 URL 通过环境变量传给启动脚本，不拼接进 PowerShell 代码。插件不包含遥测，不向其他第三方服务发送数据。
- **保存在本机：**OAuth access/refresh token 保存在 `AppData\LocalLow\WincGists\oauth.json`（Windows，DPAPI 加密）或 `~/.config/winc-gists/oauth.json`（其他系统，0600）；Gist 缓存保存在对应 LocalLow/XDG 缓存目录。`githubToken` 由 Winc 的 secret 设置管理，插件只通过 `winc/getSecret` 读取。剪贴板只在点击「复制授权码」或「复制 RAW 链接」时写入。GitHub 账号侧保留的授权和 Gist 数据遵循 GitHub 自身政策；退出登录只清理本机凭据，不撤销 GitHub 端 token。

## 实现要点

- 纯声明插件无法执行实际网络操作；本插件是 Winc 当前的 **code plugin**（`type: "code"`, `main.command`）。
- 协议：stdin/stdout，LSP 风格的 `Content-Length: N\r\n\r\n` 分帧，JSON-RPC 2.0。
  - Winc → 插件：`winc/initialize`、`winc/settingsChanged`、`winc/pageOpened`、`winc/pageClosed`、`winc/click`、`winc/action`、`winc/documentSaved`（编辑器保存）等通知。
  - 插件 → Winc 通知：`winc/render`（发到 page 的全部 tab）、`winc/openUrl`（打开 GitHub 授权页）、`winc/openFile`（在编辑器打开缓存文件）。这三类都是不带 `id` 的 notification；`winc/openFile` 若误发成带 `id` 的 request，Winc 会返回 `-32601 Method not found`。
  - 插件 → Winc 请求（带 `id`）：`winc/getSecret`、`winc/getEditor`、`winc/showInput`、`winc/showPick`。
- OAuth 在后台线程轮询，RPC 写出用锁串行化完整帧；主线程继续处理 Winc 事件和取消操作。保存自动同步由独立的单 worker 后台线程执行，网络请求不阻塞主线程；每次同步使用固定远端地址与 token 快照，按序比较「上次同步基线 / 远端 / 本地」三方摘要。
- 只用 Python 标准库（`urllib.request`、`ctypes`/Windows DPAPI、`threading`），无第三方依赖。
- 页面由节点组成：`heading`、`text`、`separator`、`button`、`link`、`code`、`box`（卡片/行）。
- 发布：`scripts/package.py` 固定时间戳、权限、条目顺序和存储方式，生成跨平台一致的 ZIP；`.github/workflows/release.yml` 在 Ubuntu 上从源码测试、重新构建并校验 `main.binaries`，推送 `v*` 标签（或手动触发）后创建 GitHub Release 并上传六个运行时包。

## 开发与自检

```powershell
cd plugins\wincgists
python -m py_compile main.py
python -W error::ResourceWarning -m unittest discover -s tests -v
```

在仓库根目录执行发布打包与打包测试：

```powershell
python scripts/package.py -o dist --update-manifest
python scripts/package.py -o dist --verify
python -W error::ResourceWarning -m unittest discover -s tests -v
```

修改 `main.py` 或 `plugin.json` 后须重新运行 `--update-manifest`，使 Release URL、大小和 SHA-256 与源码一致；CI 的 `--verify` 会拒绝不一致的清单。

本地就地调试前不要忘记执行 `python scripts/package.py --extract plugins/wincgists/.winc-bin`，并在每次修改 `main.py` 后重新执行；否则 Winc 开发模式会因为缺少 `.winc-bin/main.py` 而启动失败。市场安装由 Winc 自动完成这一步，不受影响。

测试全部离线，不访问真实 GitHub：共 143 个测试（含 5 个打包测试）覆盖节点构造、缓存文件名清理、可展开/收起的树形 Gist 列表（顶层描述与元信息、文件子项、复制 RAW 链接入口、详情入口、树节点点击路由）、列表搜索/详情页简洁布局与「更多操作」展开、列表页与详情页的同步状态行（简洁文案、错误状态仅一个重试按钮、列表只显示当前文件与未解决的其它文件、已同步后不再显示多余按钮）、后台 Gist 详情预取与展开时优先预取（缓存命中不阻塞主 RPC 线程、强制刷新绕过缓存、清空后丢弃旧结果）、截断文件读取与只读回退、保存前通过 `raw_url` 校验完整远端内容、缓存冲突提示、编辑器未保存修改时阻止远端基线推进与读取未保存缓冲区的脏检查、同名文件覆盖确认、API 主机绑定、事件分发、RPC 分帧与请求等待、`winc/openFile` 通知路径、回写时拒绝无关编辑器/其他 Gist（详情页仍限制只能保存当前 Gist，列表页可保存最近打开的文件）；OAuth 部分使用本地假 HTTP 服务器验证 Device Flow 请求字段、`authorization_pending` / `slow_down` / 成功 / HTTP 5xx、DPAPI 加密落盘与清除、刷新、401 自动刷新重试一次、拒绝授权、取消轮询、低完整性可写目录选择与保存失败时保留会话内 token，以及子进程真实驱动 `main.py` stdin/stdout 的集成用例。保存自动同步部分（`AutoSyncTests`，使用假 GitHub transport）覆盖 `winc/documentSaved` 路由与非本插件路径忽略、`autoSyncOnSave=false` 时仅保留本地并转手动同步、编辑器未保存时拒绝手动同步、远端已一致不 PATCH、远端冲突的覆盖/放弃/取消三条路径与按钮渲染、网络错误与 401 保留本地并重试、未登录不发请求、只读文件拒绝上传、同步进行中再次保存按最新内容重跑、切换设置不丢会话而切换 API 主机重置同步状态、保存同步成功后列表与详情立即刷新为 PATCH 返回的新 `updated_at`（含同步途中再次保存的分支）。浏览器启动部分验证 WinRT 启动脚本只接受 HTTPS、URL 不进入脚本源码、非 Windows 平台不调用子进程、失败时回退 `winc/openUrl`，登录动作成功调起系统浏览器时不重复发送 `winc/openUrl`。复制相关用例验证授权码与「复制授权码」按钮相邻渲染、复制当前一次性用户码、失败提示；列表树「复制 RAW 链接…」入口用原生选择框按文件名选择，优先使用列表或已预取详情中的 `raw_url`，缺失时回退详情 API，缺链接/离线/取消/剪贴板失败均有对应处理；详情页为每个含 `raw_url` 的文件显示「复制 RAW 链接」，按文件名排序后的索引复制对应 `raw_url`，缺链接/剪贴板失败/索引失效时给出错误提示。另有 5 个打包测试覆盖确定性 ZIP、清单 URL/大小/摘要、`.winc-bin` 启动命令和解压内容。当前结果：**138 tests OK**。

## 限制

- GitHub Gist API 的列表分页固定取第一页前 100 个。
- GitHub API 返回截断（`truncated: true`）时，插件会尝试从 `raw_url` 读取完整内容；如果 `raw_url` 不可用或大小不符，文件以只读方式打开，保存被禁用。保存前的远端校验也会重新读取 `raw_url`，无法取得完整远端内容时拒绝保存。
- 自动同步与「立即同步」只接受路径确实由本进程通过 WincGists 打开并缓存的 Gist 文件；普通工作区文件、未保存的新文件或其他 Gist 的编辑器不会被上传，不会回退到「最近打开」。
- 自动同步只在编辑器保存（`winc/documentSaved`）时触发，不监听外部程序对缓存文件的改动；同步状态、冲突时保留的远端内容只在进程内存中，重启 Winc 后需重新打开文件并手动「立即同步」。
- 删除 Gist / 文件不可恢复。
- Gist 列表、当前详情和编辑草稿仅在进程内保留；持久化的只有 OAuth 凭据（PAT 由 Winc secret 存储管理）。
- 「退出 GitHub 登录」不会调用 GitHub token 撤销端点；需要撤销请到 GitHub 设置中操作。
- 仅在 Windows 上使用 DPAPI 加密凭据；其他系统使用 0600 文件作为标准库限制下的折中。
- 未实现 Gist 历史版本、评论、多选批量操作等 VS Code GistPad 的完整功能。
- 需要 Winc 0.4.0 或更高版本；0.3.1030 及更早版本不可用。
