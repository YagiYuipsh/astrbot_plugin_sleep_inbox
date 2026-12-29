"""Unit tests for astrbot_plugin_sleep_inbox (runs without AstrBot runtime installed)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def _install_fake_astrbot_modules() -> None:
    """Provide lightweight stubs for AstrBot APIs so plugin code can be tested locally."""
    if "astrbot" in sys.modules:
        return

    astrbot_mod = types.ModuleType("astrbot")
    api_mod = types.ModuleType("astrbot.api")
    event_mod = types.ModuleType("astrbot.api.event")
    provider_mod = types.ModuleType("astrbot.api.provider")
    star_mod = types.ModuleType("astrbot.api.star")
    agents_mod = types.ModuleType("astrbot.api.agents")
    comp_mod = types.ModuleType("astrbot.api.message_components")
    core_mod = types.ModuleType("astrbot.core")
    core_star_mod = types.ModuleType("astrbot.core.star")
    core_star_tools_mod = types.ModuleType("astrbot.core.star.star_tools")

    class _DummyLogger:
        def info(self, *args, **kwargs):
            pass

        def warning(self, *args, **kwargs):
            pass

        def error(self, *args, **kwargs):
            pass

    class _MessageChain:
        def __init__(self) -> None:
            self.parts: list[str] = []

        def message(self, text: str) -> "_MessageChain":
            self.parts.append(text)
            return self

    class _Filter:
        class EventMessageType:
            ALL = "ALL"

        class PermissionType:
            ADMIN = "ADMIN"
            MEMBER = "MEMBER"

        @staticmethod
        def event_message_type(*args, **kwargs):
            return lambda fn: fn

        @staticmethod
        def permission_type(*args, **kwargs):
            return lambda fn: fn

        @staticmethod
        def on_llm_request(*args, **kwargs):
            return lambda fn: fn

        @staticmethod
        def on_platform_loaded(*args, **kwargs):
            return lambda fn: fn

        @staticmethod
        def command_group(name: str):
            def _decorator(fn):
                fn.command = lambda _sub: (lambda sub_fn: sub_fn)
                return fn

            return _decorator

    class _Star:
        def __init__(self, context) -> None:
            self.context = context

    class _TextPart:
        def __init__(self, text: str) -> None:
            self.text = text
            self.is_temp = False

        def mark_as_temp(self) -> "_TextPart":
            self.is_temp = True
            return self

    class _Plain:
        def __init__(self, text: str) -> None:
            self.text = text

    class _Image:
        pass

    class _Record:
        pass

    class _Video:
        pass

    class _Face:
        pass

    class _File:
        pass

    class _StarTools:
        _override_dir: Path | None = None

        @classmethod
        def get_data_dir(cls, plugin_name: str = "astrbot_plugin_sleep_inbox") -> Path:
            assert cls._override_dir is not None
            return cls._override_dir

    api_mod.AstrBotConfig = dict
    api_mod.logger = _DummyLogger()
    event_mod.AstrMessageEvent = object
    event_mod.MessageChain = _MessageChain
    event_mod.filter = _Filter
    provider_mod.ProviderRequest = object
    star_mod.Context = object
    star_mod.Star = _Star
    star_mod.register = lambda *a, **kw: (lambda cls: cls)
    agents_mod.TextPart = _TextPart
    comp_mod.Plain = _Plain
    comp_mod.Image = _Image
    comp_mod.Record = _Record
    comp_mod.Video = _Video
    comp_mod.Face = _Face
    comp_mod.File = _File
    core_star_tools_mod.StarTools = _StarTools

    sys.modules["astrbot"] = astrbot_mod
    sys.modules["astrbot.api"] = api_mod
    sys.modules["astrbot.api.event"] = event_mod
    sys.modules["astrbot.api.provider"] = provider_mod
    sys.modules["astrbot.api.star"] = star_mod
    sys.modules["astrbot.api.agents"] = agents_mod
    sys.modules["astrbot.api.message_components"] = comp_mod
    sys.modules["astrbot.core"] = core_mod
    sys.modules["astrbot.core.star"] = core_star_mod
    sys.modules["astrbot.core.star.star_tools"] = core_star_tools_mod


_install_fake_astrbot_modules()

# Load plugin package dynamically so tests work regardless of PYTHONPATH
if str(PLUGIN_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT.parent))

from astrbot_plugin_sleep_inbox.core.config import (  # noqa: E402
    active_sleep_range,
    compute_soft_sleep_until,
    get_zoneinfo,
    is_in_soft_sleep_window,
    matches_soft_sleep_keyword,
    matches_wake_command,
    parse_time_ranges,
    split_into_bubbles,
)
from astrbot_plugin_sleep_inbox.core.store import (  # noqa: E402
    SleepInboxStore,
    SleepStateStore,
)
from astrbot_plugin_sleep_inbox.main import SleepInboxPlugin  # noqa: E402


class FakeEvent:
    def __init__(
        self,
        text: str,
        origin: str = "test_platform:FriendMessage:user1",
        private: bool = True,
        sender: str = "测试用户",
        extra_segments: list | None = None,
        admin: bool = True,
    ) -> None:
        self._text = text
        self.unified_msg_origin = origin
        self._private = private
        self._sender = sender
        self._extra = extra_segments or []
        self._admin = admin
        self.stopped = False
        self.call_llm = True

    def get_message_str(self) -> str:
        return self._text

    def get_messages(self) -> list:
        from astrbot.api import message_components as Comp

        segs: list = []
        if self._text:
            segs.append(Comp.Plain(self._text))
        segs.extend(self._extra)
        return segs

    def is_private_chat(self) -> bool:
        return self._private

    def is_admin(self) -> bool:
        return self._admin

    def get_sender_name(self) -> str:
        return self._sender

    def should_call_llm(self, val: bool) -> None:
        self.call_llm = val

    def stop_event(self) -> None:
        self.stopped = True

    def plain_result(self, text: str) -> str:
        return text


class FakeConv:
    def __init__(self, history: list[dict], persona_id: str = "小助手") -> None:
        self.history = json.dumps(history, ensure_ascii=False)
        self.persona_id = persona_id


class FakeConvManager:
    def __init__(self) -> None:
        self.convs: dict[str, FakeConv] = {
            "cid-1": FakeConv([{"role": "user", "content": "晚安"}, {"role": "assistant", "content": "晚安啦"}])
        }
        self.updated_history: list[dict] | None = None

    async def get_curr_conversation_id(self, origin: str) -> str:
        return "cid-1"

    async def get_conversation(self, origin: str, cid: str) -> FakeConv:
        return self.convs[cid]

    async def update_conversation(
        self, unified_msg_origin: str, conversation_id: str | None, history: list[dict]
    ) -> None:
        self.updated_history = history
        self.convs[conversation_id or "cid-1"].history = json.dumps(
            history, ensure_ascii=False
        )


class FakePersonaManager:
    def __init__(self, raise_on_get: bool = False) -> None:
        self.raise_on_get = raise_on_get

    async def get_persona(self, persona_id: str) -> dict:
        if self.raise_on_get:
            raise ValueError(f"Persona {persona_id} does not exist")
        return {"prompt": f"你是{persona_id}", "begin_dialogs": []}

    async def get_default_persona_v3(self, umo: str | None = None) -> dict:
        return {"prompt": "你是默认小助手", "begin_dialogs": []}


class FakeLLMResp:
    def __init__(self, text: str) -> None:
        self.completion_text = text


class FakeContext:
    def __init__(self, reply_text: str = "刚醒揉眼睛\n昨晚怎么又熬到两点多呀\n拉面我今天也想吃") -> None:
        self.conversations = FakeConvManager()
        self.persona_manager = FakePersonaManager()
        self.reply_text = reply_text
        self.sent_messages: list[tuple[str, list[str]]] = []
        self.llm_calls: list[dict] = []

    async def get_current_chat_provider_id(self, umo: str) -> str:
        return "provider-main"

    async def llm_generate(self, **kwargs) -> FakeLLMResp:
        self.llm_calls.append(kwargs)
        return FakeLLMResp(self.reply_text)

    async def send_message(self, origin: str, chain) -> None:
        self.sent_messages.append((origin, list(chain.parts)))


class FakeProviderRequest:
    def __init__(self, prompt: str = "早安呀") -> None:
        self.prompt = prompt
        self.extra_user_content_parts: list = []


# --------------------------------------------------------------------------- #
#  Pure logic tests
# --------------------------------------------------------------------------- #


def _make_plugin(
    tmp_path: Path,
    ctx: FakeContext,
    now_ref: list[datetime],
    extra_cfg: dict | None = None,
) -> SleepInboxPlugin:
    from astrbot.core.star.star_tools import StarTools

    StarTools._override_dir = tmp_path
    cfg = {
        "enabled": True,
        "private_chat_only": True,
        "schedule_settings": {
            "sleep_time_ranges": ["01:00-08:00"],
            "wakeup_random_delay_min": 10,
            "wakeup_random_delay_max": 10,
        },
        "soft_sleep_settings": {
            "soft_sleep_enabled": True,
            "soft_sleep_earliest_time": "23:00",
            "soft_sleep_keywords": ["晚安", "睡了"],
            "soft_sleep_delay_minutes": 0,
        },
        "wake_settings": {
            "wake_commands": ["醒醒", "起床了"],
            "temp_wake_duration_minutes": 5,
        },
        "inbox_settings": {
            "bubble_split_enabled": True,
            "bubble_max_count": 4,
            "bubble_delay_min_sec": 0.0,
            "bubble_delay_max_sec": 0.0,
        },
        "proactive_cooperation": {
            "empty_wakeup_greeting_enabled": False,
        },
    }
    if extra_cfg:
        cfg.update(extra_cfg)
    plugin = SleepInboxPlugin(ctx, cfg)
    plugin._now = lambda: now_ref[0]  # type: ignore[method-assign]
    return plugin


class TestSleepInboxPlugin(unittest.TestCase):
    def test_overnight_sleep_window_and_soft_sleep_window(self):
        ranges = parse_time_ranges(["23:30-08:00"])
        assert len(ranges) == 1
        assert active_sleep_range(datetime(2026, 12, 25, 23, 29), ranges) is None
        assert active_sleep_range(datetime(2026, 12, 25, 23, 30), ranges) is not None
        assert active_sleep_range(datetime(2026, 12, 26, 2, 15), ranges) is not None
        assert active_sleep_range(datetime(2026, 12, 26, 8, 0), ranges) is None

        fixed = parse_time_ranges(["01:00-08:00"])
        assert is_in_soft_sleep_window(datetime(2026, 12, 25, 22, 59), "23:00", fixed) is False
        assert is_in_soft_sleep_window(datetime(2026, 12, 25, 23, 15), "23:00", fixed) is True
        assert is_in_soft_sleep_window(datetime(2026, 12, 26, 0, 30), "23:00", fixed) is True
        assert is_in_soft_sleep_window(datetime(2026, 12, 26, 14, 0), "23:00", fixed) is False

        until = compute_soft_sleep_until(datetime(2026, 12, 25, 23, 30), fixed)
        assert until == datetime(2026, 12, 26, 8, 0)

    def test_wake_commands_keywords_and_bubbles(self):
        assert matches_wake_command("醒醒", ["醒醒", "起床了"]) is True
        assert matches_wake_command("/起床了", ["醒醒", "起床了"]) is True
        assert matches_wake_command("你醒醒吧别睡了", ["醒醒"]) is False

        assert matches_soft_sleep_keyword("我先睡啦 晚安", ["晚安", "睡了"]) is True
        assert (
            matches_soft_sleep_keyword(
                "这是一篇超过六十个字的长段落文章里面刚好提到了晚安两个字所以不应该触发自动入睡倒计时" * 2,
                ["晚安"],
            )
            is False
        )

        bubbles = split_into_bubbles("第一句\n\n第二句\n第三句\n第四句\n第五句", max_bubbles=3)
        assert bubbles == ["第一句", "第二句", "第三句\n第四句\n第五句"]

    def test_store_ttl_and_max_cap(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            store = SleepInboxStore(tmp_path)
            base = datetime(2026, 12, 25, 2, 0)
            store.add_message("u1", "很久以前", "我", base - timedelta(hours=15), max_messages=3, ttl_hours=12)
            store.add_message("u1", "第一条", "我", base, max_messages=3, ttl_hours=12)
            store.add_message("u1", "第二条", "我", base + timedelta(minutes=1), max_messages=3, ttl_hours=12)
            store.add_message("u1", "第三条", "我", base + timedelta(minutes=2), max_messages=3, ttl_hours=12)
            store.add_message("u1", "第四条", "我", base + timedelta(minutes=3), max_messages=3, ttl_hours=12)

            reloaded = SleepInboxStore(tmp_path)
            msgs = reloaded.get_messages("u1", now_ts=(base + timedelta(hours=1)).timestamp(), ttl_hours=12)
            assert [m.content for m in msgs] == ["第二条", "第三条", "第四条"]

    def test_silent_capture_and_channel_a_wakeup_with_history_writeback(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)

            async def _run():
                from astrbot.api import message_components as Comp

                ctx = FakeContext()
                now_ref = [datetime(2026, 12, 25, 2, 15)]
                plugin = _make_plugin(tmp_path, ctx, now_ref)

                ev1 = FakeEvent("刚打完一把游戏")
                await plugin.on_all_messages(ev1)
                assert ev1.stopped is True
                assert ev1.call_llm is False

                now_ref[0] = datetime(2026, 12, 25, 2, 20)
                ev2 = FakeEvent("明天想吃拉面", extra_segments=[Comp.Image()])
                await plugin.on_all_messages(ev2)
                assert ev2.stopped is True

                now_ref[0] = datetime(2026, 12, 25, 8, 5)
                await plugin._scheduler_tick(now_ref[0])
                assert len(ctx.sent_messages) == 0

                now_ref[0] = datetime(2026, 12, 25, 8, 11)
                await plugin._scheduler_tick(now_ref[0])
                assert len(ctx.sent_messages) == 3
                assert ctx.llm_calls[0]["system_prompt"] == "你是小助手"
                assert ctx.conversations.updated_history is not None
                assert len(ctx.conversations.updated_history) == 4
                assert "拉面" in ctx.conversations.updated_history[-2]["content"]
                assert "[图片]" in ctx.conversations.updated_history[-2]["content"]
                assert plugin.inbox_store.get_messages(ev1.unified_msg_origin) == []

                await plugin._scheduler_tick(datetime(2026, 12, 25, 8, 15))
                assert len(ctx.sent_messages) == 3
                await plugin.terminate()

            asyncio.run(_run())

    def test_channel_b_lazy_inject_prevents_channel_a_duplicate(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)

            async def _run():
                ctx = FakeContext()
                now_ref = [datetime(2026, 12, 25, 2, 30)]
                plugin = _make_plugin(tmp_path, ctx, now_ref)

                ev = FakeEvent("半夜想吃夜宵")
                await plugin.on_all_messages(ev)
                assert ev.stopped is True

                now_ref[0] = datetime(2026, 12, 25, 8, 3)
                ev_morning = FakeEvent("早安呀")
                await plugin.on_all_messages(ev_morning)
                assert ev_morning.stopped is False

                req = FakeProviderRequest("早安呀")
                await plugin.on_llm_request_inject_inbox(ev_morning, req)
                assert len(req.extra_user_content_parts) == 1
                assert "半夜想吃夜宵" in req.extra_user_content_parts[0].text
                assert plugin.inbox_store.get_messages(ev.unified_msg_origin) == []

                now_ref[0] = datetime(2026, 12, 25, 8, 11)
                await plugin._scheduler_tick(now_ref[0])
                assert len(ctx.sent_messages) == 0
                await plugin.terminate()

            asyncio.run(_run())

    def test_wake_command_and_soft_sleep_cancellation(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)

            async def _run():
                ctx = FakeContext()
                now_ref = [datetime(2026, 12, 25, 23, 20)]
                plugin = _make_plugin(
                    tmp_path,
                    ctx,
                    now_ref,
                    extra_cfg={
                        "soft_sleep_settings": {
                            "soft_sleep_enabled": True,
                            "soft_sleep_earliest_time": "23:00",
                            "soft_sleep_keywords": ["晚安"],
                            "soft_sleep_delay_minutes": 3,
                        }
                    },
                )

                ev_gn = FakeEvent("晚安啦")
                await plugin.on_all_messages(ev_gn)
                assert ev_gn.stopped is False
                assert ev_gn.unified_msg_origin in plugin._soft_sleep_tasks

                ev_more = FakeEvent("对了明天记得带伞")
                await plugin.on_all_messages(ev_more)
                assert ev_more.stopped is False
                assert ev_gn.unified_msg_origin not in plugin._soft_sleep_tasks

                plugin.soft_sleep_delay_min = 0
                await plugin.on_all_messages(FakeEvent("真的晚安"))
                now_ref[0] = datetime(2026, 12, 25, 23, 25)
                ev_sleep_msg = FakeEvent("补一句秘密")
                await plugin.on_all_messages(ev_sleep_msg)
                assert ev_sleep_msg.stopped is True

                ev_wake = FakeEvent("醒醒")
                await plugin.on_all_messages(ev_wake)
                assert ev_wake.stopped is False

                req = FakeProviderRequest("醒醒")
                await plugin.on_llm_request_inject_inbox(ev_wake, req)
                assert len(req.extra_user_content_parts) == 2
                assert "迷糊" in req.extra_user_content_parts[0].text
                assert req.extra_user_content_parts[0].is_temp is True
                assert "补一句秘密" in req.extra_user_content_parts[1].text
                assert req.extra_user_content_parts[1].is_temp is False

                await plugin.terminate()

            asyncio.run(_run())

    def test_persona_fallback_when_bound_persona_deleted(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)

            async def _run():
                ctx = FakeContext()
                ctx.persona_manager = FakePersonaManager(raise_on_get=True)
                now_ref = [datetime(2026, 12, 25, 2, 15)]
                plugin = _make_plugin(tmp_path, ctx, now_ref)

                await plugin.on_all_messages(FakeEvent("测试回退默认人格"))
                now_ref[0] = datetime(2026, 12, 25, 8, 15)
                await plugin._scheduler_tick(now_ref[0])
                assert ctx.llm_calls[0]["system_prompt"] == "你是默认小助手"
                await plugin.terminate()

            asyncio.run(_run())

    def test_cmd_test_wake_stops_event_and_grants_temp_wake_in_sleep_window(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)

            async def _run():
                ctx = FakeContext()
                now_ref = [datetime(2026, 12, 26, 6, 30)]
                plugin = _make_plugin(tmp_path, ctx, now_ref)

                await plugin.on_all_messages(FakeEvent("测试睡着期间的留言"))

                # Non-admin "/sleep" or English "sleep well" during sleep must still be intercepted
                non_admin_cmd = FakeEvent("/sleep status", admin=False)
                await plugin.on_all_messages(non_admin_cmd)
                assert non_admin_cmd.stopped is True

                english_msg = FakeEvent("sleep well!", admin=True)
                await plugin.on_all_messages(english_msg)
                assert english_msg.stopped is True

                cmd_ev = FakeEvent("/sleep test_wake", admin=True)
                outputs = []
                async for out in plugin.cmd_test_wake(cmd_ev):
                    outputs.append(out)
                assert outputs == []
                assert cmd_ev.stopped is True
                assert cmd_ev.call_llm is False
                assert len(ctx.sent_messages) == 3

                # Immediate follow-up inside 01:00-08:00 should NOT be intercepted
                follow_ev = FakeEvent("收到醒来回复后的追问")
                await plugin.on_all_messages(follow_ev)
                assert follow_ev.stopped is False
                await plugin.terminate()

            asyncio.run(_run())

    def test_timezone_fallback_without_tzdata(self):
        tz_sh = get_zoneinfo("Asia/Shanghai")
        assert tz_sh is not None
        assert tz_sh.utcoffset(datetime(2026, 12, 29, 12, 0)) == timedelta(hours=8)

        tz_offset = get_zoneinfo("UTC+8")
        assert tz_offset is not None
        assert tz_offset.utcoffset(datetime(2026, 12, 29, 12, 0)) == timedelta(hours=8)

        tz_neg = get_zoneinfo("-05:00")
        assert tz_neg is not None
        assert tz_neg.utcoffset(datetime(2026, 12, 29, 12, 0)) == timedelta(hours=-5)

        assert get_zoneinfo("Invalid/NonExistentZone") is None


if __name__ == "__main__":
    unittest.main(verbosity=2)
