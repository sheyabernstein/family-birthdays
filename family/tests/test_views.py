import datetime as dt
import io
import re

import openpyxl
import pytest
from django.contrib.messages import get_messages
from django.db import connection
from django.template.defaultfilters import date as date_filter
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import Account
from family.hebrew import gregorian_to_hebrew
from family.models import Person, Union
from notifications.models import Broadcast, EventType, NotificationPreference, Occurrence
from notifications.tasks import compute_occurrences_for_union
from tenants.models import Family, FamilyMembership

pytestmark = pytest.mark.django_db


def _member(family, role):
    account = Account.objects.create_user(email=f"{role}@example.com")
    FamilyMembership.objects.create(account=account, family=family, role=role)
    return account


def _login_as(client, account, family):
    client.force_login(account)
    session = client.session
    session["family_id"] = family.id
    session.save()
    # Already "recently seen" - keeps the capture below from picking up
    # TrackLastSeenMiddleware's own one-time update (see that class's docstring).
    Account.objects.filter(pk=account.pk).update(last_seen_at=timezone.now())


def _export_workbook(client, url):
    resp = client.get(url)
    return openpyxl.load_workbook(io.BytesIO(resp.content))


def _years_ago(years):
    return timezone.localdate() - dt.timedelta(days=int(years * 365.25))


def test_owner_can_create_a_person(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)

    resp = client.post(
        "/people/new/",
        {
            "first_name_en": "New",
            "last_name_en": "Person",
            "first_name_he": "חדש",
            "is_living": "on",
            "yahrzeit_adar_observance": "adar_ii",
            "yahrzeit_day30_observance": "start_of_next_month",
        },
    )

    person = Person.objects.get(first_name_en="New", last_name_en="Person")
    assert person.family_id == family.id
    assert resp.status_code == 302
    assert resp.url == f"/people/{person.uuid}/"


def test_editor_can_create_a_person(client, family):
    editor = _member(family, FamilyMembership.Role.EDITOR)
    _login_as(client, editor, family)

    resp = client.post(
        "/people/new/",
        {
            "first_name_en": "New",
            "last_name_en": "Person",
            "first_name_he": "חדש",
            "is_living": "on",
            "yahrzeit_adar_observance": "adar_ii",
            "yahrzeit_day30_observance": "start_of_next_month",
        },
    )

    assert resp.status_code == 302
    assert Person.objects.filter(first_name_en="New", last_name_en="Person").exists()


def test_plain_member_cannot_create_a_person(client, family):
    member = _member(family, FamilyMembership.Role.MEMBER)
    _login_as(client, member, family)

    resp = client.get("/people/new/")

    assert resp.status_code == 403
    assert not Person.objects.filter(first_name_en="New").exists()


@pytest.mark.parametrize(
    ["role", "expected_status", "person_survives"],
    [
        [FamilyMembership.Role.OWNER, 302, False],
        [FamilyMembership.Role.EDITOR, 403, True],
    ],
    ids=[
        "owner can delete a person",
        "editor cannot delete a person",
    ],
)
def test_delete_person_permission_by_role(client, family, role, expected_status, person_survives):
    member = _member(family, role)
    person = Person.objects.create(family=family, first_name_en="Test", last_name_en="Person")
    _login_as(client, member, family)

    resp = client.post(f"/people/{person.uuid}/delete/")

    assert resp.status_code == expected_status
    assert Person.objects.filter(pk=person.pk).exists() == person_survives


@pytest.mark.parametrize(
    ["url_suffix"],
    [
        ["edit/"],
        ["spouse/new/"],
    ],
    ids=[
        "cannot edit a person from another family",
        "cannot add a spouse for a person outside your family",
    ],
)
def test_person_endpoints_404_for_a_person_outside_your_family(client, family, url_suffix):
    other_family = Family.objects.create(name="Other Family")
    other_person = Person.objects.create(family=other_family, first_name_en="Not", last_name_en="Yours")
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)

    resp = client.get(f"/people/{other_person.uuid}/{url_suffix}")

    assert resp.status_code == 404


def test_father_choices_are_scoped_to_the_current_family(client, family):
    other_family = Family.objects.create(name="Other Family")
    Person.objects.create(family=other_family, first_name_en="Outside", last_name_en="Family")
    own_person = Person.objects.create(
        family=family, first_name_en="Inside", last_name_en="Family", gender=Person.Gender.MALE
    )
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)

    resp = client.get("/people/new/")

    father_ids = {p.pk for p in resp.context["form"].fields["father"].queryset}
    assert father_ids == {own_person.pk}


def test_person_create_page_query_count_does_not_scale_with_candidates_with_parents(client, family):
    # _parents_hint (family.widgets, rendered for every father/mother
    # picker option) reads person.father/person.mother - a real N+1
    # risk without select_related on the candidate queryset, since this
    # page can show a couple hundred people.
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)

    def _add_candidates(count):
        for i in range(count):
            grandparent = Person.objects.create(family=family, first_name_en=f"G{i}", last_name_en="Test")
            Person.objects.create(
                family=family, first_name_en=f"P{i}", last_name_en="Test", father=grandparent
            )

    with CaptureQueriesContext(connection) as few:
        client.get("/people/new/")

    _add_candidates(15)
    with CaptureQueriesContext(connection) as many:
        client.get("/people/new/")

    assert len(many.captured_queries) == len(few.captured_queries)


def test_father_and_mother_choices_are_filtered_by_gender(client, family):
    man = Person.objects.create(
        family=family, first_name_en="Man", last_name_en="Person", gender=Person.Gender.MALE
    )
    woman = Person.objects.create(
        family=family, first_name_en="Woman", last_name_en="Person", gender=Person.Gender.FEMALE
    )
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)

    resp = client.get("/people/new/")

    form = resp.context["form"]
    assert {p.pk for p in form.fields["father"].queryset} == {man.pk}
    assert {p.pk for p in form.fields["mother"].queryset} == {woman.pk}


def test_father_choices_exclude_the_persons_own_descendants(client, family):
    grandfather = Person.objects.create(
        family=family, first_name_en="Grandfather", last_name_en="Rokach", gender=Person.Gender.MALE
    )
    father = Person.objects.create(
        family=family,
        first_name_en="Father",
        last_name_en="Rokach",
        gender=Person.Gender.MALE,
        father=grandfather,
    )
    unrelated_man = Person.objects.create(
        family=family, first_name_en="Unrelated", last_name_en="Man", gender=Person.Gender.MALE
    )
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)

    resp = client.get(f"/people/{grandfather.uuid}/edit/")

    father_ids = {p.pk for p in resp.context["form"].fields["father"].queryset}
    assert father.pk not in father_ids
    assert unrelated_man.pk in father_ids


def test_father_field_keeps_a_wrong_gender_value_already_on_file(client, family):
    # Pre-existing bad data (e.g. from an import) shouldn't become
    # invisible - and unsaveable-without-wiping - just because the
    # dropdown is now gender-filtered. See family.forms._parent_queryset.
    mother_stored_as_father = Person.objects.create(
        family=family, first_name_en="Wrongly", last_name_en="Filed", gender=Person.Gender.FEMALE
    )
    child = Person.objects.create(
        family=family, first_name_en="Child", last_name_en="Rokach", father=mother_stored_as_father
    )
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)

    resp = client.get(f"/people/{child.uuid}/edit/")

    father_ids = {p.pk for p in resp.context["form"].fields["father"].queryset}
    assert mother_stored_as_father.pk in father_ids
    label = resp.context["form"].fields["father"].label_from_instance(mother_stored_as_father)
    assert "wrong gender on file" in label


def test_mother_field_keeps_an_already_cyclic_value_on_file(client, family):
    # Pre-existing bad data (a two-node cycle - a real incident, not
    # hypothetical, see AGENTS.md/family/views.PersonCreateView) shouldn't
    # become invisible in the edit form just because the dropdown now
    # also excludes descendants, to stop a *new* cycle from being
    # created. See family.forms._parent_queryset.
    a = Person.objects.create(family=family, first_name_en="A", last_name_en="Person")
    b = Person.objects.create(family=family, first_name_en="B", last_name_en="Person", mother=a)
    # .update() bypasses Person.clean() entirely - simulating the exact
    # legacy corrupted state a normal .save() would now correctly reject.
    Person.objects.filter(pk=a.pk).update(mother_id=b.pk)
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)

    resp = client.get(f"/people/{a.uuid}/edit/")

    mother_ids = {p.pk for p in resp.context["form"].fields["mother"].queryset}
    assert b.pk in mother_ids


def test_mother_field_does_not_leak_a_cross_family_person_even_when_already_on_file(client, two_families):
    # _parent_queryset's own "never drop what's already assigned" fallback
    # unions in a fresh fetch of current_id - that fetch has to stay
    # scoped to this family too, or a data bug that lets mother_id point
    # at another family's person (never supposed to happen, and only ever
    # enforced by the form, not the DB - see AGENTS.md) would leak that
    # other family's person into this family's picker dropdown, crossing
    # the tenant boundary the rest of the app is careful about.
    family_a, family_b, account_a, _account_b = two_families
    other_family_person = Person.objects.create(
        family=family_b, first_name_en="Outsider", last_name_en="Person"
    )
    a = Person.objects.create(family=family_a, first_name_en="A", last_name_en="Person")
    # .update() bypasses Person.clean()/PersonForm entirely - simulating a
    # data bug that got a cross-family mother_id onto the row in the
    # first place, which is exactly the kind of pre-existing bad data
    # _parent_queryset's fallback exists to keep visible without leaking
    # it beyond this one family.
    Person.objects.filter(pk=a.pk).update(mother_id=other_family_person.pk)
    _login_as(client, account_a, family_a)

    resp = client.get(f"/people/{a.uuid}/edit/")

    mother_ids = {p.pk for p in resp.context["form"].fields["mother"].queryset}
    assert other_family_person.pk not in mother_ids


def test_edit_form_rejects_resaving_an_already_cyclic_mother_value(client, family):
    # The picker keeping a pre-existing cyclic value visible (previous
    # test) doesn't mean re-submitting it should succeed - Person.clean()
    # rejects it either way, and the form needs to actually surface that
    # rather than silently re-saving or silently wiping the field.
    a = Person.objects.create(family=family, first_name_en="A", last_name_en="Person")
    b = Person.objects.create(family=family, first_name_en="B", last_name_en="Person", mother=a)
    Person.objects.filter(pk=a.pk).update(mother_id=b.pk)
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)

    resp = client.post(
        f"/people/{a.uuid}/edit/",
        {
            "first_name_en": "A",
            "last_name_en": "Person",
            "mother": b.pk,
            "yahrzeit_adar_observance": "adar_ii",
            "yahrzeit_day30_observance": "start_of_next_month",
        },
    )

    assert resp.status_code == 200
    assert b"descendants" in resp.content
    a.refresh_from_db()
    assert a.mother_id == b.pk


