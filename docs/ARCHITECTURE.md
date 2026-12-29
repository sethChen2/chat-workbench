# 架构说明

面向想改代码或审计行为的人。README 只讲「是什么、怎么用」，这里讲「为什么这么实现」。

## 进程模型

```
┌─────────────────────────── Electron 主进程（TypeScript）───────────────────────────┐
│  BrowserWindow（React 渲染层）←→ IPC（白名单 + 路径授权）                              │
│        │                                                                            │
│        └── archive/client.ts、sidecar/client.ts ── stdin/stdout JSON ──┐             │
└───────────────────────────────────────────────────────────────────────┼─────────────┘
                                                                        ▼
                                              Python 侧车（PyInstaller 单文件 exe）
                                              解密 / 导入 / 归档 / 导出 / 密钥扫描
```

三点约束决定了这个形状：

- **主进程不碰原生模块。** SQLCipher、进程内存读取、SQLite 归档全在 Python 里，贡献者不需要 MSVC / node-gyp 工具链，`npm install` 不会编译任何东西。
- **侧车是长驻单进程。** 一次 `spawn` 后用行分隔 JSON 请求响应，避免每次操作付一次进程启动成本；启动时 `windowsHide: true`，打包后的 exe 是控制台子系统程序，不隐藏就会挂一个黑窗口。
- **渲染层没有任何文件系统权限。** 路径只从「主进程自己扫出来的」或「系统目录选择器授权的」两处来，见下文授权闸门。

## 数据流

```
密钥提取（只读扫描客户端内存）
      → 本地库快照（复制到缓存目录）
      → SQLCipher 解密（官方 sqlcipher_export 导出明文）
      → 归一化导入（平台表 → conversations / messages / raw_events）
      → 阅读 / 搜索 / 导出
```

### 1. 账号与路径发现（`src/main/adapters/discovery.ts`）

「文档」不是 `%USERPROFILE%\Documents` 这么简单：它可能被 OneDrive 接管（中文系统叫「文档」）、被用户挪到别的盘、或指向网络位置。因此：

1. 读注册表 `HKCU\...\User Shell Folders` 的 `Personal`（`REG_EXPAND_SZ`，`%USERPROFILE%` 需自行展开）——这是系统认可的权威位置；
2. 兜底 `Documents`、`文档`、`OneDrive*\Documents`、`OneDrive*\文档`；
3. 微信 4.x 会把数据根写进 `%APPDATA%\Tencent\xwechat\config\*.ini`（可能是 UTF-16 / UTF-8 / GBK，值可能带 `FileSavePath=` 前缀，也可能已经指到 `xwechat_files` 本身），按盘符路径正则抽取后两种形态都试；
4. 上面都没命中时，才去看 `D:`/`E:`/`F:` 顶层的 `xwechat_files`、`Tencent Files`——常见机器上零额外开销；
5. 账号判定靠标记目录：微信 `db_storage`，QQ `nt_qq\nt_db` 且**必须**含 `nt_msg.db`（避免把只有缓存的空目录当账号）。

整段遍历是异步且有深度/文件数上限（`MAX_DEPTH=4`、`MAX_DATABASE_FILES=400`）：`Documents` 在 OneDrive 上时同步 `readdirSync` 会卡死主进程。

### 2. 密钥（`sidecar/keyrecover.py`）

- 只读打开客户端进程，扫描已提交内存里形如 SQLCipher 密钥的候选，**当场验证**（用候选打开库并做完整性检查），验证不过就丢掉，不做猜测性输出。
- 微信 4.2 起派生的 AES 密钥不再以 `x'<hex>'` 串驻留进程内存，传统内存盲扫基本失效；这条链路成功率取决于客户端版本，所以「手动粘贴密钥」是一等公民而非补丁。
- QQ NT 是 16 字节 passphrase（也接受 32 位十六进制）。
- 密钥只存在于渲染层 state、IPC 载荷与侧车内存中：不写配置文件、不进归档、不进日志。同一账号的库密钥长期不变，因此手动粘贴一次可长期复用。

### 3. 快照与解密（`sidecar/auto_import.py`、`sidecar/sqlcipher_export.py`）

不要在客户端正在写库时直接解密——WAL 正在变化，读到半页就失败。策略是「复制后一律尝试解密」：

1. 复制主库到缓存目录（连同 `-wal`/`-shm` 如果存在）；
2. **无条件**尝试 `sqlcipher_export`，成功即返回（导出本身会全页校验，等价于完整性检查）；
3. 失败则重新复制重试，最多 6 次，最后两次改为只读打开主库读取；
4. 解密成功后删除快照，只保留归档。

