# WincGists

WincGists 是一个独立的 [Winc](https://github.com/DEEIX-AI/Winc) 插件，用 GitHub 账号浏览、搜索、打开和编辑你的 GitHub Gist。界面受 VS Code GistPad 启发，与原项目没有关联，也不是其官方移植。

> **状态：预发布，等待 Winc 正式版支持 code plugin。** 当前稳定版 Winc 0.3.1030 只能加载 declarative 插件，无法运行本插件。Winc `dev` 分支已包含 `type: "code"` 支持；待正式版发布后再更新兼容下限并开放正式安装。

## 插件内容

插件位于 [`plugins/wincgists/`](plugins/wincgists/)，包含：

- [`main.py`](plugins/wincgists/main.py)：code plugin 主进程，仅使用 Python 标准库
- [`plugin.json`](plugins/wincgists/plugin.json)：Winc manifest
- [`README.md`](plugins/wincgists/README.md)：功能、安装、权限和开发说明
- [`tests/`](plugins/wincgists/tests/)：离线单元测试与协议集成测试

## 功能概览

- GitHub OAuth Device Flow 登录，支持 Personal Access Token 备选
- 浏览、搜索自己的 Gist
- 查看文件列表，在 Winc 编辑器中打开缓存副本并回写
- 新建 Gist、添加/删除文件、Fork、删除 Gist
- 复制当前 OAuth 授权码、复制文件 RAW 链接
- 支持 GitHub Enterprise 的 `apiBase`

完整说明见 [插件 README](plugins/wincgists/README.md)。

## 开发与测试

需要 Python 3.10+，不依赖第三方包：

```powershell
cd plugins\wincgists
python -m py_compile main.py
python -W error::ResourceWarning -m unittest discover -s tests -v
```

当前离线测试结果：**66 tests OK**。

## 许可证

[MIT](LICENSE)
