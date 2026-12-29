# 参与开发

欢迎 issue 和 PR。这个项目接触的是**别人的隐私数据**，所以规则比别人严一点。

## 先读什么

- [README](README.md)：项目是什么、怎么用
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)：进程模型、解密与归档管线、授权闸门、失败模式
- [chat-workbench/sidecar/selftest.py](chat-workbench/sidecar/selftest.py)：56 项自测，等于行为说明书

## 环境

| 用途 | 需要 |
|---|---|
| 只改界面 / 主进程 | Node 18+，`npm install` |
| 改侧车 / 打包 | Python 3.10+（3.11、3.12 亦可，依赖按版本分档），`pip install -r sidecar/requirements.txt` |
| 出安装包 | 以上全部 + `electron-builder` |

不需要 MSVC、不需要 node-gyp：主进程零原生模块，解密全在 Python 侧车。

## 构建与自测

```powershell
cd chat-workbench
npm install
npm run dev                                    # 开发模式（热更新）

python sidecar\selftest.py                     # 侧车自测：56 项，合成数据，不碰真实客户端

powershell -ExecutionPolicy Bypass -File scripts\build-sidecar.ps1   # 重打 cw-sidecar.exe
npm run build
npx electron-builder --win nsis "-c.directories.output=releases/<版本>"
```

提交前至少满足：`npm run build` 通过（含类型检查）+ `python sidecar\selftest.py` 全绿。

## 代码结构

| 位置 | 职责 | 约定 |
|---|---|---|
| `src/main/index.ts` | IPC 注册、窗口、授权闸门 | 新增 IPC 必须同时定义参数校验与路径授权，不能直接信任渲染层 |
| `src/main/adapters/` | 平台差异（路径发现、能力、密钥策略） | 新增平台在 `SourceId` 里加枚举，不要 if 分支散落 |
| `src/main/archive/`、`src/main/sidecar/` | 侧车调用与归档读写的门面 | 归档路径只允许主进程拼接 |
| `src/renderer/` | React 界面 | 不引第三方 UI 框架，样式集中在 `styles.css` |
| `sidecar/` | Python：解密、导入、归档、导出、密钥扫描 | 只用标准库 + `sqlcipher3`、`zstandard`；单文件模块，避免引入框架 |
| `scripts/` | 构建脚本 | PowerShell 与 bash 各一份时保持行为一致 |

## 硬性规则

1. **不要提交任何真实数据。** 不提交聊天库、明文归档、导出样例、真实密钥、真实 QQ 号 / wxid、带聊天内容的截图。自测一律用合成夹具（`selftest.py` 里的 `wxid_friend`、`chat_room_001@chatroom` 这种）。
2. **不要提交构建产物。** `releases/`、`sidecar/dist/`、`out/` 已在 `.gitignore` 里。
3. **不要新增联网行为。** 这个项目的卖点是全程离线；任何遥测、崩溃上报、CDN 字体、远程图片都不接受。
4. **不要削弱授权闸门。** 把渲染层传入的路径直接交给侧车，属于安全问题，PR 会被拒。
5. **密钥不得落盘。** 不写日志、不写配置、不进归档。

## 提交约定

- 一个提交一件事，消息用 `<类型>: <做了什么>`，类型取 `feat` / `fix` / `docs` / `refactor` / `test` / `build`。
- 改了解析或导出行为，同步补 `selftest.py` 用例；改了对用户可见的行为，同步 README 或 `docs/ARCHITECTURE.md`。
- 版本号改动同时更新 `chat-workbench/package.json` 与 README 中的下载版本。

## 报告问题

请附：Windows 版本、微信 / QQ 版本、现象与报错原文、是否能稳定复现。**不要**贴真实的聊天内容、密钥或完整归档；需要样本时用合成数据描述结构即可。

## 许可

提交即表示同意以 [MIT](chat-workbench/LICENSE) 授权。
