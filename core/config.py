"""Pure-function configuration parsing, time-window math, and bubble splitting."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, time as dt_time, timedelta, timezone as dt_timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo

TIME_PATTERN = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
RANGE_PATTERN = re.compile(r"^\s*([01]?\d|2[0-3]):([0-5]\d)\s*-\s*([01]?\d|2[0-3]):([0-5]\d)\s*$")
UTC_OFFSET_PATTERN = re.compile(r"^(?:UTC|GMT)?\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?$", re.IGNORECASE)

# Standard fixed-offset fallback for hosts/containers lacking system tzdata (e.g. Windows / minimal Docker)
_FIXED_OFFSET_ZONES: dict[str, tuple[int, int]] = {
    "utc": (0, 0),
    "etc/utc": (0, 0),
    "gmt": (0, 0),
    "etc/gmt": (0, 0),
    "asia/shanghai": (8, 0),
    "asia/chongqing": (8, 0),
    "asia/harbin": (8, 0),
    "asia/urumqi": (8, 0),
    "asia/hong_kong": (8, 0),
    "asia/macau": (8, 0),
    "asia/taipei": (8, 0),
    "asia/singapore": (8, 0),
    "asia/kuala_lumpur": (8, 0),
    "prc": (8, 0),
    "asia/tokyo": (9, 0),
    "asia/seoul": (9, 0),
    "asia/bangkok": (7, 0),
    "asia/jakarta": (7, 0),
    "asia/ho_chi_minh": (7, 0),
    "asia/kolkata": (5, 30),
    "asia/dubai": (4, 0),
}


@dataclass(frozen=True)
class TimeRange:
    """A daily time window ``[start, end)`` supporting overnight wrap."""

    start_minutes: int
    end_minutes: int
    raw: str

    @property
    def is_overnight(self) -> bool:
        return self.start_minutes > self.end_minutes

    def contains(self, dt: datetime) -> bool:
        """Return whether ``dt`` falls within this daily window."""
        cur = dt.hour * 60 + dt.minute
        if self.start_minutes == self.end_minutes:
            return False
        if not self.is_overnight:
            return self.start_minutes <= cur < self.end_minutes
        return cur >= self.start_minutes or cur < self.end_minutes

    def current_window_end(self, dt: datetime) -> datetime | None:
        """If ``dt`` is inside this window, return the concrete wakeup datetime."""
        if not self.contains(dt):
            return None
        eh, em = divmod(self.end_minutes, 60)
        end_dt = dt.replace(hour=eh, minute=em, second=0, microsecond=0)
        if self.is_overnight and (dt.hour * 60 + dt.minute) >= self.start_minutes:
            end_dt += timedelta(days=1)
        return end_dt

    def next_end_after(self, dt: datetime) -> datetime:
        """Return the earliest upcoming window end strictly after ``dt``."""
        eh, em = divmod(self.end_minutes, 60)
        candidate = dt.replace(hour=eh, minute=em, second=0, microsecond=0)
        if candidate <= dt:
            candidate += timedelta(days=1)
        return candidate


def get_zoneinfo(tz_name: str) -> tzinfo | None:
    """Return ``tzinfo`` for ``tz_name`` with zero-dependency fixed-offset fallback."""
    if not tz_name or not isinstance(tz_name, str):
        return None
    cleaned = tz_name.strip()
    if not cleaned:
        return None
    try:
        return ZoneInfo(cleaned)
    except Exception:
        pass

    lowered = cleaned.lower()
    if lowered in _FIXED_OFFSET_ZONES:
        hours, minutes = _FIXED_OFFSET_ZONES[lowered]
        return dt_timezone(timedelta(hours=hours, minutes=minutes), name=cleaned)

    m = UTC_OFFSET_PATTERN.match(cleaned)
    if m:
        sign = 1 if m.group(1) == "+" else -1
        hours = int(m.group(2))
        minutes = int(m.group(3) or "0")
        if hours <= 14 and minutes < 60 and not (hours == 14 and minutes > 0):
            delta = sign * timedelta(hours=hours, minutes=minutes)
            return dt_timezone(delta, name=cleaned)

    return None


def now_in_tz(tz_name: str) -> datetime:
    """Return current timezone-aware (or local fallback) datetime."""
    tz = get_zoneinfo(tz_name)
    return datetime.now(tz) if tz is not None else datetime.now()


def parse_hhmm(value: str, fallback: tuple[int, int]) -> tuple[int, int]:
    """Parse ``HH:MM`` into ``(hour, minute)`` with safe fallback."""
    if isinstance(value, str):
        m = TIME_PATTERN.match(value.strip())
        if m:
            return int(m.group(1)), int(m.group(2))
    return fallback


def parse_time_ranges(raw_ranges: list[Any] | None) -> list[TimeRange]:
    """Parse list of ``HH:MM-HH:MM`` strings into ``TimeRange`` objects."""
    result: list[TimeRange] = []
    if not isinstance(raw_ranges, list):
        return result
    for item in raw_ranges:
        if not isinstance(item, str):
            continue
        m = RANGE_PATTERN.match(item)
        if not m:
            continue
        sh, sm, eh, em = map(int, m.groups())
        start_m = sh * 60 + sm
        end_m = eh * 60 + em
        if start_m == end_m:
            continue
        result.append(
            TimeRange(
                start_minutes=start_m,
                end_minutes=end_m,
                raw=f"{sh:02d}:{sm:02d}-{eh:02d}:{em:02d}",
            )
        )
    return result


def active_sleep_range(now: datetime, ranges: list[TimeRange]) -> TimeRange | None:
    """Return the first ``TimeRange`` containing ``now``, else ``None``."""
    for tr in ranges:
        if tr.contains(now):
            return tr
    return None


def is_in_soft_sleep_window(
    now: datetime,
    earliest_hhmm: str,
    sleep_ranges: list[TimeRange],
    default_wakeup_hhmm: str = "08:00",
) -> bool:
    """Check whether ``now`` is eligible to trigger soft sleep.

    Eligible from ``earliest_hhmm`` (e.g. 23:00) until the next wakeup time
    (typically early morning, e.g. 08:00), excluding daytime hours.
    """
    eh, em = parse_hhmm(earliest_hhmm, (23, 0))
    earliest_m = eh * 60 + em

    if sleep_ranges:
        # Use the end of the primary sleep range as the morning cutoff
        cutoff_m = sleep_ranges[0].end_minutes
    else:
        wh, wm = parse_hhmm(default_wakeup_hhmm, (8, 0))
        cutoff_m = wh * 60 + wm

    cur_m = now.hour * 60 + now.minute
    if earliest_m == cutoff_m:
        return False
    if earliest_m < cutoff_m:
        return earliest_m <= cur_m < cutoff_m
    return cur_m >= earliest_m or cur_m < cutoff_m


def compute_soft_sleep_until(
    now: datetime,
    sleep_ranges: list[TimeRange],
    default_wakeup_hhmm: str = "08:00",
) -> datetime:
    """Compute the wakeup timestamp when soft sleep activates at ``now``."""
    if sleep_ranges:
        # Pick the nearest upcoming sleep-window end after now
        return min(tr.next_end_after(now) for tr in sleep_ranges)
    wh, wm = parse_hhmm(default_wakeup_hhmm, (8, 0))
    candidate = now.replace(hour=wh, minute=wm, second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate


def get_primary_wakeup_base_for_date(
    now: datetime,
    sleep_ranges: list[TimeRange],
    default_wakeup_hhmm: str = "08:00",
) -> datetime:
    """Return today's base wakeup datetime (before adding random lay-in delay)."""
    if sleep_ranges:
        eh, em = divmod(sleep_ranges[0].end_minutes, 60)
    else:
        eh, em = parse_hhmm(default_wakeup_hhmm, (8, 0))
    return datetime.combine(now.date(), dt_time(eh, em), tzinfo=now.tzinfo)


