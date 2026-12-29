"""Atomic JSON persistence for sleep inbox messages and per-session sleep state."""

from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any


@dataclass
class CachedMessage:
    """One message captured while the bot is asleep."""

    timestamp: float
    time_str: str
    sender_name: str
    content: str


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Atomically write JSON to ``path`` so crashes never leave half-written files."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


class SleepInboxStore:
    """Persists overnight unread messages per ``unified_msg_origin``."""

    def __init__(self, data_dir: Path) -> None:
        self._path = data_dir / "sleep_inbox.json"
        self._messages: dict[str, list[CachedMessage]] = {}
        self.load()

    def load(self) -> None:
        raw = _read_json(self._path)
        loaded: dict[str, list[CachedMessage]] = {}
        for origin, items in raw.items():
            if not isinstance(items, list):
                continue
            parsed: list[CachedMessage] = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                content = str(item.get("content") or "").strip()
                if not content:
                    continue
                try:
                    ts = float(item.get("timestamp", 0.0))
                except (TypeError, ValueError):
                    ts = 0.0
                parsed.append(
                    CachedMessage(
                        timestamp=ts,
                        time_str=str(item.get("time_str") or ""),
                        sender_name=str(item.get("sender_name") or ""),
                        content=content,
                    )
                )
            if parsed:
                loaded[str(origin)] = parsed
        self._messages = loaded

    def save(self) -> None:
        payload = {
            origin: [asdict(m) for m in msgs]
            for origin, msgs in self._messages.items()
            if msgs
        }
        _atomic_write_json(self._path, payload)

    def add_message(
        self,
        origin: str,
        content: str,
        sender_name: str,
        now_dt: datetime,
        max_messages: int = 20,
        ttl_hours: int = 12,
    ) -> CachedMessage:
        """Append one captured message, prune expired/excess items, and persist."""
        now_ts = now_dt.timestamp()
        msg = CachedMessage(
            timestamp=now_ts,
            time_str=now_dt.strftime("%H:%M"),
            sender_name=sender_name,
            content=content.strip(),
        )
        items = self._prune_list(
            self._messages.get(origin, []), now_ts, ttl_hours
        )
        items.append(msg)
        if max_messages > 0 and len(items) > max_messages:
            items = items[-max_messages:]
        self._messages[origin] = items
        self.save()
        return msg

    def get_messages(
        self,
        origin: str,
        now_ts: float | None = None,
        ttl_hours: int = 12,
    ) -> list[CachedMessage]:
        """Return unexpired cached messages for ``origin`` (read-only copy)."""
        ts = time.time() if now_ts is None else now_ts
        raw_items = self._messages.get(origin, [])
        pruned = self._prune_list(raw_items, ts, ttl_hours)
        if len(pruned) != len(raw_items):
            if pruned:
                self._messages[origin] = pruned
            else:
                self._messages.pop(origin, None)
            self.save()
        return list(pruned)

    def pop_messages(
        self,
        origin: str,
        now_ts: float | None = None,
        ttl_hours: int = 12,
    ) -> list[CachedMessage]:
        """Return unexpired cached messages for ``origin`` and clear the inbox."""
        msgs = self.get_messages(origin, now_ts=now_ts, ttl_hours=ttl_hours)
        if origin in self._messages:
            self._messages.pop(origin, None)
            self.save()
        return msgs

    def clear(self, origin: str) -> int:
        """Clear all messages for ``origin`` and return how many were removed."""
        removed = len(self._messages.pop(origin, []))
        if removed:
            self.save()
        return removed

    def origins_with_messages(
        self,
        now_ts: float | None = None,
        ttl_hours: int = 12,
    ) -> list[str]:
        """List all origins that currently have unexpired unread messages."""
        ts = time.time() if now_ts is None else now_ts
        origins: list[str] = []
        for origin in list(self._messages.keys()):
            if self.get_messages(origin, now_ts=ts, ttl_hours=ttl_hours):
                origins.append(origin)
        return origins

    @staticmethod
    def _prune_list(
        items: list[CachedMessage],
        now_ts: float,
        ttl_hours: int,
    ) -> list[CachedMessage]:
        if ttl_hours <= 0:
            return list(items)
        cutoff = now_ts - ttl_hours * 3600.0
        return [m for m in items if m.timestamp >= cutoff]


