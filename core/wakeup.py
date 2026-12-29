"""Channel A proactive wakeup reply generation, bubble sending, and history write-back."""

from __future__ import annotations

import asyncio
import json
import random
from datetime import datetime
from typing import Any

from astrbot.api import logger
from astrbot.api.event import MessageChain

from .config import split_into_bubbles
from .store import CachedMessage


def format_messages_block(messages: list[CachedMessage], mode: str = "auto") -> tuple[str, str]:
    """Render cached overnight messages and a mode-specific instruction hint."""
    selected = messages
    if mode == "latest" and len(messages) > 5:
        selected = messages[-5:]

    lines = [f"[{m.time_str}] {m.content}" for m in selected]
    block = "\n".join(lines)

    if mode == "summary":
        hint = "消息较多时请自然挑重点一起回应或吐槽，不要像念清单一样逐条复读。"
    elif mode == "latest":
        hint = "优先自然承接最近的几条重点内容回应即可，不用逐条回顾。"
    else:
        # auto
        if len(messages) <= 3:
            hint = "只有寥寥几条，顺着对方提到的每件小事自然接话回应即可。"
        else:
            hint = "对方发了好几条，挑最有趣或最需要回应的重点自然汇总吐槽，并可顺嘴提一句睡着时发了好多消息。"

    return block, hint


def build_user_history_digest(messages: list[CachedMessage]) -> str:
    """Build a compact user turn string written back into conversation history."""
    if len(messages) == 1:
        m = messages[0]
        return f"（睡着期间 {m.time_str} 留言）{m.content}"
    parts = [f"[{m.time_str}] {m.content}" for m in messages]
    return "（睡着期间的留言）\n" + "\n".join(parts)


def _get_conv_manager(context: Any) -> Any | None:
    """Compatible accessor for AstrBot v4.2x ``conversation_manager`` and v4.30+ ``conversations``."""
    return getattr(context, "conversations", None) or getattr(
        context, "conversation_manager", None
    )


def _parse_history(raw_history: Any) -> list[dict[str, Any]]:
    if isinstance(raw_history, list):
        return [item for item in raw_history if isinstance(item, dict)]
    if isinstance(raw_history, str) and raw_history.strip():
        try:
            parsed = json.loads(raw_history)
            if isinstance(parsed, list):
                return [item for item in parsed if isinstance(item, dict)]
        except Exception:
            return []
    return []


