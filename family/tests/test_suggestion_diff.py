import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from hdate import HebrewDate
from hdate.hebrew_date import Months

from accounts.models import Account
from family.hebrew import format_hebrew_date
from family.models import Person, Suggestion, Union
from family.suggestion_diff import attach_diffs

pytestmark = pytest.mark.django_db


@pytest.fixture
def submitter(family):
    return Account.objects.create_user(email="submitter@example.com")


def _person(family, **kwargs):
    kwargs.setdefault("first_name_he", "פלוני")
    return Person.objects.create(family=family, **kwargs)


def _edit_suggestion(family, submitter, target, **proposed):
    return Suggestion.objects.create(
        family=family,
        submitted_by=submitter,
        target_model=Suggestion.TargetModel.PERSON,
        target_person=target,
        proposed_changes={"first_name_he": target.first_name_he, **proposed},
    )


def _diff(suggestion):
    attach_diffs([suggestion])
    return suggestion.diff


def test_diff_of_an_edit_lists_only_the_changed_fields_with_current_and_proposed(family, submitter):
    target = _person(family, first_name_en="Avrumi", nickname="Old")
    suggestion = _edit_suggestion(family, submitter, target, first_name_en="Avrumi", nickname="Avi")

    diff = _diff(suggestion)

    assert [(row.label, row.current, row.proposed) for row in diff.rows] == [("Nickname", "Old", "Avi")]
    assert not diff.is_new
    assert {"First name (Hebrew)", "First name (English)"} <= {row.label for row in diff.unchanged}


def test_diff_treats_none_and_blank_as_the_same_so_they_are_not_a_change(family, submitter):
    target = _person(family, first_name_en="Avrumi")
    suggestion = _edit_suggestion(family, submitter, target, nickname="", dob_gregorian=None, father=None)

    assert _diff(suggestion).rows == []


def test_diff_shows_a_parent_as_a_picker_label_not_a_pk(family, submitter):
    old_father = _person(family, first_name_en="Yosef", last_name_en="Bernstein")
    new_father = _person(family, first_name_en="Yossi", last_name_en="Bernstein")
    target = _person(family, first_name_en="Avrumi", father=old_father)
    suggestion = _edit_suggestion(family, submitter, target, father=new_father.pk)

    (row,) = _diff(suggestion).rows

    assert row.label == "Father"
    assert row.current.startswith("Yosef Bernstein (")
    assert row.proposed.startswith("Yossi Bernstein (")
    assert str(new_father.pk) != row.proposed


def test_diff_shows_a_choice_by_its_label(family, submitter):
    target = _person(family, first_name_en="Avrumi", gender=Person.Gender.MALE)
    suggestion = _edit_suggestion(family, submitter, target, gender=Person.Gender.FEMALE)

    (row,) = _diff(suggestion).rows

    assert (row.current, row.proposed) == ("Male", "Female")


def test_diff_shows_a_date_in_a_readable_format(family, submitter):
    import datetime as dt

    target = _person(family, first_name_en="Avrumi", dob_gregorian=dt.date(1950, 1, 3))
    suggestion = _edit_suggestion(family, submitter, target, dob_gregorian="1950-01-04")

    (row,) = _diff(suggestion).rows

    assert (row.current, row.proposed) == ("3 Jan 1950", "4 Jan 1950")


def test_diff_groups_the_hebrew_date_fields_into_one_row(family, submitter):
    target = _person(
        family,
        first_name_en="Avrumi",
        dob_hebrew_year=5710,
        dob_hebrew_month=Months.TEVET.value,
        dob_hebrew_day=3,
    )
    suggestion = _edit_suggestion(
        family,
        submitter,
        target,
        dob_hebrew_year=5710,
        dob_hebrew_month=Months.TEVET.value,
        dob_hebrew_day=4,
    )

    (row,) = _diff(suggestion).rows

    assert row.label == "Date of birth (Hebrew)"
    assert row.current == format_hebrew_date(HebrewDate(5710, Months.TEVET, 3))
    assert row.proposed == format_hebrew_date(HebrewDate(5710, Months.TEVET, 4))


def test_diff_lists_an_unchanged_hebrew_date_once_among_the_unchanged_fields(family, submitter):
    target = _person(
        family,
        first_name_en="Avrumi",
        dob_hebrew_year=5710,
        dob_hebrew_month=Months.TEVET.value,
        dob_hebrew_day=3,
    )
    suggestion = _edit_suggestion(
        family,
        submitter,
        target,
        dob_hebrew_year=5710,
        dob_hebrew_month=Months.TEVET.value,
        dob_hebrew_day=3,
    )

    diff = _diff(suggestion)

    assert diff.rows == []
    labels = [row.label for row in diff.unchanged]
    assert labels.count("Date of birth (Hebrew)") == 1
    assert not any("Hebrew birth" in label for label in labels)


def test_diff_shows_a_partial_hebrew_date_with_what_is_known(family, submitter):
    target = _person(family, first_name_en="Avrumi")
    suggestion = _edit_suggestion(
        family, submitter, target, dob_hebrew_month=Months.TEVET.value, dob_hebrew_day=3
    )

    (row,) = _diff(suggestion).rows

    assert row.label == "Date of birth (Hebrew)"
    assert row.current == ""
    assert "3" in row.proposed and "Tevet" in row.proposed