def normalize_str_list(raw: Any, fallback: list[str] | None = None) -> list[str]:
    """Normalize a config list into stripped non-empty strings."""
    if isinstance(raw, list):
        cleaned = [str(x).strip() for x in raw if str(x).strip()]
        if cleaned:
            return cleaned
    return list(fallback) if fallback else []


def matches_wake_command(text: str, wake_commands: list[str]) -> bool:
    """Exact match for configured wake commands (tolerant of leading slash/spaces)."""
    cleaned = text.strip()
    if not cleaned:
        return False
    stripped = cleaned.lstrip("/!！").strip()
    for cmd in wake_commands:
        c = cmd.strip()
        if not c:
            continue
        if cleaned == c or stripped == c:
            return True
    return False


def matches_soft_sleep_keyword(text: str, keywords: list[str]) -> bool:
    """Return True if ``text`` contains any configured goodnight keyword."""
    cleaned = text.strip()
    if not cleaned or len(cleaned) > 60:
        # Avoid triggering soft sleep on long pasted articles mentioning "晚安"
        return False
    for kw in keywords:
        k = kw.strip()
        if k and k in cleaned:
            return True
    return False


def split_into_bubbles(text: str, max_bubbles: int = 4) -> list[str]:
    """Split a multi-line reply into natural short chat bubbles."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return []
    max_bubbles = max(1, int(max_bubbles))
    if len(lines) <= max_bubbles:
        return lines
    # Keep first (max_bubbles - 1) lines and join the remaining into the final bubble
    head = lines[: max_bubbles - 1]
    tail = "\n".join(lines[max_bubbles - 1 :])
    return [*head, tail]


def clamp_int(value: Any, default: int, min_val: int, max_val: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(min_val, min(max_val, parsed))


def clamp_float(value: Any, default: float, min_val: float, max_val: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return max(min_val, min(max_val, parsed))
