import datetime as dt
from unittest.mock import MagicMock

import css_inline
import pytest
from django.conf import settings
from django.core import mail
from django.template.defaultfilters import date as date_filter
from django.utils import timezone

from accounts.models import Account
from family.models import Person, Union
from family.templatetags.family_extras import hebrew_str, weekday_naturalday
from notifications.enums import ChannelEnum, ShiftReason
from notifications.helpers import SMS_CHAR_BUDGET, html_to_plain_text
from notifications.models import Broadcast, EventType, Occurrence
from notifications.services import (
    IDENTIFIER_PLACEHOLDER,
    absolute_url,
    send_email,
    send_sms,
    static_absolute_url,
)
from notifications.sms import SmsRateLimitedError, SmsUnrecoverableError
from notifications.tasks import _render_broadcast_message, _render_occurrence_message

pytestmark = pytest.mark.django_db


def _occurrence_for(family, code, *, days_ago=0, days_ahead=0):
    event_type = EventType.objects.get(family=None, code=code)
    person = Person.objects.create(family=family, first_name_en="Sari", last_name_en="Rokach")
    today = timezone.localdate()
    if days_ahead:
        # Mirrors the real Shabbos/Yom Tov shift (family.hebrew.
        # resolve_send_date): the notification goes out ahead of the
        # actual anchor date, not on it.
        occurrence_date = today + dt.timedelta(days=days_ahead)
        send_date = today
    else:
        occurrence_date = today - dt.timedelta(days=days_ago)
        send_date = occurrence_date
    return Occurrence.objects.create(
        person=person,
        event_type=event_type,
        hebrew_year=5786,
        occurrence_date=occurrence_date,
        send_date=send_date,
        shift_reasons=[ShiftReason.SHABBOS] if days_ahead else [],
    )


def _union_occurrence_for(family, code, *, days_ago=0, days_ahead=0):
    event_type = EventType.objects.get(family=None, code=code)
    person_a = Person.objects.create(family=family, first_name_en="Sari", last_name_en="Rokach")
    person_b = Person.objects.create(family=family, first_name_en="Moshe", last_name_en="Rokach")
    union = Union.objects.create(person_a=person_a, person_b=person_b)
    today = timezone.localdate()
    if days_ahead:
        occurrence_date = today + dt.timedelta(days=days_ahead)
        send_date = today
    else:
        occurrence_date = today - dt.timedelta(days=days_ago)
        send_date = occurrence_date
    return Occurrence.objects.create(
        union=union,
        event_type=event_type,
        hebrew_year=5786,
        occurrence_date=occurrence_date,
        send_date=send_date,
        shift_reasons=[ShiftReason.SHABBOS] if days_ahead else [],
    )


# --- Occurrence email rendering ---


@pytest.mark.parametrize(
    ["code"],
    [
        [EventType.BuiltinCode.BIRTHDAY],
        [EventType.BuiltinCode.YAHRZEIT],
        [EventType.BuiltinCode.BAR_MITZVAH],
        [EventType.BuiltinCode.BAT_MITZVAH],
    ],
    ids=["birthday", "yahrzeit", "bar mitzvah", "bat mitzvah"],
)
def test_occurrence_email_renders_the_persons_own_template_with_an_icon(family, code):
    occurrence = _occurrence_for(family, code)

    subject, body, html = _render_occurrence_message(occurrence, channel=ChannelEnum.EMAIL)

    assert "Sari Rokach" in subject
    assert "Sari Rokach" in html
    assert "Sari Rokach" in body
    assert "<script" not in html
    assert f"{settings.SITE_BASE_URL}/static/notifications/img/event-icons/" in html
    # Not a hardcoded "localhost:8000" - that only ever matched by
    # coincidence with settings.SITE_BASE_URL's own default, and broke
    # the moment a real .env set a different value (127.0.0.1 vs
    # localhost) with no code change at all.
    assert f'href="{settings.SITE_BASE_URL}/notifications/?identifier={IDENTIFIER_PLACEHOLDER}"' in html


def test_occurrence_email_uses_the_familys_own_base_url_when_set(family):
    family.base_url = "https://family.example.com"
    family.save(update_fields=["base_url"])
    occurrence = _occurrence_for(family, EventType.BuiltinCode.BIRTHDAY)

    _subject, _body, html = _render_occurrence_message(occurrence, channel=ChannelEnum.EMAIL)

    assert "https://family.example.com/static/notifications/img/event-icons/" in html
    assert f'href="https://family.example.com/notifications/?identifier={IDENTIFIER_PLACEHOLDER}"' in html
    assert settings.SITE_BASE_URL not in html


@pytest.mark.parametrize(
    ["code"],
    [
        [EventType.BuiltinCode.ANNIVERSARY],
        [EventType.BuiltinCode.WEDDING],
        [EventType.BuiltinCode.ENGAGEMENT],
        [EventType.BuiltinCode.ENGAGEMENT_ANNIVERSARY],
    ],
    ids=["anniversary", "wedding", "engagement", "engagement anniversary"],
)
def test_occurrence_email_renders_a_union_occurrence_with_both_spouses(family, code):
    occurrence = _union_occurrence_for(family, code)

    _subject, body, html = _render_occurrence_message(occurrence, channel=ChannelEnum.EMAIL)

    assert "Sari Rokach" in html and "Moshe Rokach" in html
    assert "Sari Rokach" in body and "Moshe Rokach" in body


def test_occurrence_email_shows_the_subjects_hebrew_first_name(family):
    event_type = EventType.objects.get(family=None, code=EventType.BuiltinCode.BIRTHDAY)
    person = Person.objects.create(
        family=family, first_name_en="Blimi", last_name_en="Rokach", first_name_he="בלומא"
    )
    occurrence = Occurrence.objects.create(
        person=person,
        event_type=event_type,
        hebrew_year=5786,
        occurrence_date=timezone.localdate(),
        send_date=timezone.localdate(),
    )

    _subject, _body, html = _render_occurrence_message(occurrence, channel=ChannelEnum.EMAIL)

    assert "Blimi Rokach</strong>'s (בלומא) birthday" in html


def test_occurrence_email_shows_the_parents_label_even_without_a_naming_collision(family):
    event_type = EventType.objects.get(family=None, code=EventType.BuiltinCode.BIRTHDAY)
    father = Person.objects.create(family=family, first_name_en="Shloime", last_name_en="Rokach")
    person = Person.objects.create(family=family, first_name_en="Blimi", last_name_en="Rokach", father=father)
    occurrence = Occurrence.objects.create(
        person=person,
        event_type=event_type,
        hebrew_year=5786,
        occurrence_date=timezone.localdate(),
        send_date=timezone.localdate(),
    )

    _subject, _body, html = _render_occurrence_message(occurrence, channel=ChannelEnum.EMAIL)

    assert "Shloime&#x27;s Blimi" in html or "Shloime's Blimi" in html


