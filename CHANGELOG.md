# Changelog

## v1.1.0 (2026-06-14)

### ✨ New Features
- **父子任务嵌套** — VTODO 支持 `RELATED-TO;RELTYPE=PARENT`，`add_todo`/`edit_todo` 新增 `parent_uid`
- **批量创建待办** — `batch_add_todos` 工具，一次性创建多条待办，某条失败不影响其他
- 待办列表树状缩进显示 (`└─`)

### 🔧 Refined
- 提醒时间限定为 9 个标准值 (0/5/15/30/60/120/1440/2880/10080)
- 移除不支持的响铃功能 (`ACTION:AUDIO`)
- 配置项 `auto_clean_days` 支持过期日程自动清理

## v1.0.0 (2026-06-14)

### 🎉 Initial Release

**日程（VEVENT）**
- `add_event` — 创建日程，支持重复规则、多次提醒、分类标签、状态
- `list_events` — 查询日程，支持时间范围、关键词、分类、状态筛选
- `edit_event` — 修改日程，按 UID 修改字段，未传字段保持原值
- `delete_event` — 删除日程，按 UID 删除
- `complete_event` — 标记日程为已完成（STATUS:CANCELLED）

**待办（VTODO）**
- `add_todo` — 创建待办，支持截止时间、优先级（1-9）、提醒
- `list_todos` — 查询待办，支持关键词、分类、状态筛选
- `edit_todo` — 修改待办，按 UID 修改字段
- `complete_todo` — 标记待办为已完成（STATUS:COMPLETED，记录完成时间）

**核心特性**
- 自然语言时间解析（dateparser，支持中文）
- iCalendar 标准格式生成与解析（RFC 5545）
- Radicale CalDAV 协议对接（PROPFIND / REPORT / PUT / DELETE / MKCALENDAR）
- 重复规则：支持 RRULE 和中文自然语言（每天/每周/每月15日等）
- 多次提醒：9 个标准提醒时间点（0/5/15/30/60/120/1440/2880/10080 分钟）
- 分类标签（CATEGORIES）
- 过期日程自动清理（可配置天数，后台定时任务）
- 日历 URL 自动发现（带用户名前缀/无前缀双路径尝试）
- 优雅降级：Radicale 不可达时返回本地 ICS 数据
