# Antigravity × QQ 官方机器人桥接插件（`agy-qqbot-bridge`）

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Version](https://img.shields.io/badge/Version-v1.1.0-brightgreen.svg)](#)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20PowerShell%207-lightgrey.svg)](#快速开始开箱即用)
[![Maintenance](https://img.shields.io/badge/维护状态-本人不定期维护-orange.svg)](#免责声明与维护说明)

> **作者**：Rinshinoki  
> **维护声明**：本项目为个人开源作品，**本人不定期维护**，不承诺固定更新频率与 Issue 响应时效。  
> **非官方声明**：本项目与 Google / Antigravity 及 Tencent / QQ 无任何官方关联、背书或授权关系。

通过 QQ 官方机器人 WebSocket 长连接与 Antigravity Stop Hook，实现**手机 QQ（私聊 / 群 `@`）与本机桌面端 Antigravity 的双向对话**，支持工作区级模型独立锁定、附件双向收发、跨工作区会话托管与内置中文侧边栏控制台。

---

## 本项目可能的相关用法和解决的问题

**本项目仅用于个人以单 Bot 方式便捷指挥 agy 桌面端工作。如有进一步的多 Bot 协同等进阶需求，建议使用 Orca 等更加成熟的社区项目。**

适合以下个人使用场景：
- **随时随地远程指挥本机桌面端**：外出、通勤或离开电脑时，直接用手机 QQ 给自己的机器人发消息，触发家中/办公室电脑上已登录的 Antigravity 桌面端查资料、写代码、跑脚本或整理文档。
- **零公网服务器与动态 IP 友好**：基于 QQ 官方 WebSocket 长连接，无需云服务器、域名或内网穿透；配合「清空 QQbot IP 白名单 + 本机 `allowed_openids` 强白名单」方案，在校园网、家庭宽带、手机热点等动态 IP 环境下也能直接连通。
- **隔离模型消耗与防误切**：在 Antigravity 其他窗口使用高思考强度模型时，QQ 绑定的工作区仍严格锁定在指定轻量模型（开箱默认 `gemini-4-hydrogen-low`），互不干扰。
- **单入口管理多项目进度**：以一个 QQ 主控会话作为“管家”，统一查看本机其他 Antigravity 工作区、一键建新项目、派发后台任务并自动接收完成汇报，或通过 `/attach` 临时切入某个子任务对话追问。

---

## 项目原理

```mermaid
flowchart LR
    A["手机 QQ<br/>(私聊 / 群 @)"] <-->|"WebSocket 长连接 / REST v2<br/>(qq-botpy 官方 SDK)"| B["QQ 开放平台"]
    B <-->|"无需公网入站端口"| C["本地 Sidecar 进程<br/>(sidecars/qq-bridge/main.py)"]
    C -->|"agentapi CLI<br/>(--as-user / --model)"| D["本机 Antigravity 桌面端"]
    D -->|"任务完成触发 Stop Hook<br/>(hooks/on_stop.py)"| E["本地回环 IPC<br/>(127.0.0.1 + X-Bridge-Token)"]
    E --> C
    C -->|"SQLite 队列 / 会话状态<br/>侧边栏 Web UI"| F["插件数据目录<br/>(%USERPROFILE%/.gemini/antigravity/plugin_data)"]
```

1. **消息入站（QQ → Antigravity）**：本地 Sidecar 通过 `qq-botpy` 与 QQ 开放平台建立出站 WebSocket 长连接。收到消息后先校验 `allowed_openids` 白名单；通过后进入按会话隔离的 SQLite 消息队列，依次通过本机 `agentapi`（`new-conversation` / `send-message --as-user`）投递给 Antigravity，并显式透传工作区锁定的规范模型 ID。
2. **结果回传（Antigravity → QQ）**：Antigravity 每轮回复结束时触发插件注册的 `Stop` Hook（`hooks/on_stop.py`），脚本解析回复内容并通过仅监听 `127.0.0.1` 且带随机 `X-Bridge-Token` 鉴权的本地 IPC 推送给 Sidecar，由 Sidecar 自动分段、脱敏后回传至 QQ。
3. **跨区协同与附件通道**：内置 `workspace_manager.py` 与 `qqbot-workspace-ops` 技能，使主控会话能够安全读写其他工作区、派生/监听跨区任务（`watched_tasks`），并在用户需要时按需通过 QQ v2 文件接口将图片/文件回传至手机端（`≤5MB` Base64 直传、`>5MB` 分片上传，默认上限 100MB）。

---

## 核心功能

- **双向对话与并发防护**：支持 QQ 私聊（C2C）与群 `@` 消息；内置按会话串行队列、忙碌锁与已删对话（`NotFound`）自动自愈重建。
- **工作区模型严格隔离**：
  - 开箱默认 **`gemini-4-hydrogen-low`**（Flash / Hydrogen 低思考强度，速度快、省额度）。
  - 支持在任意工作区根目录放置 `.agy-qqbot.json` 独立锁定模型，或在 QQ 发送 `/model` 实时切换（支持编号、中文别名如 `氢低`/`氦轻`/`霓虹中` 及完整规范模型 ID），完全不受桌面端其他工作区切模型影响。
- **附件双向收发**：
  - **收**：手机 QQ 发送的图片或文件自动下载至当前工作区 `.qq_uploads/`（默认单文件上限 20MB，带过期自动清理）并转交 Antigravity 分析。
  - **发**：Agent 可按需调用 `workspace_manager.py send-file` 将图片/文件经 QQ v2 接口回传手机端（`≤5MB` Base64 直传，`>5MB` 四步分片上传，默认上限 100MB），内置敏感文件拦截（自动拒绝 `.env`、`id_rsa`、`*.pem`、`*.key`、`ipc.json`、`bridge.db` 等）与上传预签名 URL SSRF 校验。
- **跨工作区管家与异步交接**：
  - 支持 `/ws` 查看本机所有工作区与会话、`/newproject`（`/np`）一键创建空项目目录并注册绑定新工作区、`/tasks` 查看跟进任务、`/attach` 与 `/detach` 临时直连或切回主控会话。
  - 支持外派任务 `--auto-wake` 静默唤醒主控汇总（带连续唤醒次数熔断保护，防止死循环）。
- **长任务守护与上下文压缩**：
  - 内置异步看门狗（默认 30 秒发送处理中提示、300 秒超时自动解锁并派发下条排队消息）与过期 `watched_tasks` 巡检恢复机制（自动读取 `transcript.jsonl` 补发漏掉的 Stop Hook 完成通知）。
  - 支持 `/compact [保留重点]` 压缩长对话上下文，下一条消息自动携带前置摘要开启全新对话。
- **内置中文侧边栏控制台**：在 Antigravity 侧边栏直接查看连接状态、当前工作区锁定模型、一键复制未授权 `openid`、强制解锁/重置活跃会话、管理跨区跟进任务以及在线预览最近 30 行运行日志。

---

## 快速开始（开箱即用）

### 环境要求

- **操作系统**：Windows 10 / 11
- **桌面端**：已安装并登录 **Antigravity 桌面端**（至少启动过一次，具备 `agentapi`）
- **运行环境**：**PowerShell 7 (`pwsh`)** 与 **Python 3.10+**（已加入系统 `PATH`）

### 第一步：下载项目并执行一键部署脚本

克隆本仓库或下载 ZIP 解压后，在仓库根目录打开 **PowerShell 7** 执行：

```powershell
git clone https://github.com/Rinshinoki/agy-qqbot-bridge.git
cd agy-qqbot-bridge
pwsh -NoProfile -ExecutionPolicy Bypass -File .\scripts\setup.ps1
```

也可通过参数一步指定 QQ 专属工作区并写入 `.agy-qqbot.json` 锁定初始模型：

```powershell
pwsh -NoProfile -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -Workspace "D:\Workspaces\QQbot" -Model "gemini-4-hydrogen-low"
```

脚本会自动完成环境检查、复制插件到 `%USERPROFILE%\.gemini\config\plugins\agy-qqbot-bridge\`、安装 Python 依赖（`qq-botpy`、`aiohttp`），并按需生成工作区模型锁定文件。

### 第二步：在 QQ 开放平台创建机器人并配置「无 IP 白名单」全放行

1. 登录 [QQ 开放平台](https://q.qq.com) -> 创建/进入个人机器人 -> **开发设置**，记录 **`AppID`** 与 **`AppSecret`**。
2. **无需添加 IP 白名单，使所有 IP 均可正常访问的配置方式**：
   - 进入机器人管理后台：**开发设置 -> IP 白名单**。
   - **不要添加任何 IP**；如果列表中已有历史 IP，请将**全部 IP 清空并保存**。
   - 原理：QQ 开放平台在 IP 白名单**非空**（哪怕只有 1 条记录）时会开启严格来源 IP 校验并拦截其他动态 IP（报错 `11298` / `接口访问源IP不在白名单`）；而当**白名单列表完全为空**时，平台默认放行所有来源 IP，家庭宽带、校园网或手机热点切换 IP 均无需维护。
   - **安全提示（必看）**：清空平台 IP 白名单后，请务必在下一步中将插件参数 **`allowed_openids` 严格限制为你本人的 QQ `openid`**，并妥善保管 `AppSecret` 切勿泄露。
   - 若未来平台收紧策略或你有固定代理需求，可参考完整文档：[QQ 机器人连接、IP 白名单与排障指南](./docs/qq-connection-guide.md)。

### 第三步：在 Antigravity 中启用插件并绑定本人 `openid`

1. 打开 Antigravity -> **Plugins（插件管理）** -> 找到 **QQ 机器人桥接（`agy-qqbot-bridge`）**（如首次部署未显示，刷新或重启一次 Antigravity 桌面端）。
2. 填写插件设置并启用：
   - **`qq_app_id`**：填入 QQ 机器人 `AppID`
   - **`qq_app_secret`**：填入 QQ 机器人 `AppSecret`（仅保存在本机配置中）
   - **`allowed_openids`**：首次保留默认占位值 **`none`**
   - **`default_workspace`**：选择 QQ 绑定的本地工作区目录
   - **`default_model`**：保持默认 **`gemini-4-hydrogen-low`**（或填入 `agy models` 中的任意规范模型 ID）
   - **`proxy_url`**：直连保持默认 **`none`**（如需走固定出口代理再填写 `http://...` 或 `socks5://...`）
3. 在 QQ 中向机器人发送一条任意消息（如 `你好`）；此时插件会安全拦截并在 Antigravity 侧边栏面板的「未授权访问」区域显示你的 `openid`。
4. 点击一键复制你的 `openid`，填回插件设置的 **`allowed_openids`** 并保存重启插件。
5. 再次在 QQ 发送 `/ping` 或 `/status`，收到回复即部署完成！

---

## 常用 QQ 指令速查

| 指令 | 说明 |
| :--- | :--- |
| `/help` | 查看全部可用指令（别名 `/h`、`/?`） |
| `/ping` | 检测桥接连通性 |
| `/status` | 查看版本号、当前工作区、锁定模型、`conversation_id`、队列与代理状态 |
| `/model` | 查看当前工作区锁定模型及可选模型编号菜单 |
| `/model <参数>` | 切换当前工作区锁定模型（支持编号 `/model 1`、别名 `/model 氢低` / `/model 氦轻`、完整 ID 或 `/model 0` 跟随默认） |
| `/ws [工作区名]` | 查看本机全部 Antigravity 工作区，或查看指定工作区最近会话 |
| `/newproject <项目名> [首轮任务]` | 一键创建纯空项目目录、注册绑定新工作区并可选启动首轮任务（别名 `/np`） |
| `/tasks` | 查看跨工作区跟进任务列表（别名 `/t`） |
| `/attach <编号或ID>` | 临时直连跟进指定跨工作区任务会话 |
| `/detach` | 退出直连跟进，一键切回原 QQbot 主控会话 |
| `/unwatch <编号或ID>` | 取消跟进指定跨工作区任务 |
| `/cd <目录路径>` | 切换当前 QQ 会话的工作目录并重置对话绑定 |
| `/compact [保留重点]` | 压缩当前对话上下文，下条消息将在新对话中自动携带摘要 |
| `/clear` | 清空排队队列并解除忙碌锁定，保留当前会话（别名 `/unlock`） |
| `/new` | 重置当前会话，下一条消息开启全新对话 |

---

## 工作区模型隔离优先级与可选环境变量

### 模型解析优先级（从高到低）
1. 在 QQ 中通过 `/model` 为当前工作区设置的运行时偏好（保存在 `prefs.json` 并同步更新已存在的 `.agy-qqbot.json`）；
2. 当前工作区根目录的 `.agy-qqbot.json`（格式示例：`{"model": "gemini-helium-low"}`）；
3. 插件设置项 `default_model`（`QQ_DEFAULT_MODEL`）；
4. 内置默认值：`gemini-4-hydrogen-low`。

> 可在终端运行 `agy models` 查看当前账号支持的全部规范模型 ID。

### 可选高级环境变量（默认无需配置）

| 环境变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `QQ_PROGRESS_HINT_SECONDS` | `30` | 长任务处理中提示阈值（秒），设为 `0` 关闭 |
| `QQ_TASK_TIMEOUT_SECONDS` | `300` | 单任务超时自动解锁阈值（秒），设为 `0` 关闭 |
| `QQ_MAX_ATTACHMENT_MB` | `20` | QQ 入站附件单文件下载上限（MB） |
| `QQ_MAX_OUTBOUND_FILE_MB` | `100` | QQ 出站文件上传上限（MB，`>5MB` 自动走四步分片上传） |
| `QQ_TASK_INSPECT_INTERVAL_SECONDS` | `60` | 过期跟进任务（`watched_tasks`）后台巡检间隔（秒），设为 `0` 关闭 |
| `QQ_TASK_STALE_SECONDS` | `300` | 跟进任务判定过期并尝试从 `transcript.jsonl` 恢复的阈值（秒），设为 `0` 关闭 |
| `QQ_MAX_AUTO_WAKES` | `5` | 跨区子任务连续自动唤醒主控的熔断上限 |
| `QQ_PROJECTS_ROOT` | 默认工作区父目录 | `/newproject` 新建项目的默认父目录 |

---

## 目录结构

```text
agy-qqbot-bridge/
├── plugin.json                        # Antigravity 插件清单
├── hooks.json                         # Stop Hook 注册配置
├── LICENSE                            # MIT 开源许可证
├── README.md                          # 中文使用说明
├── docs/
│   └── qq-connection-guide.md         # QQ IP 白名单全放行配置、代理备选与排障手册
├── hooks/
│   └── on_stop.py                     # Antigravity Stop Hook 回调脚本
├── scripts/
│   ├── setup.ps1                      # 一键环境检测、部署与工作区模型初始化脚本
│   └── deploy.ps1                     # 源码同步部署至全局插件目录脚本
├── sidecars/qq-bridge/
│   ├── sidecar.json                   # Sidecar 参数与侧边栏 UI 定义
│   ├── main.py                        # QQ WebSocket 网关、本地 IPC 服务与任务协调器
│   ├── agy_client.py                  # Antigravity agentapi CLI 与模型锁定封装
│   ├── workspace_manager.py           # 跨工作区发现、安全文件/会话管理与 send-file CLI
│   ├── attachments.py                 # QQ 附件下载与缓存清理模块
│   ├── store.py                       # SQLite 会话、队列与跟进任务持久化
│   ├── web_ui.py                      # 内置中文侧边栏运维控制台
│   ├── i18n.py                        # 中文文案模板
│   ├── text_utils.py                  # 长消息分段与 URL 脱敏工具
│   └── requirements.txt               # Python 依赖（qq-botpy、aiohttp）
├── skills/qqbot-workspace-ops/
│   └── SKILL.md                       # 插件内置跨工作区管家技能说明
└── tests/                             # 单元测试套件（134 用例）
```

---

## 开发者测试与二次部署

```powershell
# 运行全部单元测试
python -m unittest discover -s tests -p "test_*.py" -v

# 仅同步最新源码到本机 Antigravity 全局插件目录（跳过重复 pip 安装）
pwsh -NoProfile -ExecutionPolicy Bypass -File .\scripts\deploy.ps1 -SkipPipInstall
```

---

## 免责声明与维护说明

1. **非官方项目声明**：本项目为作者 **Rinshinoki** 个人开发并开源的第三方社区插件，与 **Google / Antigravity** 以及 **Tencent（腾讯）/ QQ 开放平台** 不存在任何官方合作、隶属、授权或背书关系。文中提及的商标与产品名称均归其各自权利人所有。
2. **合规使用边界**：本项目仅面向**个人学习、研究及个人单 Bot 远程辅助操作本人桌面端 Antigravity** 场景。**严禁**将本项目用于商业 API 转售、多账号共享号池、绕过官方配额或访问控制、批量发送垃圾消息或任何违反当地法律法规及 Google / 腾讯服务条款的用途。因违规使用导致的账号受限、封禁或法律责任，均由使用者自行承担。
3. **本机安全与凭据责任**：Antigravity 桌面端可能具有读写本地文件与执行命令的权限。使用本插件（尤其是清空 QQ 开放平台 IP 白名单以支持动态 IP 直连）时，请务必严格配置 `allowed_openids` 仅允许本人可信账号，并妥善保管 `AppSecret`、本地 `ipc.json` 与日志，切勿公开上传任何凭据文件。
4. **无担保与兼容性说明**：本项目依据 [MIT License](./LICENSE) 按“**现状（AS IS）**”提供，不附带任何明示或暗示的担保。插件依赖 Antigravity 桌面端及 QQ 开放平台当前的接口与插件机制，上游更新可能导致部分或全部功能失效；作者不对因使用或无法使用本项目而产生的任何直接或间接损失（包括但不限于数据丢失、额度消耗异常、服务中断）承担任何责任。
5. **维护说明**：**本人不定期维护**本项目，不保证对 Issue / Pull Request 的回复与修复时效。欢迎有需要的开发者自行 Fork 按需定制。