def test_yahrzeit_email_shows_the_patronymic_label_but_not_parents_label(family):
    # Yahrzeit is the one event type with its own traditional "X ben Y"
    # form (patronymic_label) - unlike every other event type, it
    # deliberately doesn't also include the generic parents_label
    # alongside it, since both name the same father and showing both
    # just repeated the same name twice in a row (found for real: a
    # yahrzeit for a person with a living, tracked father showed both
    # "Elimelech's Avraham" and "Avraham ben Elimelech" back to back).
    event_type = EventType.objects.get(family=None, code=EventType.BuiltinCode.YAHRZEIT)
    father = Person.objects.create(family=family, first_name_en="Elimelech", first_name_he="אלימלך")
    person = Person.objects.create(
        family=family, first_name_en="Avraham", first_name_he="אברהם", father=father
    )
    occurrence = Occurrence.objects.create(
        person=person,
        event_type=event_type,
        hebrew_year=5786,
        occurrence_date=timezone.localdate(),
        send_date=timezone.localdate(),
    )

    _subject, _body, html = _render_occurrence_message(occurrence, channel=ChannelEnum.EMAIL)

    assert "אברהם בן אלימלך" in html
    assert "Elimelech&#x27;s Avraham" not in html and "Elimelech's Avraham" not in html


def test_yahrzeit_sms_shows_the_patronymic_label_but_not_parents_label(family):
    event_type = EventType.objects.get(family=None, code=EventType.BuiltinCode.YAHRZEIT)
    father = Person.objects.create(family=family, first_name_en="Elimelech", first_name_he="אלימלך")
    person = Person.objects.create(
        family=family, first_name_en="Avraham", first_name_he="אברהם", father=father
    )
    occurrence = Occurrence.objects.create(
        person=person,
        event_type=event_type,
        hebrew_year=5786,
        occurrence_date=timezone.localdate(),
        send_date=timezone.localdate(),
    )

    _subject, body, _html = _render_occurrence_message(occurrence, channel=ChannelEnum.SMS)

    assert "אברהם בן אלימלך" in body
    assert "Elimelech's Avraham" not in body


def test_occurrence_email_omits_the_parents_label_without_a_living_tracked_parent(family):
    event_type = EventType.objects.get(family=None, code=EventType.BuiltinCode.BIRTHDAY)
    person = Person.objects.create(family=family, first_name_en="Blimi", last_name_en="Rokach")
    occurrence = Occurrence.objects.create(
        person=person,
        event_type=event_type,
        hebrew_year=5786,
        occurrence_date=timezone.localdate(),
        send_date=timezone.localdate(),
    )

    _subject, _body, html = _render_occurrence_message(occurrence, channel=ChannelEnum.EMAIL)

    assert "'s Blimi" not in html


def test_occurrence_email_falls_back_to_the_default_template_for_a_familys_own_custom_event_type(family):
    custom = EventType.objects.create(family=family, code="graduation", name="Graduation")
    occurrence = Occurrence.objects.create(
        person=Person.objects.create(family=family, first_name_en="Sari", last_name_en="Rokach"),
        event_type=custom,
        hebrew_year=5786,
        occurrence_date=timezone.localdate(),
        send_date=timezone.localdate(),
    )

    _subject, body, html = _render_occurrence_message(occurrence, channel=ChannelEnum.EMAIL)

    assert "Graduation" in html
    assert "Sari Rokach" in body


def test_occurrence_email_plain_text_body_has_no_html_tags(family):
    occurrence = _occurrence_for(family, EventType.BuiltinCode.BIRTHDAY)

    _subject, body, _html = _render_occurrence_message(occurrence, channel=ChannelEnum.EMAIL)

    assert "<" not in body


# --- Occurrence SMS rendering ---


@pytest.mark.parametrize(
    ["code"],
    [
        [EventType.BuiltinCode.BIRTHDAY],
        [EventType.BuiltinCode.YAHRZEIT],
        [EventType.BuiltinCode.BAR_MITZVAH],
        [EventType.BuiltinCode.BAT_MITZVAH],
    ],
    ids=["birthday", "yahrzeit", "bar mitzvah", "bat mitzvah"],
)
def test_occurrence_sms_renders_the_persons_own_short_plain_text(family, code):
    occurrence = _occurrence_for(family, code)

    subject, body, html = _render_occurrence_message(occurrence, channel=ChannelEnum.SMS)

    assert subject == ""
    assert html == ""
    assert "Sari Rokach" in body
    assert "<" not in body
    assert len(body) <= SMS_CHAR_BUDGET


@pytest.mark.parametrize(
    ["code"],
    [
        [EventType.BuiltinCode.ANNIVERSARY],
        [EventType.BuiltinCode.WEDDING],
        [EventType.BuiltinCode.ENGAGEMENT],
        [EventType.BuiltinCode.ENGAGEMENT_ANNIVERSARY],
    ],
    ids=["anniversary", "wedding", "engagement", "engagement anniversary"],
)
def test_occurrence_sms_renders_a_union_occurrence_with_both_spouses(family, code):
    occurrence = _union_occurrence_for(family, code)

    subject, body, html = _render_occurrence_message(occurrence, channel=ChannelEnum.SMS)

    assert subject == ""
    assert html == ""
    assert "Sari Rokach" in body and "Moshe Rokach" in body
    assert "<" not in body
    assert len(body) <= SMS_CHAR_BUDGET


def test_occurrence_sms_shows_the_subjects_hebrew_first_name(family):
    event_type = EventType.objects.get(family=None, code=EventType.BuiltinCode.BIRTHDAY)
    person = Person.objects.create(
        family=family, first_name_en="Blimi", last_name_en="Rokach", first_name_he="בלומא"
    )
    occurrence = Occurrence.objects.create(
        person=person,
        event_type=event_type,
        hebrew_year=5786,
        occurrence_date=timezone.localdate(),
        send_date=timezone.localdate(),
    )

    _subject, body, _html = _render_occurrence_message(occurrence, channel=ChannelEnum.SMS)

    assert "Blimi Rokach's (בלומא) birthday" in body


def test_occurrence_sms_keeps_the_possessive_without_a_hebrew_first_name(family):
    event_type = EventType.objects.get(family=None, code=EventType.BuiltinCode.BIRTHDAY)
    person = Person.objects.create(family=family, first_name_en="Blimi", last_name_en="Rokach")
    occurrence = Occurrence.objects.create(
        person=person,
        event_type=event_type,
        hebrew_year=5786,
        occurrence_date=timezone.localdate(),
        send_date=timezone.localdate(),
    )

    _subject, body, _html = _render_occurrence_message(occurrence, channel=ChannelEnum.SMS)

    assert "Blimi Rokach's birthday" in body