class SleepStateStore:
    """Persists soft-sleep deadlines, forced test sleep, known origins, and daily wakeup plan."""

    def __init__(self, data_dir: Path) -> None:
        self._path = data_dir / "sleep_state.json"
        self._sessions: dict[str, dict[str, Any]] = {}
        self._daily_schedule: dict[str, Any] = {}
        self.load()

    def load(self) -> None:
        raw = _read_json(self._path)
        sessions = raw.get("sessions", {})
        daily = raw.get("daily_schedule", {})
        self._sessions = sessions if isinstance(sessions, dict) else {}
        self._daily_schedule = daily if isinstance(daily, dict) else {}

    def save(self) -> None:
        _atomic_write_json(
            self._path,
            {
                "sessions": self._sessions,
                "daily_schedule": self._daily_schedule,
            },
        )

    def _ensure_session(self, origin: str) -> dict[str, Any]:
        sess = self._sessions.get(origin)
        if not isinstance(sess, dict):
            sess = {}
            self._sessions[origin] = sess
        return sess

    def touch_origin(self, origin: str, now_ts: float) -> None:
        """Record an active private-chat origin so empty-greeting mode knows where to send."""
        sess = self._ensure_session(origin)
        if sess.get("last_seen", 0.0) < now_ts - 60.0:
            sess["last_seen"] = now_ts
            self.save()

    def known_origins(self) -> list[str]:
        return list(self._sessions.keys())

    # -- Soft sleep -------------------------------------------------------- #

    def set_soft_sleep_until(self, origin: str, until_ts: float) -> None:
        sess = self._ensure_session(origin)
        sess["soft_sleep_until"] = float(until_ts)
        self.save()

    def get_soft_sleep_until(self, origin: str) -> float | None:
        sess = self._sessions.get(origin, {})
        val = sess.get("soft_sleep_until")
        return float(val) if isinstance(val, (int, float)) else None

    def clear_soft_sleep(self, origin: str) -> None:
        sess = self._sessions.get(origin)
        if isinstance(sess, dict) and "soft_sleep_until" in sess:
            sess.pop("soft_sleep_until", None)
            self.save()

    # -- Forced sleep (testing) -------------------------------------------- #

    def set_forced_sleep(self, origin: str, enabled: bool) -> None:
        sess = self._ensure_session(origin)
        if enabled:
            sess["forced_sleep"] = True
        else:
            sess.pop("forced_sleep", None)
        self.save()

    def is_forced_sleep(self, origin: str) -> bool:
        return bool(self._sessions.get(origin, {}).get("forced_sleep", False))

    # -- Temp wake & groggy flag (in-memory or persisted) ------------------ #

    def set_temp_wake_until(self, origin: str, until_ts: float, groggy: bool = False) -> None:
        sess = self._ensure_session(origin)
        sess["temp_wake_until"] = float(until_ts)
        if groggy:
            sess["pending_groggy_hint"] = True
        self.save()

    def get_temp_wake_until(self, origin: str) -> float | None:
        val = self._sessions.get(origin, {}).get("temp_wake_until")
        return float(val) if isinstance(val, (int, float)) else None

    def clear_temp_wake(self, origin: str) -> None:
        sess = self._sessions.get(origin)
        if isinstance(sess, dict):
            changed = False
            for k in ("temp_wake_until", "pending_groggy_hint"):
                if k in sess:
                    sess.pop(k, None)
                    changed = True
            if changed:
                self.save()

    def consume_groggy_hint(self, origin: str) -> bool:
        sess = self._sessions.get(origin)
        if isinstance(sess, dict) and sess.get("pending_groggy_hint"):
            sess.pop("pending_groggy_hint", None)
            self.save()
            return True
        return False

    # -- Daily random wakeup plan ------------------------------------------ #

    def get_daily_plan(self, date_str: str) -> dict[str, Any] | None:
        if self._daily_schedule.get("date") == date_str:
            return dict(self._daily_schedule)
        return None

    def set_daily_plan(self, date_str: str, trigger_ts: float, trigger_str: str) -> dict[str, Any]:
        self._daily_schedule = {
            "date": date_str,
            "trigger_ts": float(trigger_ts),
            "trigger_str": trigger_str,
            "completed_origins": [],
        }
        self.save()
        return dict(self._daily_schedule)

    def is_wakeup_completed_today(self, date_str: str, origin: str) -> bool:
        if self._daily_schedule.get("date") != date_str:
            return False
        return origin in self._daily_schedule.get("completed_origins", [])

    def mark_wakeup_completed_today(self, date_str: str, origin: str) -> None:
        if self._daily_schedule.get("date") != date_str:
            self._daily_schedule = {
                "date": date_str,
                "trigger_ts": 0.0,
                "trigger_str": "",
                "completed_origins": [],
            }
        completed: list[str] = self._daily_schedule.setdefault("completed_origins", [])
        if origin not in completed:
            completed.append(origin)
            self.save()