「快照字节必须与源文件一致」曾被当成解密前提，这在客户端持续 checkpoint 时几乎永不成立，是早期 QQ 备份必然失败的原因——现在一致性只是重试的判据，不是前提。

磁盘空间在备份前预检：峰值约为源数据两倍（快照 + 明文），空间不足时直接报「大约需要 X GB，只剩 Y GB」，而不是让 SQLite 抛 `OSError`。每次备份开始前清理 `cache/(wechat|qq)-*`，被强杀时残留的明文副本不会一直留在盘上。

### 4. 归档（`sidecar/archive.py`）

Schema 版本 4，五张表：

| 表 | 作用 |
|---|---|
| `import_batches` | 每次导入一条，记录状态、条数、失败原因 |
| `raw_events` | 原始载荷，按 `(source, account, conversation, external_id)` 唯一 |
| `conversations` | 会话投影：标题、条数、最后消息时间 |
| `messages` | 消息投影：发送者、时间、`kind`、正文 |
| `avatars` | 从客户端头像缓存里取的图片，按身份键（wxid / NT uid / QQ 号 / `g:<群>`） |

两条设计决定：

- **幂等键含会话**：平台消息 ID 不保证跨会话唯一，因此唯一索引是 `(source, account_id, conversation_external, external_id)`；重复导入是 upsert（更新正文），不是插入副本。
- **保留原始载荷**：解析器改版后可以从 `raw_events` 重新投影，不必再让用户开一次客户端。

### 5. 阅读与搜索

- 会话列表 + 聊天流；长会话只渲染最近 120 条并向后懒加载，避免几万条一次性进 DOM。
- 全文索引用 SQLite 内置 `trigram` 分词器——它是唯一能匹配中文子串的内置方案；查询短于 3 个字符时退化为 `instr()` 扫描（trigram 需要 3 个字符起步）。
- 搜索、列表、导出、清空都按 `source + accountId` 收窄，多账号互不可见。

### 6. 导出（`sidecar/export_chat.py`）

- 格式：`html` / `csv` / `txt` / `markdown` / `json` / `jsonl`。
- `kind` 枚举固定为 `text / image / voice / video / emoji / file / link / system / other`，筛选条件直接拼进 SQL（`kind IN (...)`），不是导完再过滤。
- 非文字消息在导入时就已文字化（语音时长、视频时长、位置地名、名片昵称、系统通知去标签），导出只是搬运。
- 文件名按 Windows 260 字符上限自动缩短，保留时间戳；SQLite 读取用 `Path.as_uri()` 而不是字符串拼 `file:`，路径里的 `#` / `%` 不会被截断。

## 授权闸门（`src/main/index.ts`）

渲染层不可信：即使被注入，也不能让侧车去读任意文件。

| 操作 | 要求 |
|---|---|
| 解密 / 扫密钥 | 数据库必须在本进程扫描出的 `databaseDir` 下，或用户通过目录选择器授权过的目录内 |
| 读明文库 / 列表 / 导入 | 只能是本会话里刚由本程序解出的明文库路径 |
| 导出 | 目标目录必须由用户通过选择器授权；归档路径由主进程拼接，渲染层传入的一律丢弃 |
| 平台 / 账号 ID | 白名单枚举 + `^[\w.-]{1,64}$` 正则，杜绝注入 |

窗口本身不允许导航离开本地页面，`window.open` 只放行 https 并交给系统浏览器。

## 打包

- 侧车：PyInstaller `--onefile`，产物 `sidecar/dist/cw-sidecar.exe`，由 `scripts/build-sidecar.ps1` 调用；依赖版本按 Python 版本分档固定在 `sidecar/requirements.txt`。
- 应用：`npm run build`（Vite + tsc）→ `electron-builder --win nsis`；安装包内 sidecar 位于 `resources/sidecar/cw-sidecar.exe`。
- 版本号需同时改 `chat-workbench/package.json` 与 README，构建后可用 `asar` 内容与 sidecar 的 SHA1 交叉校验发布物。

## 失败模式

| 现象 | 原因 |
|---|---|
| 「没有找到账号」 | 客户端未登录 / 数据目录不在默认位置且未被识别 |
| 解密反复重试后失败 | 密钥不对，或库正在被写且密度极高；手动粘贴密钥 |
| 内存扫描无结果 | 客户端版本不再明文驻留密钥（微信 4.2+），改用手动密钥 |
| 导出为空 | 时间范围与内容类型筛完没有交集 |
| 语音只有 `[语音]` 没有时长 | 归档由 0.5.0 之前版本生成，重跑一次备份即可 |