def test_occurrence_sms_includes_the_hebrew_date_without_a_year(family):
    occurrence = _occurrence_for(family, EventType.BuiltinCode.BIRTHDAY)

    _subject, body, _html = _render_occurrence_message(occurrence, channel=ChannelEnum.SMS)

    assert hebrew_str(occurrence.occurrence_date, False) in body
    # Confirms the year really is dropped, not just present alongside a
    # coincidentally-matching month/day string - hebrew_str's own
    # thousands-digit-dropping year (e.g. "תשפ"ז") still has its own
    # distinct suffix that a year-less render never produces.
    assert hebrew_str(occurrence.occurrence_date) not in body


def test_wedding_sms_includes_the_hebrew_date_without_a_year(family):
    occurrence = _union_occurrence_for(family, EventType.BuiltinCode.WEDDING)

    _subject, body, _html = _render_occurrence_message(occurrence, channel=ChannelEnum.SMS)

    assert hebrew_str(occurrence.occurrence_date, False) in body
    assert hebrew_str(occurrence.occurrence_date) not in body


def test_occurrence_sms_shows_the_parents_label_even_without_a_naming_collision(family):
    # Same feature as the email templates (see the email-side test of the
    # same name) - this was implemented for email only and missed for
    # SMS entirely until caught here.
    event_type = EventType.objects.get(family=None, code=EventType.BuiltinCode.BIRTHDAY)
    father = Person.objects.create(family=family, first_name_en="Shloime", last_name_en="Rokach")
    person = Person.objects.create(family=family, first_name_en="Blimi", last_name_en="Rokach", father=father)
    occurrence = Occurrence.objects.create(
        person=person,
        event_type=event_type,
        hebrew_year=5786,
        occurrence_date=timezone.localdate(),
        send_date=timezone.localdate(),
    )

    _subject, body, _html = _render_occurrence_message(occurrence, channel=ChannelEnum.SMS)

    assert "Shloime's Blimi" in body


def test_occurrence_sms_does_not_html_escape_an_ampersand_in_the_parents_label(family):
    # Regression: Django's normal template autoescaping was still active
    # for these plain-text .txt templates, so parents_label's own " & "
    # (used whenever both parents are shown) rendered as the literal
    # text "&amp;" in the actual SMS - never actually decoded back for a
    # channel that's read as plain text, not HTML.
    event_type = EventType.objects.get(family=None, code=EventType.BuiltinCode.BIRTHDAY)
    father = Person.objects.create(family=family, first_name_en="Shloime", last_name_en="Rokach")
    mother = Person.objects.create(family=family, first_name_en="Bruchele", last_name_en="Rokach")
    person = Person.objects.create(
        family=family, first_name_en="Blimi", last_name_en="Rokach", father=father, mother=mother
    )
    occurrence = Occurrence.objects.create(
        person=person,
        event_type=event_type,
        hebrew_year=5786,
        occurrence_date=timezone.localdate(),
        send_date=timezone.localdate(),
    )

    _subject, body, _html = _render_occurrence_message(occurrence, channel=ChannelEnum.SMS)

    assert "Shloime & Bruchele's Blimi" in body
    assert "&amp;" not in body
    assert "&#x27;" not in body


def test_occurrence_sms_falls_back_to_the_default_template(family):
    custom = EventType.objects.create(family=family, code="graduation", name="Graduation")
    occurrence = Occurrence.objects.create(
        person=Person.objects.create(family=family, first_name_en="Sari", last_name_en="Rokach"),
        event_type=custom,
        hebrew_year=5786,
        occurrence_date=timezone.localdate(),
        send_date=timezone.localdate(),
    )

    _subject, body, _html = _render_occurrence_message(occurrence, channel=ChannelEnum.SMS)

    assert "Graduation" in body


# --- Regression coverage for the wording half of the send_date__lte fix
# (notifications.tasks.send_due_notifications) - a notification caught up
# late (occurrence_date already in the past by the time it's actually
# sent, e.g. after a worker outage) must not still claim "is today ..."
# for an event that already happened. is_late is False whenever
# occurrence_date == today - including the normal case where send_date
# lands *earlier* than occurrence_date for a Shabbos/Yom Tov shift -
# since the event itself hasn't passed. Wording is built with
# occurrence_date|weekday_naturalday (see _occurrence_template_context's
# own docstring for the real production bug that drove this - a
# birthday shifted a day earlier for Yom Tov was neither late nor
# actually today, and every template's "not late" branch claimed "Today
# is ..." anyway; weekday_naturalday reads "today"/"tomorrow"/
# "yesterday" for a 1-day gap either direction, a weekday name for a
# 2-6 day gap, and a formatted date beyond that, covering the on-time
# and shifted-early cases with the same filter). ---


@pytest.mark.parametrize(
    ["code", "today_phrase", "late_phrase"],
    [
        [EventType.BuiltinCode.BIRTHDAY, "birthday is today", "birthday was"],
        [EventType.BuiltinCode.YAHRZEIT, "yahrzeit is today", "yahrzeit was"],
        [EventType.BuiltinCode.BAR_MITZVAH, "Bar Mitzvah is today", "Bar Mitzvah was"],
        [EventType.BuiltinCode.BAT_MITZVAH, "Bat Mitzvah is today", "Bat Mitzvah was"],
    ],
    ids=["birthday", "yahrzeit", "bar mitzvah", "bat mitzvah"],
)
def test_person_occurrence_email_wording_by_lateness(family, code, today_phrase, late_phrase):
    on_time = _occurrence_for(family, code, days_ago=0)
    _subject, _body, html = _render_occurrence_message(on_time, channel=ChannelEnum.EMAIL)
    assert today_phrase in html
    assert late_phrase not in html

    late = _occurrence_for(family, code, days_ago=3)
    _subject, _body, html = _render_occurrence_message(late, channel=ChannelEnum.EMAIL)
    assert late_phrase in html
    assert today_phrase not in html


@pytest.mark.parametrize(
    ["code", "on_time_phrase", "late_phrase"],
    [
        [EventType.BuiltinCode.ANNIVERSARY, "anniversary is today", "anniversary was"],
        [EventType.BuiltinCode.WEDDING, "wedding is today", "took place on"],
        [EventType.BuiltinCode.ENGAGEMENT, "are engaged", "got engaged on"],
        [
            EventType.BuiltinCode.ENGAGEMENT_ANNIVERSARY,
            "engagement anniversary is today",
            "engagement anniversary was",
        ],
    ],
    ids=["anniversary", "wedding", "engagement", "engagement anniversary"],
)
def test_union_occurrence_email_wording_by_lateness(family, code, on_time_phrase, late_phrase):
    on_time = _union_occurrence_for(family, code, days_ago=0)
    _subject, _body, html = _render_occurrence_message(on_time, channel=ChannelEnum.EMAIL)
    assert on_time_phrase in html
    assert late_phrase not in html

    late = _union_occurrence_for(family, code, days_ago=3)
    _subject, _body, html = _render_occurrence_message(late, channel=ChannelEnum.EMAIL)
    assert late_phrase in html
    assert on_time_phrase not in html