def test_diff_of_a_new_person_lists_only_the_filled_in_fields(family, submitter):
    suggestion = Suggestion.objects.create(
        family=family,
        submitted_by=submitter,
        target_model=Suggestion.TargetModel.PERSON,
        proposed_changes={
            "first_name_he": "אברהם",
            "first_name_en": "Avrumi",
            "nickname": "",
            "gender": "M",
            "dob_gregorian": None,
            "dob_year_only": False,
        },
    )

    diff = _diff(suggestion)

    assert diff.is_new
    assert diff.unchanged == []
    assert [(row.label, row.proposed) for row in diff.rows] == [
        ("First name (English)", "Avrumi"),
        ("First name (Hebrew)", "אברהם"),
        ("Gender", "Male"),
    ]
    assert all(row.current == "" for row in diff.rows)


def test_diff_of_a_new_spouse_leads_with_the_relationship_and_the_proposed_union(family, submitter):
    existing = _person(family, first_name_en="Sarah", last_name_en="Rokach")
    suggestion = Suggestion.objects.create(
        family=family,
        submitted_by=submitter,
        target_model=Suggestion.TargetModel.PERSON,
        proposed_changes={"first_name_he": "אברהם", "first_name_en": "Avrumi"},
        link_kind=Suggestion.LinkKind.SPOUSE,
        link_with=existing,
        link_union_changes={"status": "married", "marriage_date_gregorian": "2020-06-01"},
    )

    diff = _diff(suggestion)

    labels = [row.label for row in diff.rows]
    assert labels[:3] == ["First name (English)", "First name (Hebrew)", "Spouse of"]
    spouse_row = diff.rows[2]
    assert spouse_row.proposed.startswith("Sarah Rokach (")
    assert ("Status", "Married") in [(row.label, row.proposed) for row in diff.rows]
    assert ("Marriage date (Gregorian)", "1 Jun 2020") in [(row.label, row.proposed) for row in diff.rows]


def test_diff_of_a_union_edit_shows_status_and_dates(family, submitter):
    import datetime as dt

    husband = _person(family, first_name_en="Avrumi", gender=Person.Gender.MALE)
    wife = _person(family, first_name_en="Sarah", gender=Person.Gender.FEMALE)
    union = Union.objects.create(
        person_a=husband,
        person_b=wife,
        status=Union.Status.MARRIED,
        marriage_date_gregorian=dt.date(2020, 6, 1),
    )
    suggestion = Suggestion.objects.create(
        family=family,
        submitted_by=submitter,
        target_model=Suggestion.TargetModel.UNION,
        target_union=union,
        proposed_changes={
            "status": "divorced",
            "marriage_date_gregorian": "2020-06-01",
            "divorce_date_gregorian": "2023-02-10",
        },
    )

    diff = _diff(suggestion)

    assert [(row.label, row.current, row.proposed) for row in diff.rows] == [
        ("Status", "Married", "Divorced"),
        ("Divorce date (Gregorian)", "", "10 Feb 2023"),
    ]
    assert "Marriage date (Gregorian)" in [row.label for row in diff.unchanged]


def test_attach_diffs_query_count_does_not_scale_with_the_number_of_suggestions(family, submitter):
    fathers = [_person(family, first_name_en=f"Father{n}") for n in range(4)]
    targets = [_person(family, first_name_en=f"Kid{n}", father=fathers[n]) for n in range(4)]
    for n, target in enumerate(targets):
        _edit_suggestion(family, submitter, target, father=fathers[(n + 1) % 4].pk)
    # A spouse-link suggestion's "Spouse of" label needs the linked
    # person's own relations hint (spouse/children), which must come
    # from the same batched lookup as everyone else's.
    for n in range(4):
        linked = _person(family, first_name_en=f"Linked{n}")
        _person(family, first_name_en=f"LinkedKid{n}", father=linked)
        Suggestion.objects.create(
            family=family,
            submitted_by=submitter,
            target_model=Suggestion.TargetModel.PERSON,
            proposed_changes={"first_name_he": "חדש", "first_name_en": f"New{n}"},
            link_kind=Suggestion.LinkKind.SPOUSE,
            link_with=linked,
        )
    suggestions = list(Suggestion.objects.select_related("target_person", "link_with"))

    with CaptureQueriesContext(connection) as one:
        attach_diffs(suggestions[:1])
    with CaptureQueriesContext(connection) as many:
        attach_diffs(suggestions)

    assert len(many) == len(one)
    assert len(many) <= 6


def test_diff_of_a_new_person_keeps_a_text_value_that_happens_to_read_no(family, submitter):
    suggestion = Suggestion.objects.create(
        family=family,
        submitted_by=submitter,
        target_model=Suggestion.TargetModel.PERSON,
        proposed_changes={"first_name_he": "נו", "nickname": "No", "dob_year_only": False},
    )

    diff = _diff(suggestion)

    assert ("Nickname", "No") in [(row.label, row.proposed) for row in diff.rows]
    assert "Year of birth only" not in [row.label for row in diff.rows]
