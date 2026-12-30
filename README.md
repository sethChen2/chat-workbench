# Chat Workbench

**Windows 用户点这里下载安装包 → [Releases · 最新版](https://github.com/sethChen2/chat-workbench/releases/latest)**（在 **Assets** 里点 `Chat.Workbench.Setup.<版本>.exe`，约 88 MB）

> [!WARNING]
> 页面右上角绿色的 **Code → Download ZIP** 下载的是**源码**，解压后没有安装程序，需要在 Node + Python 环境里自行编译（见下方「从源码构建」）。想直接使用，请点上面的 Releases 链接。目前最新是 `v0.5.0`，安装包文件名 `Chat.Workbench.Setup.0.5.0.exe`。

把**你自己账号**的微信 4.x / QQ NT 聊天记录，完整整理到本机离线归档里：打开就能读、能搜，想保存时按聊天、时间范围和内容类型导出成 HTML / CSV / TXT / Markdown / JSON / JSONL。

所有解析都在你自己的电脑上完成，没有服务器、没有上传。

**[下载安装](https://github.com/sethChen2/chat-workbench/releases/latest)** · **[架构说明](docs/ARCHITECTURE.md)** · **[反馈问题](https://github.com/sethChen2/chat-workbench/issues)** · **[参与开发](CONTRIBUTING.md)**

[![release](https://img.shields.io/github/v/release/sethChen2/chat-workbench?color=317cfe&labelColor=black&style=flat-square)](https://github.com/sethChen2/chat-workbench/releases/latest)
[![downloads](https://img.shields.io/github/downloads/sethChen2/chat-workbench/total?color=317cfe&labelColor=black&style=flat-square)](https://github.com/sethChen2/chat-workbench/releases/latest)
[![stars](https://img.shields.io/github/stars/sethChen2/chat-workbench?color=317cfe&labelColor=black&style=flat-square)](https://github.com/sethChen2/chat-workbench/stargazers)
[![license](https://img.shields.io/badge/license-MIT-317cfe?labelColor=black&style=flat-square)](chat-workbench/LICENSE)

> [!IMPORTANT]
> 本项目只读本地已加密的聊天库，**不登录你的账号、不发送消息、不注入客户端、不联网**。密钥只在内存里用一次，不写盘。

## 特性

![会话列表与聊天流：真实头像、日期分隔、多类型消息](docs/images/features-1.png)

![导出面板：按内容类型、时间范围与文件格式选择要导出的部分](docs/images/features-3.png)

![长会话聊天流：语音带时长、图片与表情保留为标记](docs/images/features-2.png)

- **一键备份**：自动认账号、取密钥、快照、解密、入库。文档目录被 OneDrive 接管、微信或 QQ 数据搬到别的盘、非管理员、小屏笔记本，都能正常找到账号。
- **本地阅读**：会话列表 + 聊天流，真实头像、群拼图、日期分隔、关键词高亮；几万条的长会话只渲染最近 120 条，滚动继续加载。
- **中文全文搜索**：三字以上按子串命中，一两个字自动回退扫描。
- **按内容类型导出**：文字 / 图片 / 语音 / 视频 / 表情 / 文件 / 链接 / 系统消息 / 其他可逐类勾选；语音带时长、位置带地名、名片带昵称，系统通知去掉 HTML 标签。
- **可追溯**：每次导入落一条批次记录，失败保留原因；重复导入自动去重。

## 能用来做什么

**1. 备份与翻阅自己的聊天记录**
本地库是加密的，换机、重装、客户端清缓存都可能丢历史。归档之后随时能翻，也能带走一份明文副本。

**2. 导出语料，做 AI 角色 / 语言风格**
`JSON Lines` / `JSON` 每条消息都带发送者、时间、类型、正文：

```json
{"conversation":"老同学","sender":"阿明","sentAt":1700000201000,"time":"2023-11-15 03:23:21","kind":"text","body":"有的，几点？"}
```

筛选某个人的发言 → 拼成多轮对话 → 微调或 few-shot，让模型学这个人的口头禅、句长、断句与语气。可以先只导「最近 30 天」「只看文字」做小规模试验。表情、语音时长这类标记会保留，方便判断语气（大量 `[语音]` 说明对方偏爱语音）。

> 本项目只负责**离线导出语料**，不含训练代码；语料质量取决于你选的范围与清洗方式。

**3. 检索与留痕**
中文全文搜索，按会话 / 时间 / 内容类型导出 HTML 或 CSV，用于回忆约定、整理素材、做个人知识库。

## 安装

### Windows 一键安装（推荐）

1. 打开 [Releases · 最新版](https://github.com/sethChen2/chat-workbench/releases/latest)
2. 拉到页面下方 **Assets** 区域，点 `Chat.Workbench.Setup.<版本>.exe`（约 88 MB；同一区域的 `SHA256SUMS.txt` 可校验）——**不是**右上角的 `Code → Download ZIP`
3. 双击安装。**不需要 Python / Node，也不需要管理员权限**
4. 打开软件 → 选微信或 QQ → 自动识别账号 → 点「一键备份」

运行前请让微信 4.x 或 QQ NT 保持**登录并运行**（密钥要从运行中的客户端内存里只读一次）。系统盘留出约为聊天数据 2 倍的可用空间，备份完成会自动清理。

### 从源码构建

```powershell
cd chat-workbench
npm install
powershell -ExecutionPolicy Bypass -File scripts\build-sidecar.ps1   # 需要 Python 3.10+
npm run build
npx electron-builder --win nsis "-c.directories.output=releases/<版本>"
```

自测（纯合成数据，不接触真实客户端）：`python sidecar\selftest.py`。细节见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 常见问题

**下载了 ZIP，解压后找不到安装程序？**
那是源码包。安装包在 [Releases](https://github.com/sethChen2/chat-workbench/releases/latest) 的 **Assets** 里，文件名形如 `Chat.Workbench.Setup.0.5.0.exe`。

**提示没有找到账号？**
先确认客户端已登录并正在运行；仍找不到就用「手动选择目录」，指向 `xwechat_files` 或 `Tencent Files`。

**备份失败 / 一直重试？**
多半是密钥不对或客户端正在高频写库。在高级选项里手动粘贴密钥再试；同一账号的库密钥长期不变，粘一次可复用。

**内存扫描扫不到密钥？**
微信 4.2 起密钥不再明文驻留进程内存，这条链路成功率取决于客户端版本，改用「手动导入密钥」是稳妥做法。

**导出是空的？**
时间范围与内容类型筛完没有交集，放宽其中一项。

**语音只显示 `[语音]` 没有时长？**
归档由 0.5.0 之前的版本生成，升级后重跑一次备份即可。

**能导出图片、表情、语音音频原文件吗？**
暂时不能。媒体原文件不在消息库里，本工具只把它们文字化成可读标记。

**支持 macOS / Linux 吗？**
目前只支持 Windows 10 / 11。核心逻辑是跨平台的，但没有打包与验证过。

## 隐私与合规

- 仅用于备份**本人账号**在本机已登录、已同步的聊天记录；漫游历史与未同步消息不在本地库里，导不出来。
- 不联网、不上传、不注入客户端；密钥不写盘、不进归档、不进日志。
- **用导出的语料训练或发布模型（含角色扮演、数字分身）时，对话另一方的消息属于他人个人信息**：请先取得对方知情同意，不要公开发布含他人隐私的原始语料，也不要把导出内容上传到第三方服务。仿制他人形象 / 声音还须遵守当地关于人格权与深度合成标识的规定。
- 请遵守当地法律与平台条款，不要用它处理他人数据。

## 文档与贡献

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)：进程模型、密钥与快照策略、归档 schema、授权闸门、失败模式
- [CONTRIBUTING.md](CONTRIBUTING.md)：环境、构建、自测、提交规范、**禁止提交真实数据**

## 关键词

聊天记录导出 · 微信聊天记录导出 · QQ 聊天记录导出 · 微信 4.0 数据库解密 · QQ NT 聊天记录 · 聊天记录备份工具 · 聊天记录转 JSONL / CSV · AI 语料导出 · LLM 微调数据集 · 角色扮演语料 · 人物语言风格 · 数字分身 · SQLCipher 离线解密 · Electron 桌面应用

## 许可

[MIT](chat-workbench/LICENSE)
