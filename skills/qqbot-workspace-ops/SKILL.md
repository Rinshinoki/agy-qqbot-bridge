---
name: qqbot-workspace-ops
description: >-
  跨工作区文件目录管理与 Antigravity 跨工作区会话管理技能。当用户通过 QQ 机器人或当前对话要求查看/管理其他工作区、
  新建本地项目目录并自动注册绑定新 Antigravity 工作区、读取/编辑/移动/新建其他工作区中的文件或文件夹、列出其他工作区的会话、
  读取其他会话进展、向其他会话发消息交流、或在指定工作区新建/重命名/归档/删除会话时触发。
---

# 跨工作区文件与会话管理指南（QQbot 管家模式）

本技能由 `agy-qqbot-bridge` 插件自带，使当前 Antigravity 会话（特别是 QQbot 主控会话）能够通过统一的本地工具安全管理本机**所有 Antigravity 工作区的文件目录与会话**。

## 一、定位管理工具

执行所有跨工作区操作时，优先调用插件内置的 `workspace_manager.py`（输出标准 UTF-8 JSON）：

```powershell
$WM = "$env:USERPROFILE\.gemini\config\plugins\agy-qqbot-bridge\sidecars\qq-bridge\workspace_manager.py"
python $WM <subcommand> [args...]
```

> 若在源码仓库内调试且全局插件未安装，可回退定位工作区内的 `agy-qqbot-bridge\sidecars\qq-bridge\workspace_manager.py`。

## 二、核心能力速查

### 1. 发现所有工作区、查看项目根目录与一键开新项目

```powershell
# 列出本机所有已注册的 Antigravity 工作区（含 project_id、名称、绑定目录、锁定模型）
python $WM workspaces

# 查看当前默认项目根目录（优先 QQ_PROJECTS_ROOT，其次默认工作区的父目录）
python $WM projects-root

# 一键创建纯空项目目录 + 注册绑定 Antigravity 工作区（默认不自动生成文件，交给首轮任务会话初始化）
python $WM create-project --name "<项目名>"

# 一键建项目并立即启动首轮任务会话（自动注册至 watched_tasks 交接闭环，支持指定模型或复杂度）
python $WM create-project --name "<项目名>" --complexity "medium" --prompt "<首轮任务说明>"

# 列出全部工作区最近会话，或按工作区名/项目ID/目录筛选
python $WM convs --limit 15
python $WM convs --workspace "MyProject" --limit 10

# 读取任意会话的最新进展与最近几轮对话（自动展开截断字段）
python $WM read-conv <conversation_id> --turns 4
```

> **新项目注册说明**：`create-project` 会先在默认项目根目录下创建纯空目录（不预置模板文件），然后优先探测官方接口、不可用时自动回退生成标准 `projects/<uuid>.json` 并立即校验可读性；若重复对同一目录调用则幂等复用已有绑定。用户在 QQ 中也可以直接发送 `/newproject <项目名> [首轮任务]`（别名 `/np`）一键触发。

### 2. 在其他工作区新建、交流与管理会话（自动挂入异步交接闭环）

```powershell
# 在目标工作区新建会话（默认自动注册至 watched_tasks；可加 --no-watch 关闭监听）
python $WM create-conv --workspace "<工作区名或路径>" --title "<标题>" --model "<模型或auto>" --complexity "<low|medium|high>" --prompt "<任务内容>"

# 向其他工作区已有会话发送消息/追问（默认自动刷新 watched_tasks 监听）
python $WM send-conv <conversation_id> --content "<要转达的指令或问题>"

# 查看/手动注册/移除 QQ 桥接中的跨工作区跟进任务
python $WM tasks
python $WM watch-task <conversation_id> --workspace "<工作区名>" --title "<标题>"
python $WM unwatch-task <编号或会话ID>

# 重命名、归档、置顶、加星
python $WM update-conv <conversation_id> --title "<新标题>"
python $WM update-conv <conversation_id> --archived true

# 永久删除会话（必须先获得用户明确确认，再带 --confirm 执行！）
python $WM delete-conv <conversation_id> --confirm
```

> **自动异步交接机制**：`create-conv` 与 `send-conv` 派出的任务默认进入 `watched_tasks`。任务跑完时，Stop Hook 会自动将结果摘要推送至 QQ，同时静默写入 QQbot 主控会话的交接缓存（用户下条消息自动带入，省额度且不二次刷屏）。用户也可在 QQ 中发送 `/tasks` 查看列表、`/attach <编号>` 临时直连追问、`/detach` 一键切回主控会话。