def test_default_template_wording_by_lateness_for_a_person(family):
    custom = EventType.objects.create(family=family, code="graduation", name="Graduation")
    person = Person.objects.create(family=family, first_name_en="Sari", last_name_en="Rokach")

    on_time = Occurrence.objects.create(
        person=person,
        event_type=custom,
        hebrew_year=5786,
        occurrence_date=timezone.localdate(),
        send_date=timezone.localdate(),
    )
    _subject, _body, html = _render_occurrence_message(on_time, channel=ChannelEnum.EMAIL)
    assert "Graduation is today" in html

    late = Occurrence.objects.create(
        person=person,
        event_type=custom,
        hebrew_year=5787,
        occurrence_date=timezone.localdate() - dt.timedelta(days=3),
        send_date=timezone.localdate() - dt.timedelta(days=3),
    )
    _subject, _body, html = _render_occurrence_message(late, channel=ChannelEnum.EMAIL)
    assert "Graduation was" in html
    assert "Graduation is today" not in html


def test_sms_wording_switches_for_a_late_birthday(family):
    late = _occurrence_for(family, EventType.BuiltinCode.BIRTHDAY, days_ago=3)

    _subject, body, _html = _render_occurrence_message(late, channel=ChannelEnum.SMS)

    assert "birthday was" in body
    assert "is today" not in body


def test_sms_still_says_today_when_not_late(family):
    on_time = _occurrence_for(family, EventType.BuiltinCode.BIRTHDAY, days_ago=0)

    _subject, body, _html = _render_occurrence_message(on_time, channel=ChannelEnum.SMS)

    assert "is today" in body
    assert "was" not in body


def test_shabbat_shift_ahead_of_occurrence_date_is_not_treated_as_late(family):
    # send_date earlier than occurrence_date (the normal Shabbos/Yom Tov
    # shift - see family.hebrew.resolve_send_date) is not "lateness" -
    # the event itself is still ahead, only the notification went out a
    # day early. This is the exact shape of a real bug that shipped to
    # production: every template's "not late" branch used to say
    # "Today is ..." unconditionally, which was simply false here - the
    # occurrence_date is tomorrow, not today. Also covers the subject
    # line, since a prior version of this test only checked the body -
    # the subject had its own independent "always says today" bug (see
    # _occurrence_subject) that a body-only test would never catch.
    occurrence = _occurrence_for(family, EventType.BuiltinCode.BIRTHDAY, days_ahead=1)

    subject, _body, html = _render_occurrence_message(occurrence, channel=ChannelEnum.EMAIL)

    assert "birthday is tomorrow" in html
    assert "is today" not in html
    assert "birthday was" not in html
    assert "is tomorrow" in subject
    assert "today" not in subject


@pytest.mark.parametrize(
    ["code", "event_name"],
    [
        [EventType.BuiltinCode.BIRTHDAY, "birthday"],
        [EventType.BuiltinCode.YAHRZEIT, "yahrzeit"],
        [EventType.BuiltinCode.BAR_MITZVAH, "Bar Mitzvah"],
        [EventType.BuiltinCode.BAT_MITZVAH, "Bat Mitzvah"],
    ],
    ids=["birthday", "yahrzeit", "bar mitzvah", "bat mitzvah"],
)
def test_person_occurrence_says_tomorrow_when_shifted_a_single_day_early(family, code, event_name):
    # Every non-Wedding event type, not just birthday (the one that
    # actually broke in production) - the same "not late" branch used to
    # hardcode "Today is ..." in all of them.
    occurrence = _occurrence_for(family, code, days_ahead=1)

    subject, body, html = _render_occurrence_message(occurrence, channel=ChannelEnum.EMAIL)
    assert f"{event_name} is tomorrow" in html
    assert "is today" not in html
    assert "is tomorrow" in subject
    assert "today" not in subject

    _subject, sms_body, _html = _render_occurrence_message(occurrence, channel=ChannelEnum.SMS)
    assert f"{event_name} is tomorrow" in sms_body
    assert "is today" not in sms_body


def test_union_occurrence_says_tomorrow_when_shifted_a_single_day_early(family):
    occurrence = _union_occurrence_for(family, EventType.BuiltinCode.ANNIVERSARY, days_ahead=1)

    subject, body, html = _render_occurrence_message(occurrence, channel=ChannelEnum.EMAIL)
    assert "anniversary is tomorrow" in html
    assert "is today" not in html
    assert "is tomorrow" in subject
    assert "today" not in subject

    _subject, sms_body, _html = _render_occurrence_message(occurrence, channel=ChannelEnum.SMS)
    assert "anniversary is tomorrow" in sms_body
    assert "is today" not in sms_body


def test_default_template_says_tomorrow_when_shifted_a_single_day_early(family):
    custom = EventType.objects.create(family=family, code="graduation", name="Graduation")
    person = Person.objects.create(family=family, first_name_en="Sari", last_name_en="Rokach")
    occurrence = Occurrence.objects.create(
        person=person,
        event_type=custom,
        hebrew_year=5786,
        occurrence_date=timezone.localdate() + dt.timedelta(days=1),
        send_date=timezone.localdate(),
        shift_reasons=[ShiftReason.SHABBOS],
    )

    _subject, _body, html = _render_occurrence_message(occurrence, channel=ChannelEnum.EMAIL)

    assert "Graduation is tomorrow" in html
    assert "Graduation is today" not in html


@pytest.mark.parametrize(
    ["code", "event_name"],
    [
        [EventType.BuiltinCode.BIRTHDAY, "birthday"],
        [EventType.BuiltinCode.YAHRZEIT, "yahrzeit"],
        [EventType.BuiltinCode.BAR_MITZVAH, "Bar Mitzvah"],
        [EventType.BuiltinCode.BAT_MITZVAH, "Bat Mitzvah"],
    ],
    ids=["birthday", "yahrzeit", "bar mitzvah", "bat mitzvah"],
)
def test_person_occurrence_says_yesterday_when_late_by_exactly_one_day(family, code, event_name):
    # naturalday only renders the "yesterday"/"tomorrow" words for a
    # 1-day gap - everything else (the days_ago=3 cases elsewhere in
    # this file) falls back to a formatted date, so this boundary needs
    # its own coverage.
    occurrence = _occurrence_for(family, code, days_ago=1)

    subject, body, html = _render_occurrence_message(occurrence, channel=ChannelEnum.EMAIL)
    assert f"{event_name} was yesterday" in html
    assert "was yesterday" in subject

    _subject, sms_body, _html = _render_occurrence_message(occurrence, channel=ChannelEnum.SMS)
    assert f"{event_name} was yesterday" in sms_body


