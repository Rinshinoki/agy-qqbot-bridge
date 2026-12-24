"""Chinese message templates for QQ Bot replies."""

from __future__ import annotations

MESSAGES: dict[str, str] = {
    "unauthorized": (
        "当前账号未授权。请在 Antigravity 插件侧边栏或 bridge.log 中复制你的 openid，"
        "并添加到 allowed_openids 后重试。"
    ),
    "ping_reply": "pong! Antigravity QQ 机器人桥接运行正常。",
    "new_reply": "已重置当前会话，下一条消息将开启新的 Antigravity 对话。",
    "queued": "上一条任务仍在处理中，已加入排队。",
    "queue_full": "排队消息已满，请等待当前任务完成后再发送。",
    "done_no_text": "任务已完成（无文本输出）。",
    "error_prefix": "执行出错：",
    "agy_dispatch_error": "调用本机 Antigravity 失败，请检查桌面端状态或查看 bridge.log。",
    "help_reply": (
        "Antigravity QQ 桥接指令列表：\n"
        "/help - 查看可用指令（支持 /h、/?）\n"
        "/ping - 检测桥接连通状态\n"
        "/status - 查看当前会话、工作目录与队列状态\n"
        "/ws [工作区名] - 查看全部 Antigravity 工作区，或查看指定工作区的最近会话\n"
        "/newproject <项目名> [首轮任务] - 创建空目录、注册绑定新工作区，并可选启动首轮任务（别名 /np）\n"
        "/tasks - 查看跨工作区跟进任务列表（别名 /t）\n"
        "/attach <编号或会话ID> - 临时直连跟进指定跨工作区任务会话\n"
        "/detach - 退出直连跟进，一键切回原 QQbot 主控会话\n"
        "/unwatch <编号或会话ID> - 移除/取消跟进指定任务\n"
        "/cd <目录路径> - 切换工作目录并重置 conversation_id\n"
        "/model [模型名] - 查看或切换当前 QQ 工作区锁定模型（如 1、氦轻、氢低、gemini-4-hydrogen-low、0）\n"
        "/clear - 清空排队消息并解除忙碌锁定（同 /unlock）\n"
        "/compact [保留重点] - 压缩当前上下文，下条消息将在新对话中继承摘要\n"
        "/new - 重置当前会话，下条消息开启新对话\n"
        "支持直接发送图片或文件附件，桥接会自动下载到本地工作区并交给 Antigravity 分析。"
    ),
    "status_reply": (
        "Antigravity QQ 桥接状态（v{version}）\n"
        "工作目录：{workspace}\n"
        "默认模型：{model}\n"
        "conversation_id：{conversation_id}\n"
        "运行状态：{state}\n"
        "排队消息：{queue_size}\n"
        "网络代理：{proxy}"
    ),
    "cd_usage": (
        "当前工作目录：{workspace}\n"
        "用法：/cd <本地目录路径>"
    ),
    "cd_not_found": "目录不存在：{path}",
    "cd_not_dir": "路径不是目录：{path}",
    "cd_not_allowed": (
        "拒绝切换工作目录：{path}\n"
        "该目录不在允许的根目录白名单（allowed_roots）范围内。如需放行，请在插件设置中配置 allowed_roots。"
    ),
    "cd_success": (
        "已切换工作目录为：{path}\n"
        "已重置 conversation_id 绑定，下一条消息将在此目录开启新对话。"
    ),
    "clear_reply": "已清空 {dropped} 条排队消息并解除忙碌锁定（保留当前 conversation_id 绑定）。",
    "progress_hint": "任务仍在处理中（已超过 {seconds} 秒），请稍候，完成后会自动回复你。",
    "task_timeout": "等待 Antigravity 响应超时（超过 {seconds} 秒），已自动解除会话忙碌状态，你可以重新发送消息。",
    "task_timeout_next": "等待 Antigravity 响应超时（超过 {seconds} 秒），已自动跳过当前任务并继续处理排队中的下一条消息。",
    "compact_no_session": "当前没有进行中的 Antigravity 对话，无需压缩。",
    "compact_session_missing": "原 Antigravity 对话已在桌面端被删除或失效，已自动解除旧绑定。直接发送消息即可开启新对话。",
    "compact_busy": "当前有任务正在执行中，请等待完成或先发送 /clear 后再执行 /compact。",
    "compact_started": "正在压缩当前对话上下文，请稍候...",
    "compact_done": "上下文压缩完成！已重置旧对话，下一条消息将在全新对话中自动继承以下摘要：\n\n{summary}",
    "compact_failed": "上下文压缩失败：{error}\n当前会话绑定保持不变。",
    "compact_empty_reply": "上下文压缩未生成有效摘要，当前会话绑定保持不变。",
    "compact_prompt": (
        "请将我们当前对话的上下文压缩为一份精炼的交接摘要，用于开启全新的对话继续工作。"
        "请严格使用中文、分点简明输出以下内容（不要调用外部工具，不要修改文件，总字数尽量控制在 600 字以内）：\n"
        "1. 当前目标与背景\n"
        "2. 已完成事项与关键结论\n"
        "3. 关键文件路径、接口契约或配置约定\n"
        "4. 待办事项与下一步入口{focus_section}"
    ),
    "compact_focus_section": "\n\n请特别重点保留以下信息：{focus}",
    "compact_context_prefix": "[前置上下文摘要 - 由上一轮 /compact 生成]\n{summary}\n\n[当前用户消息]\n{message}",
    "model_status": "当前工作区锁定模型：{model}\n用法：/model <编号/中文别名/模型ID>（如 1、氢低、氦轻、gemini-4-hydrogen-low、gemini-helium-low，或输入 /model 0 恢复跟随系统默认）",
    "model_updated": "已将当前 QQ 绑定工作区锁定模型切换为：{model}\n后续新建对话与消息将固定使用该模型，与其他工作区互不影响。",
    "attachment_default_prompt": "请查看并分析我发送的以下附件内容。",
    "attachment_all_failed": "附件下载失败，无法交给 Antigravity 处理：\n{errors}",
    "tasks_empty": (
        "当前没有正在跟进的跨工作区任务。\n"
        "当你通过 QQbot 在其他工作区新建或联系任务会话时，系统会自动加入跟进列表并在跑完时主动通知你。"
    ),
    "attach_usage": (
        "用法：/attach <任务编号或会话ID>\n"
        "示例：/attach 1 或 /attach 8f3a2c10\n"
        "发送 /tasks 可查看当前可跟进的任务编号。"
    ),
    "attach_not_found": "未找到匹配的跨工作区任务或会话：{ref}\n请先发送 /tasks 或 /ws <工作区名> 确认编号或会话 ID。",
    "attach_busy": "当前会话有任务正在处理中，请等待完成或先发送 /clear 后再执行 /attach。",
    "attach_success": (
        "已切入直连跟进模式：\n"
        "目标会话：{title} ({short_id})\n"
        "目标工作区：{workspace}\n"
        "你接下来的消息将直接发往该任务会话；随时发送 /detach 即可一键切回原 QQbot 主控会话。"
    ),
    "attach_missing_detached": (
        "当前直连的任务会话已在桌面端被删除或失效，已自动为你切回原 QQbot 主控会话。\n"
        "你可以直接继续对话，或发送 /tasks 查看其他跟进任务。"
    ),
    "detach_not_attached": "当前已处于 QQbot 主控会话模式，无需退出直连。",
    "detach_success": (
        "已退出直连跟进，切回原 QQbot 主控会话。\n"
        "工作目录：{workspace}\n"
        "主控 conversation_id：{conversation_id}"
    ),
    "unwatch_usage": "用法：/unwatch <任务编号或会话ID>（可先发 /tasks 查看编号）",
    "unwatch_not_found": "未找到匹配编号或会话 ID 的跟进任务：{ref}",
    "unwatch_success": "已取消跟进任务 #{task_id}：{title} ({short_id})",
    "compact_attached_blocked": "当前处于直连任务跟进模式，请先发送 /detach 切回主控会话后再执行 /compact。",
    "task_completed_push": (
        "[跨工作区任务完成 #{task_id}]\n"
        "工作区：{workspace}\n"
        "任务：{title} ({short_id})\n"
        "结果摘要：\n{summary}\n\n"
        "提示：摘要已自动记入主控会话上下文；如需直接追问该任务，发送 /attach {task_id}。"
    ),
    "task_failed_push": (
        "[跨工作区任务异常 #{task_id}]\n"
        "工作区：{workspace}\n"
        "任务：{title} ({short_id})\n"
        "错误信息：{summary}\n\n"
        "提示：如需直接排查该任务，发送 /attach {task_id}。"
    ),
    "task_recovered_push": (
        "[跨工作区任务兜底汇报 #{task_id}]\n"
        "工作区：{workspace}\n"
        "任务：{title} ({short_id})\n"
        "检测到该任务长时间未触发 Stop Hook，已从会话记录读取最新回复：\n{summary}\n\n"
        "提示：摘要已自动记入主控会话上下文；如需直接追问该任务，发送 /attach {task_id}。"
    ),
    "handoff_context_prefix": (
        "[跨工作区任务自动交接记录 - 以下外派任务已完成并已向用户推送摘要，请在后续对话中知晓]\n"
        "{notes}\n\n"
        "[当前用户消息]\n"
        "{message}"
    ),
    "auto_wake_prompt": (
        "[跨工作区任务自动唤醒 #{task_id} | 连续自动唤醒 {streak}/{max_streak}]\n"
        "工作区：{workspace}\n"
        "任务：{title} ({short_id})\n"
        "状态：{status_label}\n"
        "结果摘要：\n{summary}\n\n"
        "请根据上述子任务结果判断下一步动作（继续推进后续阶段、处理异常，或直接向用户汇报精简最终结论）。"
        "注意：本次为静默自动唤醒，子任务原始卡片未单独推送至 QQ，请你在最终回复中直接给出用户需要看到的简洁总结。"
    ),
    "auto_wake_circuit_open": (
        "[跨工作区任务{status_label} #{task_id} | 自动续跑已熔断]\n"
        "工作区：{workspace}\n"
        "任务：{title} ({short_id})\n"
        "已达到连续自动唤醒上限（{max_streak} 次），为防止循环消耗额度已暂停自动唤醒主控会话。\n"
        "结果摘要：\n{summary}\n\n"
        "提示：回复任意消息可重置自动唤醒计数并继续推进；如需直连排查，发送 /attach {task_id}。"
    ),
    "newproject_usage": (
        "用法：/newproject <项目名> [首轮任务说明]（别名 /np）\n"
        "示例：\n"
        "  /newproject my-app\n"
        "  /newproject my-app 帮我初始化 Python FastAPI 项目并写好 README\n"
        "  /newproject \"我的 新项目\" 规划目录结构\n"
        "当前项目根目录：{projects_root}"
    ),
    "newproject_failed": "创建新项目工作区失败：{error}",
}


def t(key: str, *_args: object, **kwargs: object) -> str:
    """Lookup a bot reply template and optionally format placeholders."""
    template = MESSAGES.get(key)
    if template is None:
        return key
    if kwargs:
        return template.format(**kwargs)
    return template
