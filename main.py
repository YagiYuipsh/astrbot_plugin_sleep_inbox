"""AstrBot Sleep Inbox Plugin — main entry point."""

from __future__ import annotations

import asyncio
import random
from datetime import datetime, timedelta
from typing import Any

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star
from astrbot.core.star.star_tools import StarTools

from .core.config import (
    TimeRange,
    active_sleep_range,
    clamp_float,
    clamp_int,
    compute_soft_sleep_until,
    get_primary_wakeup_base_for_date,
    get_zoneinfo,
    is_in_soft_sleep_window,
    matches_soft_sleep_keyword,
    matches_wake_command,
    normalize_str_list,
    now_in_tz,
    parse_time_ranges,
)
from .core.store import SleepInboxStore, SleepStateStore
from .core.wakeup import format_messages_block, run_proactive_wakeup


def _build_text_part(text: str, *, temp: bool = False) -> Any | None:
    """Import AstrBot ``TextPart`` compatibly across v4 versions.

    When ``temp=True``, calls ``.mark_as_temp()`` if supported (AstrBot v4.30+)
    so one-shot system hints are not persisted into long-term history.
    """
    for mod_path in ("astrbot.api.agents", "astrbot.core.agent.message"):
        try:
            mod = __import__(mod_path, fromlist=["TextPart"])
            cls = getattr(mod, "TextPart", None)
            if cls is not None:
                part = cls(text=text)
                if temp:
                    mark_fn = getattr(part, "mark_as_temp", None)
                    if callable(mark_fn):
                        marked = mark_fn()
                        if marked is not None:
                            part = marked
                return part
        except Exception:
            continue
    return None


def extract_message_summary(event: AstrMessageEvent) -> str:
    """Extract clean text plus lightweight placeholders for non-text media."""
    text = (event.get_message_str() or "").strip()
    media_tags: list[str] = []
    try:
        chain = event.get_messages() or []
    except Exception:
        chain = []

    for seg in chain:
        cls_name = type(seg).__name__
        if isinstance(seg, Comp.Plain):
            continue
        if isinstance(seg, Comp.Image) or cls_name == "Image":
            media_tags.append("[图片]")
        elif isinstance(seg, Comp.Record) or cls_name in ("Record", "Audio", "Voice"):
            media_tags.append("[语音]")
        elif isinstance(seg, Comp.Video) or cls_name == "Video":
            media_tags.append("[视频]")
        elif isinstance(seg, Comp.Face) or cls_name in ("Face", "Emoji", "Sticker"):
            media_tags.append("[表情]")
        elif isinstance(seg, Comp.File) or cls_name == "File":
            media_tags.append("[文件]")

    if text and media_tags:
        return f"{text} {' '.join(media_tags)}"
    if text:
        return text
    if media_tags:
        return " ".join(media_tags)
    return ""


