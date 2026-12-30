# OneSteep（一沏）

**一个项目，一个窗口，和不同的 AI 一起工作。**

OneSteep 是一款开源的 macOS 多 Agent 工作台。你可以按项目查看 Codex、Claude Code、Antigravity 和 DeepSeek Harness 的本机会话，继续上次的讨论，也可以在对话中请另一个 AI 帮忙核对资料。

[下载 Mac 版](https://github.com/CoffeeTea-CT/onesteep/releases/latest)　·　[第一次使用](docs/GETTING_STARTED.md)　·　[提示词](docs/AI_SETUP.txt)　·　[English](#english)

![OneSteep 素瓷主题。示例项目中，AI 根据库存和销量给出补货建议](docs/images/workspace.png)

## 用 OneSteep 做什么？

假设你正准备一份补货计划。打开项目文件夹，让一个 AI 根据库存和销量整理清单。选中有疑问的那行，引用到下一条消息里，叫另一个 AI 核对计算。关掉窗口去开会，回来时从左侧项目列表找到这段讨论，接着处理还没定下来的部分。

- **按项目找回对话**　同一个项目下可以查看不同客户端的会话。选择其中一条，在对应客户端的上下文中继续。
- **在对话中分工**　配置角色后，用 `@` 点名 Bot。一个 AI 起草，另一个核对依据，回到原对话查看结果。
- **边读边改**　打开本地文档，在分栏里查看或编辑 Markdown。选中一段文字直接引用，也可以添加批注。
- **跟踪多步任务**　在任务中心查看进度、需要你确认的问题和交付结果。按需连接飞书机器人，从单聊交办任务。
- **选择阅读外观**　素瓷、墨叶、紫墨三套主题，均支持浅色、深色和跟随系统。

## 2.28.8 更新

修复了在 OneSteep 中给新版 DeepSeek Harness 会话改名失败的问题。关闭原客户端正在占用的会话后，可在 OneSteep 侧栏选择「重命名会话」。保存成功后，两边重新打开都能看到新标题。

### 2.28.7

修复了部分 Mac 重启后项目列表变空、历史会话打不开的问题。只要能确认原磁盘和目录，OneSteep 会保留已有项目、草稿、置顶和工作流书签。升级前已经无法识别的旧目录，请在「项目 → 管理」中重新选择原目录。

## 第一次使用

下载包适用于 **Apple 芯片 Mac，macOS 13 或更新版本**。准备一个已登录、能正常回复的 AI 客户端即可。无需配置飞书，也不需要安装开发工具。

1. 在 [Releases](https://github.com/CoffeeTea-CT/onesteep/releases/latest) 的 **Assets** 中下载文件名以 `macOS-arm64.zip` 结尾的安装包。GitHub 自动生成的 Source code 只含源码。
2. 解压后打开 **01-先读我.html**。可按照截图设置，也可复制 **02-提示词.txt** 的内容，让常用的 AI 逐步带你操作。
3. 把 `OneSteep.app` 移到个人「应用程序」文件夹 `~/Applications` 后打开。左下角显示「本机在线」时，点「新建空白工作区…」。
4. 点输入框下的模型名称，选一个已登录的客户端和模型。试着发送「请只回复接入成功，不要读取或修改文件」。看见 AI 的回复就完成了。

应用采用本地签名，尚未通过 Apple 开发者公证。请核对来源和下载页的 SHA-256。遇到打开受阻、没有可用模型或不知道如何创建文件夹，请看[图文指南](docs/GETTING_STARTED.md)。

## 数据与权限

工作区是你选择的本机文件夹。首次启动会注册本机后台服务，关掉窗口后服务仍可运行。OneSteep 使用你自己的 AI 客户端和账号。请求、附件和项目上下文可能由客户端发送给模型提供方，并产生费用。

建议先在空白工作区试用，核对输入栏下方的权限。普通对话、任务和委派的权限可能不同，部分自动执行路径可直接调用工具。不要随意绑定含有密钥的文件夹。反馈问题前，请移除私人对话、路径、账号和令牌。

## 开发与贡献

[从源码构建与测试](docs/BUILD.md) · [版本记录](CHANGELOG.md) · [安全反馈](SECURITY.md)

## English

OneSteep is a native macOS workspace for local AI clients. Resume project conversations, compare responses from different agents, and track tasks in one window. Bring your own supported client and account. Model requests may leave the device and incur charges.

For Apple Silicon Macs running macOS 13 or newer, download the **macOS-arm64** archive under [Releases](https://github.com/CoffeeTea-CT/onesteep/releases). The build is ad-hoc signed and not notarized by Apple. Verify its checksum before opening. Move the app to `~/Applications`, launch it, create an empty workspace and select a configured client. The interface and onboarding guide are in Simplified Chinese.

## 开源许可

项目原创代码按 [MIT](LICENSE) 许可发布。第三方组件保留各自的许可与版权声明。参阅[前端组件](THIRD_PARTY_NOTICES.txt)和[运行环境](THIRD_PARTY_RUNTIME.txt)。