@pytest.mark.parametrize(
    ["role", "history_visible"],
    [
        [FamilyMembership.Role.EDITOR, True],
        [FamilyMembership.Role.MEMBER, False],
    ],
    ids=[
        "history shows for an editor",
        "history hides for a plain member",
    ],
)
def test_person_detail_history_visibility_by_role(client, family, role, history_visible):
    member = _member(family, role)
    person = Person.objects.create(family=family, first_name_en="Test", last_name_en="Person")
    _login_as(client, member, family)

    resp = client.get(f"/people/{person.uuid}/")

    assert ("history_events" in resp.context) is history_visible


def test_person_detail_hides_birth_year_from_a_plain_member(client, family):
    member = _member(family, FamilyMembership.Role.MEMBER)
    person = Person.objects.create(
        family=family,
        first_name_en="Test",
        last_name_en="Person",
        dob_gregorian=dt.date(1990, 3, 4),
        dob_hebrew_year=5750,
        dob_hebrew_month=6,
        dob_hebrew_day=7,
    )
    _login_as(client, member, family)

    resp = client.get(f"/people/{person.uuid}/")

    assert resp.context["can_see_birth_year"] is False
    assert b"1990" not in resp.content
    # Day-of-week is tied to a specific year (e.g. "Sunday, March 4" only
    # holds for one particular year) - showing it while hiding the year
    # would narrow the year right back down, since a weekday/month/day
    # combination only recurs every ~28 years.
    assert b"Sunday" not in resp.content
    assert b"March 4" in resp.content


def test_person_detail_shows_birth_year_to_an_editor(client, family):
    editor = _member(family, FamilyMembership.Role.EDITOR)
    person = Person.objects.create(
        family=family, first_name_en="Test", last_name_en="Person", dob_gregorian=dt.date(1990, 3, 4)
    )
    _login_as(client, editor, family)

    resp = client.get(f"/people/{person.uuid}/")

    assert resp.context["can_see_birth_year"] is True
    assert b"1990" in resp.content


def test_person_detail_shows_birth_year_to_a_member_viewing_their_own_record(client, family):
    account = Account.objects.create_user(email="me@example.com")
    FamilyMembership.objects.create(account=account, family=family, role=FamilyMembership.Role.MEMBER)
    person = Person.objects.create(
        family=family,
        first_name_en="My",
        last_name_en="Self",
        account=account,
        dob_gregorian=dt.date(1990, 3, 4),
    )
    _login_as(client, account, family)

    resp = client.get(f"/people/{person.uuid}/")

    assert resp.context["can_see_birth_year"] is True
    assert b"1990" in resp.content


def test_person_detail_offers_add_father_mother_child_links_to_an_editor(client, family):
    editor = _member(family, FamilyMembership.Role.EDITOR)
    person = Person.objects.create(family=family, first_name_en="Test", last_name_en="Person")
    _login_as(client, editor, family)

    resp = client.get(f"/people/{person.uuid}/")

    assert resp.context["can_add_relatives"] is True
    assert f"link_as=father&link_of={person.uuid}" in resp.context["add_father_url"]
    assert f"link_as=mother&link_of={person.uuid}" in resp.context["add_mother_url"]
    assert f"father={person.uuid}" in resp.context["add_child_url"]


def test_person_detail_add_child_prefills_the_recorded_spouse_as_the_other_parent(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    husband = Person.objects.create(
        family=family, first_name_en="Shimon", last_name_en="Test", gender=Person.Gender.MALE
    )
    wife = Person.objects.create(
        family=family, first_name_en="Rivka", last_name_en="Test", gender=Person.Gender.FEMALE
    )
    Union.objects.create(person_a=husband, person_b=wife, status=Union.Status.MARRIED)
    _login_as(client, owner, family)

    resp = client.get(f"/people/{husband.uuid}/")

    add_child_url = resp.context["add_child_url"]
    assert f"father={husband.uuid}" in add_child_url
    assert f"mother={wife.uuid}" in add_child_url


def test_person_detail_omits_add_father_url_once_a_father_is_recorded(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    father = Person.objects.create(family=family, first_name_en="Dad", last_name_en="Test")
    person = Person.objects.create(family=family, first_name_en="Test", last_name_en="Person", father=father)
    _login_as(client, owner, family)

    resp = client.get(f"/people/{person.uuid}/")

    assert "add_father_url" not in resp.context
    assert "add_mother_url" in resp.context


def test_person_detail_hides_add_relative_links_from_a_plain_member(client, family):
    member = _member(family, FamilyMembership.Role.MEMBER)
    person = Person.objects.create(family=family, first_name_en="Test", last_name_en="Person")
    _login_as(client, member, family)

    resp = client.get(f"/people/{person.uuid}/")

    assert resp.context["can_add_relatives"] is False
    assert b"+ Add father" not in resp.content
    assert b"+ Add child" not in resp.content


def test_person_detail_hides_add_relative_links_for_an_in_law_outside_your_own_family(client, two_families):
    family_a, family_b, account_a, _ = two_families
    person_b = Person.objects.create(family=family_b, first_name_en="In", last_name_en="Law")
    spouse_a = Person.objects.create(family=family_a, first_name_en="My", last_name_en="Relative")
    Union.objects.create(person_a=spouse_a, person_b=person_b, status=Union.Status.MARRIED)
    _login_as(client, account_a, family_a)

    resp = client.get(f"/people/{person_b.uuid}/")

    assert resp.context["can_add_relatives"] is False


@pytest.mark.parametrize(
    ["gender", "event_code", "dob_kind", "years_ago", "expected_present"],
    [
        [Person.Gender.MALE, EventType.BuiltinCode.BAR_MITZVAH, "gregorian", 40, False],
        [Person.Gender.MALE, EventType.BuiltinCode.BAR_MITZVAH, "gregorian", 10, True],
        [Person.Gender.FEMALE, EventType.BuiltinCode.BAT_MITZVAH, "gregorian", 40, False],
        [Person.Gender.MALE, EventType.BuiltinCode.BAR_MITZVAH, "none", None, True],
        [Person.Gender.MALE, EventType.BuiltinCode.BAR_MITZVAH, "hebrew", 40, False],
    ],
    ids=[
        "bar mitzvah hides once a boy has already passed the age",
        "bar mitzvah shows for a boy who has not reached the age yet",
        "bat mitzvah hides once a woman has already passed the age",
        "bar mitzvah still shows without a known date of birth - can't prove it's passed",
        "bar mitzvah hides for a hebrew-only dob past the age",
    ],
)
def test_bar_or_bat_mitzvah_toggle_visibility(
    client, family, gender, event_code, dob_kind, years_ago, expected_present
):
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)
    dob_kwargs = {}
    if dob_kind == "gregorian":
        dob_kwargs["dob_gregorian"] = _years_ago(years_ago)
    elif dob_kind == "hebrew":
        # person.age is Gregorian-only and None here - the cutoff has to
        # fall back to Hebrew-year math (see person_has_passed_coming_of_age),
        # not silently never fire just because dob_gregorian isn't set.
        today_hebrew_year = gregorian_to_hebrew(timezone.localdate()).year
        dob_kwargs["dob_hebrew_year"] = today_hebrew_year - years_ago
    person = Person.objects.create(
        family=family, first_name_en="Test", last_name_en="Person", gender=gender, **dob_kwargs
    )

    resp = client.get(f"/people/{person.uuid}/")

    codes = {row["event_type"].code for row in resp.context["event_rows"]}
    assert (event_code in codes) == expected_present


def test_person_create_prefills_father_and_mother_from_query_params(client, family):
    # This is the "+ Add child" placeholder from the family tree - see
    # family_tree.html's refreshPlaceholders().
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)
    father = Person.objects.create(family=family, first_name_en="Dad", last_name_en="Test")
    mother = Person.objects.create(family=family, first_name_en="Mom", last_name_en="Test")

    resp = client.get(f"/people/new/?father={father.uuid}&mother={mother.uuid}")

    assert resp.context["form"].initial["father"] == father.pk
    assert resp.context["form"].initial["mother"] == mother.pk


def test_person_create_link_as_father_auto_links_the_new_person(client, family):
    # The "+ Add father" placeholder - the new person doesn't own the
    # relationship, so this has to happen as a side effect of the save.
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)
    child = Person.objects.create(
        family=family, first_name_en="Kid", last_name_en="Test", first_name_he="ילד"
    )

    resp = client.post(
        f"/people/new/?link_as=father&link_of={child.uuid}",
        {
            "first_name_en": "New",
            "last_name_en": "Father",
            "first_name_he": "חדש",
            "gender": Person.Gender.MALE,
            "link_as": "father",
            "link_of": str(child.uuid),
            "yahrzeit_adar_observance": "adar_ii",
            "yahrzeit_day30_observance": "start_of_next_month",
        },
    )

    new_father = Person.objects.get(first_name_en="New", last_name_en="Father")
    child.refresh_from_db()
    assert child.father_id == new_father.id
    assert resp.status_code == 302


def test_person_create_link_as_mother_rejects_a_cycle_created_via_the_new_persons_own_parent_field(
    client, family
):
    # Real incident: creating a new person as an existing person's parent
    # via "+ Add mother", while *also* filling in the new person's own
    # (unrelated) "Mother" field with the very person they were just
    # added as the parent of - closing a two-node cycle across the two
    # saves this view makes (the new person, then the anchor).
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)
    anchor = Person.objects.create(
        family=family, first_name_en="Anchor", last_name_en="Test", gender=Person.Gender.FEMALE
    )

    resp = client.post(
        f"/people/new/?link_as=mother&link_of={anchor.uuid}",
        {
            "first_name_en": "New",
            "last_name_en": "Mother",
            "first_name_he": "חדשה",
            "gender": Person.Gender.FEMALE,
            "mother": anchor.pk,
            "link_as": "mother",
            "link_of": str(anchor.uuid),
            "yahrzeit_adar_observance": "adar_ii",
            "yahrzeit_day30_observance": "start_of_next_month",
        },
    )

    new_mother = Person.objects.get(first_name_en="New", last_name_en="Mother")
    anchor.refresh_from_db()
    # The new person's own (unrelated) mother field is exactly what was
    # submitted - nothing wrong with that part on its own.
    assert new_mother.mother_id == anchor.pk
    # But the automatic "link them as the anchor's mother" step must be
    # rejected, not silently applied - anchor.mother is still unset,
    # not pointing back at their own descendant.
    assert anchor.mother_id is None
    assert resp.status_code == 302
    messages = [str(m) for m in get_messages(resp.wsgi_request)]
    assert any("couldn't set them as" in m for m in messages)