async def fetch_persona_and_history(
    context: Any,
    origin: str,
    max_turns: int = 12,
) -> tuple[str, list[dict[str, Any]], str | None, list[dict[str, Any]]]:
    """Fetch ``(system_prompt, contexts_for_llm, cid, full_history)`` for ``origin``.

    Defensively handles AstrBot v4 API differences without crashing.
    """
    conv_mgr = _get_conv_manager(context)
    cid: str | None = None
    persona_id: str | None = None
    full_history: list[dict[str, Any]] = []

    if conv_mgr is not None:
        try:
            cid = await conv_mgr.get_curr_conversation_id(origin)
            if cid:
                conv = await conv_mgr.get_conversation(origin, cid)
                if conv is not None:
                    full_history = _parse_history(getattr(conv, "history", None))
                    persona_id = getattr(conv, "persona_id", None)
        except Exception as e:
            logger.warning(f"[SleepInbox] 读取会话历史失败（将降级继续）: {e}")

    system_prompt = ""
    begin_dialogs: list[dict[str, Any]] = []
    persona_mgr = getattr(context, "persona_manager", None)

    if persona_mgr is not None:
        persona_obj = None
        if persona_id and persona_id != "[%NONE]":
            # 1) Prefer non-raising v3 helper (AstrBot v4.30+)
            try:
                get_v3 = getattr(persona_mgr, "get_persona_v3_by_id", None)
                if callable(get_v3):
                    maybe = get_v3(persona_id)
                    persona_obj = await maybe if asyncio.iscoroutine(maybe) else maybe
            except Exception as e:
                logger.warning(f"[SleepInbox] get_persona_v3_by_id 失败，尝试回退: {e}")

            # 2) Fallback to get_persona (may raise ValueError if persona was renamed/deleted)
            if persona_obj is None:
                try:
                    get_persona = getattr(persona_mgr, "get_persona", None)
                    if callable(get_persona):
                        maybe = get_persona(persona_id)
                        persona_obj = await maybe if asyncio.iscoroutine(maybe) else maybe
                except Exception as e:
                    logger.warning(f"[SleepInbox] 读取指定人格 {persona_id} 失败，回退默认人格: {e}")

        # 3) Independent fallback to session/global default persona
        if persona_obj is None:
            try:
                get_default = getattr(persona_mgr, "get_default_persona_v3", None)
                if callable(get_default):
                    maybe = get_default(origin)
                    persona_obj = await maybe if asyncio.iscoroutine(maybe) else maybe
            except Exception as e:
                logger.warning(f"[SleepInbox] 读取默认人格失败（将降级继续）: {e}")

        if isinstance(persona_obj, dict):
            system_prompt = str(persona_obj.get("prompt") or "")
            raw_dialogs = persona_obj.get("begin_dialogs") or []
            begin_dialogs = _normalize_begin_dialogs(raw_dialogs)
        elif persona_obj is not None:
            system_prompt = str(
                getattr(persona_obj, "system_prompt", None)
                or getattr(persona_obj, "prompt", None)
                or ""
            )
            raw_dialogs = getattr(persona_obj, "begin_dialogs", None) or []
            begin_dialogs = _normalize_begin_dialogs(raw_dialogs)

    recent_history = full_history[-max_turns:] if max_turns > 0 else []
    contexts = [*begin_dialogs, *recent_history] if not recent_history else recent_history
    return system_prompt, contexts, cid, full_history


def _normalize_begin_dialogs(raw_dialogs: Any) -> list[dict[str, Any]]:
    """Convert AstrBot persona begin_dialogs (list[str] or list[dict]) to OpenAI messages."""
    if not isinstance(raw_dialogs, list) or not raw_dialogs:
        return []
    if all(isinstance(x, dict) for x in raw_dialogs):
        return list(raw_dialogs)
    # In AstrBot v3/v4, begin_dialogs is often an alternating list of user/assistant strings
    msgs: list[dict[str, Any]] = []
    for idx, text in enumerate(raw_dialogs):
        if not isinstance(text, str):
            continue
        role = "user" if idx % 2 == 0 else "assistant"
        msgs.append({"role": role, "content": text})
    return msgs


async def write_back_conversation_history(
    context: Any,
    origin: str,
    cid: str | None,
    full_history: list[dict[str, Any]],
    user_content: str | None,
    assistant_content: str,
) -> bool:
    """Append the overnight exchange back into AstrBot's persisted conversation history."""
    conv_mgr = _get_conv_manager(context)
    if conv_mgr is None:
        logger.warning("[SleepInbox] 未找到 conversation_manager，跳过写回历史")
        return False

    new_history = list(full_history)
    if user_content:
        new_history.append({"role": "user", "content": user_content})
    new_history.append({"role": "assistant", "content": assistant_content})

    try:
        target_cid = cid
        if not target_cid:
            target_cid = await conv_mgr.get_curr_conversation_id(origin)
        if not target_cid:
            new_conv = getattr(conv_mgr, "new_conversation", None)
            if callable(new_conv):
                target_cid = await new_conv(origin)

        update_fn = getattr(conv_mgr, "update_conversation", None)
        if callable(update_fn):
            await update_fn(
                unified_msg_origin=origin,
                conversation_id=target_cid,
                history=new_history,
            )
            return True
    except TypeError:
        # Fallback for positional-argument signature in older AstrBot versions
        try:
            await conv_mgr.update_conversation(origin, target_cid, new_history)
            return True
        except Exception as e:
            logger.warning(f"[SleepInbox] 写回会话历史失败（兼容回退）: {e}")
    except Exception as e:
        logger.warning(f"[SleepInbox] 写回会话历史失败: {e}")
    return False


