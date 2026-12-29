"""Pure helpers for user profiles: privacy scrubbing and update scheduling.

No project imports on purpose, so they are trivially testable.
"""

import re
from datetime import datetime, timedelta
from typing import Iterable, Optional

SUMMARY_MAX_CHARS = 800
NAMES_MAX = 8
NAME_MAX_CHARS = 30

_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# Phone-like runs: digits with spaces, dashes, parentheses; needs >= 10 digits.
# Dots are deliberately excluded so "21.06-24.06 13940" is not mistaken for a phone.
_PHONE_RE = re.compile(r"(?<![\w@])\+?\d[\d\s()\-]{8,}\d(?!\w)")
# Full birth-date-like dates: 12.03.1990, 12/03/1990
_NUMERIC_DATE_RE = re.compile(r"\b\d{1,2}[./]\d{1,2}[./](?:19|20)\d{2}\b")
_MONTHS = (
    "января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря"
)
_WORD_DATE_RE = re.compile(rf"\b\d{{1,2}}\s+(?:{_MONTHS})\s+(?:19|20)\d{{2}}(?:\s*г(?:ода|\.)?)?", re.I)

_PLACEHOLDER = "[скрыто]"


def scrub_text(text: str, placeholder: str = _PLACEHOLDER) -> str:
    """Hide emails, phone numbers and full dates (possible birth dates)."""
    text = _EMAIL_RE.sub(placeholder, text)

    def _phone(m: re.Match) -> str:
        digits = sum(c.isdigit() for c in m.group(0))
        return placeholder if digits >= 10 else m.group(0)

    text = _PHONE_RE.sub(_phone, text)
    text = _NUMERIC_DATE_RE.sub(placeholder, text)
    text = _WORD_DATE_RE.sub(placeholder, text)
    return text


def clean_summary(summary: object) -> str:
    """Scrub and cap the model-written characterisation."""
    if not isinstance(summary, str):
        return ""
    s = scrub_text(summary, placeholder="").strip()
    s = re.sub(r"[ \t]{2,}", " ", s)
    if len(s) > SUMMARY_MAX_CHARS:
        cut = s[:SUMMARY_MAX_CHARS]
        # prefer ending at a sentence/word boundary
        for sep in (". ", "! ", "? ", "\n", " "):
            i = cut.rfind(sep)
            if i > SUMMARY_MAX_CHARS * 0.6:
                cut = cut[: i + (1 if sep.strip() else 0)]
                break
        s = cut.rstrip()
    return s


def clean_names(names: object) -> list[str]:
    """Dedupe, drop junk (contact-like strings, long strings), cap the list."""
    if not isinstance(names, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for n in names:
        if not isinstance(n, str):
            continue
        n = n.strip().lstrip("@#").strip()
        if not n or len(n) > NAME_MAX_CHARS:
            continue
        if scrub_text(n) != n or sum(c.isdigit() for c in n) > 4:
            continue
        key = n.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(n)
        if len(out) >= NAMES_MAX:
            break
    return out


def naive_utc(dt: Optional[datetime]) -> Optional[datetime]:
    """Mongo hands datetimes back naive-UTC; normalise aware ones to match."""
    if dt is None:
        return None
    if dt.tzinfo is not None:
        from datetime import timezone

        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def select_candidates(
    new_counts: dict[int, int],
    updated_at: dict[int, Optional[datetime]],
    now: datetime,
    *,
    min_messages: int,
    first_min_messages: int,
    max_age_hours: float,
    daily_min_messages: int,
    max_users: int,
) -> list[int]:
    """Decide whose profile is worth an LLM update right now.

    - no profile yet:   >= first_min_messages new messages
    - existing profile: >= min_messages new messages (volume trigger), or
                        older than max_age_hours AND >= daily_min_messages new
                        messages (time trigger; skipped for people who were quiet)
    Most active users first, capped at max_users per run.
    """
    scored: list[tuple[int, int]] = []
    for uid, count in new_counts.items():
        last = updated_at.get(uid)
        if last is None:
            ok = count >= first_min_messages
        else:
            aged = now - last >= timedelta(hours=max_age_hours)
            ok = count >= min_messages or (aged and count >= daily_min_messages)
        if ok:
            scored.append((count, uid))
    scored.sort(reverse=True)
    return [uid for _, uid in scored[:max_users]]


def find_profiles(profiles: Iterable, user_ids: Iterable[int], names: Iterable[str]) -> list:
    """Pick profiles by user id, or by nickname / @username / known name form."""
    wanted_ids = {u for u in user_ids if u is not None}
    wanted_names = {n.casefold().lstrip("@#") for n in names if n}
    out = []
    for p in profiles:
        known = {(p.nickname or "").casefold(), (p.username or "").casefold()}
        known |= {n.casefold() for n in p.names}
        known.discard("")
        if p.user_id in wanted_ids or (known & wanted_names):
            out.append(p)
    return out
