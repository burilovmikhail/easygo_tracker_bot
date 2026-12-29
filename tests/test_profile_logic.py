from datetime import datetime, timedelta
from types import SimpleNamespace

from bot.profile_logic import (
    clean_names,
    clean_summary,
    find_profiles,
    scrub_text,
    select_candidates,
)

NOW = datetime(2026, 12, 29, 12, 0)
KW = dict(min_messages=50, first_min_messages=15, max_age_hours=20, daily_min_messages=10, max_users=8)


# --- privacy scrubbing -------------------------------------------------------

def test_scrub_email_and_phone():
    out = scrub_text("пиши на ivan.petrov@mail.ru или звони +7 (900) 123-45-67")
    assert "@mail.ru" not in out and "900" not in out


def test_scrub_birth_date_numeric_and_words():
    assert "1990" not in scrub_text("родился 12.03.1990")
    assert "1990" not in scrub_text("мне 12 марта 1990 года исполнилось")


def test_scrub_keeps_step_reports():
    s = "#отчет #Nick 21.06-24.06 13940"
    assert scrub_text(s) == s
    assert scrub_text("#отчет #Nick 26.12 13940") == "#отчет #Nick 26.12 13940"


def test_summary_is_scrubbed_and_capped():
    s = clean_summary("Любит бег. Почта a@b.ru. " + "Шутит. " * 300)
    assert "a@b.ru" not in s
    assert len(s) <= 800


def test_summary_non_string():
    assert clean_summary(None) == ""


def test_names_cleaned():
    names = clean_names(["Серёга", "серёга", "@sergey", "+79001234567", "x" * 50, "Серый", 5])
    assert names == ["Серёга", "sergey", "Серый"]


# --- update scheduling -------------------------------------------------------

def test_new_user_needs_first_threshold():
    assert select_candidates({1: 14}, {}, NOW, **KW) == []
    assert select_candidates({1: 15}, {}, NOW, **KW) == [1]


def test_volume_trigger():
    upd = {1: NOW - timedelta(hours=1)}
    assert select_candidates({1: 49}, upd, NOW, **KW) == []
    assert select_candidates({1: 50}, upd, NOW, **KW) == [1]


def test_time_trigger_needs_some_activity():
    old = {1: NOW - timedelta(hours=21)}
    assert select_candidates({1: 9}, old, NOW, **KW) == []
    assert select_candidates({1: 10}, old, NOW, **KW) == [1]


def test_cap_and_order():
    counts = {i: 20 + i for i in range(1, 12)}
    got = select_candidates(counts, {}, NOW, **{**KW, "max_users": 3})
    assert got == [11, 10, 9]


# --- lookup ------------------------------------------------------------------

def test_find_profiles_by_id_nick_and_name():
    a = SimpleNamespace(user_id=1, username="sergey", nickname="Серёга", names=["Серый"])
    b = SimpleNamespace(user_id=2, username="vasya", nickname=None, names=[])
    assert find_profiles([a, b], [2], []) == [b]
    assert find_profiles([a, b], [], ["серёга"]) == [a]
    assert find_profiles([a, b], [], ["серый"]) == [a]
    assert find_profiles([a, b], [], ["@vasya"]) == [b]
    assert find_profiles([a, b], [], ["никто"]) == []