def test_occurrence_names_the_weekday_when_shifted_multiple_days_early(family):
    # A 2-day Diaspora Yom Tov immediately followed by Shabbos can shift
    # send_date up to family.hebrew.MAX_SHIFT_DAYS (4) days ahead of
    # occurrence_date - naturalday only has words for a 1-day gap, and a
    # full formatted date ("is September 28") reads worse than naming
    # the weekday for a gap this small, so this falls back to
    # weekday_naturalday's weekday-name branch rather than a bare date.
    occurrence = _occurrence_for(family, EventType.BuiltinCode.BIRTHDAY, days_ahead=3)
    # date_filter (Django's own formatting, reads the Shabbos-patched
    # WEEKDAYS dict - see family.apps.FamilyConfig.ready() and AGENTS.md's
    # "Dates" section), not strftime's %A - the app never renders a
    # Saturday as "Saturday", so asserting against %A's output would
    # spuriously fail whenever this test happens to run 3 days before a
    # real Saturday.
    expected_weekday = f"on {date_filter(occurrence.occurrence_date, 'l')}"

    subject, _body, html = _render_occurrence_message(occurrence, channel=ChannelEnum.EMAIL)

    assert f"birthday is {expected_weekday}" in html
    assert f"is {expected_weekday}" in subject
    assert "is tomorrow" not in html
    assert "is today" not in html


def test_occurrence_falls_back_to_a_short_dated_phrase_beyond_a_week_late(family):
    # Only a genuinely late catch-up send (a worker outage, not a
    # Shabbos/Yom Tov shift - those are capped at MAX_SHIFT_DAYS) can
    # produce a gap this large. A bare weekday name would be ambiguous
    # about which week, so this names the date itself - without the year
    # naturalday's own formatting would add.
    occurrence = _occurrence_for(family, EventType.BuiltinCode.BIRTHDAY, days_ago=9)
    expected = f"on {date_filter(occurrence.occurrence_date, 'D, M j')}"

    subject, _body, html = _render_occurrence_message(occurrence, channel=ChannelEnum.EMAIL)

    assert f"birthday was {expected}" in html
    assert f"was {expected}" in subject
    assert str(occurrence.occurrence_date.year) not in html.split("birthday was")[1].split("</p>")[0]


def test_date_stamp_shows_the_occurrence_date_not_the_send_date(family):
    # The small-print date stamp used to pair the Hebrew occurrence_date
    # with the Gregorian send_date - when a notification goes out early
    # for Shabbos/Yom Tov those disagree, and the stamp read as if the
    # event itself had moved. It should show the Gregorian half of the
    # same occurrence_date the Hebrew half and the naturalday headline
    # above it already commit to.
    occurrence = _occurrence_for(family, EventType.BuiltinCode.BIRTHDAY, days_ahead=3)
    assert occurrence.occurrence_date != occurrence.send_date

    _subject, _body, html = _render_occurrence_message(occurrence, channel=ChannelEnum.EMAIL)

    assert date_filter(occurrence.occurrence_date, "l, F j, Y") in html
    assert date_filter(occurrence.send_date, "l, F j, Y") not in html
    assert "moved up for Shabbos" not in html


def test_subject_line_matches_the_body_wording_when_late(family):
    # A subject saying "today" over a body that says "was <date>"
    # would be a confusing mismatch - see _occurrence_subject.
    late = _occurrence_for(family, EventType.BuiltinCode.BIRTHDAY, days_ago=3)

    subject, _body, _html = _render_occurrence_message(late, channel=ChannelEnum.EMAIL)

    assert "today" not in subject
    assert "was" in subject


def test_subject_line_says_today_when_not_late(family):
    on_time = _occurrence_for(family, EventType.BuiltinCode.BIRTHDAY, days_ago=0)

    subject, _body, _html = _render_occurrence_message(on_time, channel=ChannelEnum.EMAIL)

    assert "today" in subject


def test_wedding_subject_says_coming_up_not_today_even_on_time(family):
    # Wedding is sent notify_days_before=3 ahead of the day itself, so
    # "today" was never accurate for it even in the on-time case.
    on_time = _union_occurrence_for(family, EventType.BuiltinCode.WEDDING, days_ago=0)

    subject, _body, _html = _render_occurrence_message(on_time, channel=ChannelEnum.EMAIL)

    assert "coming up" in subject
    assert "today" not in subject


def test_wedding_subject_says_was_on_when_late(family):
    late = _union_occurrence_for(family, EventType.BuiltinCode.WEDDING, days_ago=3)

    subject, _body, _html = _render_occurrence_message(late, channel=ChannelEnum.EMAIL)

    assert "was" in subject
    assert "coming up" not in subject


# --- Newborn wording for Birthday ---


def _newborn_occurrence_for(family, *, first_name_he="ילד", gender="", father=None, mother=None, days_ago=0):
    event_type = EventType.objects.get(family=None, code=EventType.BuiltinCode.BIRTHDAY)
    today = timezone.localdate()
    dob = today - dt.timedelta(days=days_ago)
    person = Person.objects.create(
        family=family,
        first_name_he=first_name_he,
        gender=gender,
        father=father,
        mother=mother,
        dob_gregorian=dob,
        dob_hebrew_year=5786,
    )
    return Occurrence.objects.create(
        person=person,
        event_type=event_type,
        hebrew_year=5786,
        occurrence_date=dob,
        send_date=dob,
    )


def test_newborn_birthday_announces_a_baby_instead_of_a_birthday(family):
    father = Person.objects.create(family=family, first_name_en="Kivi", last_name_en="Rokach")
    mother = Person.objects.create(family=family, first_name_en="Malki", last_name_en="Rokach")
    occurrence = _newborn_occurrence_for(family, gender=Person.Gender.MALE, father=father, mother=mother)

    subject, body, html = _render_occurrence_message(occurrence, channel=ChannelEnum.EMAIL)

    assert "Kivi & Malki had a new baby boy!" in html
    assert "Kivi & Malki had a new baby boy!" in body
    assert "new baby boy" in subject
    assert "birthday is" not in html and "birthday was" not in html