class SleepInboxPlugin(Star):
    """Lightweight sleep inbox plugin tailored for private chat companionship."""

    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.config = config

        # -- General ------------------------------------------------------ #
        self.enabled: bool = bool(config.get("enabled", True))
        self.private_chat_only: bool = bool(config.get("private_chat_only", True))
        self.whitelist_origins: set[str] = set(
            normalize_str_list(config.get("whitelist_origins"), fallback=[])
        )
        self.timezone: str = str(config.get("timezone", "Asia/Shanghai") or "Asia/Shanghai")
        if get_zoneinfo(self.timezone) is None:
            logger.warning(
                "[SleepInbox] 无法识别时区 %r（若宿主机缺少系统 tzdata，建议改填 Asia/Shanghai 或 UTC+8），将回退使用宿主机本地时间",
                self.timezone,
            )

        # -- Schedule ----------------------------------------------------- #
        sched = self._subdict(config, "schedule_settings")
        self.sleep_ranges: list[TimeRange] = parse_time_ranges(
            sched.get("sleep_time_ranges", ["01:00-08:00"])
        )
        self.wakeup_delay_min: int = clamp_int(
            sched.get("wakeup_random_delay_min", 0), 0, 0, 180
        )
        self.wakeup_delay_max: int = clamp_int(
            sched.get("wakeup_random_delay_max", 30), 30, 0, 180
        )
        if self.wakeup_delay_max < self.wakeup_delay_min:
            self.wakeup_delay_max = self.wakeup_delay_min

        # -- Soft sleep --------------------------------------------------- #
        soft = self._subdict(config, "soft_sleep_settings")
        self.soft_sleep_enabled: bool = bool(soft.get("soft_sleep_enabled", True))
        self.soft_sleep_earliest: str = str(soft.get("soft_sleep_earliest_time", "23:00"))
        self.soft_sleep_keywords: list[str] = normalize_str_list(
            soft.get("soft_sleep_keywords"),
            fallback=["晚安", "睡了", "睡觉了", "去睡了", "好梦", "先睡啦"],
        )
        self.soft_sleep_delay_min: int = clamp_int(
            soft.get("soft_sleep_delay_minutes", 3), 3, 0, 60
        )
        self.soft_sleep_default_wakeup: str = str(
            soft.get("soft_sleep_default_wakeup_time", "08:00")
        )

        # -- Wake commands ------------------------------------------------ #
        wake = self._subdict(config, "wake_settings")
        self.wake_commands: list[str] = normalize_str_list(
            wake.get("wake_commands"),
            fallback=["醒醒", "起床了"],
        )
        self.temp_wake_duration_min: int = clamp_int(
            wake.get("temp_wake_duration_minutes", 5), 5, 1, 120
        )
        self.temp_wake_groggy_hint: str = str(
            wake.get(
                "temp_wake_groggy_hint",
                "你原本已经睡着了，刚刚才被手机消息震醒，还有点迷糊困倦（保持你原本的性格口吻，自然简短回应即可，不要播报系统规则）。",
            )
            or ""
        ).strip()

        # -- Inbox & wakeup ----------------------------------------------- #
        inbox = self._subdict(config, "inbox_settings")
        self.max_cached_messages: int = clamp_int(
            inbox.get("max_cached_messages", 20), 20, 1, 100
        )
        self.message_ttl_hours: int = clamp_int(
            inbox.get("message_ttl_hours", 12), 12, 1, 72
        )
        raw_mode = str(inbox.get("wakeup_process_mode", "auto")).strip().lower()
        self.wakeup_process_mode: str = (
            raw_mode if raw_mode in ("auto", "summary", "latest") else "auto"
        )
        self.history_context_turns: int = clamp_int(
            inbox.get("history_context_turns", 12), 12, 0, 40
        )
        self.bubble_split_enabled: bool = bool(inbox.get("bubble_split_enabled", True))
        self.bubble_max_count: int = clamp_int(
            inbox.get("bubble_max_count", 4), 4, 1, 8
        )
        self.bubble_delay_min: float = clamp_float(
            inbox.get("bubble_delay_min_sec", 1.5), 1.5, 0.0, 10.0
        )
        self.bubble_delay_max: float = clamp_float(
            inbox.get("bubble_delay_max_sec", 3.0), 3.0, 0.0, 10.0
        )
        self.wakeup_prompt_template: str = str(
            inbox.get(
                "wakeup_prompt_template",
                (
                    "现在是 {current_time}，你刚睡醒拿起手机，才看到对方在你睡着期间发来的 {message_count} 条未读消息：\n"
                    "{messages_block}\n\n"
                    "要求：\n"
                    "1. 完全保持你原本的人设性格和日常聊天口吻自然回复，像真人刚醒翻手机看到消息一样。\n"
                    "2. {mode_hint}\n"
                    "3. 如果对方在凌晨较晚时间发消息，可以顺嘴自然关心或轻吐槽一句熬夜；绝不要生硬复述时间戳列表，不写动作旁白。\n"
                    "4. 用简短口语回复，适合分成 2~4 行短气泡（用换行分隔）。"
                ),
            )
        )
        self.lazy_inject_template: str = str(
            inbox.get(
                "lazy_inject_template",
                (
                    "【系统补充上下文】你睡着期间没看手机，醒来看到对方期间发来的 {message_count} 条未读消息：\n"
                    "{messages_block}\n"
                    "请把这些未读消息和对方刚才发的新消息自然衔接在一起回应，不要生硬播报系统提示。"
                ),
            )
        )

        # -- Proactive cooperation ---------------------------------------- #
        proactive = self._subdict(config, "proactive_cooperation")
        self.empty_wakeup_greeting_enabled: bool = bool(
            proactive.get("empty_wakeup_greeting_enabled", False)
        )
        self.empty_wakeup_greeting_prompt: str = str(
            proactive.get(
                "empty_wakeup_greeting_prompt",
                "现在是 {current_time}，你刚睡醒拿起手机，请用自己原本的自然聊天口吻简短跟对方打个早安招呼（1~2 句短口语，不写动作旁白）。",
            )
        )

        # -- Stores & runtime state --------------------------------------- #
        data_dir = StarTools.get_data_dir("astrbot_plugin_sleep_inbox")
        self.inbox_store = SleepInboxStore(data_dir)
        self.state_store = SleepStateStore(data_dir)

        self._locks: dict[str, asyncio.Lock] = {}
        self._soft_sleep_tasks: dict[str, asyncio.Task[None]] = {}
        self._scheduler_task: asyncio.Task[None] | None = None
        self._retry_counts: dict[tuple[str, str], int] = {}

        if self.enabled:
            self._start_scheduler()

        logger.info(
            "[SleepInbox] 已加载 | 固定睡眠=%s | 软入睡=%s(最早%s,延迟%dm) | 起床随机延迟=%d~%dm | 空箱早安=%s",
            [r.raw for r in self.sleep_ranges],
            self.soft_sleep_enabled,
            self.soft_sleep_earliest,
            self.soft_sleep_delay_min,
            self.wakeup_delay_min,
            self.wakeup_delay_max,
            self.empty_wakeup_greeting_enabled,
        )

    @staticmethod
    def _subdict(config: Any, key: str) -> dict[str, Any]:
        val = config.get(key, {})
        return val if isinstance(val, dict) else {}

    def _get_lock(self, origin: str) -> asyncio.Lock:
        lock = self._locks.get(origin)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[origin] = lock
        return lock

    def _now(self) -> datetime:
        return now_in_tz(self.timezone)

    def _is_eligible_event(self, event: AstrMessageEvent) -> bool:
        if not self.enabled:
            return False
        if self.private_chat_only and not event.is_private_chat():
            return False
        if self.whitelist_origins and event.unified_msg_origin not in self.whitelist_origins:
            return False
        return True

    def _get_sleep_status(self, origin: str, now_dt: datetime) -> tuple[bool, str]:
        """Return ``(is_asleep, reason_label)`` taking temp-wake into account."""
        now_ts = now_dt.timestamp()
        temp_until = self.state_store.get_temp_wake_until(origin)
        if temp_until is not None:
            if now_ts < temp_until:
                return False, "临时清醒中"
            self.state_store.clear_temp_wake(origin)

        if self.state_store.is_forced_sleep(origin):
            return True, "强制测试睡眠中"

        soft_until = self.state_store.get_soft_sleep_until(origin)
        if soft_until is not None:
            if now_ts < soft_until:
                return True, "晚安软入睡中"
            self.state_store.clear_soft_sleep(origin)

        if active_sleep_range(now_dt, self.sleep_ranges) is not None:
            return True, "固定睡眠时段中"

        return False, "清醒"

    def _cancel_pending_soft_sleep(self, origin: str) -> None:
        task = self._soft_sleep_tasks.pop(origin, None)
        if task is not None and not task.done():
            task.cancel()
            logger.info("[SleepInbox] 检测到继续聊天，已取消待生效的晚安软入睡计时 | origin=%s", origin)

    def _schedule_soft_sleep(self, origin: str, now_dt: datetime) -> None:
        self._cancel_pending_soft_sleep(origin)
        delay_seconds = self.soft_sleep_delay_min * 60
        until_dt = compute_soft_sleep_until(
            now_dt, self.sleep_ranges, self.soft_sleep_default_wakeup
        )

        if delay_seconds <= 0:
            self.state_store.set_soft_sleep_until(origin, until_dt.timestamp())
            logger.info(
                "[SleepInbox] 晚安软入睡已立即生效 | origin=%s | 直到=%s",
                origin,
                until_dt.strftime("%Y-%m-%d %H:%M"),
            )
            return

        async def _delayed_activate() -> None:
            try:
                await asyncio.sleep(delay_seconds)
                self.state_store.set_soft_sleep_until(origin, until_dt.timestamp())
                logger.info(
                    "[SleepInbox] 晚安软入睡已生效 | origin=%s | 直到=%s",
                    origin,
                    until_dt.strftime("%Y-%m-%d %H:%M"),
                )
            except asyncio.CancelledError:
                pass
            finally:
                self._soft_sleep_tasks.pop(origin, None)

        self._soft_sleep_tasks[origin] = asyncio.create_task(_delayed_activate())
        logger.info(
            "[SleepInbox] 命中晚安关键词，%d 分钟后自动进入睡眠 | origin=%s",
            self.soft_sleep_delay_min,
            origin,
        )

    # ------------------------------------------------------------------ #
    #  Message interception (sleep inbox + wake word + soft sleep)
    # ------------------------------------------------------------------ #

    _ADMIN_SLEEP_SUBCOMMANDS = frozenset(
        {"", "status", "force_sleep", "wake", "test_wake", "clear", "help"}
    )

    @classmethod
    def _is_admin_sleep_command(cls, event: AstrMessageEvent, text: str) -> bool:
        """Return True only when an admin invokes ``/sleep`` management commands."""
        if not text:
            return False
        normalized = text[1:].strip() if text.startswith("/") else text
        parts = normalized.split(maxsplit=2)
        if not parts or parts[0] != "sleep":
            return False
        sub = parts[1] if len(parts) > 1 else ""
        if sub not in cls._ADMIN_SLEEP_SUBCOMMANDS:
            return False
        is_admin_fn = getattr(event, "is_admin", None)
        if callable(is_admin_fn):
            return bool(is_admin_fn())
        return getattr(event, "role", None) == "admin"

    @filter.event_message_type(filter.EventMessageType.ALL, priority=10000)
    async def on_all_messages(self, event: AstrMessageEvent) -> None:
        text = (event.get_message_str() or "").strip()
        # Never block our own admin management commands during sleep
        if self._is_admin_sleep_command(event, text):
            return

        if not self._is_eligible_event(event):
            return

        origin = event.unified_msg_origin
        now_dt = self._now()
        self.state_store.touch_origin(origin, now_dt.timestamp())

        is_asleep, reason = self._get_sleep_status(origin, now_dt)

        if not is_asleep:
            # Extend temp wake if currently temporarily woken during sleep hours
            temp_until = self.state_store.get_temp_wake_until(origin)
            if temp_until is not None and now_dt.timestamp() < temp_until:
                new_until = (
                    now_dt + timedelta(minutes=self.temp_wake_duration_min)
                ).timestamp()
                self.state_store.set_temp_wake_until(origin, new_until, groggy=False)
                return

            # Handle configurable soft sleep trigger / cancellation
            if self.soft_sleep_enabled and is_in_soft_sleep_window(
                now_dt,
                self.soft_sleep_earliest,
                self.sleep_ranges,
                self.soft_sleep_default_wakeup,
            ):
                if matches_soft_sleep_keyword(text, self.soft_sleep_keywords):
                    self._schedule_soft_sleep(origin, now_dt)
                else:
                    self._cancel_pending_soft_sleep(origin)
            else:
                self._cancel_pending_soft_sleep(origin)
            return

        # Currently asleep: check explicit wake command first
        if matches_wake_command(text, self.wake_commands):
            self._cancel_pending_soft_sleep(origin)
            wake_until = (
                now_dt + timedelta(minutes=self.temp_wake_duration_min)
            ).timestamp()
            self.state_store.set_temp_wake_until(origin, wake_until, groggy=True)
            logger.info(
                "[SleepInbox] 命中唤醒词，临时清醒 %d 分钟 | origin=%s | 原状态=%s",
                self.temp_wake_duration_min,
                origin,
                reason,
            )
            return

        # Silent capture into persistent sleep inbox
        summary = extract_message_summary(event)
        if summary:
            async with self._get_lock(origin):
                self.inbox_store.add_message(
                    origin=origin,
                    content=summary,
                    sender_name=event.get_sender_name() or "",
                    now_dt=now_dt,
                    max_messages=self.max_cached_messages,
                    ttl_hours=self.message_ttl_hours,
                )
            logger.info(
                "[SleepInbox] 睡眠中静默收件 (%s) | origin=%s | 内容长度=%d",
                reason,
                origin,
                len(summary),
            )

        event.should_call_llm(False)
        event.stop_event()

    # ------------------------------------------------------------------ #
    #  Channel B: lazy context injection when user speaks before wakeup
    # ------------------------------------------------------------------ #

    @filter.on_llm_request()
    async def on_llm_request_inject_inbox(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> None:
        if not self._is_eligible_event(event):
            return

        origin = event.unified_msg_origin
        now_dt = self._now()

        async with self._get_lock(origin):
            messages = self.inbox_store.pop_messages(
                origin,
                now_ts=now_dt.timestamp(),
                ttl_hours=self.message_ttl_hours,
            )
            groggy = self.state_store.consume_groggy_hint(origin)

        if not messages and not groggy:
            return

        groggy_snippet = (
            f"【当前状态】{self.temp_wake_groggy_hint}"
            if (groggy and self.temp_wake_groggy_hint)
            else ""
        )

        inbox_snippet = ""
        if messages:
            messages_block, _ = format_messages_block(
                messages, mode=self.wakeup_process_mode
            )
            try:
                inbox_snippet = self.lazy_inject_template.format(
                    message_count=len(messages),
                    messages_block=messages_block,
                )
            except Exception:
                inbox_snippet = (
                    f"【系统补充上下文】你睡着期间收到 {len(messages)} 条未读消息：\n"
                    f"{messages_block}\n请与对方刚才的新消息自然一起回应。"
                )

        if not groggy_snippet and not inbox_snippet:
            return

        # Prefer extra_user_content_parts to preserve prompt caching:
        # - groggy hint is marked temp (not persisted into history on v4.30+)
        # - overnight unread digest stays normal so the persona remembers it next turn
        parts = getattr(req, "extra_user_content_parts", None)
        appended_parts = False
        if isinstance(parts, list):
            if groggy_snippet:
                gp = _build_text_part(groggy_snippet, temp=True)
                if gp is not None:
                    parts.append(gp)
                    appended_parts = True
            if inbox_snippet:
                ip = _build_text_part(inbox_snippet, temp=False)
                if ip is not None:
                    parts.append(ip)
                    appended_parts = True

        if not appended_parts:
            combined = "\n\n".join(s for s in (groggy_snippet, inbox_snippet) if s)
            req.prompt = f"{combined}\n\n{req.prompt or ''}".strip()

        logger.info(
            "[SleepInbox] 通道B已注入上下文 | origin=%s | 未读=%d | 迷糊提示=%s",
            origin,
            len(messages),
            groggy,
        )

    # ------------------------------------------------------------------ #
    #  Channel A: background random natural-wakeup scheduler
    # ------------------------------------------------------------------ #

    def _start_scheduler(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._scheduler_task is None or self._scheduler_task.done():
            self._scheduler_task = loop.create_task(self._scheduler_loop())

    @filter.on_platform_loaded()
    async def on_platform_loaded(self) -> None:
        if self.enabled:
            self._start_scheduler()

    def _ensure_daily_wakeup_plan(self, now_dt: datetime) -> dict[str, Any]:
        date_str = now_dt.strftime("%Y-%m-%d")
        plan = self.state_store.get_daily_plan(date_str)
        if plan is not None:
            return plan

        base_dt = get_primary_wakeup_base_for_date(
            now_dt, self.sleep_ranges, self.soft_sleep_default_wakeup
        )
        delay_min = random.randint(self.wakeup_delay_min, self.wakeup_delay_max)
        trigger_dt = base_dt + timedelta(minutes=delay_min)
        plan = self.state_store.set_daily_plan(
            date_str=date_str,
            trigger_ts=trigger_dt.timestamp(),
            trigger_str=trigger_dt.strftime("%Y-%m-%d %H:%M"),
        )
        logger.info("[SleepInbox] 已生成今日随机起床计划: %s", plan["trigger_str"])
        return plan

    async def _scheduler_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(30)
                if not self.enabled:
                    continue
                await self._scheduler_tick()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"[SleepInbox] 后台起床调度异常: {e}")

    async def _scheduler_tick(self, now_dt: datetime | None = None) -> None:
        current = now_dt or self._now()
        plan = self._ensure_daily_wakeup_plan(current)
        trigger_ts = float(plan.get("trigger_ts", 0.0))

        # Only trigger once we pass today's planned wakeup minute (and not still in fixed sleep)
        if current.timestamp() < trigger_ts:
            return
        if active_sleep_range(current, self.sleep_ranges) is not None:
            return

        date_str = current.strftime("%Y-%m-%d")
        target_origins = set(
            self.inbox_store.origins_with_messages(
                now_ts=current.timestamp(),
                ttl_hours=self.message_ttl_hours,
            )
        )
        if self.empty_wakeup_greeting_enabled:
            for o in self.state_store.known_origins():
                if not self.whitelist_origins or o in self.whitelist_origins:
                    target_origins.add(o)

        for origin in sorted(target_origins):
            if self.state_store.is_wakeup_completed_today(date_str, origin):
                continue
            retry_key = (date_str, origin)
            if self._retry_counts.get(retry_key, 0) >= 3:
                continue
            await self._process_origin_wakeup(origin, current, date_str=date_str)

    async def _process_origin_wakeup(
        self,
        origin: str,
        now_dt: datetime,
        *,
        date_str: str | None = None,
        force: bool = False,
    ) -> str | None:
        async with self._get_lock(origin):
            messages = self.inbox_store.get_messages(
                origin,
                now_ts=now_dt.timestamp(),
                ttl_hours=self.message_ttl_hours,
            )
            if not messages and not (self.empty_wakeup_greeting_enabled or force):
                if date_str:
                    self.state_store.mark_wakeup_completed_today(date_str, origin)
                return None

            reply = await run_proactive_wakeup(
                context=self.context,
                origin=origin,
                messages=messages,
                now_dt=now_dt,
                mode=self.wakeup_process_mode,
                prompt_template=self.wakeup_prompt_template,
                empty_greeting_prompt=self.empty_wakeup_greeting_prompt,
                history_turns=self.history_context_turns,
                split_enabled=self.bubble_split_enabled,
                max_bubbles=self.bubble_max_count,
                delay_min=self.bubble_delay_min,
                delay_max=self.bubble_delay_max,
            )

            if reply is None:
                if date_str:
                    retry_key = (date_str, origin)
                    self._retry_counts[retry_key] = self._retry_counts.get(retry_key, 0) + 1
                return None

            # Only clear inbox & mark done AFTER delivery succeeded
            if messages:
                self.inbox_store.clear(origin)
            self.state_store.clear_soft_sleep(origin)
            if force:
                self.state_store.set_forced_sleep(origin, False)
            if date_str:
                self.state_store.mark_wakeup_completed_today(date_str, origin)
            return reply

    # ------------------------------------------------------------------ #
    #  Management & daytime testing commands: /sleep ...
    # ------------------------------------------------------------------ #

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command_group("sleep")
    def sleep_group(self) -> None:
        """睡眠收件箱调试与状态指令组（仅管理员）。"""

    @filter.permission_type(filter.PermissionType.ADMIN)
    @sleep_group.command("status")
    async def cmd_status(self, event: AstrMessageEvent):
        origin = event.unified_msg_origin
        now_dt = self._now()
        is_asleep, reason = self._get_sleep_status(origin, now_dt)
        msgs = self.inbox_store.get_messages(
            origin, now_ts=now_dt.timestamp(), ttl_hours=self.message_ttl_hours
        )
        plan = self._ensure_daily_wakeup_plan(now_dt)
        pending_soft = origin in self._soft_sleep_tasks and not self._soft_sleep_tasks[origin].done()

        lines = [
            f"【睡眠收件箱状态】({now_dt.strftime('%H:%M')})",
            f"- 当前状态: {'睡眠中' if is_asleep else '清醒'} ({reason})",
            f"- 软入睡倒计时: {'进行中' if pending_soft else '无'}",
            f"- 固定睡眠时段: {', '.join(r.raw for r in self.sleep_ranges) or '未配置'}",
            f"- 今日随机醒来点: {plan.get('trigger_str', '未生成')}",
            f"- 未读收件箱: {len(msgs)} 条",
            f"- 会话 ID: {origin}",
        ]
        if msgs:
            preview = "\n".join(f"  · [{m.time_str}] {m.content[:28]}" for m in msgs[-5:])
            lines.append("最近未读预览:\n" + preview)

        event.should_call_llm(False)
        yield event.plain_result("\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @sleep_group.command("force_sleep")
    async def cmd_force_sleep(self, event: AstrMessageEvent):
        origin = event.unified_msg_origin
        self._cancel_pending_soft_sleep(origin)
        self.state_store.clear_temp_wake(origin)
        self.state_store.set_forced_sleep(origin, True)
        event.should_call_llm(False)
        yield event.plain_result(
            "已进入强制测试睡眠态：接下来发的消息都会静默收进收件箱。\n"
            "可用 /sleep status 查看收件，/sleep test_wake 测试主动醒来，或 /sleep wake 退出睡眠。"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @sleep_group.command("wake")
    async def cmd_wake(self, event: AstrMessageEvent):
        origin = event.unified_msg_origin
        self._cancel_pending_soft_sleep(origin)
        self.state_store.set_forced_sleep(origin, False)
        self.state_store.clear_soft_sleep(origin)
        self.state_store.clear_temp_wake(origin)
        cnt = len(
            self.inbox_store.get_messages(
                origin, now_ts=self._now().timestamp(), ttl_hours=self.message_ttl_hours
            )
        )
        event.should_call_llm(False)
        yield event.plain_result(
            f"已退出强制/软睡眠态（当前收件箱保留 {cnt} 条未读，直接发一句早安即可测试通道 B 无感注入）。"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @sleep_group.command("test_wake")
    async def cmd_test_wake(self, event: AstrMessageEvent):
        origin = event.unified_msg_origin
        now_dt = self._now()
        self._cancel_pending_soft_sleep(origin)
        event.should_call_llm(False)
        reply = await self._process_origin_wakeup(origin, now_dt, date_str=None, force=True)
        if reply is None:
            event.stop_event()
            yield event.plain_result("触发测试醒来失败（可能模型调用异常或返回为空，请查看后台日志）。")
            return
        # If currently inside a fixed sleep window, grant temporary awake time
        # so the user can immediately reply to verify history write-back.
        if active_sleep_range(now_dt, self.sleep_ranges) is not None:
            wake_until = (
                now_dt + timedelta(minutes=self.temp_wake_duration_min)
            ).timestamp()
            self.state_store.set_temp_wake_until(origin, wake_until, groggy=False)
        # Stop event so "/sleep test_wake" never falls through to the main LLM
        event.stop_event()
        return

    @filter.permission_type(filter.PermissionType.ADMIN)
    @sleep_group.command("clear")
    async def cmd_clear(self, event: AstrMessageEvent):
        origin = event.unified_msg_origin
        removed = self.inbox_store.clear(origin)
        event.should_call_llm(False)
        yield event.plain_result(f"已清空当前会话收件箱（共清除 {removed} 条）。")

    async def terminate(self) -> None:
        if self._scheduler_task is not None and not self._scheduler_task.done():
            self._scheduler_task.cancel()
        for task in list(self._soft_sleep_tasks.values()):
            if not task.done():
                task.cancel()
        self._soft_sleep_tasks.clear()
        logger.info("[SleepInbox] 插件已卸载")