### 3. 安全跨工作区文件目录操作

```powershell
# 浏览其他工作区目录树
python $WM ls --workspace "<工作区名或路径>" --path "." --depth 2

# 读取文件
python $WM read-file --workspace "<工作区名或路径>" --path "src/app.py"

# 新建子目录
python $WM mkdir --workspace "<工作区名或路径>" --path "docs/specs"

# 写入文件（新建或空文件直接生效；覆盖非空文件需用户确认后加 --confirm）
python $WM write-file --workspace "<工作区名或路径>" --path "notes.md" --content "..."

# 移动/重命名文件或目录（支持跨工作区移动；若覆盖非空目标需确认后加 --confirm）
python $WM move-path --src-workspace "<源工作区>" --src-path "a.txt" --dst-workspace "<目标工作区>" --dst-path "docs/a.txt"

# 删除文件/目录（必须先获得用户明确确认，再带 --confirm 执行！）
python $WM delete-path --workspace "<工作区名>" --path "temp.txt" --confirm
```

> 对于小范围代码精确修改，定位到目标工作区的绝对路径后，也可以直接结合标准 `read_file` / `edit_file` 完成局部编辑；涉及删除或整文件覆盖时同样严格遵守下方分级安全护栏。

### 4. 按需发送文件/图片至 QQ 手机端（≤5MB Base64 直传）

```powershell
# 发送文件或图片（默认自动识别 image/file，发往最近活跃 C2C 会话）
python $WM send-file "<本地文件路径>" --caption "<可选说明>"

# 显式指定目标会话、媒体类型或展示文件名
python $WM send-file "<本地文件路径>" --qq-key "c2c:<openid>" --type auto --file-name "report.pdf" --caption "这是最新报告"
```

> **自主按需触发原则**：不要每生成一个文件就自动推送至 QQ；仅在用户明确要求发送，或交付关键报告/截图/压缩包能显著提升手机端体验时主动调用。当前 P0 单文件上限 **5MB**（超限会返回 `file_too_large` 与压缩建议），自动拦截 `.env`、`id_rsa`、`*.pem`、`*.key`、`ipc.json`、`bridge.db` 等敏感文件。

## 三、新建跨工作区会话的智能模型选择规则

当用户在其他工作区新建任务会话时，**不要默认锁死为 QQbot 工作区的模型**，按以下优先级决定模型：

1. **用户显式指定优先**：若用户指定了模型（如“用霓虹高”、“用氦中”、“用 Flash 低”），直接传入对应别名或规范 ID。
2. **自主评估任务复杂度**：若用户未指定模型，先根据任务难度自主选型，并在回复中说明所用模型及原因：
   - **轻度/简单查询/文档整理/单文件小改** (`--complexity low`) → `gemini-4-hydrogen-low`（氢低 / Flash 低）或 `gemini-helium-low`（氦轻）
   - **中度开发/多文件功能迭代/接口联调** (`--complexity medium`) → `gemini-helium-medium`（氦中）
   - **重度架构设计/复杂并发排错/深度重构** (`--complexity high`) → `gemini-4-neon-high`（霓虹高）
3. **尊重目标工作区声明**：若既未指定模型也未指定复杂度，且目标工作区存在 `.agy-qqbot.json`，自动继承目标工作区配置。

## 四、分级安全护栏（强制执行）

* **可直接执行（免二次确认）**：
  - 列出工作区、列出/读取会话进展、浏览目录、读取文件；
  - 新建目录、新建新文件、局部非破坏性编辑、向已有会话发消息、新建/重命名/归档/置顶会话。
* **必须先向用户复述并等待明确确认后才可带 `--confirm` 执行**：
  - **永久删除任何会话**（`delete-conv`）；
  - **删除任何文件或目录**（`delete-path`）；
  - **覆盖非空已有文件**（`write-file` / `move-path` 返回 `requires_confirmation: true` 时）。
* **复述格式要求**：明确列出【操作类型】、【目标工作区】、【精确文件路径或会话标题 + ID】，等待用户回复“确认”后再执行。

## 五、向 QQ 用户汇报规范

* 回复简洁清晰，尽量结构化分点，避免刷屏；
* 跨工作区新建或联系会话后，始终汇报：**工作区名称**、**会话标题与短 ID（前 8 位）**、**选用的模型**与当前状态，方便用户后续随时跟进。