def test_newborn_birthday_omits_the_placeholder_name(family):
    # Showing "ילד" as if it were the baby's real name would read as a
    # mistake, not an announcement - the whole point of is_unnamed.
    occurrence = _newborn_occurrence_for(family, first_name_he="ילד", gender=Person.Gender.MALE)

    _subject, body, html = _render_occurrence_message(occurrence, channel=ChannelEnum.EMAIL)

    assert "ילד" not in html
    assert "ילד" not in body


def test_newborn_birthday_names_the_baby_once_actually_named(family):
    occurrence = _newborn_occurrence_for(family, first_name_he="יוסף", gender=Person.Gender.MALE)
    occurrence.person.first_name_en = "Yossi"
    occurrence.person.save()

    _subject, _body, html = _render_occurrence_message(occurrence, channel=ChannelEnum.EMAIL)

    assert "new baby boy, <strong>Yossi</strong>" in html


def test_newborn_birthday_falls_back_to_gender_neutral_wording_without_a_recorded_gender(family):
    occurrence = _newborn_occurrence_for(family, gender="")

    _subject, body, html = _render_occurrence_message(occurrence, channel=ChannelEnum.EMAIL)

    assert "a new baby!" in html
    assert "a new baby!" in body


def test_newborn_birthday_falls_back_without_a_living_tracked_parent(family):
    occurrence = _newborn_occurrence_for(family, gender=Person.Gender.FEMALE)

    _subject, _body, html = _render_occurrence_message(occurrence, channel=ChannelEnum.EMAIL)

    assert "There's a new baby girl!" in html


def test_newborn_birthday_says_when_it_was_a_late_catchup_send(family):
    # Entering a newborn today can still only send on the next tick -
    # see notifications/AGENTS.md's send_date-in-the-past bullet - and if
    # that's delayed further, is_late kicks in exactly as it does for an
    # ordinary birthday.
    occurrence = _newborn_occurrence_for(family, gender=Person.Gender.MALE, days_ago=3)

    _subject, _body, html = _render_occurrence_message(occurrence, channel=ChannelEnum.EMAIL)

    assert "new baby boy" in html
    assert weekday_naturalday(occurrence.occurrence_date, timezone.localdate()) in html


def test_newborn_birthday_is_only_true_in_the_persons_own_birth_year(family):
    # A real first birthday (hebrew_year one past dob_hebrew_year) is an
    # ordinary birthday again, not a newborn announcement.
    person = Person.objects.create(
        family=family, first_name_he="יוסף", first_name_en="Yossi", dob_hebrew_year=5786
    )
    event_type = EventType.objects.get(family=None, code=EventType.BuiltinCode.BIRTHDAY)
    occurrence = Occurrence.objects.create(
        person=person,
        event_type=event_type,
        hebrew_year=5787,
        occurrence_date=timezone.localdate(),
        send_date=timezone.localdate(),
    )

    _subject, _body, html = _render_occurrence_message(occurrence, channel=ChannelEnum.EMAIL)

    assert "birthday is today" in html
    assert "new baby" not in html


def test_is_newborn_does_not_apply_to_a_non_birthday_event_type(family):
    # Regression: is_newborn only compared occurrence.hebrew_year to
    # dob_hebrew_year, with no event_type check - an infant who dies in
    # the same Hebrew year they were born gets a Yahrzeit occurrence
    # whose hebrew_year also equals dob_hebrew_year, which hijacked the
    # subject line into "new baby boy" even though the body is (rightly)
    # still the yahrzeit template - a subject/body mismatch of exactly
    # the kind the lateness wording bugs above were fixed to avoid.
    event_type = EventType.objects.get(family=None, code=EventType.BuiltinCode.YAHRZEIT)
    person = Person.objects.create(
        family=family,
        first_name_he="ילד",
        gender=Person.Gender.MALE,
        dob_hebrew_year=5786,
        dod_hebrew_year=5786,
    )
    occurrence = Occurrence.objects.create(
        person=person,
        event_type=event_type,
        hebrew_year=5786,
        occurrence_date=timezone.localdate(),
        send_date=timezone.localdate(),
    )

    subject, _body, html = _render_occurrence_message(occurrence, channel=ChannelEnum.EMAIL)

    assert "new baby" not in subject
    assert "new baby" not in html
    assert "yahrzeit is today" in html


def test_newborn_birthday_sms_omits_the_placeholder_name_and_stays_in_budget(family):
    occurrence = _newborn_occurrence_for(family, first_name_he="ילדה", gender=Person.Gender.FEMALE)

    _subject, body, _html = _render_occurrence_message(occurrence, channel=ChannelEnum.SMS)

    assert "ילדה" not in body
    assert "new baby girl" in body
    assert len(body) <= SMS_CHAR_BUDGET


# --- Broadcast rendering ---


def test_broadcast_email_includes_sanitized_text_and_tied_people(family):
    owner = Account.objects.create_user(email="owner@example.com")
    person = Person.objects.create(family=family, first_name_en="Sari", last_name_en="Rokach")
    broadcast = Broadcast.objects.create(
        family=family, text="<div>Big <strong>news</strong>!</div>", created_by=owner
    )

    subject, body, html = _render_broadcast_message(broadcast, [person], channel=ChannelEnum.EMAIL)

    assert "<strong>news</strong>" in html
    assert "Sari Rokach" in html
    assert "Big news!" in body
    assert "Sari Rokach" in subject


def test_broadcast_email_uses_the_familys_own_base_url_when_set(family):
    family.base_url = "https://family.example.com"
    family.save(update_fields=["base_url"])
    owner = Account.objects.create_user(email="owner@example.com")
    broadcast = Broadcast.objects.create(family=family, text="News", created_by=owner)

    _subject, _body, html = _render_broadcast_message(broadcast, [], channel=ChannelEnum.EMAIL)

    assert "https://family.example.com/static/notifications/img/event-icons/" in html
    assert settings.SITE_BASE_URL not in html


def test_broadcast_email_marks_a_deceased_tied_person(family):
    # A tagged person isn't this message's own subject the way an
    # occurrence's person/union is - it's a passing mention - so their
    # memorial_marker still applies, in both the subject and body.
    owner = Account.objects.create_user(email="owner@example.com")
    person = Person.objects.create(
        family=family, first_name_en="Sari", last_name_en="Rokach", dod_gregorian=dt.date(2020, 1, 1)
    )
    broadcast = Broadcast.objects.create(family=family, text="Remembering her today.", created_by=owner)

    subject, _body, html = _render_broadcast_message(broadcast, [person], channel=ChannelEnum.EMAIL)

    # "Sari Rokach ע״ה" isn't a literal HTML substring - display_name_
    # with_marker wraps the marker in its own <span> for RTL isolation/
    # styling (see that filter's own docstring) - so check the plain
    # text render instead of the raw HTML.
    assert "Sari Rokach ע״ה" in html_to_plain_text(html)
    assert "Sari Rokach ע״ה" in subject