async def send_bubbles(
    context: Any,
    origin: str,
    reply_text: str,
    split_enabled: bool = True,
    max_bubbles: int = 4,
    delay_min: float = 1.5,
    delay_max: float = 3.0,
) -> list[str]:
    """Send reply text as one or several short chat bubbles."""
    segments = (
        split_into_bubbles(reply_text, max_bubbles=max_bubbles)
        if split_enabled
        else [reply_text.strip()]
    )
    segments = [s for s in segments if s]
    if not segments:
        return []

    lo = min(delay_min, delay_max)
    hi = max(delay_min, delay_max)

    for idx, seg in enumerate(segments):
        if idx > 0 and hi > 0:
            await asyncio.sleep(random.uniform(lo, hi))
        chain = MessageChain().message(seg)
        await context.send_message(origin, chain)

    return segments


async def run_proactive_wakeup(
    context: Any,
    origin: str,
    messages: list[CachedMessage],
    now_dt: datetime,
    *,
    mode: str,
    prompt_template: str,
    empty_greeting_prompt: str,
    history_turns: int,
    split_enabled: bool,
    max_bubbles: int,
    delay_min: float,
    delay_max: float,
) -> str | None:
    """Generate and deliver a proactive wakeup reply, then write back history."""
    try:
        provider_id = await context.get_current_chat_provider_id(umo=origin)
    except TypeError:
        provider_id = await context.get_current_chat_provider_id(origin)
    except Exception as e:
        logger.error(f"[SleepInbox] 获取当前会话模型失败 ({origin}): {e}")
        return None

    system_prompt, contexts, cid, full_history = await fetch_persona_and_history(
        context, origin, max_turns=history_turns
    )

    current_time_str = now_dt.strftime("%H:%M")
    if messages:
        messages_block, mode_hint = format_messages_block(messages, mode=mode)
        try:
            prompt = prompt_template.format(
                current_time=current_time_str,
                message_count=len(messages),
                mode_hint=mode_hint,
                messages_block=messages_block,
            )
        except Exception:
            prompt = (
                f"现在是 {current_time_str}，你刚睡醒看到对方睡着期间发来的 {len(messages)} 条消息：\n"
                f"{messages_block}\n请以你原本的自然聊天口吻自然回复。"
            )
        user_digest: str | None = build_user_history_digest(messages)
    else:
        try:
            prompt = empty_greeting_prompt.format(current_time=current_time_str)
        except Exception:
            prompt = f"现在是 {current_time_str}，你刚睡醒，简短自然地跟对方打个早安招呼。"
        user_digest = None

    try:
        llm_kwargs: dict[str, Any] = {
            "chat_provider_id": provider_id,
            "prompt": prompt,
            "contexts": contexts,
        }
        if system_prompt:
            llm_kwargs["system_prompt"] = system_prompt
        response = await context.llm_generate(**llm_kwargs)
        reply_text = (getattr(response, "completion_text", "") or "").strip()
    except Exception as e:
        logger.error(f"[SleepInbox] 生成醒来回复失败 ({origin}): {e}")
        return None

    if not reply_text:
        logger.warning(f"[SleepInbox] 模型返回空醒来回复 ({origin})")
        return None

    sent_segments = await send_bubbles(
        context=context,
        origin=origin,
        reply_text=reply_text,
        split_enabled=split_enabled,
        max_bubbles=max_bubbles,
        delay_min=delay_min,
        delay_max=delay_max,
    )
    if not sent_segments:
        return None

    written = await write_back_conversation_history(
        context=context,
        origin=origin,
        cid=cid,
        full_history=full_history,
        user_content=user_digest,
        assistant_content="\n".join(sent_segments),
    )
    logger.info(
        "[SleepInbox] 已推送醒来回复 | origin=%s | 未读=%d | 气泡=%d | 写回历史=%s",
        origin,
        len(messages),
        len(sent_segments),
        written,
    )
    return "\n".join(sent_segments)