def test_person_create_link_of_is_scoped_to_your_own_family(client, family):
    other_family = Family.objects.create(name="Other Family")
    other_person = Person.objects.create(family=other_family, first_name_en="Not", last_name_en="Yours")
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)

    resp = client.post(
        f"/people/new/?link_as=father&link_of={other_person.uuid}",
        {
            "first_name_en": "New",
            "last_name_en": "Father",
            "link_as": "father",
            "link_of": str(other_person.uuid),
            "yahrzeit_adar_observance": "adar_ii",
            "yahrzeit_day30_observance": "start_of_next_month",
        },
    )

    assert resp.status_code == 404


def test_person_create_redirects_to_next_when_given(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)

    resp = client.post(
        "/people/new/",
        {
            "first_name_en": "New",
            "last_name_en": "Person",
            "first_name_he": "חדש",
            "next": "/some/place/",
            "yahrzeit_adar_observance": "adar_ii",
            "yahrzeit_day30_observance": "start_of_next_month",
        },
    )

    assert resp.status_code == 302
    assert resp.url == "/some/place/"


def test_person_detail_404s_for_a_person_outside_your_family_and_unrelated(client, two_families):
    family_a, family_b, account_a, _ = two_families
    person_b = Person.objects.create(family=family_b, first_name_en="Other", last_name_en="Family")
    _login_as(client, account_a, family_a)

    resp = client.get(f"/people/{person_b.uuid}/")

    assert resp.status_code == 404


def test_person_detail_200s_for_an_in_law_through_marriage(client, two_families):
    family_a, family_b, account_a, _ = two_families
    person_a = Person.objects.create(family=family_a, first_name_en="Mine", last_name_en="Family")
    person_b = Person.objects.create(family=family_b, first_name_en="Married", last_name_en="In")
    Union.objects.create(person_a=person_a, person_b=person_b)
    _login_as(client, account_a, family_a)

    resp = client.get(f"/people/{person_b.uuid}/")

    assert resp.status_code == 200


def test_person_detail_404s_for_a_nobody_visibility_person(client, family):
    member = _member(family, FamilyMembership.Role.MEMBER)
    person = Person.objects.create(
        family=family, first_name_en="Private", last_name_en="Person", visibility=Person.Visibility.NOBODY
    )
    _login_as(client, member, family)

    resp = client.get(f"/people/{person.uuid}/")

    assert resp.status_code == 404


def test_person_detail_200s_for_a_nobody_visibility_person_to_an_editor(client, family):
    editor = _member(family, FamilyMembership.Role.EDITOR)
    person = Person.objects.create(
        family=family, first_name_en="Private", last_name_en="Person", visibility=Person.Visibility.NOBODY
    )
    _login_as(client, editor, family)

    resp = client.get(f"/people/{person.uuid}/")

    assert resp.status_code == 200


def test_family_tree_404s_for_a_nobody_visibility_person(client, family):
    member = _member(family, FamilyMembership.Role.MEMBER)
    person = Person.objects.create(
        family=family, first_name_en="Private", last_name_en="Person", visibility=Person.Visibility.NOBODY
    )
    _login_as(client, member, family)

    resp = client.get(f"/people/{person.uuid}/tree/")

    assert resp.status_code == 404


def test_family_tree_cuts_a_nobody_visibility_persons_branch_for_a_plain_member(client, family):
    member = _member(family, FamilyMembership.Role.MEMBER)
    root = Person.objects.create(family=family, first_name_en="Root", last_name_en="Person")
    private_child = Person.objects.create(
        family=family,
        first_name_en="Private",
        last_name_en="Person",
        father=root,
        visibility=Person.Visibility.NOBODY,
    )
    Person.objects.create(
        family=family, first_name_en="Grandchild", last_name_en="Person", father=private_child
    )
    _login_as(client, member, family)

    resp = client.get(f"/people/{root.uuid}/tree/")

    ids = {node["id"] for node in resp.context["chart_data"]}
    assert str(root.uuid) in ids
    assert str(private_child.uuid) not in ids


def test_family_tree_shows_a_nobody_visibility_persons_branch_to_an_editor(client, family):
    editor = _member(family, FamilyMembership.Role.EDITOR)
    root = Person.objects.create(family=family, first_name_en="Root", last_name_en="Person")
    private_child = Person.objects.create(
        family=family,
        first_name_en="Private",
        last_name_en="Person",
        father=root,
        visibility=Person.Visibility.NOBODY,
    )
    _login_as(client, editor, family)

    resp = client.get(f"/people/{root.uuid}/tree/")

    ids = {node["id"] for node in resp.context["chart_data"]}
    assert str(private_child.uuid) in ids


def test_person_detail_hides_a_nobody_visibility_father_from_a_plain_member(client, family):
    # A visible person's own father/mother is a different Person record
    # than the page's own subject (already checked in get_object) - a
    # restricted father must not still leak through as a link straight to
    # their own 404'd page.
    member = _member(family, FamilyMembership.Role.MEMBER)
    father = Person.objects.create(
        family=family, first_name_en="Private", last_name_en="Father", visibility=Person.Visibility.NOBODY
    )
    child = Person.objects.create(family=family, first_name_en="Visible", last_name_en="Child", father=father)
    _login_as(client, member, family)

    resp = client.get(f"/people/{child.uuid}/")

    assert resp.context["father"] is None
    assert b"Private" not in resp.content


def test_person_detail_shows_a_nobody_visibility_father_to_an_editor(client, family):
    editor = _member(family, FamilyMembership.Role.EDITOR)
    father = Person.objects.create(
        family=family, first_name_en="Private", last_name_en="Father", visibility=Person.Visibility.NOBODY
    )
    child = Person.objects.create(family=family, first_name_en="Visible", last_name_en="Child", father=father)
    _login_as(client, editor, family)

    resp = client.get(f"/people/{child.uuid}/")

    assert resp.context["father"] == father


def test_person_detail_hides_a_nobody_visibility_child_from_a_plain_member(client, family):
    member = _member(family, FamilyMembership.Role.MEMBER)
    parent = Person.objects.create(family=family, first_name_en="Visible", last_name_en="Parent")
    Person.objects.create(
        family=family,
        first_name_en="Private",
        last_name_en="Child",
        father=parent,
        visibility=Person.Visibility.NOBODY,
    )
    _login_as(client, member, family)

    resp = client.get(f"/people/{parent.uuid}/")

    assert resp.context["children"] == []
    assert b"Private" not in resp.content


def test_person_detail_hides_a_nobody_visibility_spouse_from_a_plain_member(client, family):
    member = _member(family, FamilyMembership.Role.MEMBER)
    visible = Person.objects.create(family=family, first_name_en="Visible", last_name_en="Person")
    private_spouse = Person.objects.create(
        family=family,
        first_name_en="Private",
        last_name_en="Spouse",
        visibility=Person.Visibility.NOBODY,
    )
    Union.objects.create(person_a=visible, person_b=private_spouse)
    _login_as(client, member, family)

    resp = client.get(f"/people/{visible.uuid}/")

    assert resp.context["unions"] == []
    assert b"Private" not in resp.content


def test_birthday_and_bar_mitzvah_toggles_hide_and_yahrzeit_shows_for_a_deceased_person(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)
    deceased = Person.objects.create(
        family=family,
        first_name_en="Late",
        last_name_en="Person",
        gender=Person.Gender.MALE,
        dob_gregorian=_years_ago(10),
        dod_gregorian=timezone.localdate() - dt.timedelta(days=1),
    )

    resp = client.get(f"/people/{deceased.uuid}/")

    codes = {row["event_type"].code for row in resp.context["event_rows"]}
    assert EventType.BuiltinCode.BIRTHDAY not in codes
    assert EventType.BuiltinCode.BAR_MITZVAH not in codes
    assert EventType.BuiltinCode.YAHRZEIT in codes


def test_birthday_toggle_still_shows_for_a_deceased_person_with_no_dob_at_all(client, family):
    # Mirrors the real bug this was caught from - a lineage stub with no
    # birth data recorded at all should still lose Birthday once dead,
    # not just when a dob happens to be on file.
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)
    deceased = Person.objects.create(
        family=family,
        first_name_en="Late",
        last_name_en="NoDob",
        gender=Person.Gender.MALE,
        dod_gregorian=timezone.localdate() - dt.timedelta(days=1),
    )

    resp = client.get(f"/people/{deceased.uuid}/")

    codes = {row["event_type"].code for row in resp.context["event_rows"]}
    assert EventType.BuiltinCode.BIRTHDAY not in codes