def test_broadcast_email_without_tied_people_uses_a_generic_subject(family):
    owner = Account.objects.create_user(email="owner@example.com")
    broadcast = Broadcast.objects.create(family=family, text="Hello", created_by=owner)

    subject, _body, _html = _render_broadcast_message(broadcast, [], channel=ChannelEnum.EMAIL)

    assert subject == f"{family.name} update"


def test_broadcast_sms_strips_html_and_stays_within_budget(family):
    owner = Account.objects.create_user(email="owner@example.com")
    long_text = "<div>" + ("word " * 60) + "</div>"
    broadcast = Broadcast.objects.create(family=family, text=long_text, created_by=owner)

    subject, body, html = _render_broadcast_message(broadcast, [], channel=ChannelEnum.SMS)

    assert subject == ""
    assert html == ""
    assert "<" not in body
    assert len(body) <= SMS_CHAR_BUDGET
    assert body.endswith("…")


def test_broadcast_sms_separates_lines_across_block_level_tags(family):
    # strip_tags() only removes tag markup - it has no concept of block
    # vs. inline elements, so adjacent block-level content used to be
    # concatenated with zero separation at all: found for real, a
    # Broadcast's <div>.../<br>.../<h1> (Trix's own output for what reads
    # as separate lines to whoever wrote it) rendered as one word with no
    # spaces between what were three separate lines. These are kept as
    # real newlines (not flattened to spaces) - \n is part of the
    # standard GSM-7 alphabet and a real device renders it as an actual
    # line break, confirmed by sending one via SNS to a real phone.
    owner = Account.objects.create_user(email="owner@example.com")
    html = "<div>testing broadcasts in the new system<br><strong>this is bold</strong></div><h1>this is a header</h1>"
    broadcast = Broadcast.objects.create(family=family, text=html, created_by=owner)

    _subject, body, _html = _render_broadcast_message(broadcast, [], channel=ChannelEnum.SMS)

    assert "systemthis" not in body
    assert "boldthis" not in body
    assert "testing broadcasts in the new system\nthis is bold\nthis is a header" in body


def test_broadcast_sms_does_not_html_escape_the_authors_own_text(family):
    # Regression: Broadcast.save() sanitizes text through nh3, which
    # re-serializes it as valid HTML - an author's own literal "&"
    # survives that round-trip as the entity "&amp;", which strip_tags()
    # alone (used to derive the plain SMS body) never decodes back.
    owner = Account.objects.create_user(email="owner@example.com")
    broadcast = Broadcast.objects.create(family=family, text="Mazel Tov to John & Jane!", created_by=owner)

    _subject, body, _html = _render_broadcast_message(broadcast, [], channel=ChannelEnum.SMS)

    assert "John & Jane" in body
    assert "&amp;" not in body


def test_static_absolute_url_builds_a_full_url_to_a_static_asset():
    url = static_absolute_url("notifications/img/event-icons/birth.png")

    assert url == f"{settings.SITE_BASE_URL}/static/notifications/img/event-icons/birth.png"


def test_absolute_url_builds_a_full_url_to_a_named_view():
    url = absolute_url("notifications:subscriptions")

    assert url.startswith(("http://", "https://"))
    assert url.endswith("/notifications/")


def test_absolute_url_honors_a_given_base_url_override():
    url = absolute_url("notifications:subscriptions", base_url="https://family.example.com")

    assert url == "https://family.example.com/notifications/"


def test_static_absolute_url_honors_a_given_base_url_override():
    url = static_absolute_url(
        "notifications/img/event-icons/birth.png", base_url="https://family.example.com"
    )

    assert url == "https://family.example.com/static/notifications/img/event-icons/birth.png"


# --- send_email ---


def test_send_email_sends_a_real_multipart_email_when_html_is_given():
    send_email(
        to="a@example.com", subject="Subj", body="Plain body", html="<p>Rich</p>", event_type="broadcast"
    )

    sent = mail.outbox[-1]
    assert sent.body == "Plain body"
    assert len(sent.alternatives) == 1
    html_content, mimetype = sent.alternatives[0]
    # Run through css_inline (see notifications.services._inline_css),
    # which normalizes a bare fragment into a full document - the actual
    # content survives, just no longer byte-for-byte identical.
    assert "<p>Rich</p>" in html_content
    assert mimetype == "text/html"


def test_send_email_inlines_plain_css_rules_onto_their_elements():
    html = "<html><head><style>p { color: red; }</style></head><body><p>Hi</p></body></html>"

    send_email(to="a@example.com", subject="Subj", body="Plain body", html=html, event_type="broadcast")

    html_content, _ = mail.outbox[-1].alternatives[0]
    assert 'style="color: red' in html_content


def test_send_email_keeps_at_rules_for_clients_that_support_them():
    html = (
        "<html><head><style>@media (prefers-color-scheme: dark) "
        "{ p { color: white; } }</style></head><body><p>Hi</p></body></html>"
    )

    send_email(to="a@example.com", subject="Subj", body="Plain body", html=html, event_type="broadcast")

    html_content, _ = mail.outbox[-1].alternatives[0]
    assert "prefers-color-scheme: dark" in html_content


def test_send_email_falls_back_to_the_original_html_on_an_inlining_error(monkeypatch):
    def _raise(*args, **kwargs):
        raise css_inline.InlineError("boom")

    monkeypatch.setattr("notifications.services.css_inline.inline", _raise)

    send_email(
        to="a@example.com", subject="Subj", body="Plain body", html="<p>Rich</p>", event_type="broadcast"
    )

    html_content, _ = mail.outbox[-1].alternatives[0]
    assert html_content == "<p>Rich</p>"


def test_send_email_is_plain_text_only_without_html():
    send_email(to="a@example.com", subject="Subj", body="Plain body", event_type="broadcast")

    assert mail.outbox[-1].alternatives == []


def test_send_email_uses_the_default_sender_when_blank():
    send_email(to="a@example.com", subject="Subj", body="Plain body", event_type="broadcast")

    assert mail.outbox[-1].from_email == f"Family Tree <{settings.DEFAULT_FROM_EMAIL}>"


def test_send_email_uses_the_given_sender_name_and_address():
    send_email(
        to="a@example.com",
        subject="Subj",
        body="Plain body",
        event_type="broadcast",
        from_name="Family Rokach",
        from_email="noreply-rokach@family-tree.example",
    )

    assert mail.outbox[-1].from_email == "Family Rokach <noreply-rokach@family-tree.example>"


def test_send_email_omits_reply_to_when_blank():
    send_email(to="a@example.com", subject="Subj", body="Plain body", event_type="broadcast")

    assert mail.outbox[-1].reply_to == []


