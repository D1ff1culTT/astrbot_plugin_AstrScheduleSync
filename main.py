import uuid
import asyncio
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
from typing import Optional, List, Dict

import dateparser
import requests
from requests.auth import HTTPBasicAuth

from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.star import Context, Star, register
from astrbot.api import logger


# ── 提醒时间：仅允许以下值（分钟）─────────────────────────────────────

_ALLOWED_REMINDERS = [0, 5, 15, 30, 60, 120, 1440, 2880, 10080]

# ── 重复规则：自然语言 → RRULE ──────────────────────────────────────

_RRULE_PATTERNS = [
    (re.compile(r"^每天$"), "FREQ=DAILY"),
    (re.compile(r"^每周$"), "FREQ=WEEKLY"),
    (re.compile(r"^每月$"), "FREQ=MONTHLY"),
    (re.compile(r"^每年$"), "FREQ=YEARLY"),
    (re.compile(r"^每个工作日$"), "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR"),
    (re.compile(r"^每周末$"), "FREQ=WEEKLY;BYDAY=SA,SU"),
    (re.compile(r"^每周([一二三四五六七日天])$"), "_weekday"),
    (re.compile(r"^每月(\d{1,2})[号日]$"), "_monthday"),
    (re.compile(r"^每年(\d{1,2})月(\d{1,2})[号日]$"), "_yearday"),
]

_WEEKDAY_MAP = {
    "一": "MO", "二": "TU", "三": "WE", "四": "TH",
    "五": "FR", "六": "SA", "日": "SU", "天": "SU",
}


def _parse_recurrence(text: str) -> Optional[str]:
    """将自然语言重复描述转为 iCalendar RRULE；已是 RRULE 则直接返回。"""
    if not text or not text.strip():
        return None
    text = text.strip()
    # 如果已经是 RRULE 格式（以 FREQ= 开头）
    if text.upper().startswith("FREQ="):
        return text.upper()
    # 尝试匹配自然语言
    for pattern, rrule in _RRULE_PATTERNS:
        m = pattern.match(text)
        if not m:
            continue
        if rrule == "_weekday":
            day = _WEEKDAY_MAP.get(m.group(1))
            return f"FREQ=WEEKLY;BYDAY={day}" if day else None
        if rrule == "_monthday":
            return f"FREQ=MONTHLY;BYMONTHDAY={m.group(1)}"
        if rrule == "_yearday":
            return f"FREQ=YEARLY;BYMONTH={m.group(1)};BYMONTHDAY={m.group(2)}"
        return rrule
    return None


# ── ICS 简易解析器 ──────────────────────────────────────────────────

def _parse_ics_events(ics_text: str) -> List[Dict]:
    """从 ICS 文本中提取所有 VEVENT 和 VTODO 的基本信息。"""
    events = []
    # 按 VEVENT 或 VTODO 切分
    blocks = re.split(r"BEGIN:(VEVENT|VTODO)\s*\r?\n", ics_text, flags=re.IGNORECASE)
    # blocks 现在交替为 [component_type, content, ...]
    for i in range(1, len(blocks), 2):
        comp_type = blocks[i].upper()
        block = blocks[i + 1] if i + 1 < len(blocks) else ""
        if f"END:{comp_type}" not in block.upper():
            continue
        block = re.split(rf"END:{comp_type}", block, flags=re.IGNORECASE)[0]
        evt = {"_type": "VTODO" if comp_type == "VTODO" else "VEVENT"}
        for line in block.strip().splitlines():
            line = line.strip()
            if not line or ":" not in line:
                continue
            key, _, val = line.partition(":")
            key = key.upper().split(";")[0]
            val = _unescape_ics(val)
            if key == "UID":
                evt["uid"] = val
            elif key == "SUMMARY":
                evt["summary"] = val
            elif key == "DTSTART":
                evt["dtstart"] = val
            elif key == "DTEND" or key == "DUE":
                evt["dtend" if comp_type == "VEVENT" else "due"] = val
            elif key == "DESCRIPTION":
                evt["description"] = val
            elif key == "LOCATION":
                evt["location"] = val
            elif key == "RRULE":
                evt["rrule"] = val
            elif key == "CATEGORIES":
                evt["categories"] = [c.strip() for c in val.split(",") if c.strip()]
            elif key == "STATUS":
                evt["status"] = val.upper()
            elif key == "PRIORITY":
                try:
                    evt["priority"] = int(val)
                except ValueError:
                    pass
            elif key == "COMPLETED":
                evt["completed"] = val
            elif key == "RELATED-TO":
                evt["parent_uid"] = val.split(";")[-1].strip()  # 可能带 RELTYPE 参数
        if evt.get("uid"):
            events.append(evt)
    return events


def _parse_single_event(ics_text: str) -> Optional[Dict]:
    """从单事件 ICS 文本中提取信息。"""
    events = _parse_ics_events(ics_text)
    return events[0] if events else None


def _unescape_ics(text: str) -> str:
    """反转义 ICS 文本。"""
    return text.replace("\\n", "\n").replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\")


def _escape_ics_text(text: str) -> str:
    """转义 ICS 文本字段。"""
    if not text:
        return text
    text = text.replace("\\", "\\\\")
    text = text.replace(";", "\\;")
    text = text.replace(",", "\\,")
    text = text.replace("\n", "\\n")
    return text


def _format_dt_display(dt_str: str) -> str:
    """将 ICS 时间字符串转为可读格式。"""
    if not dt_str:
        return "?"
    # 20240601T150000Z or 20240601T150000
    try:
        has_tz = dt_str.endswith("Z")
        clean = dt_str.rstrip("Z")
        if len(clean) >= 15:
            dt = datetime.strptime(clean[:15], "%Y%m%dT%H%M%S")
            tz_suffix = " UTC" if has_tz else ""
            return dt.strftime("%Y-%m-%d %H:%M") + tz_suffix
        elif len(clean) >= 8:
            dt = datetime.strptime(clean[:8], "%Y%m%d")
            return dt.strftime("%Y-%m-%d（全天）")
    except ValueError:
        pass
    return dt_str


# ── 插件主体 ────────────────────────────────────────────────────────

