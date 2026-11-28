"""Just enough cron to answer "when does this schedule run next?"."""

from __future__ import annotations

from datetime import datetime, timedelta

_MONTHS = {m: i + 1 for i, m in enumerate(
    "jan feb mar apr may jun jul aug sep oct nov dec".split())}
_DAYS = {d: i for i, d in enumerate("sun mon tue wed thu fri sat".split())}
_MACROS = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
}


class CronError(ValueError):
    pass


def _number(text: str, names: dict[str, int]) -> int:
    text = text.strip().lower()
    if text[:3] in names and text.isalpha():
        return names[text[:3]]
    if not text.isdigit():
        raise CronError(f"not a number: {text!r}")
    return int(text)


def _field(text: str, lo: int, hi: int, names: dict[str, int] | None = None) -> frozenset[int]:
    names = names or {}
    out: set[int] = set()
    for part in text.split(","):
        rng, _, step_text = part.partition("/")
        step = int(step_text) if step_text.isdigit() else (1 if not step_text else 0)
        if step < 1:
            raise CronError(f"bad step in {part!r}")
        if rng in ("*", "?"):
            a, b = lo, hi
        elif "-" in rng:
            a_text, b_text = rng.split("-", 1)
            a, b = _number(a_text, names), _number(b_text, names)
        else:
            a = _number(rng, names)
            b = hi if step_text else a
        if not (lo <= a <= hi and lo <= b <= hi) or a > b:
            raise CronError(f"out of range: {part!r}")
        out.update(range(a, b + 1, step))
    return frozenset(out)


def split_line(line: str) -> tuple[str, str] | None:
    """Split a crontab line into (schedule, command); None for anything else."""
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    if line.startswith("@"):
        macro, _, command = line.partition(" ")
        expr = _MACROS.get(macro.lower())
        return (expr, command.strip()) if expr else None
    parts = line.split(None, 5)
    if len(parts) < 6 or "=" in parts[0]:
        return None
    return " ".join(parts[:5]), parts[5]


class Schedule:
    def __init__(self, expr: str):
        expr = _MACROS.get(expr.strip().lower(), expr)
        parts = expr.split()
        if len(parts) != 5:
            raise CronError(f"expected 5 fields: {expr!r}")
        self.expr = " ".join(parts)
        self.minutes = sorted(_field(parts[0], 0, 59))
        self.hours = sorted(_field(parts[1], 0, 23))
        self.days = _field(parts[2], 1, 31)
        self.months = _field(parts[3], 1, 12, _MONTHS)
        # 7 is Sunday too.
        self.weekdays = frozenset(d % 7 for d in _field(parts[4], 0, 7, _DAYS))
        self._any_day = parts[2].startswith(("*", "?"))
        self._any_weekday = parts[4].startswith(("*", "?"))

    def _day_matches(self, d: datetime) -> bool:
        if d.month not in self.months:
            return False
        dom = d.day in self.days
        dow = (d.isoweekday() % 7) in self.weekdays
        if self._any_day and self._any_weekday:
            return True
        if self._any_day:
            return dow
        if self._any_weekday:
            return dom
        return dom or dow  # cron runs when either matches

    def next(self, after: datetime) -> datetime | None:
        """The first run strictly after ``after`` (same time zone, if any)."""
        tz = after.tzinfo
        start = after.replace(tzinfo=None, second=0, microsecond=0) + timedelta(minutes=1)
        day = start.replace(hour=0, minute=0)
        for _ in range(366 * 8):
            if self._day_matches(day):
                for h in self.hours:
                    for m in self.minutes:
                        cand = day.replace(hour=h, minute=m)
                        if cand >= start:
                            return cand.replace(tzinfo=tz)
            day += timedelta(days=1)
        return None
