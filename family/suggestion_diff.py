"""Reviewer-facing "what is this suggestion actually changing" rows for the review queue.

A Suggestion's proposed_changes is a snapshot of the whole suggestion
form (see family.suggestions._serialize_changes), not just the edited
fields, so showing it raw makes a one-field edit look like a seventeen-
field one. This compares it against the target's current values instead,
labels everything the way the real forms do, and groups each Hebrew
year/month/day triple into one row.
"""

import dataclasses
import datetime as dt
from collections.abc import Iterable
from typing import Any

from django.db.models import BooleanField, DateField, ForeignKey, Model
from django.utils.dateformat import format as format_date
from django.utils.text import capfirst
from hdate import HebrewDate
from hdate.hebrew_date import Months

from family.hebrew import format_hebrew_date
from family.models import (
    HEBREW_MONTH_CHOICES,
    SUGGESTABLE_PERSON_FIELDS,
    SUGGESTABLE_UNION_FIELDS,
    Person,
    Suggestion,
    Union,
)
from family.widgets import _person_option_label, prefetch_for_person_picker

# (row label, year field, month field, day field) - each triple becomes
# one row, placed where its year field sits in the suggestable list.
_PERSON_HEBREW_DATES = [
    ("Date of birth (Hebrew)", "dob_hebrew_year", "dob_hebrew_month", "dob_hebrew_day"),
    ("Date of death (Hebrew)", "dod_hebrew_year", "dod_hebrew_month", "dod_hebrew_day"),
]
_UNION_HEBREW_DATES = [
    ("Marriage date (Hebrew)", "marriage_hebrew_year", "marriage_hebrew_month", "marriage_hebrew_day"),
    (
        "Engagement date (Hebrew)",
        "engagement_hebrew_year",
        "engagement_hebrew_month",
        "engagement_hebrew_day",
    ),
]
_MONTH_LABELS = dict(HEBREW_MONTH_CHOICES)


@dataclasses.dataclass(frozen=True)
class DiffRow:
    """One line of a suggestion's diff; current is blank for a new record or an unset field."""

    label: str
    current: str
    proposed: str


@dataclasses.dataclass(frozen=True)
class SuggestionDiff:
    """A suggestion's rows, split into what it changes and what it leaves as is.

    For a brand-new record there is nothing to compare against, so rows
    is every filled-in field and unchanged is always empty.
    """

    rows: list[DiffRow]
    unchanged: list[DiffRow]
    is_new: bool


def _normalize(value: Any) -> Any:
    """Maps a stored or proposed value onto one comparable primitive, blank as None.

    Mirrors family.suggestions._value_for_json, so a current model
    value and a JSON-stored proposed one compare equal when they mean
    the same thing.
    """
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    if isinstance(value, Model):
        return value.pk
    if value in ("", None):
        return None
    return value


def _hebrew_date_display(year: Any, month: Any, day: Any) -> str:
    """Formats whatever part of a Hebrew date is known - fully, when all three are present."""
    if year and month and day:
        return format_hebrew_date(HebrewDate(year, Months(month), day))
    parts = [_MONTH_LABELS.get(month, "") if month else "", str(day or ""), str(year or "")]
    return " ".join(part for part in parts if part)


def _display(model: type[Model], field_name: str, value: Any, people: dict[int, Person]) -> str:
    """Renders one normalized value the way a person would read it, blank as an empty string."""
    if value is None:
        return ""
    field = model._meta.get_field(field_name)
    if isinstance(field, ForeignKey):
        person = people.get(value)
        return _person_option_label(person) if person else f"#{value} (deleted)"
    if field.choices:
        return str(dict(field.flatchoices).get(value, value))
    if isinstance(field, BooleanField):
        return "Yes" if value else "No"
    if isinstance(field, DateField):
        return format_date(dt.date.fromisoformat(value), "j M Y")
    return str(value)