@register("AstrScheduleSync", "YourName", "让 Agent 创建/查询/修改/删除日历事件，同步到 Radicale CalDAV 服务器", "1.1.0")
class AstrScheduleSync(Star):
    def __init__(self, context: Context, config: dict = None):
        super().__init__(context)
        self.config = config or {}
        self._connected = False
        self._calendar_url = None  # 缓存已解析的日历 URL

    async def initialize(self):
        """异步初始化——检测 Radicale 服务器是否可达。"""
        url = self.config.get("radicale_url", "")
        username = self.config.get("radicale_username", "")
        password = self.config.get("radicale_password", "")

        if not url:
            logger.warning("AstrScheduleSync: 未配置 Radicale 服务器地址，日程上传功能不可用。")
            return

        self._radicale_url = url.rstrip("/")
        self._username = username
        self._password = password
        self._calendar_name = self.config.get("calendar_name", "AstrBot日程")
        self._default_duration = int(self.config.get("default_duration_hours", 1))
        self._auth = HTTPBasicAuth(username, password) if username else None

        try:
            resp = await asyncio.to_thread(
                lambda: requests.get(self._radicale_url, auth=self._auth, timeout=10)
            )
            resp.raise_for_status()
            self._connected = True
            logger.info(f"AstrScheduleSync: 成功连接到 Radicale ({self._radicale_url})")
        except Exception as e:
            self._connected = False
            logger.warning(f"AstrScheduleSync: 无法连接到 Radicale ({self._radicale_url}): {e}")

        # 启动过期日程自动清理（如已配置）
        self._auto_clean_days = int(self.config.get("auto_clean_days", 0))
        if self._connected and self._auto_clean_days > 0:
            self._clean_task = asyncio.create_task(self._auto_clean_loop())
        else:
            self._clean_task = None

    # ═══════════════════════════════════════════════════════════════
    # 工具 1: add_event — 创建日程
    # ═══════════════════════════════════════════════════════════════

    @filter.llm_tool(name="add_event")
    async def add_event(
        self,
        event: AstrMessageEvent,
        summary: str,
        start_time: str,
        end_time: str = None,
        description: str = None,
        location: str = None,
        recurrence: str = None,
        reminder_minutes = None,
        categories = None,
        status: str = None,
    ):
        """向用户的日历中添加一个日程事件。支持重复日程、多次提醒、分类标签和状态。当用户要求安排日程、创建提醒、设置会议时调用。

        Args:
            summary(string): 日程标题或内容，例如"开会"、"与张三的午餐"
            start_time(string): 起始时间，支持自然语言如"明天下午3点""下周五19:00""2024-06-01 14:00"
            end_time(string): 结束时间，可选。未提供则默认为开始时间后1小时
            description(string): 详细描述，可选
            location(string): 地点，例如"会议室A"，可选
            recurrence(string): 重复规则，可选。支持RRULE格式如"FREQ=WEEKLY;BYDAY=MO"或自然语言如"每天""每周""每个工作日""每周三""每月15日"
            reminder_minutes(int): 提前提醒时间（分钟），可选。只能从 [0, 5, 15, 30, 60, 120, 1440, 2880, 10080] 中选择（0=事件发生时, 5=5分钟前, 15=15分钟前, 30=30分钟前, 60=1小时前, 120=2小时前, 1440=1天前, 2880=2天前, 10080=1周前）。也支持传入数组如[30,60]实现多次提醒
            categories(string): 分类标签，可选。如"工作"或多个以逗号分隔如"工作,重要"
            status(string): 日程状态，可选。默认为CONFIRMED。可选值：CONFIRMED（已确认）、TENTATIVE（待定）、CANCELLED（已取消/已完成）
        """
        dur = getattr(self, "_default_duration", 1)

        dt_start = dateparser.parse(start_time, languages=["zh"])
        if dt_start is None:
            return f"❌ 无法解析开始时间「{start_time}」，请提供更明确的时间如「明天下午3点」。"
        if end_time:
            dt_end = dateparser.parse(end_time, languages=["zh"])
            if dt_end is None:
                return f"❌ 无法解析结束时间「{end_time}」。"
        else:
            dt_end = dt_start + timedelta(hours=dur)
        if dt_start >= dt_end:
            return "❌ 开始时间必须早于结束时间。"

        # 解析重复规则
        rrule = _parse_recurrence(recurrence) if recurrence else None
        if recurrence and not rrule:
            return f"❌ 无法解析重复规则「{recurrence}」，请使用 RRULE 格式（如 FREQ=WEEKLY;BYDAY=MO）或自然语言（每天/每周/每月15日）。"

        event_uid = f"{uuid.uuid4()}@astrbot-schedule"
        ics_data = self._generate_ics(
            summary, dt_start, dt_end, description, location,
            rrule=rrule, reminder_minutes=reminder_minutes,
            categories=categories, status=status, uid=event_uid,
        )
        result_msg = await self._upload_event(ics_data, summary, event_uid)
        return result_msg

    # ═══════════════════════════════════════════════════════════════
    # 工具 2: list_events — 查询日程
    # ═══════════════════════════════════════════════════════════════

    @filter.llm_tool(name="list_events")
    async def list_events(
        self,
        event: AstrMessageEvent,
        start_time: str = None,
        end_time: str = None,
        keyword: str = None,
        category: str = None,
        status: str = None,
        include_completed: bool = True,
        limit: int = 10,
    ):
        """查询日历中的已有日程。支持按时间、关键词、分类、状态筛选。

        Args:
            start_time(string): 查询起始时间，可选。默认为今天。支持自然语言
            end_time(string): 查询截止时间，可选。默认为起始时间后7天
            keyword(string): 按标题关键词搜索，可选
            category(string): 按分类标签筛选，可选。如"工作"
            status(string): 按状态筛选，可选。CONFIRMED/TENTATIVE/CANCELLED
            include_completed(bool): 是否包含已完成日程，默认True。设为False可隐藏已完成
            limit(int): 最多返回条数，默认10
        """
        if not getattr(self, "_connected", False):
            return "⚠️ 未连接到 Radicale 服务器，无法查询日程。"

        now = datetime.now()
        if start_time:
            dt_start = dateparser.parse(start_time, languages=["zh"])
            if dt_start is None:
                return f"❌ 无法解析起始时间「{start_time}」。"
        else:
            dt_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

        if end_time:
            dt_end = dateparser.parse(end_time, languages=["zh"])
            if dt_end is None:
                return f"❌ 无法解析截止时间「{end_time}」。"
        else:
            dt_end = dt_start + timedelta(days=7)

        if dt_start >= dt_end:
            return "❌ 起始时间必须早于截止时间。"

        try:
            cal_url = await self._resolve_calendar_url()
            ics_text = await self._query_calendar(cal_url, dt_start, dt_end, component="VEVENT")
            all_events = _parse_ics_events(ics_text)

            # 关键词过滤
            if keyword:
                kw = keyword.lower()
                all_events = [
                    e for e in all_events
                    if kw in (e.get("summary") or "").lower()
                ]

            # 分类过滤
            if category:
                cat_lower = category.lower()
                all_events = [
                    e for e in all_events
                    if any(cat_lower in c.lower() for c in (e.get("categories") or []))
                ]

            # 状态过滤
            if status:
                st = status.upper()
                all_events = [
                    e for e in all_events
                    if (e.get("status") or "CONFIRMED") == st
                ]

            # 已完成的过滤
            if not include_completed:
                all_events = [
                    e for e in all_events
                    if (e.get("status") or "CONFIRMED") != "CANCELLED"
                ]

            # 截取
            total = len(all_events)
            events = all_events[:limit]

            if not events:
                range_str = f"{dt_start.strftime('%m/%d')} – {dt_end.strftime('%m/%d')}"
                kw_str = f"，关键词「{keyword}」" if keyword else ""
                return f"📅 {range_str}{kw_str} 没有找到日程。"

            lines = [f"📅 找到 {total} 条日程（显示前 {len(events)} 条）："]
            for i, evt in enumerate(events, 1):
                lines.append(self._format_event_line(i, evt))
            return "\n".join(lines)
        except Exception as e:
            logger.error(f"AstrScheduleSync: 查询日程失败: {e}")
            return f"❌ 查询日程失败: {e}"

    # ═══════════════════════════════════════════════════════════════
    # 工具 3: edit_event — 修改日程
    # ═══════════════════════════════════════════════════════════════

    @filter.llm_tool(name="edit_event")
    async def edit_event(
        self,
        event: AstrMessageEvent,
        event_uid: str,
        summary: str = None,
        start_time: str = None,
        end_time: str = None,
        description: str = None,
        location: str = None,
        recurrence: str = None,
        reminder_minutes = None,
        categories = None,
        status: str = None,
    ):
        """修改日历中已存在的日程。只需提供要修改的字段，未提供的字段保持不变。修改前会先获取现有日程信息。

        Args:
            event_uid(string): 日程的唯一标识符（UID），可通过 list_events 查询获得
            summary(string): 新标题，可选
            start_time(string): 新起始时间，可选
            end_time(string): 新结束时间，可选
            description(string): 新描述，可选
            location(string): 新地点，可选
            recurrence(string): 新重复规则，可选。传空字符串可清除重复规则
            reminder_minutes(int): 新提醒时间(分钟)，可选。只能从 [0,5,15,30,60,120,1440,2880,10080] 中选择。单个值或数组。传0可清除所有提醒
            categories(string): 新分类标签，可选。如"工作"或"工作,重要"。传空字符串可清除
            status(string): 新状态，可选。CONFIRMED/TENTATIVE/CANCELLED
        """
        if not getattr(self, "_connected", False):
            return "⚠️ 未连接到 Radicale 服务器，无法修改日程。"

        # 1. 获取现有事件
        try:
            cal_url = await self._resolve_calendar_url()
            event_url = f"{cal_url}{event_uid}.ics"
            existing_ics = await self._fetch_event_ics(event_url)
        except Exception as e:
            return f"❌ 找不到日程 UID={event_uid}: {e}"

        existing = _parse_single_event(existing_ics)
        if not existing:
            return f"❌ 无法解析日程 UID={event_uid} 的数据。"

        # 2. 解析新值
        default_dur = getattr(self, "_default_duration", 1)
        dt_start = dateparser.parse(start_time, languages=["zh"]) if start_time else None
        dt_end = dateparser.parse(end_time, languages=["zh"]) if end_time else None

        # 如果只修改开始时间，结束时间按原时长顺延
        if dt_start and not dt_end:
            old_start = existing.get("dtstart", "")
            old_end = existing.get("dtend", "")
            old_dur = default_dur
            try:
                os_dt = datetime.strptime(old_start.rstrip("Z")[:15], "%Y%m%dT%H%M%S")
                oe_dt = datetime.strptime(old_end.rstrip("Z")[:15], "%Y%m%dT%H%M%S")
                old_dur = max(0.5, (oe_dt - os_dt).total_seconds() / 3600)
            except Exception:
                pass
            dt_end = dt_start + timedelta(hours=old_dur)

        # 3. 合并修改
        new_summary = summary if summary is not None else existing.get("summary")
        new_desc = description if description is not None else existing.get("description")
        new_loc = location if location is not None else existing.get("location")
        new_rrule = None
        if recurrence is not None:
            if recurrence.strip() == "":
                new_rrule = None  # 清除
            else:
                new_rrule = _parse_recurrence(recurrence)
                if not new_rrule:
                    return f"❌ 无法解析重复规则「{recurrence}」。"
        else:
            new_rrule = existing.get("rrule")
        new_reminder = reminder_minutes if reminder_minutes is not None else None
        new_categories = categories if categories is not None else existing.get("categories")
        new_status = status if status is not None else existing.get("status")

        # 如果是第一次修改且未指定 reminder，尝试保留原有提醒
        if new_reminder is None:
            alarms = re.findall(r"TRIGGER:-PT(\d+)M", existing_ics, re.IGNORECASE)
            if alarms:
                # 保留原有多个提醒
                new_reminder = [int(m) for m in alarms] if len(alarms) > 1 else int(alarms[0])

        # 4. 生成新 ICS 并上传
        ics_data = self._generate_ics(
            new_summary,
            dt_start or self._parse_dt_from_ics(existing.get("dtstart", "")),
            dt_end or self._parse_dt_from_ics(existing.get("dtend", "")),
            new_desc,
            new_loc,
            rrule=new_rrule,
            reminder_minutes=new_reminder,
            categories=new_categories,
            status=new_status,
            uid=event_uid,
        )

        try:
            await self._put_event(event_url, ics_data)
            logger.info(f"AstrScheduleSync: 已更新日程 UID={event_uid}")
            return f"✅ 日程「{new_summary}」(UID={event_uid}) 已更新。"
        except Exception as e:
            logger.error(f"AstrScheduleSync: 更新日程失败: {e}")
            return f"❌ 更新日程失败: {e}"

    # ═══════════════════════════════════════════════════════════════
    # 工具 4: delete_event — 删除日程
    # ═══════════════════════════════════════════════════════════════

    @filter.llm_tool(name="delete_event")
    async def delete_event(
        self,
        event: AstrMessageEvent,
        event_uid: str,
    ):
        """从日历中删除一个日程。

        Args:
            event_uid(string): 要删除的日程唯一标识符（UID），可通过 list_events 查询获得
        """
        if not getattr(self, "_connected", False):
            return "⚠️ 未连接到 Radicale 服务器，无法删除日程。"

        try:
            cal_url = await self._resolve_calendar_url()
            event_url = f"{cal_url}{event_uid}.ics"

            def _delete():
                resp = requests.delete(event_url, auth=self._auth, timeout=30)
                resp.raise_for_status()

            await asyncio.to_thread(_delete)
            logger.info(f"AstrScheduleSync: 已删除日程 UID={event_uid}")
            return f"✅ 日程 (UID={event_uid}) 已删除。"
        except Exception as e:
            logger.error(f"AstrScheduleSync: 删除日程失败: {e}")
            return f"❌ 删除日程失败: {e}。请确认 UID 正确（可通过 list_events 查询）。"

    # ═══════════════════════════════════════════════════════════════
    # 工具 5: complete_event — 标记完成
    # ═══════════════════════════════════════════════════════════════

    @filter.llm_tool(name="complete_event")
    async def complete_event(
        self,
        event: AstrMessageEvent,
        event_uid: str,
    ):
        """将日程标记为已完成/已取消（设置 STATUS:CANCELLED）。

        Args:
            event_uid(string): 日程的唯一标识符（UID），可通过 list_events 查询获得
        """
        if not getattr(self, "_connected", False):
            return "⚠️ 未连接到 Radicale 服务器，无法修改日程。"

        try:
            cal_url = await self._resolve_calendar_url()
            event_url = f"{cal_url}{event_uid}.ics"
            existing_ics = await self._fetch_event_ics(event_url)
        except Exception as e:
            return f"❌ 找不到日程 UID={event_uid}: {e}"

        existing = _parse_single_event(existing_ics)
        if not existing:
            return f"❌ 无法解析日程 UID={event_uid}。"

        # 在原有 ICS 基础上替换 STATUS
        if re.search(r"^STATUS:", existing_ics, re.IGNORECASE | re.MULTILINE):
            new_ics = re.sub(
                r"^STATUS:.*$", "STATUS:CANCELLED",
                existing_ics, flags=re.IGNORECASE | re.MULTILINE
            )
        else:
            new_ics = existing_ics.replace(
                "END:VEVENT", "STATUS:CANCELLED\r\nEND:VEVENT"
            )

        try:
            await self._put_event(event_url, new_ics)
            summary = existing.get("summary", "?")
            logger.info(f"AstrScheduleSync: 已标记完成 UID={event_uid}")
            return f"✅ 日程「{summary}」(UID={event_uid}) 已标记为已完成。"
        except Exception as e:
            logger.error(f"AstrScheduleSync: 标记完成失败: {e}")
            return f"❌ 标记完成失败: {e}"

    # ═══════════════════════════════════════════════════════════════
    # 工具 6: add_todo — 创建待办
    # ═══════════════════════════════════════════════════════════════

    @filter.llm_tool(name="add_todo")
    async def add_todo(
        self,
        event: AstrMessageEvent,
        summary: str,
        due: str = None,
        start_time: str = None,
        description: str = None,
        categories: str = None,
        priority: int = None,
        reminder_minutes = None,
        parent_uid: str = None,
    ):
        """向用户的日历中添加一个待办事项（VTODO）。支持父子任务嵌套。当用户说要"添加待办""记一个任务""提醒我XXX"时调用。

        Args:
            summary(string): 待办标题或内容，例如"买牛奶"、"提交报告"
            due(string): 截止时间，支持自然语言，可选。如"明天下午5点"
            start_time(string): 计划开始时间，可选
            description(string): 详细描述，可选
            categories(string): 分类标签，可选。如"个人"或"工作,重要"
            priority(int): 优先级1-9，可选。1=最高，5=中等，9=最低
            reminder_minutes(int): 提前提醒时间，可选。只能从 [0,5,15,30,60,120,1440,2880,10080] 中选择，支持数组
            parent_uid(string): 父任务UID，可选。传入后该待办将成为指定父任务的子任务
        """
        if not getattr(self, "_connected", False):
            return "⚠️ 未连接到 Radicale 服务器，无法创建待办。"

        dt_due = dateparser.parse(due, languages=["zh"]) if due else None
        if due and not dt_due:
            return f"❌ 无法解析截止时间「{due}」。"
        dt_start = dateparser.parse(start_time, languages=["zh"]) if start_time else None
        if start_time and not dt_start:
            return f"❌ 无法解析开始时间「{start_time}」。"
        if dt_start and dt_due and dt_start >= dt_due:
            return "❌ 开始时间必须早于截止时间。"

        todo_uid = f"{uuid.uuid4()}@astrbot-todo"
        ics_data = self._generate_vtodo(
            summary, due=dt_due, dtstart=dt_start,
            description=description, categories=categories,
            priority=priority, reminder_minutes=reminder_minutes,
            parent_uid=parent_uid, uid=todo_uid,
        )

        try:
            cal_url = await self._resolve_calendar_url()
            event_url = f"{cal_url}{todo_uid}.ics"
            await self._put_event(event_url, ics_data)
            due_str = f"，截止 {_format_dt_display(dt_due.strftime('%Y%m%dT%H%M%S'))}" if dt_due else ""
            prio_str = f"，优先级 P{priority}" if priority else ""
            logger.info(f"AstrScheduleSync: 已创建待办「{summary}」")
            return f"✅ 待办「{summary}」已创建{prio_str}{due_str}。UID: `{todo_uid}`"
        except Exception as e:
            logger.error(f"AstrScheduleSync: 创建待办失败: {e}")
            return f"❌ 创建待办失败: {e}\nUID: `{todo_uid}`"

    # ═══════════════════════════════════════════════════════════════
    # 工具 7: list_todos — 查询待办
    # ═══════════════════════════════════════════════════════════════

    @filter.llm_tool(name="list_todos")
    async def list_todos(
        self,
        event: AstrMessageEvent,
        keyword: str = None,
        category: str = None,
        status: str = None,
        include_completed: bool = False,
        limit: int = 10,
    ):
        """查询日历中的待办事项。

        Args:
            keyword(string): 按标题关键词搜索，可选
            category(string): 按分类标签筛选，可选。如"工作"
            status(string): 按状态筛选，可选。NEEDS-ACTION（待处理）/IN-PROCESS（进行中）/COMPLETED（已完成）/CANCELLED（已取消）
            include_completed(bool): 是否包含已完成，默认False（仅显示未完成的）
            limit(int): 最多返回条数，默认10
        """
        if not getattr(self, "_connected", False):
            return "⚠️ 未连接到 Radicale 服务器，无法查询待办。"

        try:
            cal_url = await self._resolve_calendar_url()
            # 查询大范围时间（过去1年 → 未来1年）
            now = datetime.now()
            dt_from = now - timedelta(days=365)
            dt_to = now + timedelta(days=365)
            ics_text = await self._query_calendar(cal_url, dt_from, dt_to, component="VTODO")
            all_items = [e for e in _parse_ics_events(ics_text) if e.get("_type") == "VTODO"]

            if keyword:
                kw = keyword.lower()
                all_items = [e for e in all_items if kw in (e.get("summary") or "").lower()]
            if category:
                cl = category.lower()
                all_items = [e for e in all_items if any(cl in c.lower() for c in (e.get("categories") or []))]
            if status:
                st = status.upper()
                all_items = [e for e in all_items if (e.get("status") or "NEEDS-ACTION") == st]
            if not include_completed:
                all_items = [e for e in all_items if (e.get("status") or "NEEDS-ACTION") not in ("COMPLETED", "CANCELLED")]

            total = len(all_items)
            if not all_items:
                return "📋 没有找到待办事项。"

            # 构建父子树：父任务排前面，子任务紧随其后缩进
            uid_set = {e.get("uid") for e in all_items}
            parents = [e for e in all_items if e.get("parent_uid") not in uid_set]
            # 确保所有项都被包含（处理孤立 parent_uid）
            seen = {e.get("uid") for e in parents}
            for e in all_items:
                if e.get("uid") not in seen:
                    parents.append(e)

            def _render_tree(nodes, indent=0, counter=[0]):
                result = []
                for node in nodes:
                    if counter[0] >= limit:
                        break
                    counter[0] += 1
                    prefix = "   " * indent + ("└─ " if indent > 0 else "")
                    line = self._format_event_line(counter[0], node, prefix=prefix)
                    result.append(line)
                    children = [e for e in all_items if e.get("parent_uid") == node.get("uid")]
                    if children:
                        result.extend(_render_tree(children, indent + 1, counter))
                return result

            lines = [f"📋 共 {total} 条待办（显示前 {min(limit, total)} 条）："]
            lines.extend(_render_tree(parents))
            return "\n".join(lines)
        except Exception as e:
            logger.error(f"AstrScheduleSync: 查询待办失败: {e}")
            return f"❌ 查询待办失败: {e}"

    # ═══════════════════════════════════════════════════════════════
    # 工具 8: edit_todo — 修改待办
    # ═══════════════════════════════════════════════════════════════

    @filter.llm_tool(name="edit_todo")
    async def edit_todo(
        self,
        event: AstrMessageEvent,
        todo_uid: str,
        summary: str = None,
        due: str = None,
        start_time: str = None,
        description: str = None,
        categories: str = None,
        priority: int = None,
        status: str = None,
        reminder_minutes = None,
        parent_uid: str = None,
    ):
        """修改日历中已存在的待办事项。

        Args:
            todo_uid(string): 待办的UID，通过 list_todos 查询获得
            summary(string): 新标题，可选
            due(string): 新截止时间，可选
            start_time(string): 新开始时间，可选
            description(string): 新描述，可选
            categories(string): 新分类标签，可选
            priority(int): 新优先级1-9，可选
            status(string): 新状态，可选。NEEDS-ACTION/IN-PROCESS/COMPLETED/CANCELLED
            reminder_minutes(int): 新提醒时间，可选
            parent_uid(string): 新父任务UID，可选。传空字符串可取消父子关系
        """
        if not getattr(self, "_connected", False):
            return "⚠️ 未连接到 Radicale 服务器，无法修改待办。"

        try:
            cal_url = await self._resolve_calendar_url()
            todo_url = f"{cal_url}{todo_uid}.ics"
            existing_ics = await self._fetch_event_ics(todo_url)
        except Exception as e:
            return f"❌ 找不到待办 UID={todo_uid}: {e}"

        existing = _parse_single_event(existing_ics)
        if not existing:
            return f"❌ 无法解析待办 UID={todo_uid}。"

        dt_due = dateparser.parse(due, languages=["zh"]) if due else None
        dt_start = dateparser.parse(start_time, languages=["zh"]) if start_time else None

        new_summary = summary if summary is not None else existing.get("summary")
        new_desc = description if description is not None else existing.get("description")
        new_cats = categories if categories is not None else existing.get("categories")
        new_priority = priority if priority is not None else existing.get("priority")
        new_status = status if status is not None else existing.get("status")
        new_reminder = reminder_minutes if reminder_minutes is not None else None
        # parent_uid: 显式传入 → 使用（空字符串=清除）；未传 → 保留原有
        if parent_uid is not None:
            new_parent = parent_uid if parent_uid.strip() else None
        else:
            new_parent = existing.get("parent_uid")

        if new_reminder is None:
            alarms = re.findall(r"TRIGGER:-PT(\d+)M", existing_ics, re.IGNORECASE)
            if alarms:
                new_reminder = [int(m) for m in alarms] if len(alarms) > 1 else int(alarms[0])

        ics_data = self._generate_vtodo(
            new_summary,
            due=dt_due or (self._parse_dt_from_ics(existing.get("due", "")) if existing.get("due") else None),
            dtstart=dt_start or (self._parse_dt_from_ics(existing.get("dtstart", "")) if existing.get("dtstart") else None),
            description=new_desc,
            categories=new_cats,
            priority=new_priority,
            status=new_status,
            reminder_minutes=new_reminder,
            parent_uid=new_parent,
            uid=todo_uid,
        )

        try:
            await self._put_event(todo_url, ics_data)
            logger.info(f"AstrScheduleSync: 已更新待办 UID={todo_uid}")
            return f"✅ 待办「{new_summary}」(UID={todo_uid}) 已更新。"
        except Exception as e:
            logger.error(f"AstrScheduleSync: 更新待办失败: {e}")
            return f"❌ 更新待办失败: {e}"

    # ═══════════════════════════════════════════════════════════════
    # 工具 9: complete_todo — 完成待办
    # ═══════════════════════════════════════════════════════════════

    @filter.llm_tool(name="complete_todo")
    async def complete_todo(
        self,
        event: AstrMessageEvent,
        todo_uid: str,
    ):
        """将待办事项标记为已完成。

        Args:
            todo_uid(string): 待办的UID，通过 list_todos 查询获得
        """
        if not getattr(self, "_connected", False):
            return "⚠️ 未连接到 Radicale 服务器，无法修改待办。"

        try:
            cal_url = await self._resolve_calendar_url()
            todo_url = f"{cal_url}{todo_uid}.ics"
            existing_ics = await self._fetch_event_ics(todo_url)
        except Exception as e:
            return f"❌ 找不到待办 UID={todo_uid}: {e}"

        existing = _parse_single_event(existing_ics)
        if not existing:
            return f"❌ 无法解析待办 UID={todo_uid}。"

        # 替换状态并添加完成时间
        completed_dt = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        if re.search(r"^STATUS:", existing_ics, re.IGNORECASE | re.MULTILINE):
            new_ics = re.sub(
                r"^STATUS:.*$", "STATUS:COMPLETED",
                existing_ics, flags=re.IGNORECASE | re.MULTILINE
            )
        else:
            new_ics = existing_ics.replace(
                "END:VTODO", "STATUS:COMPLETED\r\nEND:VTODO"
            )

        # 添加 COMPLETED 时间戳
        if re.search(r"^COMPLETED:", new_ics, re.IGNORECASE | re.MULTILINE):
            new_ics = re.sub(
                r"^COMPLETED:.*$", f"COMPLETED:{completed_dt}",
                new_ics, flags=re.IGNORECASE | re.MULTILINE
            )
        else:
            new_ics = new_ics.replace(
                "END:VTODO", f"COMPLETED:{completed_dt}\r\nEND:VTODO"
            )

        try:
            await self._put_event(todo_url, new_ics)
            summary = existing.get("summary", "?")
            logger.info(f"AstrScheduleSync: 已标记完成待办 UID={todo_uid}")
            return f"✅ 待办「{summary}」(UID={todo_uid}) 已标记为已完成。"
        except Exception as e:
            logger.error(f"AstrScheduleSync: 标记完成待办失败: {e}")
            return f"❌ 标记完成待办失败: {e}"

    # ═══════════════════════════════════════════════════════════════
    # 工具 10: batch_add_todos — 批量创建待办
    # ═══════════════════════════════════════════════════════════════

    @filter.llm_tool(name="batch_add_todos")
    async def batch_add_todos(
        self,
        event: AstrMessageEvent,
        todos: list,
    ):
        """批量创建多个待办事项。用于一次性创建大量子任务或清单。

        Args:
            todos(array): 待办列表。每项格式：{"summary":"标题","parent_uid":"父UID(可选)","priority":5,"categories":"标签(可选)","due":"截止时间(可选)","description":"描述(可选)"}
        """
        if not getattr(self, "_connected", False):
            return '{"created":0,"uids":[],"errors":["未连接到 Radicale 服务器"]}'

        if not todos or not isinstance(todos, list):
            return '{"created":0,"uids":[],"errors":["todos 必须是非空数组"]}'

        cal_url = await self._resolve_calendar_url()
        created = 0
        uids = []
        errors = []

        for i, item in enumerate(todos):
            if not isinstance(item, dict) or "summary" not in item:
                errors.append(f"[{i}] 缺少 summary 字段")
                continue

            summary = item["summary"]
            parent_uid = item.get("parent_uid", "")
            priority = item.get("priority", 5)
            categories = item.get("categories", "")
            due_raw = item.get("due", "")
            description = item.get("description", "")
            start_time_raw = item.get("start_time", "")
            reminder_minutes = item.get("reminder_minutes")

            # 解析时间
            dt_due = dateparser.parse(due_raw, languages=["zh"]) if due_raw else None
            if due_raw and not dt_due:
                errors.append(f"[{i}] 无法解析截止时间「{due_raw}」")
                continue
            dt_start = dateparser.parse(start_time_raw, languages=["zh"]) if start_time_raw else None
            if start_time_raw and not dt_start:
                errors.append(f"[{i}] 无法解析开始时间「{start_time_raw}」")
                continue

            # 校验 priority
            try:
                prio = int(priority) if priority else 5
                if prio < 1 or prio > 9:
                    prio = 5
            except (ValueError, TypeError):
                prio = 5

            todo_uid = f"{uuid.uuid4()}@astrbot-todo"
            ics_data = self._generate_vtodo(
                summary,
                due=dt_due,
                dtstart=dt_start,
                description=description or None,
                categories=categories or None,
                priority=prio,
                reminder_minutes=reminder_minutes,
                parent_uid=parent_uid or None,
                uid=todo_uid,
            )

            try:
                event_url = f"{cal_url}{todo_uid}.ics"
                await self._put_event(event_url, ics_data)
                created += 1
                uids.append(todo_uid)
            except Exception as e:
                errors.append(f"[{i}]「{summary}」上传失败: {e}")

        logger.info(f"AstrScheduleSync: 批量创建待办 {created}/{len(todos)} 条")
        import json
        return json.dumps({"created": created, "uids": uids, "errors": errors}, ensure_ascii=False)

    # ── ICS 生成 ─────────────────────────────────────────────────────

    def _generate_ics(
        self,
        summary: str,
        dt_start: datetime,
        dt_end: datetime,
        description: str = None,
        location: str = None,
        rrule: str = None,
        reminder_minutes = None,
        categories = None,
        status: str = None,
        uid: str = None,
    ) -> str:
        """生成 iCalendar (.ics) 字符串，可含 RRULE、CATEGORIES、STATUS 和多个 VALARM。"""
        evt_uid = uid or f"{uuid.uuid4()}@astrbot-schedule"
        dtstamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

        if dt_start.tzinfo is not None:
            start_s = dt_start.strftime("%Y%m%dT%H%M%SZ")
            end_s = dt_end.strftime("%Y%m%dT%H%M%SZ")
        else:
            start_s = dt_start.strftime("%Y%m%dT%H%M%S")
            end_s = dt_end.strftime("%Y%m%dT%H%M%S")

        lines = [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "PRODID:-//AstrBot//ScheduleSync//CN",
            "BEGIN:VEVENT",
            f"UID:{evt_uid}",
            f"DTSTAMP:{dtstamp}",
            f"DTSTART:{start_s}",
            f"DTEND:{end_s}",
            f"SUMMARY:{_escape_ics_text(summary)}",
        ]

        if description:
            lines.append(f"DESCRIPTION:{_escape_ics_text(description)}")
        if location:
            lines.append(f"LOCATION:{_escape_ics_text(location)}")
        if rrule:
            lines.append(f"RRULE:{rrule}")
        if categories:
            cats = categories if isinstance(categories, str) else ",".join(categories)
            lines.append(f"CATEGORIES:{cats}")
        if status and status.upper() in ("TENTATIVE", "CONFIRMED", "CANCELLED"):
            lines.append(f"STATUS:{status.upper()}")

        # VALARM（多次提醒）
        for mins in self._normalize_reminders(reminder_minutes):
            lines.extend([
                "BEGIN:VALARM",
                f"TRIGGER:-PT{mins}M",
                "ACTION:DISPLAY",
                f"DESCRIPTION:{_escape_ics_text(summary)}",
                "END:VALARM",
            ])

        lines.extend(["END:VEVENT", "END:VCALENDAR"])
        return "\r\n".join(lines)

    # ── VTODO 生成 ──────────────────────────────────────────────────────

    def _generate_vtodo(
        self,
        summary: str,
        due: datetime = None,
        dtstart: datetime = None,
        description: str = None,
        categories = None,
        priority: int = None,
        status: str = None,
        reminder_minutes = None,
        parent_uid: str = None,
        uid: str = None,
    ) -> str:
        """生成 VTODO 组件的 ICS 字符串，支持父子嵌套。"""
        todo_uid = uid or f"{uuid.uuid4()}@astrbot-todo"
        dtstamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

        lines = [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "PRODID:-//AstrBot//ScheduleSync//CN",
            "BEGIN:VTODO",
            f"UID:{todo_uid}",
            f"DTSTAMP:{dtstamp}",
            f"SUMMARY:{_escape_ics_text(summary)}",
        ]

        if dtstart:
            fmt = "%Y%m%dT%H%M%SZ" if dtstart.tzinfo else "%Y%m%dT%H%M%S"
            lines.append(f"DTSTART:{dtstart.strftime(fmt)}")
        if due:
            fmt = "%Y%m%dT%H%M%SZ" if due.tzinfo else "%Y%m%dT%H%M%S"
            lines.append(f"DUE:{due.strftime(fmt)}")
        if description:
            lines.append(f"DESCRIPTION:{_escape_ics_text(description)}")
        if priority is not None and 1 <= priority <= 9:
            lines.append(f"PRIORITY:{priority}")
        if categories:
            cats = categories if isinstance(categories, str) else ",".join(categories)
            lines.append(f"CATEGORIES:{cats}")
        if parent_uid:
            lines.append(f"RELATED-TO;RELTYPE=PARENT:{parent_uid}")
        status_val = status or "NEEDS-ACTION"
        if status_val.upper() in ("NEEDS-ACTION", "IN-PROCESS", "COMPLETED", "CANCELLED"):
            lines.append(f"STATUS:{status_val.upper()}")

        # VALARM
        for mins in self._normalize_reminders(reminder_minutes):
            lines.extend([
                "BEGIN:VALARM",
                f"TRIGGER:-PT{mins}M",
                "ACTION:DISPLAY",
                f"DESCRIPTION:{_escape_ics_text(summary)}",
                "END:VALARM",
            ])

        lines.extend(["END:VTODO", "END:VCALENDAR"])
        return "\r\n".join(lines)

    # ── 提醒时间标准化 ─────────────────────────────────────────────────

    @staticmethod
    def _normalize_reminders(value) -> List[int]:
        """将 reminder_minutes 标准化为去重有序整数列表，仅保留允许的值。"""
        if value is None:
            return []
        if isinstance(value, bool):
            return []
        raw = []
        if isinstance(value, (int, float)):
            raw = [int(value)]
        elif isinstance(value, (list, tuple)):
            raw = [int(v) for v in value if isinstance(v, (int, float))]
        # 过滤：仅保留 >0 且在允许列表中的值，去重，按数值升序排列
        allowed = _ALLOWED_REMINDERS
        result = sorted(set(v for v in raw if v > 0 and v in allowed))
        return result

    # ── ICS 时间解析辅助 ─────────────────────────────────────────────

    @staticmethod
    def _parse_dt_from_ics(ics_dt: str) -> datetime:
        """从 ICS 时间字符串（如 20240601T150000Z）解析为 datetime。"""
        clean = ics_dt.rstrip("Z")
        try:
            if len(clean) >= 15:
                return datetime.strptime(clean[:15], "%Y%m%dT%H%M%S")
            return datetime.strptime(clean[:8], "%Y%m%d")
        except ValueError:
            return datetime.now()

    # ── 显示格式化 ──────────────────────────────────────────────────

    @staticmethod
    @staticmethod
    def _format_event_line(index: int, evt: dict, prefix: str = "") -> str:
        """格式化单条日程/待办为一行展示文本。prefix 用于子树缩进。"""
        uid = evt.get("uid", "?")
        summary = evt.get("summary", "无标题")
        is_todo = evt.get("_type") == "VTODO"
        start = _format_dt_display(evt.get("dtstart", ""))
        end_key = "due" if is_todo else "dtend"
        end = _format_dt_display(evt.get(end_key, ""))
        loc = f" 📍{evt['location']}" if evt.get("location") else ""
        rrule = evt.get("rrule", "")
        repeat = f" 🔁{rrule}" if rrule else ""
        cats = evt.get("categories", [])
        tag = f" 🏷️{', '.join(cats)}" if cats else ""
        status = evt.get("status", "")
        priority = evt.get("priority")
        prio_str = ""

        if is_todo:
            type_icon = "📋"
            time_str = f"📅 截止 {end}" if evt.get("due") else ""
            if priority is not None:
                prio_str = f" ⭐P{priority}"
            if status == "COMPLETED":
                status_icon = " ✅"
            elif status == "CANCELLED":
                status_icon = " ❌"
            elif status == "IN-PROCESS":
                status_icon = " 🔄"
            else:
                status_icon = " 📌"
        else:
            type_icon = ""
            time_str = f"⏰ {start} → {end}"
            status_icon = " ✅" if status == "CANCELLED" else (" ❓" if status == "TENTATIVE" else "")

        line1 = f"{prefix}{index}.{status_icon}{type_icon} {summary}{prio_str}"
        indent = "   " * (len(prefix) // 3 + 1) if prefix else "   "
        line2 = f"{indent}{time_str}{loc}{repeat}{tag}"
        return f"{line1}\n{line2}\n{indent}🆔 `{uid}`"

    # ── Radicale / CalDAV 操作 ──────────────────────────────────────

    async def _upload_event(self, ics_data: str, summary: str, event_uid: str) -> str:
        """上传 ICS 事件到 Radicale。"""
        if not getattr(self, "_connected", False):
            return (
                f"⚠️ 未连接到 Radicale 服务器，日程「{summary}」仅在本地生成。\n"
                f"UID: `{event_uid}`\n```\n{ics_data}\n```"
            )

        try:
            cal_url = await self._resolve_calendar_url()
            event_url = f"{cal_url}{event_uid}.ics"
            await self._put_event(event_url, ics_data)
            logger.info(f"AstrScheduleSync: 成功同步「{summary}」→ Radicale")
            return (
                f"✅ 日程「{summary}」已同步到 Radicale！\n"
                f"UID: `{event_uid}`（可用于后续修改/删除）"
            )
        except Exception as e:
            logger.error(f"AstrScheduleSync: 上传失败: {e}")
            return (
                f"❌ 同步失败: {e}\nUID: `{event_uid}`\n"
                f"本地 ICS 数据：\n```\n{ics_data}\n```"
            )

    async def _put_event(self, event_url: str, ics_data: str):
        """PUT 一个 ICS 事件到指定 URL。"""
        def _put():
            headers = {"Content-Type": "text/calendar; charset=utf-8"}
            resp = requests.put(
                event_url, data=ics_data.encode("utf-8"),
                auth=self._auth, headers=headers, timeout=30,
            )
            resp.raise_for_status()
        await asyncio.to_thread(_put)

    async def _fetch_event_ics(self, event_url: str) -> str:
        """GET 获取事件 ICS 数据。"""
        def _get():
            resp = requests.get(event_url, auth=self._auth, timeout=30)
            resp.raise_for_status()
            return resp.text
        return await asyncio.to_thread(_get)

    async def _query_calendar(self, cal_url: str, dt_start: datetime,
                              dt_end: datetime, component: str = "VEVENT,VTODO") -> str:
        """CalDAV REPORT (calendar-query) 查询时间段内的 VEVENT/VTODO。"""
        start_s = dt_start.strftime("%Y%m%dT%H%M%SZ")
        end_s = dt_end.strftime("%Y%m%dT%H%M%SZ")
        comp_filters = ""
        for comp in component.split(","):
            comp_filters += (
                f'      <C:comp-filter name="{comp.strip()}">\n'
                f'        <C:time-range start="{start_s}" end="{end_s}"/>\n'
                f'      </C:comp-filter>\n'
            )

        body = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<C:calendar-query xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">\n'
            '  <D:prop>\n'
            '    <D:getetag/>\n'
            '    <C:calendar-data/>\n'
            '  </D:prop>\n'
            '  <C:filter>\n'
            '    <C:comp-filter name="VCALENDAR">\n'
            f'{comp_filters}'
            '    </C:comp-filter>\n'
            '  </C:filter>\n'
            '</C:calendar-query>'
        )

        def _report():
            headers = {"Content-Type": "application/xml; charset=utf-8", "Depth": "1"}
            resp = requests.request(
                "REPORT", cal_url, data=body.encode("utf-8"),
                auth=self._auth, headers=headers, timeout=30,
            )
            resp.raise_for_status()
            return resp.text

        return await asyncio.to_thread(_report)

    async def _resolve_calendar_url(self) -> str:
        """获取日历 URL（带缓存）。"""
        if self._calendar_url:
            return self._calendar_url

        radicale_url = self._radicale_url
        username = getattr(self, "_username", "")
        calendar_name = getattr(self, "_calendar_name", "AstrBot日程")

        candidates = []
        if username:
            candidates.append(
                f"{radicale_url}/{quote(username, safe='')}/{quote(calendar_name, safe='')}/"
            )
        candidates.append(f"{radicale_url}/{quote(calendar_name, safe='')}/")

        errors = []
        for cal_url in candidates:
            try:
                pf = await asyncio.to_thread(
                    lambda u=cal_url: requests.request(
                        "PROPFIND", u, auth=self._auth,
                        headers={"Depth": "0"}, timeout=10,
                    )
                )
                if pf.status_code == 207:
                    self._calendar_url = cal_url
                    logger.info(f"AstrScheduleSync: 使用日历 {cal_url}")
                    return cal_url
                if pf.status_code in (401, 403):
                    errors.append(f"{cal_url} → HTTP {pf.status_code}（认证失败或无权访问）")
                    continue
                if pf.status_code == 404:
                    mk = await asyncio.to_thread(
                        lambda u=cal_url: requests.request(
                            "MKCALENDAR", u, auth=self._auth, timeout=10,
                        )
                    )
                    if mk.status_code in (201, 200, 405):
                        self._calendar_url = cal_url
                        logger.info(f"AstrScheduleSync: 使用日历 {cal_url}")
                        return cal_url
                    if mk.status_code in (401, 403):
                        errors.append(f"{cal_url} → 日历不存在，无权创建（HTTP {mk.status_code}）")
                        continue
                    errors.append(f"{cal_url} → 创建失败 HTTP {mk.status_code}")
                    continue
                errors.append(f"{cal_url} → HTTP {pf.status_code}")
            except requests.RequestException as e:
                errors.append(f"{cal_url} → 请求异常: {e}")
                continue

        detail = "\n".join(f"  • {e}" for e in errors)
        raise RuntimeError(
            f"无法访问日历「{calendar_name}」。请检查：\n"
            f"1. 服务器地址和端口\n"
            f"2. 用户名密码\n"
            f"3. 用户权限\n\n尝试过的 URL：\n{detail}"
        )

    # ── 自动清理过期日程 ───────────────────────────────────────────────

    async def _auto_clean_loop(self):
        """后台定时清理过期日程。每小时执行一次。"""
        await asyncio.sleep(60)  # 启动后等1分钟再首次执行
        while True:
            try:
                await self._clean_expired_events()
            except Exception as e:
                logger.warning(f"AstrScheduleSync: 自动清理出错: {e}")
            await asyncio.sleep(3600)  # 每小时

    async def _clean_expired_events(self):
        """清理超过 auto_clean_days 天的过期日程。"""
        if not self._connected or self._auto_clean_days <= 0:
            return
        cutoff = datetime.now(timezone.utc) - timedelta(days=self._auto_clean_days)
        try:
            cal_url = await self._resolve_calendar_url()
            # 查询过去N*2天到N天前的日程
            dt_from = cutoff - timedelta(days=self._auto_clean_days * 2)
            ics_text = await self._query_calendar(cal_url, dt_from, cutoff)
            events = _parse_ics_events(ics_text)
            deleted = 0
            for evt in events:
                uid = evt.get("uid", "")
                if not uid:
                    continue
                try:
                    evt_url = f"{cal_url}{uid}.ics"
                    def _del():
                        requests.delete(evt_url, auth=self._auth, timeout=10)
                    await asyncio.to_thread(_del)
                    deleted += 1
                except Exception:
                    pass
            if deleted > 0:
                logger.info(
                    f"AstrScheduleSync: 自动清理了 {deleted} 条过期日程 "
                    f"（{self._auto_clean_days}天前）"
                )
        except Exception as e:
            logger.debug(f"AstrScheduleSync: 自动清理跳过: {e}")

    async def terminate(self):
        if self._clean_task:
            self._clean_task.cancel()
        logger.info("AstrScheduleSync: 插件已卸载。")