def test_send_email_sets_reply_to_when_given():
    send_email(
        to="a@example.com",
        subject="Subj",
        body="Plain body",
        reply_to="owner@example.com",
        event_type="broadcast",
    )

    assert mail.outbox[-1].reply_to == ["owner@example.com"]


# --- send_sms ---


def test_send_sms_uses_the_default_sender_id_when_blank():
    result = send_sms(to="+15551234567", body="Hi", event_type="broadcast")

    assert result["sender_id"] == "FamilyTree"


def test_send_sms_uses_the_given_sender_id():
    result = send_sms(to="+15551234567", body="Hi", sender_id="RokachFam", event_type="broadcast")

    assert result["sender_id"] == "RokachFam"


def test_send_sms_increments_the_sent_metric_on_success():
    from config.observability import metrics

    before = metrics.notifications_sms_sent_total.labels(status="sent", event_type="broadcast")._value.get()

    send_sms(to="+15551234567", body="Hi", event_type="broadcast")

    after = metrics.notifications_sms_sent_total.labels(status="sent", event_type="broadcast")._value.get()
    assert after == before + 1


def test_send_sms_increments_the_failed_metric_on_an_unrecoverable_error(monkeypatch):
    from config.observability import metrics

    def _raise(**kwargs):
        raise SmsUnrecoverableError("bad number")

    monkeypatch.setattr("notifications.services._sms_backend", lambda: MagicMock(send=_raise))
    before = metrics.notifications_sms_sent_total.labels(status="failed", event_type="broadcast")._value.get()

    with pytest.raises(SmsUnrecoverableError):
        send_sms(to="+15551234567", body="Hi", event_type="broadcast")

    after = metrics.notifications_sms_sent_total.labels(status="failed", event_type="broadcast")._value.get()
    assert after == before + 1


def test_send_sms_does_not_count_a_rate_limit_hit_as_a_failed_send(monkeypatch):
    """SmsRateLimitedError is transient by construction (see its own docstring) - send_message already

    treats a non-final hit as a quiet, expected retry rather than a real
    failure, so the metric shouldn't disagree and count it as one -
    otherwise a send of more than a handful of SMS at once (e.g. a
    family-wide digest) floods notifications_sms_sent_total{status=
    "failed"} with blips that resolve to a real send moments later.
    """
    from config.observability import metrics

    def _raise(**kwargs):
        raise SmsRateLimitedError("10 publishes attempted, limit is 8/s")

    monkeypatch.setattr("notifications.services._sms_backend", lambda: MagicMock(send=_raise))
    before = metrics.notifications_sms_sent_total.labels(status="failed", event_type="broadcast")._value.get()

    with pytest.raises(SmsRateLimitedError):
        send_sms(to="+15551234567", body="Hi", event_type="broadcast")

    after = metrics.notifications_sms_sent_total.labels(status="failed", event_type="broadcast")._value.get()
    assert after == before


# --- Gregorian date alongside the relative phrase ---


def _short_date(date):
    return date_filter(date, "M j")


@pytest.mark.parametrize(
    ["code", "union"],
    [
        [EventType.BuiltinCode.BIRTHDAY, False],
        [EventType.BuiltinCode.YAHRZEIT, False],
        [EventType.BuiltinCode.BAR_MITZVAH, False],
        [EventType.BuiltinCode.BAT_MITZVAH, False],
        [EventType.BuiltinCode.ANNIVERSARY, True],
        [EventType.BuiltinCode.ENGAGEMENT_ANNIVERSARY, True],
    ],
    ids=["birthday", "yahrzeit", "bar mitzvah", "bat mitzvah", "anniversary", "engagement anniversary"],
)
@pytest.mark.parametrize(
    ["kwargs", "phrase"],
    [[{"days_ahead": 1}, "tomorrow"], [{"days_ago": 1}, "yesterday"], [{}, "today"]],
    ids=["shifted early", "late", "on time"],
)
def test_occurrence_says_the_gregorian_date_next_to_the_relative_phrase(family, code, union, kwargs, phrase):
    make = _union_occurrence_for if union else _occurrence_for
    occurrence = make(family, code, **kwargs)
    expected = f"{phrase}, {_short_date(occurrence.occurrence_date)}"

    subject, _body, html = _render_occurrence_message(occurrence, channel=ChannelEnum.EMAIL)
    _subject, sms_body, _html = _render_occurrence_message(occurrence, channel=ChannelEnum.SMS)

    assert expected in html
    assert expected in subject
    assert expected in sms_body


def test_wedding_says_the_relative_phrase_and_date_in_email_and_sms_but_not_the_subject(family):
    occurrence = _union_occurrence_for(family, EventType.BuiltinCode.WEDDING, days_ahead=1)
    expected = f"wedding is tomorrow, {_short_date(occurrence.occurrence_date)}"

    subject, _body, html = _render_occurrence_message(occurrence, channel=ChannelEnum.EMAIL)
    _subject, sms_body, _html = _render_occurrence_message(occurrence, channel=ChannelEnum.SMS)

    assert expected in html
    assert expected in sms_body
    assert "coming up" in subject
    assert "coming up" not in html


@pytest.mark.parametrize(
    ["code", "verb"],
    [
        [EventType.BuiltinCode.WEDDING, "wedding took place yesterday"],
        [EventType.BuiltinCode.ENGAGEMENT, "got engaged yesterday"],
    ],
    ids=["wedding", "engagement"],
)
def test_late_wedding_and_engagement_use_the_same_phrase_as_everything_else(family, code, verb):
    occurrence = _union_occurrence_for(family, code, days_ago=1)
    expected = f"{verb}, {_short_date(occurrence.occurrence_date)}"

    _subject, body, html = _render_occurrence_message(occurrence, channel=ChannelEnum.EMAIL)
    _subject, sms_body, _html = _render_occurrence_message(occurrence, channel=ChannelEnum.SMS)

    assert " ".join(body.split()).count(expected.split(",")[0]) == 1
    assert expected in " ".join(html.split())
    assert expected in sms_body


def test_on_time_engagement_stays_dateless_in_the_sentence(family):
    occurrence = _union_occurrence_for(family, EventType.BuiltinCode.ENGAGEMENT)

    _subject, sms_body, _html = _render_occurrence_message(occurrence, channel=ChannelEnum.SMS)

    assert "are engaged!" in sms_body
    assert _short_date(occurrence.occurrence_date) not in sms_body


def test_newborn_birthday_wording_does_not_gain_a_date(family):
    occurrence = _newborn_occurrence_for(family, gender=Person.Gender.MALE, days_ago=1)

    _subject, sms_body, _html = _render_occurrence_message(occurrence, channel=ChannelEnum.SMS)

    assert _short_date(occurrence.occurrence_date) not in sms_body