def _rows_for(
    model: type[Model],
    field_names: list[str],
    hebrew_dates: list[tuple[str, str, str, str]],
    *,
    proposed: dict[str, Any],
    current: Model | None,
    people: dict[int, Person],
) -> list[tuple[DiffRow, bool]]:
    """Builds (row, changed) for every proposed field, a Hebrew date triple collapsed to one row."""
    grouped = {year: (label, year, month, day) for label, year, month, day in hebrew_dates}
    skipped = {name for _, *names in hebrew_dates for name in names[1:]}
    rows: list[tuple[DiffRow, bool]] = []
    for name in field_names:
        if name in skipped or name not in proposed and name not in grouped:
            continue
        if name in grouped:
            label, year_f, month_f, day_f = grouped[name]
            fields = (year_f, month_f, day_f)
            if not any(f in proposed for f in fields):
                continue
            new_values = [_normalize(proposed.get(f)) for f in fields]
            old_values = [_normalize(getattr(current, f, None)) if current else None for f in fields]
            row = DiffRow(
                label=label,
                current=_hebrew_date_display(*old_values),
                proposed=_hebrew_date_display(*new_values),
            )
            rows.append((row, new_values != old_values))
            continue
        new_value = _normalize(proposed[name])
        field = model._meta.get_field(name)
        # An unchecked bool is the form's default, not something the
        # submitter filled in - only worth a row when it changes a real record.
        if current is None and isinstance(field, BooleanField) and not new_value:
            continue
        raw_current = getattr(current, field.attname, None) if current else None
        old_value = _normalize(raw_current)
        row = DiffRow(
            label=capfirst(str(field.verbose_name)),
            current=_display(model, name, old_value, people),
            proposed=_display(model, name, new_value, people),
        )
        rows.append((row, new_value != old_value))
    return rows


def _person_pks(suggestion: Suggestion) -> set[int]:
    """Every Person pk this suggestion's rows might need to name: proposed and current parents, and a link target."""
    pks = {suggestion.proposed_changes.get(name) for name in ("father", "mother")}
    pks.add(suggestion.link_with_id)
    if suggestion.target_person_id:
        pks |= {suggestion.target_person.father_id, suggestion.target_person.mother_id}
    return {pk for pk in pks if pk}


def attach_diffs(suggestions: Iterable[Suggestion]) -> None:
    """Sets .diff (a SuggestionDiff) on each suggestion.

    Expects target_person/target_union already select_related (see
    SuggestionsView). One query for every person named across all the
    suggestions (parents and link targets alike, with the relations
    hint's own prefetch), not one per suggestion.
    """
    suggestions = list(suggestions)
    pks: set[int] = set()
    for suggestion in suggestions:
        pks |= _person_pks(suggestion)
    people = {p.pk: p for p in prefetch_for_person_picker(Person.objects.filter(pk__in=pks))}

    for suggestion in suggestions:
        is_person = suggestion.target_model == Suggestion.TargetModel.PERSON
        model = Person if is_person else Union
        current = suggestion.target_person if is_person else suggestion.target_union
        pairs = _rows_for(
            model,
            SUGGESTABLE_PERSON_FIELDS if is_person else SUGGESTABLE_UNION_FIELDS,
            _PERSON_HEBREW_DATES if is_person else _UNION_HEBREW_DATES,
            proposed=suggestion.proposed_changes,
            current=current,
            people=people,
        )
        if suggestion.link_kind:
            link_row = DiffRow(
                label=suggestion.get_link_kind_display(),
                current="",
                proposed=_person_option_label(people[suggestion.link_with_id]),
            )
            pairs.append((link_row, True))
            pairs += _rows_for(
                Union,
                SUGGESTABLE_UNION_FIELDS,
                _UNION_HEBREW_DATES,
                proposed=suggestion.link_union_changes or {},
                current=None,
                people=people,
            )
        is_new = current is None
        if is_new:
            rows = [row for row, _ in pairs if row.proposed]
            unchanged: list[DiffRow] = []
        else:
            rows = [row for row, changed in pairs if changed]
            unchanged = [row for row, changed in pairs if not changed]
        suggestion.diff = SuggestionDiff(rows=rows, unchanged=unchanged, is_new=is_new)
