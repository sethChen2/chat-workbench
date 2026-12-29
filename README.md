# Chat Workbench

把**你自己账号**的微信 4.x / QQ NT 聊天记录，完整整理到本机离线归档里，打开就能读、能搜；想保存时再按聊天、时间范围和内容类型导出成 HTML / CSV / TXT / Markdown / JSON。

全程离线：不联网、不上传、不注入客户端。密钥只在本机内存里用一次，归档与导出文件都在你自己的磁盘上。

```
密钥提取（只读内存扫描） → 本地库快照 → SQLCipher 解密 → 明文 SQLite 归档 → 阅读 / 搜索 / 导出
```

**下载即用（Windows 10/11 x64）**：[Chat Workbench 0.5.0 安装包](https://github.com/sethChen2/chat-workbench/releases/latest) · 约 88 MB · 免装 Python / Node · 无需管理员权限

## 功能一览

- **一键备份**：自动认账号（含数据目录被 OneDrive 重定向或搬到其它盘的情况）、取密钥、快照、解密、入库；微信 4.x 与 QQ NT 两条独立链路。
- **本地阅读**：按会话列表 + 聊天流阅读，真实头像、群拼图、日期分隔、关键词高亮；长会话只渲染最近 120 条，滚动继续加载。
- **中文全文搜索**：trigram 分词，三字以上子串命中；一至两字自动回退子串扫描。
- **按内容类型导出**：文字 / 图片 / 语音 / 视频 / 表情 / 文件 / 链接 / 系统消息 / 其他，默认全选，也可“只看文字”。语音带时长、位置带地名、名片带昵称；系统通知会去掉 HTML 标签。
- **多账号隔离**：微信与 QQ 各自独立模块，切换账号后列表、搜索、导出、清空都只作用于该账号。
- **可追溯**：每次导入落一条批次记录，失败保留原因。

详细能力、已知限制与版本变更见 [chat-workbench/README.md](chat-workbench/README.md)。

## 能用来做什么

**1. 备份与翻阅自己的聊天记录**
微信 4.x / QQ NT 的本地库是加密的，换机、重装、客户端清理缓存都可能丢历史。这个工具把它们离线归档成一个可搜索、可导出的本地库。

**2. 导出语料，做 AI 角色 / 语言风格（人物蒸馏）**
导出格式里有 `JSON Lines` 与 `JSON`，每条消息都带 **发送者、时间、类型、正文**，可以直接整理成「说话人 → 台词」的对话语料：

```json
{"conversation":"老同学","sender":"阿明","sentAt":1700000201000,"time":"2023-11-15 03:23:21","kind":"text","body":"有的，几点？"}
```

常见用法：筛选某个人的发言 → 拼成多轮对话 → 微调（LoRA / SFT）或做 few-shot 提示，让模型学这个人的口头禅、句长、断句和语气；也可以只导出「最近 30 天」「只看文字」，先做小规模试验再扩大。历史消息里的表情、语音时长、位置等标记会保留，方便判断语气（例如大量 `[语音]` 说明对方偏爱语音）。

> 本项目只负责**离线导出语料**，本身不含任何训练代码；语料质量取决于你选的范围与清洗方式。

**3. 检索与留痕**
中文全文搜索、按会话/时间/内容类型导出 HTML 或 CSV，用于回忆约定、整理素材、做个人知识库。

## 相关关键词

聊天记录导出 · 微信聊天记录导出 · QQ 聊天记录导出 · 微信 4.0 数据库解密 · QQ NT 聊天记录 · 聊天记录备份工具 · 聊天记录转 JSONL / CSV · AI 语料导出 · LLM 微调数据集 · 角色扮演语料 · 人物语言风格 · 数字分身 / 人物蒸馏 · SQLCipher 离线解密 · Electron 桌面应用

## 目录结构

| 路径 | 内容 |
|---|---|
| `chat-workbench/` | 应用本体：Electron 主进程 / 预加载 / React 渲染层 / Python 侧车 / 构建脚本 / 自测 |
| `chat-workbench/sidecar/` | Python 侧车：SQLCipher 解密、微信与 QQ 导入、归档、导出、密钥扫描、`selftest.py` |
| `chat-workbench/src/` | TypeScript：`main`（IPC、路径发现、侧车通信）、`preload`、`renderer`（界面） |
| `chat-workbench/scripts/` | `build-sidecar.ps1` 等构建脚本 |
| `chat-workbench/.github/workflows/` | 发布流程 |

> `research/`、`scratch/` 等目录是本机研究脚本与临时产物，含本机路径与真实账号信息，**不随仓库发布**（`.gitignore` 已排除）。

## 快速开始

**直接下载安装（推荐）**

- 安装包：[Releases · 最新版](https://github.com/sethChen2/chat-workbench/releases/latest) → `Chat Workbench Setup 0.5.0.exe`（约 88 MB，SHA256 见同页 `SHA256SUMS.txt`）
- 双击安装向导即可使用，**不需要 Python / Node，也不需要管理员权限**
- 使用前请让微信 4.x 或 QQ NT 保持**登录并运行**（密钥只从运行中的客户端内存里只读一次）；系统盘留出约 2 倍聊天数据的空间，备份结束会自动清理

**从源码构建**：

```powershell
cd chat-workbench
npm install
powershell -ExecutionPolicy Bypass -File scripts\build-sidecar.ps1   # 需要 Python 3.10+ 与 pip 依赖
npm run build
npx electron-builder --win nsis "-c.directories.output=releases/0.5.0"
```

自测（不接触真实客户端，纯合成数据）：

```powershell
python sidecar\selftest.py
```

## 技术要点

- **权威解密**：通过 SQLCipher 官方 `sqlcipher_export` 导出明文库，而不是手写页级密码学；微信 4.x 与 QQ NT 的自定义头、WAL、KDF 参数分别适配。
- **快照优先**：不直接读正在写入的库；复制 → 尝试解密 → 失败重取（最多 6 次），客户端持续 checkpoint 时也能成功。
- **零原生 Node 模块**：解密与归档都在 Python 侧车里完成，贡献者不需要 MSVC 工具链；侧车打包成单个 exe 随安装包分发。
- **不落盘密钥**：密钥只在内存中使用；手动填写仅用于兜底。

## 边界与合规

- 仅用于备份**本人账号**在本机已登录、已同步的聊天记录；漫游历史、未同步消息、未缓存媒体不在本地数据库里，因此也无法导出。
- 不发送消息、不注入客户端、不联网上传；媒体原文件暂不导出，只保留可读的文字描述（如 `[语音] 3 秒`）。
- **用导出的语料训练或发布模型（含角色扮演、数字分身）时，对话另一方的消息属于他人个人信息**：请先取得对方知情同意，不要公开发布含他人隐私的原始语料，也不要把导出内容上传到第三方服务。仿制他人形象 / 声音还须遵守当地关于人格权与深度合成标识的规定。
- 请遵守当地法律与平台条款，不要用它处理他人数据。

## 许可

见 [chat-workbench/LICENSE](chat-workbench/LICENSE)。