def test_anniversary_toggle_hides_once_a_spouse_has_died(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    person_a = Person.objects.create(family=family, first_name_en="A", last_name_en="Test")
    person_b = Person.objects.create(
        family=family,
        first_name_en="B",
        last_name_en="Test",
        dod_gregorian=timezone.localdate() - dt.timedelta(days=1),
    )
    Union.objects.create(person_a=person_a, person_b=person_b)
    _login_as(client, owner, family)

    resp = client.get(f"/people/{person_a.uuid}/")

    assert resp.context["union_rows"] == []


def test_union_rows_use_the_unions_own_sending_family_not_the_viewed_persons(client, two_families):
    """A union-anchored message always sends under union.person_a's family (see resolve_audience) -

    reusing the page's own subject's channels for union_rows would let a
    channel the subject's own family allows, but the union's actual
    sending family disables, render as a toggleable control that could
    never deliver anything, with no indication to the user.
    """
    family_a, family_b, _account_a, account_b = two_families
    family_a.email_sending_enabled = False
    family_a.save(update_fields=["email_sending_enabled"])
    person_a = Person.objects.create(family=family_a, first_name_en="Mine", last_name_en="Family")
    person_b = Person.objects.create(family=family_b, first_name_en="Married", last_name_en="In")
    Union.objects.create(
        person_a=person_a,
        person_b=person_b,
        marriage_date_gregorian=timezone.localdate() - dt.timedelta(days=30),
    )
    _login_as(client, account_b, family_b)

    resp = client.get(f"/people/{person_b.uuid}/")

    assert resp.context["union_rows"] == []


def test_recording_a_death_clears_the_persons_future_anniversary_occurrences(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    person_a = Person.objects.create(family=family, first_name_en="A", last_name_en="Test")
    person_b = Person.objects.create(family=family, first_name_en="B", last_name_en="Test")
    union = Union.objects.create(
        person_a=person_a,
        person_b=person_b,
        marriage_hebrew_year=5770,
        marriage_hebrew_month=1,
        marriage_hebrew_day=1,
    )
    compute_occurrences_for_union(union)
    assert Occurrence.objects.filter(union=union, event_type__code=EventType.BuiltinCode.ANNIVERSARY).exists()
    _login_as(client, owner, family)

    resp = client.post(
        f"/people/{person_a.uuid}/edit/",
        {
            "first_name_en": "A",
            "last_name_en": "Test",
            "first_name_he": "א",
            "dod_gregorian": (timezone.localdate() - dt.timedelta(days=1)).isoformat(),
            "yahrzeit_adar_observance": "adar_ii",
            "yahrzeit_day30_observance": "start_of_next_month",
        },
    )

    assert resp.status_code == 302
    assert not Occurrence.objects.filter(
        union=union, event_type__code=EventType.BuiltinCode.ANNIVERSARY, is_sent=False
    ).exists()


@pytest.mark.parametrize(
    ["marriage_days_offset", "expected_code", "unexpected_code"],
    [
        [30, EventType.BuiltinCode.WEDDING, EventType.BuiltinCode.ANNIVERSARY],
        [-30, EventType.BuiltinCode.ANNIVERSARY, EventType.BuiltinCode.WEDDING],
    ],
    ids=[
        "wedding shows and anniversary hides for an upcoming union",
        "wedding hides and anniversary shows once already married",
    ],
)
def test_wedding_vs_anniversary_toggle_visibility(
    client, family, marriage_days_offset, expected_code, unexpected_code
):
    owner = _member(family, FamilyMembership.Role.OWNER)
    person_a = Person.objects.create(family=family, first_name_en="A", last_name_en="Test")
    person_b = Person.objects.create(family=family, first_name_en="B", last_name_en="Test")
    Union.objects.create(
        person_a=person_a,
        person_b=person_b,
        marriage_date_gregorian=timezone.localdate() + dt.timedelta(days=marriage_days_offset),
    )
    _login_as(client, owner, family)

    resp = client.get(f"/people/{person_a.uuid}/")

    codes = {row["event_type"].code for row in resp.context["union_rows"]}
    assert expected_code in codes
    assert unexpected_code not in codes


@pytest.mark.parametrize(
    ["engagement_days_offset"],
    [[30], [-30]],
    ids=["engagement date in the future", "engagement date in the past"],
)
def test_engagement_toggle_shows_without_a_marriage_date_regardless_of_engagement_date(
    client, family, engagement_days_offset
):
    # Engagement follows Wedding's own is_upcoming gating - see
    # family.views.PersonDetailView. With no marriage_date at all,
    # is_upcoming falls back to "an engagement date is on file" (see
    # Union.is_upcoming) - true either way here, since a stale engagement
    # date with no recorded marriage date most plausibly still means
    # "not yet married", not "definitely still engaged as of that date".
    owner = _member(family, FamilyMembership.Role.OWNER)
    person_a = Person.objects.create(family=family, first_name_en="A", last_name_en="Test")
    person_b = Person.objects.create(family=family, first_name_en="B", last_name_en="Test")
    Union.objects.create(
        person_a=person_a,
        person_b=person_b,
        engagement_date_gregorian=timezone.localdate() + dt.timedelta(days=engagement_days_offset),
    )
    _login_as(client, owner, family)

    resp = client.get(f"/people/{person_a.uuid}/")

    codes = {row["event_type"].code for row in resp.context["union_rows"]}
    assert EventType.BuiltinCode.ENGAGEMENT in codes


def test_engagement_toggle_hides_once_a_marriage_date_is_recorded(client, family):
    # marriage_date is authoritative once it's actually known - a past
    # engagement date shouldn't keep the Engagement toggle showing once
    # there's a real recorded wedding date to say otherwise.
    owner = _member(family, FamilyMembership.Role.OWNER)
    person_a = Person.objects.create(family=family, first_name_en="A", last_name_en="Test")
    person_b = Person.objects.create(family=family, first_name_en="B", last_name_en="Test")
    Union.objects.create(
        person_a=person_a,
        person_b=person_b,
        marriage_date_gregorian=timezone.localdate() - dt.timedelta(days=30),
        engagement_date_gregorian=timezone.localdate() - dt.timedelta(days=400),
    )
    _login_as(client, owner, family)

    resp = client.get(f"/people/{person_a.uuid}/")

    codes = {row["event_type"].code for row in resp.context["union_rows"]}
    assert EventType.BuiltinCode.ENGAGEMENT not in codes


@pytest.mark.parametrize(
    ["marriage_days_offset"],
    [[30], [-30]],
    ids=["before the wedding", "after the wedding"],
)
def test_engagement_anniversary_toggle_shows_regardless_of_marriage_date(
    client, family, marriage_days_offset
):
    # Unlike Wedding/Anniversary's own mutual exclusivity, Engagement
    # Anniversary is meant to keep recurring indefinitely alongside the
    # real Anniversary once married, not stop and get replaced by it.
    owner = _member(family, FamilyMembership.Role.OWNER)
    person_a = Person.objects.create(family=family, first_name_en="A", last_name_en="Test")
    person_b = Person.objects.create(family=family, first_name_en="B", last_name_en="Test")
    Union.objects.create(
        person_a=person_a,
        person_b=person_b,
        marriage_date_gregorian=timezone.localdate() + dt.timedelta(days=marriage_days_offset),
        engagement_date_gregorian=timezone.localdate() - dt.timedelta(days=400),
    )
    _login_as(client, owner, family)

    resp = client.get(f"/people/{person_a.uuid}/")

    codes = {row["event_type"].code for row in resp.context["union_rows"]}
    assert EventType.BuiltinCode.ENGAGEMENT_ANNIVERSARY in codes


def test_untracked_person_has_no_notify_me_toggles(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)
    person = Person.objects.create(
        family=family,
        first_name_en="Test",
        last_name_en="Person",
        dob_gregorian=dt.date(1990, 1, 1),
        notifications_enabled=False,
    )

    resp = client.get(f"/people/{person.uuid}/")

    assert resp.context["event_rows"] == []


def test_deceased_person_has_a_yahrzeit_toggle_but_not_a_birthday_one(client, family):
    # Regression guard for person_event_type_applies (notifications.
    # tasks) - shared with the nightly sweep/per-save recompute so this
    # card's toggles never disagree with what's actually scheduled.
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)
    person = Person.objects.create(
        family=family,
        first_name_en="Test",
        last_name_en="Person",
        dob_gregorian=dt.date(1990, 1, 1),
        dod_gregorian=dt.date(2020, 1, 1),
    )

    resp = client.get(f"/people/{person.uuid}/")

    codes = {row["event_type"].code for row in resp.context["event_rows"]}
    assert EventType.BuiltinCode.YAHRZEIT in codes
    assert EventType.BuiltinCode.BIRTHDAY not in codes


def test_untracked_persons_union_has_no_anniversary_toggles(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)
    person_a = Person.objects.create(family=family, first_name_en="A", last_name_en="Test")
    person_b = Person.objects.create(
        family=family, first_name_en="B", last_name_en="Test", notifications_enabled=False
    )
    Union.objects.create(person_a=person_a, person_b=person_b)

    resp = client.get(f"/people/{person_a.uuid}/")

    assert resp.context["union_rows"] == []


@pytest.mark.parametrize(
    ["role", "message_shown"],
    [
        [FamilyMembership.Role.OWNER, True],
        [FamilyMembership.Role.EDITOR, True],
        [FamilyMembership.Role.MEMBER, False],
    ],
    ids=[
        "owner sees the untracked explanation",
        "editor sees the untracked explanation",
        "plain member sees no notify-me card at all",
    ],
)
def test_untracked_person_notify_card_visibility_by_role(client, family, role, message_shown):
    viewer = _member(family, role)
    _login_as(client, viewer, family)
    person = Person.objects.create(
        family=family, first_name_en="Test", last_name_en="Person", notifications_enabled=False
    )

    resp = client.get(f"/people/{person.uuid}/")

    assert (b"isn't tracked for notifications" in resp.content) == message_shown


def test_person_list_only_shows_your_own_family(client, two_families):
    family_a, family_b, account_a, _ = two_families
    Person.objects.create(family=family_a, first_name_en="Mine", last_name_en="Family")
    Person.objects.create(family=family_b, first_name_en="Other", last_name_en="Family")
    _login_as(client, account_a, family_a)

    resp = client.get("/people/")

    body = resp.content.decode()
    assert "Mine Family" in body
    assert "Other Family" not in body


def test_person_list_hides_untracked_people_by_default(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    Person.objects.create(family=family, first_name_en="Tracked", last_name_en="Person")
    Person.objects.create(
        family=family, first_name_en="Stub", last_name_en="Ancestor", notifications_enabled=False
    )
    _login_as(client, owner, family)

    resp = client.get("/people/")

    body = resp.content.decode()
    assert "Tracked Person" in body
    assert "Stub Ancestor" not in body


def test_person_list_show_untracked_requires_editor_role(client, family):
    member = _member(family, FamilyMembership.Role.MEMBER)
    Person.objects.create(
        family=family, first_name_en="Stub", last_name_en="Ancestor", notifications_enabled=False
    )
    _login_as(client, member, family)

    resp = client.get("/people/?show_untracked=1")

    assert "Stub Ancestor" not in resp.content.decode()
    assert resp.context["can_show_untracked"] is False


def test_person_list_show_untracked_reveals_them_for_an_editor(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    Person.objects.create(
        family=family, first_name_en="Stub", last_name_en="Ancestor", notifications_enabled=False
    )
    _login_as(client, owner, family)

    resp = client.get("/people/?show_untracked=1")

    assert "Stub Ancestor" in resp.content.decode()


def test_person_list_hides_a_nobody_visibility_person_from_a_plain_member(client, family):
    member = _member(family, FamilyMembership.Role.MEMBER)
    Person.objects.create(
        family=family, first_name_en="Private", last_name_en="Person", visibility=Person.Visibility.NOBODY
    )
    _login_as(client, member, family)

    resp = client.get("/people/")

    assert "Private Person" not in resp.content.decode()


def test_person_list_shows_a_nobody_visibility_person_to_an_editor(client, family):
    editor = _member(family, FamilyMembership.Role.EDITOR)
    Person.objects.create(
        family=family, first_name_en="Private", last_name_en="Person", visibility=Person.Visibility.NOBODY
    )
    _login_as(client, editor, family)

    resp = client.get("/people/")

    assert "Private Person" in resp.content.decode()


def test_person_list_shows_an_immediate_family_person_to_their_own_child(client, family):
    member = _member(family, FamilyMembership.Role.MEMBER)
    parent = Person.objects.create(
        family=family,
        first_name_en="Private",
        last_name_en="Parent",
        visibility=Person.Visibility.IMMEDIATE_FAMILY,
    )
    Person.objects.create(
        family=family, first_name_en="Kid", last_name_en="Person", father=parent, account=member
    )
    _login_as(client, member, family)

    resp = client.get("/people/")

    assert "Private Parent" in resp.content.decode()


@pytest.mark.parametrize(
    ["role"], [[FamilyMembership.Role.OWNER], [FamilyMembership.Role.EDITOR]], ids=["owner", "editor"]
)
def test_person_export_allows_owner_and_editor(role, client, family):
    member = _member(family, role)
    Person.objects.create(family=family, first_name_en="Tracked", last_name_en="Person")
    _login_as(client, member, family)

    resp = client.get("/people/export/")

    assert resp.status_code == 200
    assert resp["Content-Type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def test_person_export_filename_includes_a_generation_timestamp(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)

    before = int(timezone.now().timestamp())
    resp = client.get("/people/export/")
    after = int(timezone.now().timestamp())

    disposition = resp["Content-Disposition"]
    assert disposition.startswith('attachment; filename="')
    timestamp = int(disposition.rsplit("-", 1)[1].removesuffix('.xlsx"'))
    assert before <= timestamp <= after


def test_person_export_orders_rows_oldest_to_youngest(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    Person.objects.create(
        family=family, first_name_en="Youngest", last_name_en="Person", dob_gregorian=_years_ago(10)
    )
    Person.objects.create(
        family=family, first_name_en="Oldest", last_name_en="Person", dob_gregorian=_years_ago(80)
    )
    Person.objects.create(family=family, first_name_en="NoDob", last_name_en="Person")
    _login_as(client, owner, family)

    workbook = _export_workbook(client, "/people/export/")

    names = [row[0] for row in workbook.active.iter_rows(min_row=2, values_only=True)]
    assert names == ["Oldest", "Youngest", "NoDob"]


def test_person_export_rejects_a_plain_member(client, family):
    member = _member(family, FamilyMembership.Role.MEMBER)
    _login_as(client, member, family)

    resp = client.get("/people/export/")

    assert resp.status_code == 403


def test_person_export_hides_untracked_people_by_default(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    Person.objects.create(family=family, first_name_en="Tracked", last_name_en="Person")
    Person.objects.create(
        family=family, first_name_en="Stub", last_name_en="Ancestor", notifications_enabled=False
    )
    _login_as(client, owner, family)

    workbook = _export_workbook(client, "/people/export/")

    names = {(row[0].value, row[1].value) for row in workbook.active.iter_rows(min_row=2)}
    assert ("Tracked", "Person") in names
    assert ("Stub", "Ancestor") not in names


def test_person_export_show_untracked_reveals_them(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    Person.objects.create(
        family=family, first_name_en="Stub", last_name_en="Ancestor", notifications_enabled=False
    )
    _login_as(client, owner, family)

    workbook = _export_workbook(client, "/people/export/?show_untracked=1")

    names = {(row[0].value, row[1].value) for row in workbook.active.iter_rows(min_row=2)}
    assert ("Stub", "Ancestor") in names


def test_person_export_includes_email_and_phone_from_the_linked_account(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    account = Account.objects.create_user(email="tracked@example.com", phone="+15551234567")
    Person.objects.create(family=family, first_name_en="Tracked", last_name_en="Person", account=account)
    _login_as(client, owner, family)

    workbook = _export_workbook(client, "/people/export/")

    row = next(row for row in workbook.active.iter_rows(min_row=2, values_only=True) if row[0] == "Tracked")
    assert row[6] == "tracked@example.com"
    assert row[7] == "+15551234567"


def test_person_export_age_is_a_formula_not_a_hardcoded_value(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    Person.objects.create(
        family=family, first_name_en="Tracked", last_name_en="Person", dob_gregorian=_years_ago(30)
    )
    _login_as(client, owner, family)

    workbook = _export_workbook(client, "/people/export/")

    # DATEDIF against TODAY(), not person.age's own pre-computed int - so
    # the age keeps reading correctly whenever the file is later opened,
    # not frozen at whatever it was on export day.
    row = next(row for row in workbook.active.iter_rows(min_row=2) if row[0].value == "Tracked")
    assert row[5].value == '=IF(D2="","",DATEDIF(D2,TODAY(),"Y"))'


def test_person_export_colors_a_branch_and_leaves_the_tree_root_uncolored(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    root = Person.objects.create(family=family, first_name_en="Root", last_name_en="Rokach")
    Person.objects.create(family=family, first_name_en="Child", last_name_en="Rokach", father=root)
    family.tree_root = root
    family.save(update_fields=["tree_root"])
    _login_as(client, owner, family)

    workbook = _export_workbook(client, "/people/export/")

    fills = {row[0].value: row[0].fill.start_color.rgb for row in workbook.active.iter_rows(min_row=2)}
    assert fills["Root"] == "00000000"
    assert fills["Child"] != "00000000"


def test_person_export_has_a_family_number_column(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    root = Person.objects.create(family=family, first_name_en="Root", last_name_en="Rokach")
    Person.objects.create(family=family, first_name_en="Child", last_name_en="Rokach", father=root)
    Person.objects.create(family=family, first_name_en="Stranger", last_name_en="Rokach")
    family.tree_root = root
    family.save(update_fields=["tree_root"])
    _login_as(client, owner, family)

    workbook = _export_workbook(client, "/people/export/")

    sheet = workbook.active
    assert sheet.cell(row=1, column=9).value == "Family #"
    numbers = {row[0].value: row[8] for row in sheet.iter_rows(min_row=2)}
    assert numbers["Root"].value == "01"
    assert numbers["Child"].value == "01.01"
    assert numbers["Child"].data_type == "s"
    assert numbers["Stranger"].value in (None, "")


def test_person_kvitel_viewable_by_a_plain_member(client, family):
    member = _member(family, FamilyMembership.Role.MEMBER)
    husband = Person.objects.create(
        family=family, first_name_he="בעל", gender=Person.Gender.MALE, account=member
    )
    wife = Person.objects.create(family=family, first_name_he="אישה", gender=Person.Gender.FEMALE)
    Union.objects.create(person_a=husband, person_b=wife, status=Union.Status.MARRIED)
    _login_as(client, member, family)

    resp = client.get(f"/people/{husband.uuid}/kvitel/")

    assert resp.status_code == 200
    assert "בעל" in resp.content.decode()
    assert "אישה" in resp.content.decode()


def test_person_kvitel_404s_for_a_nobody_visibility_person(client, family):
    member = _member(family, FamilyMembership.Role.MEMBER)
    person = Person.objects.create(family=family, first_name_he="פרטי", visibility=Person.Visibility.NOBODY)
    _login_as(client, member, family)

    resp = client.get(f"/people/{person.uuid}/kvitel/")

    assert resp.status_code == 404


def test_person_kvitel_404s_for_an_in_law_in_a_different_family(client, two_families):
    # Unlike PersonDetailView, which allows viewing a single in-law's own
    # page - build_kvitel walks an entire descendant tree, so starting
    # it from an in-law would expose that in-law's own unrelated family
    # far beyond the one relationship that connects the two.
    family_a, family_b, account_a, _ = two_families
    person_a = Person.objects.create(family=family_a, first_name_he="שלי")
    person_b = Person.objects.create(family=family_b, first_name_he="חתן")
    Union.objects.create(person_a=person_a, person_b=person_b)
    _login_as(client, account_a, family_a)

    resp = client.get(f"/people/{person_b.uuid}/kvitel/")

    assert resp.status_code == 404


def test_person_kvitel_hides_an_immediate_family_visibility_descendant_from_a_plain_member(client, family):
    member = _member(family, FamilyMembership.Role.MEMBER)
    husband = Person.objects.create(family=family, first_name_he="בעל", gender=Person.Gender.MALE)
    wife = Person.objects.create(family=family, first_name_he="אישה", gender=Person.Gender.FEMALE)
    Union.objects.create(person_a=husband, person_b=wife, status=Union.Status.MARRIED)
    Person.objects.create(
        family=family,
        first_name_he="פרטי",
        father=husband,
        mother=wife,
        visibility=Person.Visibility.IMMEDIATE_FAMILY,
    )
    _login_as(client, member, family)

    resp = client.get(f"/people/{husband.uuid}/kvitel/")

    assert resp.status_code == 200
    assert "פרטי" not in resp.content.decode()


def test_person_kvitel_shows_an_immediate_family_visibility_descendant_to_an_editor(client, family):
    editor = _member(family, FamilyMembership.Role.EDITOR)
    husband = Person.objects.create(family=family, first_name_he="בעל", gender=Person.Gender.MALE)
    wife = Person.objects.create(family=family, first_name_he="אישה", gender=Person.Gender.FEMALE)
    Union.objects.create(person_a=husband, person_b=wife, status=Union.Status.MARRIED)
    Person.objects.create(
        family=family,
        first_name_he="פרטי",
        father=husband,
        mother=wife,
        visibility=Person.Visibility.IMMEDIATE_FAMILY,
    )
    _login_as(client, editor, family)

    resp = client.get(f"/people/{husband.uuid}/kvitel/")

    assert resp.status_code == 200
    assert "פרטי" in resp.content.decode()


def test_person_kvitel_shows_an_empty_state_with_no_living_spouse_or_children(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    person = Person.objects.create(family=family, first_name_he="לבדו")
    _login_as(client, owner, family)

    resp = client.get(f"/people/{person.uuid}/kvitel/")

    assert resp.status_code == 200
    assert b"Nothing to show" in resp.content


def test_person_kvitel_export_viewable_by_a_plain_member(client, family):
    member = _member(family, FamilyMembership.Role.MEMBER)
    husband = Person.objects.create(family=family, first_name_he="בעל", gender=Person.Gender.MALE)
    wife = Person.objects.create(family=family, first_name_he="אישה", gender=Person.Gender.FEMALE)
    Union.objects.create(person_a=husband, person_b=wife, status=Union.Status.MARRIED)
    _login_as(client, member, family)

    workbook = _export_workbook(client, f"/people/{husband.uuid}/kvitel/export/")

    rows = list(workbook.active.iter_rows(values_only=True))
    assert rows == [("בעל",), ("ז' אישה",)]


def test_person_kvitel_export_marks_the_last_line_of_a_block_with_a_bottom_border(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    husband = Person.objects.create(family=family, first_name_he="בעל", gender=Person.Gender.MALE)
    wife = Person.objects.create(family=family, first_name_he="אישה", gender=Person.Gender.FEMALE)
    Union.objects.create(person_a=husband, person_b=wife, status=Union.Status.MARRIED)
    Person.objects.create(family=family, first_name_he="ילד", father=husband, mother=wife)
    _login_as(client, owner, family)

    workbook = _export_workbook(client, f"/people/{husband.uuid}/kvitel/export/")

    borders = [cell[0].border.bottom.style for cell in workbook.active.iter_rows()]
    assert borders == [None, None, "thin"]


def test_person_kvitel_export_404s_for_an_in_law_in_a_different_family(client, two_families):
    family_a, family_b, account_a, _ = two_families
    person_a = Person.objects.create(family=family_a, first_name_he="שלי")
    person_b = Person.objects.create(family=family_b, first_name_he="חתן")
    Union.objects.create(person_a=person_a, person_b=person_b)
    _login_as(client, account_a, family_a)

    resp = client.get(f"/people/{person_b.uuid}/kvitel/export/")

    assert resp.status_code == 404


def test_person_detail_shows_the_kvitel_button_only_when_there_is_something_to_show(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    alone = Person.objects.create(family=family, first_name_he="לבדו")
    husband = Person.objects.create(family=family, first_name_he="בעל", gender=Person.Gender.MALE)
    wife = Person.objects.create(family=family, first_name_he="אישה", gender=Person.Gender.FEMALE)
    Union.objects.create(person_a=husband, person_b=wife, status=Union.Status.MARRIED)
    _login_as(client, owner, family)

    resp_alone = client.get(f"/people/{alone.uuid}/")
    resp_married = client.get(f"/people/{husband.uuid}/")

    assert resp_alone.context["show_kvitel"] is False
    assert resp_married.context["show_kvitel"] is True
    assert f"/people/{husband.uuid}/kvitel/".encode() in resp_married.content
    assert f"/people/{alone.uuid}/kvitel/".encode() not in resp_alone.content


def test_person_list_shows_the_kvitel_button_only_when_tree_root_is_set(client, family):
    member = _member(family, FamilyMembership.Role.MEMBER)
    _login_as(client, member, family)

    resp_without_root = client.get("/people/")

    root = Person.objects.create(family=family, first_name_he="שורש")
    family.tree_root = root
    family.save(update_fields=["tree_root"])

    resp_with_root = client.get("/people/")

    assert f"/people/{root.uuid}/kvitel/".encode() not in resp_without_root.content
    assert f"/people/{root.uuid}/kvitel/".encode() in resp_with_root.content


def test_owner_can_add_a_brand_new_spouse(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    person_a = Person.objects.create(family=family, first_name_en="Elchanan", last_name_en="Rokach")
    _login_as(client, owner, family)

    resp = client.post(
        f"/people/{person_a.uuid}/spouse/new/",
        {
            "new_spouse_first_name_en": "Rivka",
            "new_spouse_last_name_en": "Rokach",
            "new_spouse_first_name_he": "רבקה",
            "status": "married",
        },
    )

    assert resp.status_code == 302
    union = Union.objects.get(person_a=person_a)
    assert union.person_b.first_name_en == "Rivka"
    assert union.person_b.first_name_he == "רבקה"
    assert union.person_b.family_id == family.id


def test_adding_a_new_spouse_requires_a_hebrew_first_name(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    person_a = Person.objects.create(family=family, first_name_en="Elchanan", last_name_en="Rokach")
    _login_as(client, owner, family)

    resp = client.post(
        f"/people/{person_a.uuid}/spouse/new/",
        {
            "new_spouse_first_name_en": "Rivka",
            "new_spouse_last_name_en": "Rokach",
            "status": "married",
        },
    )

    assert resp.status_code == 200
    assert not Union.objects.filter(person_a=person_a).exists()
    # Regression: an early raise in UnionForm.clean() used to leave
    # person_a/person_b both unset on the instance, so
    # ModelForm._post_clean()'s own instance.full_clean() call spuriously
    # tripped Union.clean()'s "not the same person" check (None ==
    # None) on top of the real validation error - only the real error
    # should show.
    form = resp.context["form"]
    assert "A person cannot be in a union with themselves." not in form.non_field_errors()


def test_existing_spouse_choices_exclude_the_same_gender(client, family):
    person_a = Person.objects.create(
        family=family, first_name_en="Elchanan", last_name_en="Rokach", gender=Person.Gender.MALE
    )
    woman = Person.objects.create(
        family=family, first_name_en="Rivka", last_name_en="Rokach", gender=Person.Gender.FEMALE
    )
    man = Person.objects.create(
        family=family, first_name_en="Shloime", last_name_en="Rokach", gender=Person.Gender.MALE
    )
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)

    resp = client.get(f"/people/{person_a.uuid}/spouse/new/")

    candidate_ids = {p.pk for p in resp.context["form"].fields["existing_spouse"].queryset}
    assert woman.pk in candidate_ids
    assert man.pk not in candidate_ids


def test_owner_can_link_an_existing_person_as_spouse(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    person_a = Person.objects.create(family=family, first_name_en="Elchanan", last_name_en="Rokach")
    person_b = Person.objects.create(family=family, first_name_en="Rivka", last_name_en="Rokach")
    _login_as(client, owner, family)

    resp = client.post(
        f"/people/{person_a.uuid}/spouse/new/",
        {"existing_spouse": person_b.pk, "status": "married"},
    )

    assert resp.status_code == 302
    assert Union.objects.filter(person_a=person_a, person_b=person_b).exists()


def test_cannot_submit_both_existing_and_new_spouse(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    person_a = Person.objects.create(family=family, first_name_en="Elchanan", last_name_en="Rokach")
    person_b = Person.objects.create(family=family, first_name_en="Rivka", last_name_en="Rokach")
    _login_as(client, owner, family)

    resp = client.post(
        f"/people/{person_a.uuid}/spouse/new/",
        {
            "existing_spouse": person_b.pk,
            "new_spouse_first_name_en": "Someone",
            "new_spouse_last_name_en": "Else",
            "status": "married",
        },
    )

    assert resp.status_code == 200
    assert not Union.objects.filter(person_a=person_a).exists()


def test_add_spouse_page_renders_without_a_divorce_date_field(client, family):
    # UnionForm (create) has no divorce_date_gregorian field at all -
    # unlike UnionEditForm (edit). Regression guard for a real crash:
    # the shared template used to gate this field on `{% if form.
    # divorce_date_gregorian %}`, which happened to also be the only
    # thing stopping a missing-field AttributeError on this page.
    owner = _member(family, FamilyMembership.Role.OWNER)
    person_a = Person.objects.create(family=family, first_name_en="Elchanan", last_name_en="Rokach")
    _login_as(client, owner, family)

    resp = client.get(f"/people/{person_a.uuid}/spouse/new/")

    assert resp.status_code == 200
    assert b"Divorce date" not in resp.content


@pytest.mark.parametrize(
    ["status", "expect_hidden"],
    [
        [Union.Status.MARRIED, True],
        [Union.Status.WIDOWED, True],
        [Union.Status.DIVORCED, False],
    ],
    ids=[
        "married hides the divorce date row",
        "widowed hides the divorce date row",
        "divorced shows the divorce date row",
    ],
)
def test_edit_marriage_divorce_date_visibility_follows_status(client, family, status, expect_hidden):
    owner = _member(family, FamilyMembership.Role.OWNER)
    person_a = Person.objects.create(family=family, first_name_en="Elchanan", last_name_en="Rokach")
    person_b = Person.objects.create(family=family, first_name_en="Rivka", last_name_en="Rokach")
    union = Union.objects.create(person_a=person_a, person_b=person_b, status=status)
    _login_as(client, owner, family)

    resp = client.get(f"/unions/{union.uuid}/edit/")

    text = " ".join(resp.content.decode().split())
    assert ('id="divorce-date-row" hidden>' in text) is expect_hidden


def test_plain_member_cannot_add_a_spouse(client, family):
    member = _member(family, FamilyMembership.Role.MEMBER)
    person_a = Person.objects.create(family=family, first_name_en="Elchanan", last_name_en="Rokach")
    _login_as(client, member, family)

    resp = client.get(f"/people/{person_a.uuid}/spouse/new/")

    assert resp.status_code == 403


@pytest.mark.parametrize(
    ["role", "expected_status", "union_survives"],
    [
        [FamilyMembership.Role.OWNER, 302, False],
        [FamilyMembership.Role.EDITOR, 403, True],
    ],
    ids=[
        "owner can delete a union",
        "editor cannot delete a union",
    ],
)
def test_delete_union_permission_by_role(client, family, role, expected_status, union_survives):
    member = _member(family, role)
    person_a = Person.objects.create(family=family, first_name_en="Elchanan", last_name_en="Rokach")
    person_b = Person.objects.create(family=family, first_name_en="Rivka", last_name_en="Rokach")
    union = Union.objects.create(person_a=person_a, person_b=person_b)
    _login_as(client, member, family)

    resp = client.post(f"/unions/{union.uuid}/delete/")

    assert resp.status_code == expected_status
    assert Union.objects.filter(pk=union.pk).exists() == union_survives


def test_in_laws_family_can_also_edit_the_shared_union(client, family):
    other_family = Family.objects.create(name="Other Family")
    owner_of_other = _member(other_family, FamilyMembership.Role.OWNER)
    person_a = Person.objects.create(family=family, first_name_en="Elchanan", last_name_en="Rokach")
    person_b = Person.objects.create(family=other_family, first_name_en="Rivka", last_name_en="Bernstein")
    union = Union.objects.create(person_a=person_a, person_b=person_b)
    _login_as(client, owner_of_other, other_family)

    resp = client.post(
        f"/unions/{union.uuid}/edit/",
        {
            "status": "married",
            "marriage_hebrew_year": "",
            "marriage_hebrew_month": "",
            "marriage_hebrew_day": "",
        },
    )

    assert resp.status_code == 302
    assert resp.url == f"/people/{person_a.uuid}/"


def test_gregorian_to_hebrew_returns_the_conversion(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)
    expected = gregorian_to_hebrew(dt.date(1990, 9, 22))

    resp = client.post("/ajax/gregorian-to-hebrew/", {"date": "1990-09-22"})

    assert resp.status_code == 200
    assert resp.json() == {
        "year": expected.year,
        "month": expected.month.value,
        "day": expected.day,
    }


def test_gregorian_to_hebrew_requires_login(client):
    resp = client.post("/ajax/gregorian-to-hebrew/", {"date": "1990-09-22"})

    assert resp.status_code == 302


@pytest.mark.parametrize(
    ["payload"],
    [
        [{"date": "not-a-date"}],
        [{}],
    ],
    ids=[
        "unparseable date string",
        "missing date field entirely",
    ],
)
def test_gregorian_to_hebrew_rejects_bad_input(client, family, payload):
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)

    resp = client.post("/ajax/gregorian-to-hebrew/", payload)

    assert resp.status_code == 400


def test_gregorian_to_hebrew_rejects_get(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)

    resp = client.get("/ajax/gregorian-to-hebrew/")

    assert resp.status_code == 405


def test_hebrew_to_gregorian_returns_the_conversion(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)
    hebrew = gregorian_to_hebrew(dt.date(1990, 9, 22))

    resp = client.post(
        "/ajax/hebrew-to-gregorian/",
        {"year": hebrew.year, "month": hebrew.month.value, "day": hebrew.day},
    )

    assert resp.status_code == 200
    assert resp.json() == {"date": "1990-09-22"}


def test_hebrew_to_gregorian_requires_login(client):
    resp = client.post("/ajax/hebrew-to-gregorian/", {"year": 5751, "month": 1, "day": 3})

    assert resp.status_code == 302


@pytest.mark.parametrize(
    ["payload"],
    [
        [{"year": 5751, "month": 2, "day": 31}],
        [{"year": 5751, "month": 99, "day": 1}],
        [{"year": "not-a-number", "month": 1, "day": 1}],
        [{}],
        [{"year": 3747, "month": 13, "day": 30}],
    ],
    ids=[
        "day out of range for the month",
        "month out of range",
        "unparseable year",
        "missing fields entirely",
        # A structurally valid HebrewDate (real year/month/day
        # combination) that's still too early to convert to a real
        # Gregorian one - hdate's own to_gdate() raises ValueError here
        # (Python's date.fromordinal underflows), which used to escape
        # this view entirely as an unhandled 500 - found for real via
        # Sentry (FAMILY-BIRTHDAYS-3).
        "structurally valid but unconvertibly early year",
    ],
)
def test_hebrew_to_gregorian_rejects_bad_input(client, family, payload):
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)

    resp = client.post("/ajax/hebrew-to-gregorian/", payload)

    assert resp.status_code == 400


def test_hebrew_to_gregorian_rejects_get(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)

    resp = client.get("/ajax/hebrew-to-gregorian/")

    assert resp.status_code == 405


def test_home_redirects_to_self_person_in_the_tree(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    person = Person.objects.create(family=family, first_name_en="Owner", last_name_en="Test", account=owner)
    _login_as(client, owner, family)

    resp = client.get("/")

    assert resp.status_code == 302
    assert resp.url == f"/people/{person.uuid}/tree/"


def test_home_falls_back_to_dashboard_without_a_self_person(client, family):
    # An owner who created the workspace but hasn't added themselves to
    # their own tree yet - a real, expected state, not an error.
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)

    resp = client.get("/")

    assert resp.status_code == 302
    assert resp.url == "/upcoming/"


def test_dashboard_never_shows_broadcasts(client, family):
    # Broadcasts are deliberately not part of "Upcoming" - see AGENTS.md -
    # an owner/editor manages them from their own /broadcasts/ page.
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)
    Broadcast.objects.create(
        family=family, text="Big news", created_by=owner, send_at=timezone.now() + dt.timedelta(days=1)
    )

    resp = client.get("/upcoming/")

    assert resp.status_code == 200
    assert b"Big news" not in resp.content


def _occurrence(person, code, *, occurrence_date, send_date=None):
    event_type = EventType.objects.get(family=None, code=code)
    return Occurrence.objects.create(
        person=person,
        event_type=event_type,
        hebrew_year=5786,
        occurrence_date=occurrence_date,
        send_date=send_date or occurrence_date,
    )


def test_dashboard_groups_same_date_occurrences_under_one_timeline_entry(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)
    person = Person.objects.create(family=family, first_name_en="Sari", last_name_en="Rokach")
    # Yahrzeit defaults to direct_family_only (see AGENTS.md) - the owner
    # isn't related to this person at all, so without an explicit
    # override the yahrzeit occurrence below wouldn't show up in
    # "Upcoming" and this test would have nothing to group.
    NotificationPreference.objects.create(
        account=owner,
        event_type=EventType.objects.get(family=None, code=EventType.BuiltinCode.YAHRZEIT),
        channel="email",
        state=NotificationPreference.State.SUBSCRIBED,
    )
    same_date = timezone.localdate() + dt.timedelta(days=3)
    _occurrence(person, EventType.BuiltinCode.BIRTHDAY, occurrence_date=same_date)
    _occurrence(person, EventType.BuiltinCode.YAHRZEIT, occurrence_date=same_date)

    resp = client.get("/upcoming/")

    assert len(resp.context["upcoming_groups"]) == 1
    assert len(resp.context["upcoming_groups"][0]["occurrences"]) == 2


def test_dashboard_does_not_group_occurrences_sharing_only_send_date(client, family):
    # A shared send_date doesn't imply a shared occurrence_date - two
    # independent Shabbos/Yom Tov shifts can coincidentally land on the
    # same day - grouping on send_date alone would show one of them
    # under the wrong Hebrew date (see DashboardView's own comment).
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)
    person = Person.objects.create(family=family, first_name_en="Sari", last_name_en="Rokach")
    # Same reason as the test above - the owner isn't related to this
    # person, so yahrzeit's direct_family_only default would otherwise hide
    # its occurrence entirely.
    NotificationPreference.objects.create(
        account=owner,
        event_type=EventType.objects.get(family=None, code=EventType.BuiltinCode.YAHRZEIT),
        channel="email",
        state=NotificationPreference.State.SUBSCRIBED,
    )
    shared_send_date = timezone.localdate() + dt.timedelta(days=3)
    _occurrence(
        person,
        EventType.BuiltinCode.BIRTHDAY,
        occurrence_date=shared_send_date,
        send_date=shared_send_date,
    )
    _occurrence(
        person,
        EventType.BuiltinCode.YAHRZEIT,
        occurrence_date=shared_send_date + dt.timedelta(days=1),
        send_date=shared_send_date,
    )

    resp = client.get("/upcoming/")

    assert len(resp.context["upcoming_groups"]) == 2


def test_dashboard_still_shows_an_unsent_occurrence_with_a_past_send_date(client, family):
    # A missed run, or a same-day Shabbos/Yom Tov shift, can leave send_date
    # in the past while is_sent is still False - it's real and about to
    # send, so it shouldn't silently vanish from Upcoming (see
    # send_due_notifications' own send_date__lte for the same reasoning).
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)
    person = Person.objects.create(family=family, first_name_en="Sari", last_name_en="Rokach")
    past_date = timezone.localdate() - dt.timedelta(days=1)
    _occurrence(person, EventType.BuiltinCode.BIRTHDAY, occurrence_date=past_date)

    resp = client.get("/upcoming/")

    assert len(resp.context["upcoming_groups"]) == 1


def test_dashboard_shows_the_occurrence_date_not_the_send_date(client, family):
    # The timeline's date column used to show send_date next to the
    # Hebrew occurrence_date - when a notification is shifted early for
    # Shabbos/Yom Tov those disagree, and it read as if the event itself
    # had moved. It should show the Gregorian half of occurrence_date.
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)
    person = Person.objects.create(family=family, first_name_en="Sari", last_name_en="Rokach")
    occurrence_date = timezone.localdate() + dt.timedelta(days=3)
    send_date = timezone.localdate()
    _occurrence(
        person,
        EventType.BuiltinCode.BIRTHDAY,
        occurrence_date=occurrence_date,
        send_date=send_date,
    )

    resp = client.get("/upcoming/")
    content = resp.content.decode()

    assert date_filter(occurrence_date, "l, F j, Y") in content
    assert date_filter(send_date, "l, F j, Y") not in content
    assert "moved up for Shabbos" not in content


def test_dashboard_orders_grouped_occurrences_by_event_type_name(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)
    person = Person.objects.create(family=family, first_name_en="Sari", last_name_en="Rokach")
    same_date = timezone.localdate() + dt.timedelta(days=3)
    # Created in reverse alphabetical order - the view's own explicit
    # .order_by(..., "event_type__name") is what should fix this, not
    # creation/insertion order.
    _occurrence(person, EventType.BuiltinCode.YAHRZEIT, occurrence_date=same_date)
    _occurrence(person, EventType.BuiltinCode.BIRTHDAY, occurrence_date=same_date)

    resp = client.get("/upcoming/")

    names = [o.event_type.name for o in resp.context["upcoming_groups"][0]["occurrences"]]
    assert names == sorted(names)


def test_dashboard_orders_groups_by_occurrence_date_not_send_date(client, family):
    # Wedding's own notify_days_before=3 means its send_date always lands
    # ~3 days before its occurrence_date - sorting by send_date alone
    # would show a Wedding "3 days from now" ahead of a Birthday
    # "tomorrow", reading as out of chronological order even though each
    # individual date shown (occurrence_date, per the dashboard's own
    # date stamp) is correct on its own.
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)
    person_a = Person.objects.create(family=family, first_name_en="Sari", last_name_en="Rokach")
    person_b = Person.objects.create(family=family, first_name_en="Moshe", last_name_en="Rokach")
    union = Union.objects.create(person_a=person_a, person_b=person_b)
    wedding_event_type = EventType.objects.get(family=None, code=EventType.BuiltinCode.WEDDING)
    Occurrence.objects.create(
        union=union,
        event_type=wedding_event_type,
        hebrew_year=5786,
        occurrence_date=timezone.localdate() + dt.timedelta(days=3),
        send_date=timezone.localdate(),
    )
    birthday_person = Person.objects.create(family=family, first_name_en="Blimi", last_name_en="Rokach")
    _occurrence(
        birthday_person,
        EventType.BuiltinCode.BIRTHDAY,
        occurrence_date=timezone.localdate() + dt.timedelta(days=1),
        send_date=timezone.localdate() + dt.timedelta(days=1),
    )

    resp = client.get("/upcoming/")

    groups = resp.context["upcoming_groups"]
    assert [g["occurrence_date"] for g in groups] == sorted(g["occurrence_date"] for g in groups)


def test_dashboard_query_count_does_not_scale_with_candidate_count(client, family):
    # DashboardView used to call channels_for_account() (2-4 queries) once
    # per candidate occurrence, up to 100 of them - see
    # notifications.audience.PreferenceResolver and AGENTS.md's note on
    # this page's query cost. Proven by asserting the same query count for
    # a handful of occurrences and for many more, not just an arbitrary cap.
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)

    def _add_occurrences(count):
        for i in range(count):
            person = Person.objects.create(family=family, first_name_en=f"Person{i}", last_name_en="Rokach")
            _occurrence(
                person,
                EventType.BuiltinCode.BIRTHDAY,
                occurrence_date=timezone.localdate() + dt.timedelta(days=i),
            )

    _add_occurrences(3)
    with CaptureQueriesContext(connection) as few:
        client.get("/upcoming/")

    _add_occurrences(15)
    with CaptureQueriesContext(connection) as many:
        client.get("/upcoming/")

    assert len(many.captured_queries) == len(few.captured_queries)


def test_dashboard_query_count_does_not_scale_with_childless_yahrzeit_subjects(client, family):
    # Yahrzeit's childless-person sibling-line fallback (see
    # notifications.audience) used to cost its own handful of queries per
    # distinct subject on this page. Same guard shape as above: identical
    # query count for a few childless yahrzeit subjects and many more.
    owner = _member(family, FamilyMembership.Role.OWNER)
    Person.objects.create(family=family, account=owner, first_name_en="Viewer", last_name_en="Person")
    _login_as(client, owner, family)

    def _add_childless_yahrzeits(count, start):
        for i in range(start, start + count):
            father = Person.objects.create(family=family, first_name_en=f"Father{i}", last_name_en="Person")
            Person.objects.create(
                family=family, first_name_en=f"Sibling{i}", last_name_en="Person", father=father
            )
            subject = Person.objects.create(
                family=family,
                first_name_en=f"Subject{i}",
                last_name_en="Person",
                father=father,
                is_living=False,
            )
            _occurrence(
                subject,
                EventType.BuiltinCode.YAHRZEIT,
                occurrence_date=timezone.localdate() + dt.timedelta(days=i),
            )

    _add_childless_yahrzeits(2, start=0)
    with CaptureQueriesContext(connection) as few:
        client.get("/upcoming/")

    _add_childless_yahrzeits(12, start=2)
    with CaptureQueriesContext(connection) as many:
        client.get("/upcoming/")

    assert len(many.captured_queries) == len(few.captured_queries)


def test_person_list_query_count_does_not_scale_with_restricted_visibility_candidates(client, family):
    # PersonVisibility (family.access) caches a viewer's own ancestor/
    # descendant chain, but not the live is_spouse() query
    # is_immediate_family/is_direct_family fall back to for a candidate
    # who isn't reachable by blood - each restricted-visibility person
    # unrelated to the viewer by blood cost its own extra query here.
    # Proven the same way as the sibling dashboard/preview query-count
    # guards: same query count for a handful of candidates and for many
    # more, not just an arbitrary cap.
    member = _member(family, FamilyMembership.Role.MEMBER)
    Person.objects.create(family=family, account=member, first_name_en="Viewer", last_name_en="Person")

    def _add_restricted(count):
        for i in range(count):
            Person.objects.create(
                family=family,
                first_name_en=f"Restricted{i}",
                last_name_en="Person",
                visibility=Person.Visibility.IMMEDIATE_FAMILY,
            )

    _login_as(client, member, family)

    _add_restricted(2)
    with CaptureQueriesContext(connection) as few:
        client.get("/people/")

    _add_restricted(15)
    with CaptureQueriesContext(connection) as many:
        client.get("/people/")

    assert len(many.captured_queries) == len(few.captured_queries)


# --- Cross-tenant access: every editor/owner-gated view that fetches a
# specific record by UUID must 404 for a record outside the current
# workspace, even for a role that could edit/delete that *kind* of
# record in its own family - see tenants.mixins.FamilyScopedMixin and
# AGENTS.md. Person and Union each get a direct negative test here (see
# notifications/tests/test_views.py for Broadcast's own version of this);
# Union's legitimate either-side exception is proven separately by
# test_in_laws_family_can_also_edit_the_shared_union above.


def test_person_delete_404s_for_a_person_outside_your_family(client, two_families):
    family_a, family_b, account_a, _ = two_families
    outsider = Person.objects.create(family=family_b, first_name_en="Not", last_name_en="Yours")
    _login_as(client, account_a, family_a)

    resp = client.post(f"/people/{outsider.uuid}/delete/")

    assert resp.status_code == 404
    assert Person.objects.filter(pk=outsider.pk).exists()


@pytest.mark.parametrize(
    ["url_suffix", "method"],
    [
        ["edit/", "post"],
        ["delete/", "post"],
    ],
    ids=["union update", "union delete"],
)
def test_union_endpoints_404_for_a_union_entirely_outside_your_family(
    client, two_families, url_suffix, method
):
    # Unlike the in-law case (test_in_laws_family_can_also_edit_the_shared_union),
    # neither spouse here is in family_a at all - there's no legitimate
    # either-side access to fall back on.
    family_a, family_b, account_a, _ = two_families
    person_a = Person.objects.create(family=family_b, first_name_en="A", last_name_en="Outsider")
    person_b = Person.objects.create(family=family_b, first_name_en="B", last_name_en="Outsider")
    union = Union.objects.create(person_a=person_a, person_b=person_b)
    _login_as(client, account_a, family_a)

    resp = getattr(client, method)(f"/unions/{union.uuid}/{url_suffix}")

    assert resp.status_code == 404
    assert Union.objects.filter(pk=union.pk).exists()


def test_help_shows_the_owner_by_name_and_email_when_they_have_a_person_record(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    Person.objects.create(family=family, first_name_en="Sheya", last_name_en="Bernstein", account=owner)
    member = _member(family, FamilyMembership.Role.MEMBER)
    _login_as(client, member, family)

    resp = client.get("/help/")

    assert resp.status_code == 200
    assert "Sheya Bernstein" in resp.content.decode()
    assert f"mailto:{owner.email}" in resp.content.decode()


def test_help_lists_multiple_owners_as_bullet_points(client, family):
    owner_a = Account.objects.create_user(email="a-owner@example.com")
    owner_b = Account.objects.create_user(email="b-owner@example.com")
    for account, first_name in [(owner_a, "Alpha"), (owner_b, "Bravo")]:
        FamilyMembership.objects.create(account=account, family=family, role=FamilyMembership.Role.OWNER)
        Person.objects.create(family=family, first_name_en=first_name, last_name_en="Owner", account=account)
    _login_as(client, owner_a, family)

    resp = client.get("/help/")

    text = " ".join(resp.content.decode().split())
    assert (
        '<li><strong>Alpha Owner</strong> (<a href="mailto:a-owner@example.com">a-owner@example.com</a>)</li>'
        in text
    )
    assert (
        '<li><strong>Bravo Owner</strong> (<a href="mailto:b-owner@example.com">b-owner@example.com</a>)</li>'
        in text
    )
    assert "Reach out to Test Family's owners for anything only an owner can do" in text


def test_help_falls_back_to_the_owner_account_email_with_no_person_record(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    _login_as(client, owner, family)

    resp = client.get("/help/")

    assert f"mailto:{owner.email}" in resp.content.decode()


def test_help_shows_the_preview_section_to_an_editor_but_not_a_plain_member(client, family):
    editor = _member(family, FamilyMembership.Role.EDITOR)
    _login_as(client, editor, family)
    editor_resp = client.get("/help/")
    assert "Previewing a notification" in editor_resp.content.decode()

    member = _member(family, FamilyMembership.Role.MEMBER)
    _login_as(client, member, family)
    member_resp = client.get("/help/")
    assert "Previewing a notification" not in member_resp.content.decode()


def test_help_shows_kvitel_to_everyone_but_export_and_tree_root_only_to_owners_and_editors(client, family):
    editor = _member(family, FamilyMembership.Role.EDITOR)
    _login_as(client, editor, family)
    editor_resp = client.get("/help/").content.decode()
    assert "Printing a kvitel" in editor_resp
    assert "Exporting the People list" in editor_resp
    assert "Setting a tree root" in editor_resp

    member = _member(family, FamilyMembership.Role.MEMBER)
    _login_as(client, member, family)
    member_resp = client.get("/help/").content.decode()
    assert "Printing a kvitel" in member_resp
    assert "Exporting the People list" not in member_resp
    assert "Setting a tree root" not in member_resp


def test_help_tree_link_goes_to_the_viewers_own_tree(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    person = Person.objects.create(family=family, first_name_en="Me", account=owner)
    _login_as(client, owner, family)

    resp = client.get("/help/")

    assert f"/people/{person.uuid}/tree/".encode() in resp.content


def test_help_tree_link_falls_back_to_the_tree_root_with_no_linked_person(client, family):
    owner = _member(family, FamilyMembership.Role.OWNER)
    root = Person.objects.create(family=family, first_name_en="Root")
    family.tree_root = root
    family.save(update_fields=["tree_root"])
    _login_as(client, owner, family)

    resp = client.get("/help/")

    assert f"/people/{root.uuid}/tree/".encode() in resp.content


def test_help_tree_mentions_are_unlinked_with_no_linked_person_and_no_tree_root(client, family):
    member = _member(family, FamilyMembership.Role.MEMBER)
    _login_as(client, member, family)

    resp = client.get("/help/")

    assert resp.status_code == 200
    assert re.search(rb"/people/[^/]+/tree/", resp.content) is None


def test_help_shows_nothing_owner_related_with_no_current_family(client):
    account = Account.objects.create_user(email="floating@example.com")
    client.force_login(account)

    resp = client.get("/help/")

    assert resp.status_code == 200
    assert "Reach out to" not in resp.content.decode()


def test_help_links_to_source_by_the_full_sha_for_a_non_release_build(client, settings):
    # BUILD_VERSION (a tag name on a tagged release, else a short sha) is
    # what's shown - it reads far better than a bare sha - but a build not
    # triggered by a tag push has no release to link to, so the link falls
    # back to BUILD_SHA, the full commit sha, since that's a stable ref
    # that never moves (see config/settings.py's own BUILD_SHA docstring).
    settings.BUILD_VERSION = "abc123d"
    settings.BUILD_SHA = "abc123def456"
    settings.BUILD_IS_RELEASE = False
    account = Account.objects.create_user(email="floating@example.com")
    client.force_login(account)

    resp = client.get("/help/")
    content = resp.content.decode()

    assert 'href="https://github.com/sheyabernstein/family-birthdays/tree/abc123def456"' in content


def test_help_links_to_the_gh_release_for_a_tagged_release_build(client, settings):
    # BUILD_IS_RELEASE is only ever True when CI built from a tag push -
    # in this repo's own workflow a release is always created before its
    # tag exists (gh release create makes the tag), so by the time a
    # tag-triggered build runs, the release it should link to is
    # guaranteed to already exist.
    settings.BUILD_VERSION = "0.2.2"
    settings.BUILD_SHA = "abc123def456"
    settings.BUILD_IS_RELEASE = True
    account = Account.objects.create_user(email="floating@example.com")
    client.force_login(account)

    resp = client.get("/help/")
    content = resp.content.decode()

    assert 'href="https://github.com/sheyabernstein/family-birthdays/releases/tag/0.2.2"' in content
    assert "tree/abc123def456" not in content
