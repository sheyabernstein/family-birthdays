import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from accounts.models import Account
from family.models import Person, Union
from notifications.audience import (
    PreferenceResolver,
    available_channels,
    channels_for_account,
    preference_status,
    resolve_audience,
    resolve_broadcast_audience,
)
from notifications.models import EventType, NotificationPreference
from notifications.tests.conftest import member as _member
from tenants.models import Family, FamilyMembership

pytestmark = pytest.mark.django_db


def _preference(account, event_type, state, *, person=None, union=None, channel="email"):
    return NotificationPreference.objects.create(
        account=account, event_type=event_type, person=person, union=union, channel=channel, state=state
    )


def test_default_is_subscribed_when_nothing_is_set(family, birthday_event_type):
    person = Person.objects.create(family=family, first_name_en="Test", last_name_en="Person")
    account = _member(family)

    status = preference_status(account, birthday_event_type, person=person, channel="email")

    assert status.subscribed is True
    assert status.reason == "default"
    assert channels_for_account(account, birthday_event_type, family=family, person=person) == [
        ("email", account.email)
    ]


def test_default_follows_event_type_default_state(family):
    person = Person.objects.create(family=family, first_name_en="Test", last_name_en="Person")
    account = _member(family)
    event_type = EventType.objects.create(
        family=family,
        code="opt-in-thing",
        name="Opt In Thing",
        default_state=NotificationPreference.State.MUTED,
    )

    status = preference_status(account, event_type, person=person, channel="email")

    assert status.subscribed is False
    assert status.reason == "default"


def test_specific_mute_wins_over_default(family, birthday_event_type):
    person = Person.objects.create(family=family, first_name_en="Test", last_name_en="Person")
    account = _member(family)
    _preference(account, birthday_event_type, NotificationPreference.State.MUTED, person=person)

    status = preference_status(account, birthday_event_type, person=person, channel="email")

    assert status.subscribed is False
    assert status.reason == "specific_muted"

    other_person = Person.objects.create(family=family, first_name_en="Other", last_name_en="Person")
    assert (
        preference_status(account, birthday_event_type, person=other_person, channel="email").subscribed
        is True
    )


def test_whole_type_mute_applies_to_everyone(family, birthday_event_type):
    person = Person.objects.create(family=family, first_name_en="Test", last_name_en="Person")
    account = _member(family)
    _preference(account, birthday_event_type, NotificationPreference.State.MUTED)

    assert (
        preference_status(account, birthday_event_type, person=person, channel="email").reason == "type_muted"
    )
    other_person = Person.objects.create(family=family, first_name_en="Other", last_name_en="Person")
    assert (
        preference_status(account, birthday_event_type, person=other_person, channel="email").subscribed
        is False
    )


def test_specific_subscribe_overrides_a_whole_type_mute(family, birthday_event_type):
    # The escape hatch: muted for everyone, except this one person.
    person = Person.objects.create(family=family, first_name_en="Test", last_name_en="Person")
    account = _member(family)
    _preference(account, birthday_event_type, NotificationPreference.State.MUTED)
    _preference(account, birthday_event_type, NotificationPreference.State.SUBSCRIBED, person=person)

    status = preference_status(account, birthday_event_type, person=person, channel="email")

    assert status.subscribed is True
    assert status.reason == "specific_subscribed"


def test_specific_subscribe_overrides_default_state_muted(family):
    person = Person.objects.create(family=family, first_name_en="Test", last_name_en="Person")
    account = _member(family)
    event_type = EventType.objects.create(
        family=family,
        code="opt-in-thing",
        name="Opt In Thing",
        default_state=NotificationPreference.State.MUTED,
    )
    _preference(account, event_type, NotificationPreference.State.SUBSCRIBED, person=person)

    assert preference_status(account, event_type, person=person, channel="email").subscribed is True


def test_direct_family_only_includes_ancestor_and_excludes_others(family, yahrzeit_event_type):
    viewer_person = Person.objects.create(family=family, first_name_en="Viewer", last_name_en="Person")
    account = _member(family)
    viewer_person.account = account
    viewer_person.save(update_fields=["account"])

    unrelated = Person.objects.create(family=family, first_name_en="Unrelated", last_name_en="Person")

    grandparent = Person.objects.create(family=family, first_name_en="G", last_name_en="Person")
    parent = Person.objects.create(
        family=family, first_name_en="Parent", last_name_en="Person", father=grandparent
    )
    viewer_person.father = parent
    viewer_person.save(update_fields=["father"])

    _preference(account, yahrzeit_event_type, NotificationPreference.State.DIRECT_FAMILY_ONLY)

    grandparent_status = preference_status(account, yahrzeit_event_type, person=grandparent, channel="email")
    unrelated_status = preference_status(account, yahrzeit_event_type, person=unrelated, channel="email")

    assert grandparent_status.subscribed is True
    assert grandparent_status.reason == "type_direct_family_only"
    assert unrelated_status.subscribed is False
    assert unrelated_status.reason == "type_direct_family_only"


def test_direct_family_only_can_still_be_overridden_per_person(family, yahrzeit_event_type):
    viewer_person = Person.objects.create(family=family, first_name_en="Viewer", last_name_en="Person")
    account = _member(family)
    viewer_person.account = account
    viewer_person.save(update_fields=["account"])

    unrelated = Person.objects.create(family=family, first_name_en="Unrelated", last_name_en="Person")
    _preference(account, yahrzeit_event_type, NotificationPreference.State.DIRECT_FAMILY_ONLY)
    _preference(account, yahrzeit_event_type, NotificationPreference.State.SUBSCRIBED, person=unrelated)

    status = preference_status(account, yahrzeit_event_type, person=unrelated, channel="email")

    assert status.subscribed is True
    assert status.reason == "specific_subscribed"


def test_yahrzeit_defaults_to_direct_family_only_with_nothing_set(family, yahrzeit_event_type):
    viewer_person = Person.objects.create(family=family, first_name_en="Viewer", last_name_en="Person")
    account = _member(family)
    viewer_person.account = account
    viewer_person.save(update_fields=["account"])

    parent = Person.objects.create(family=family, first_name_en="Parent", last_name_en="Person")
    viewer_person.father = parent
    viewer_person.save(update_fields=["father"])
    unrelated = Person.objects.create(family=family, first_name_en="Unrelated", last_name_en="Person")

    parent_status = preference_status(account, yahrzeit_event_type, person=parent, channel="email")
    unrelated_status = preference_status(account, yahrzeit_event_type, person=unrelated, channel="email")

    assert parent_status.subscribed is True
    assert parent_status.reason == "default"
    assert unrelated_status.subscribed is False
    assert unrelated_status.reason == "default"


def test_immediate_family_only_includes_immediate_and_excludes_others(family):
    viewer_person = Person.objects.create(family=family, first_name_en="Viewer", last_name_en="Person")
    account = _member(family)
    viewer_person.account = account
    viewer_person.save(update_fields=["account"])

    cousin = Person.objects.create(family=family, first_name_en="Cousin", last_name_en="Person")

    parent = Person.objects.create(family=family, first_name_en="Parent", last_name_en="Person")
    viewer_person.father = parent
    viewer_person.save(update_fields=["father"])
    sibling = Person.objects.create(
        family=family, first_name_en="Sibling", last_name_en="Person", father=parent
    )

    birthday_event_type = EventType.objects.get(family=None, code=EventType.BuiltinCode.BIRTHDAY)
    _preference(account, birthday_event_type, NotificationPreference.State.IMMEDIATE_FAMILY_ONLY)

    sibling_status = preference_status(account, birthday_event_type, person=sibling, channel="email")
    cousin_status = preference_status(account, birthday_event_type, person=cousin, channel="email")

    assert sibling_status.subscribed is True
    assert sibling_status.reason == "type_immediate_only"
    assert cousin_status.subscribed is False
    assert cousin_status.reason == "type_immediate_only"


def test_immediate_family_only_can_still_be_overridden_per_person(family):
    viewer_person = Person.objects.create(family=family, first_name_en="Viewer", last_name_en="Person")
    account = _member(family)
    viewer_person.account = account
    viewer_person.save(update_fields=["account"])

    cousin = Person.objects.create(family=family, first_name_en="Cousin", last_name_en="Person")
    birthday_event_type = EventType.objects.get(family=None, code=EventType.BuiltinCode.BIRTHDAY)
    _preference(account, birthday_event_type, NotificationPreference.State.IMMEDIATE_FAMILY_ONLY)
    _preference(account, birthday_event_type, NotificationPreference.State.SUBSCRIBED, person=cousin)

    status = preference_status(account, birthday_event_type, person=cousin, channel="email")

    assert status.subscribed is True
    assert status.reason == "specific_subscribed"


def test_immediate_family_only_fails_closed_without_a_viewer_person(family, birthday_event_type):
    # The account has no Person record in this family at all - can't place
    # them in the tree, so "immediate family only" can't include anyone.
    account = _member(family)
    person = Person.objects.create(family=family, first_name_en="Test", last_name_en="Person")
    _preference(account, birthday_event_type, NotificationPreference.State.IMMEDIATE_FAMILY_ONLY)

    status = preference_status(account, birthday_event_type, person=person, channel="email")

    assert status.subscribed is False


def _editor(family, email="editor@example.com"):
    account = Account.objects.create_user(email=email)
    FamilyMembership.objects.create(account=account, family=family, role=FamilyMembership.Role.EDITOR)
    return account


def test_visibility_nobody_excludes_a_default_subscribed_member(family, birthday_event_type):
    person = Person.objects.create(
        family=family, first_name_en="Private", last_name_en="Person", visibility=Person.Visibility.NOBODY
    )
    account = _member(family)

    status = preference_status(account, birthday_event_type, person=person, channel="email")

    assert status.subscribed is False
    assert status.reason == "not_visible"


def test_visibility_nobody_still_includes_an_editor(family, birthday_event_type):
    person = Person.objects.create(
        family=family, first_name_en="Private", last_name_en="Person", visibility=Person.Visibility.NOBODY
    )
    editor = _editor(family)

    assert preference_status(editor, birthday_event_type, person=person, channel="email").subscribed is True


def test_visibility_immediate_family_includes_a_parent_and_excludes_a_stranger(family, birthday_event_type):
    parent_account = _member(family, email="parent@example.com")
    parent = Person.objects.create(
        family=family, first_name_en="Parent", last_name_en="Person", account=parent_account
    )
    person = Person.objects.create(
        family=family,
        first_name_en="Kid",
        last_name_en="Person",
        father=parent,
        visibility=Person.Visibility.IMMEDIATE_FAMILY,
    )
    stranger = _member(family, email="stranger@example.com")

    assert (
        preference_status(parent_account, birthday_event_type, person=person, channel="email").subscribed
        is True
    )
    assert (
        preference_status(stranger, birthday_event_type, person=person, channel="email").subscribed is False
    )


def test_visibility_cannot_be_overridden_by_a_specific_subscribe(family, birthday_event_type):
    """The whole point of a ceiling: an explicit per-account "subscribed"
    override for this person must not see past their own visibility."""
    person = Person.objects.create(
        family=family, first_name_en="Private", last_name_en="Person", visibility=Person.Visibility.NOBODY
    )
    account = _member(family)
    _preference(account, birthday_event_type, NotificationPreference.State.SUBSCRIBED, person=person)

    status = preference_status(account, birthday_event_type, person=person, channel="email")

    assert status.subscribed is False
    assert status.reason == "not_visible"


def test_visibility_for_a_union_is_satisfied_by_either_spouse(family):
    # Anniversary defaults to opt-in (MUTED), unrelated to visibility - an
    # explicit whole-type subscribe isolates the visibility check itself.
    anniversary = EventType.objects.get(family=None, code=EventType.BuiltinCode.ANNIVERSARY)
    visible_spouse = Person.objects.create(family=family, first_name_en="A", last_name_en="Person")
    private_spouse = Person.objects.create(
        family=family, first_name_en="B", last_name_en="Person", visibility=Person.Visibility.NOBODY
    )
    union = Union.objects.create(
        person_a=visible_spouse, person_b=private_spouse, status=Union.Status.MARRIED
    )
    account = _member(family)
    _preference(account, anniversary, NotificationPreference.State.SUBSCRIBED)

    status = preference_status(account, anniversary, union=union, channel="email")

    assert status.subscribed is True


@pytest.fixture
def broadcast_event_type():
    return EventType.objects.get(family=None, code=EventType.BuiltinCode.BROADCAST)


def test_broadcast_audience_is_everyone_in_the_family_by_default_with_no_tied_people(
    family, broadcast_event_type
):
    account = _member(family)

    audience = resolve_broadcast_audience(event_type=broadcast_event_type, family=family, people=[])

    assert (account, "email", account.email) in audience


def test_broadcast_audience_excludes_accounts_outside_the_family(family, broadcast_event_type):
    other_family = Family.objects.create(name="Other Family")
    _member(other_family, email="outsider@example.com")

    audience = resolve_broadcast_audience(event_type=broadcast_event_type, family=family, people=[])

    assert audience == []


def test_broadcast_audience_whole_type_mute_excludes_the_account(family, broadcast_event_type):
    account = _member(family)
    _preference(account, broadcast_event_type, NotificationPreference.State.MUTED)

    audience = resolve_broadcast_audience(event_type=broadcast_event_type, family=family, people=[])

    assert audience == []


def test_broadcast_audience_immediate_family_only_includes_an_account_related_to_any_tied_person(
    family, broadcast_event_type
):
    viewer_person = Person.objects.create(family=family, first_name_en="Viewer", last_name_en="Person")
    account = _member(family)
    viewer_person.account = account
    viewer_person.save(update_fields=["account"])
    _preference(account, broadcast_event_type, NotificationPreference.State.IMMEDIATE_FAMILY_ONLY)

    sibling = Person.objects.create(family=family, first_name_en="Sib", last_name_en="Person")
    cousin = Person.objects.create(family=family, first_name_en="Cousin", last_name_en="Person")
    parent = Person.objects.create(family=family, first_name_en="Parent", last_name_en="Person")
    viewer_person.father = parent
    viewer_person.save(update_fields=["father"])
    sibling.father = parent
    sibling.save(update_fields=["father"])

    # Tied to a cousin (not immediate family) and a sibling (is) -
    # included because of the sibling, even though the cousin alone
    # wouldn't qualify.
    audience = resolve_broadcast_audience(
        event_type=broadcast_event_type, family=family, people=[cousin, sibling]
    )

    assert (account, "email", account.email) in audience


def test_broadcast_audience_immediate_family_only_excludes_when_no_tied_person_qualifies(
    family, broadcast_event_type
):
    viewer_person = Person.objects.create(family=family, first_name_en="Viewer", last_name_en="Person")
    account = _member(family)
    viewer_person.account = account
    viewer_person.save(update_fields=["account"])
    _preference(account, broadcast_event_type, NotificationPreference.State.IMMEDIATE_FAMILY_ONLY)

    cousin = Person.objects.create(family=family, first_name_en="Cousin", last_name_en="Person")

    audience = resolve_broadcast_audience(event_type=broadcast_event_type, family=family, people=[cousin])

    assert audience == []


def test_broadcast_audience_whole_type_immediate_family_only_excludes_with_no_tied_people(
    family, broadcast_event_type
):
    # No tied people means there's no subject to be "immediate family of"
    # - this used to crash with AttributeError (union.person_a on a None
    # union), since the docstring's claim that this state is unreachable
    # for Broadcast was wrong: NotificationPreference.clean() only blocks
    # a person/union-scoped Broadcast row, not this whole-type state.
    # The account must resolve to a real viewer Person (not just any
    # family member) to actually reach that code path - an account with
    # no linked Person short-circuits earlier via the unrelated
    # viewer-is-None fail-closed check.
    viewer_person = Person.objects.create(family=family, first_name_en="Viewer", last_name_en="Person")
    account = _member(family)
    viewer_person.account = account
    viewer_person.save(update_fields=["account"])
    _preference(account, broadcast_event_type, NotificationPreference.State.IMMEDIATE_FAMILY_ONLY)

    audience = resolve_broadcast_audience(event_type=broadcast_event_type, family=family, people=[])

    assert audience == []


def test_broadcast_audience_deduplicates_across_multiple_tied_people(family, broadcast_event_type):
    account = _member(family)
    person_a = Person.objects.create(family=family, first_name_en="A", last_name_en="Person")
    person_b = Person.objects.create(family=family, first_name_en="B", last_name_en="Person")

    audience = resolve_broadcast_audience(
        event_type=broadcast_event_type, family=family, people=[person_a, person_b]
    )

    assert audience.count((account, "email", account.email)) == 1


def test_preference_resolver_spouse_pairs_reaches_a_cross_family_marriage(two_families):
    # A Union can legitimately span two Family tenants (the one deliberate
    # crack in the tenant boundary - see family/access.py's own docstring
    # and tenants/AGENTS.md's "in-law reachable through a marriage" rule).
    # PreferenceResolver's own _spouse_pairs used to require BOTH sides of
    # a marriage to fall inside its caller-supplied family_ids scope,
    # silently treating a person as spouseless whenever their own family
    # was in scope but their spouse's wasn't - even though "are these two
    # people married" doesn't depend on which family_ids a particular
    # caller happened to scope the resolver to.
    family_a, family_b, _account_a, _account_b = two_families
    person_in_a = Person.objects.create(family=family_a, first_name_en="A", last_name_en="Person")
    spouse_in_b = Person.objects.create(family=family_b, first_name_en="B", last_name_en="Person")
    Union.objects.create(person_a=person_in_a, person_b=spouse_in_b, status=Union.Status.MARRIED)

    # Scoped to family_a only - the same shape resolve_audience uses for a
    # person-anchored event, where family_ids never includes a spouse's
    # own, separate family.
    resolver = PreferenceResolver(account_ids=[], family_ids=[family_a.id])

    assert resolver._cached_spouse_check(person_in_a, spouse_in_b) is True
    assert spouse_in_b in resolver._cached_spouses_of(person_in_a)


def test_resolve_audience_query_count_does_not_scale_with_account_count(family, birthday_event_type):
    # PreferenceResolver (see notifications.audience) batches preference and
    # immediate-family lookups into a fixed number of queries regardless of
    # how many accounts are in the family - before that, resolve_audience
    # ran 2-6 queries per account. Proven here by asserting the same query
    # count for a small and a much larger family, not just an arbitrary cap.
    person = Person.objects.create(family=family, first_name_en="Test", last_name_en="Person")
    _member(family, email="one@example.com")
    _member(family, email="two@example.com")

    with CaptureQueriesContext(connection) as small:
        resolve_audience(event_type=birthday_event_type, person=person)

    for i in range(10):
        _member(family, email=f"extra{i}@example.com")

    with CaptureQueriesContext(connection) as large:
        resolve_audience(event_type=birthday_event_type, person=person)

    assert len(large.captured_queries) == len(small.captured_queries)


# --- available_channels: family-level sending toggle ---


def test_available_channels_excludes_email_when_the_family_has_it_disabled():
    family = Family.objects.create(
        name="Disabled Family", email_sending_enabled=False, sms_sending_enabled=True
    )
    account = Account.objects.create_user(email="a@example.com", phone="+15551234567")

    assert available_channels(account, family=family) == [("sms", "+15551234567")]


def test_available_channels_excludes_sms_when_the_family_has_it_disabled():
    family = Family.objects.create(
        name="Disabled Family", email_sending_enabled=True, sms_sending_enabled=False
    )
    account = Account.objects.create_user(email="a@example.com", phone="+15551234567")

    assert available_channels(account, family=family) == [("email", "a@example.com")]


def test_available_channels_excludes_both_when_the_family_has_neither_enabled():
    # The real default for a brand-new (or not-yet-admin-approved)
    # family - see Family.email_sending_enabled/sms_sending_enabled's
    # own docstring.
    family = Family.objects.create(name="Fresh Family")
    account = Account.objects.create_user(email="a@example.com", phone="+15551234567")

    assert available_channels(account, family=family) == []


def test_available_channels_requires_both_the_account_and_the_family_to_allow_it():
    family = Family.objects.create(
        name="Enabled Family", email_sending_enabled=True, sms_sending_enabled=True
    )
    account = Account.objects.create_user(email="a@example.com")
    account.email_notifications_enabled = False
    account.save()

    assert available_channels(account, family=family) == []


def test_resolve_audience_excludes_everyone_when_the_familys_email_is_disabled(birthday_event_type):
    family = Family.objects.create(
        name="Disabled Family", email_sending_enabled=False, sms_sending_enabled=True
    )
    person = Person.objects.create(family=family, first_name_en="Test", last_name_en="Person")
    _member(family, email="member@example.com")

    audience = resolve_audience(event_type=birthday_event_type, person=person)

    assert audience == []


def test_resolve_broadcast_audience_excludes_everyone_when_the_family_has_no_channel_enabled():
    family = Family.objects.create(
        name="Nothing Enabled Family", email_sending_enabled=False, sms_sending_enabled=False
    )
    event_type = EventType.objects.get(family=None, code=EventType.BuiltinCode.BROADCAST)
    _member(family)

    audience = resolve_broadcast_audience(event_type=event_type, family=family, people=[])

    assert audience == []


# --- Yahrzeit for a childless person falls back to their siblings' tree.
# See family.relationships.childless_sibling_line_ids.


def _uncle_and_nephew(family, *, uncle_visibility=Person.Visibility.EVERYONE):
    grandparent = Person.objects.create(family=family, first_name_en="G", last_name_en="Person")
    uncle = Person.objects.create(
        family=family,
        first_name_en="Uncle",
        last_name_en="Person",
        father=grandparent,
        is_living=False,
        visibility=uncle_visibility,
    )
    sibling = Person.objects.create(
        family=family, first_name_en="Sibling", last_name_en="Person", father=grandparent
    )
    nephew_account = _member(family, email="nephew@example.com")
    nephew = Person.objects.create(
        family=family,
        first_name_en="Nephew",
        last_name_en="Person",
        father=sibling,
        account=nephew_account,
    )
    return uncle, nephew, nephew_account


def test_yahrzeit_for_a_childless_person_reaches_a_siblings_child_by_default(family, yahrzeit_event_type):
    uncle, _nephew, nephew_account = _uncle_and_nephew(family)

    status = preference_status(nephew_account, yahrzeit_event_type, person=uncle, channel="email")

    assert status.subscribed is True
    assert status.reason == "default"


def test_yahrzeit_for_a_childless_person_reaches_an_explicit_direct_family_only_subscriber(
    family, yahrzeit_event_type
):
    uncle, _nephew, nephew_account = _uncle_and_nephew(family)
    _preference(nephew_account, yahrzeit_event_type, NotificationPreference.State.DIRECT_FAMILY_ONLY)

    status = preference_status(nephew_account, yahrzeit_event_type, person=uncle, channel="email")

    assert status.subscribed is True
    assert status.reason == "type_direct_family_only"


def test_yahrzeit_sibling_line_does_not_apply_when_the_person_has_children(family, yahrzeit_event_type):
    uncle, _nephew, nephew_account = _uncle_and_nephew(family)
    Person.objects.create(family=family, first_name_en="Child", last_name_en="Person", father=uncle)

    status = preference_status(nephew_account, yahrzeit_event_type, person=uncle, channel="email")

    assert status.subscribed is False


def test_yahrzeit_sibling_line_does_not_reach_a_cousin(family, yahrzeit_event_type):
    uncle, _nephew, _nephew_account = _uncle_and_nephew(family)
    great_grandparent = Person.objects.create(family=family, first_name_en="GG", last_name_en="Person")
    uncle.father.father = great_grandparent
    uncle.father.save(update_fields=["father"])
    parents_sibling = Person.objects.create(
        family=family, first_name_en="ParentsSibling", last_name_en="Person", father=great_grandparent
    )
    cousin_account = _member(family, email="cousin@example.com")
    Person.objects.create(
        family=family,
        first_name_en="Cousin",
        last_name_en="Person",
        father=parents_sibling,
        account=cousin_account,
    )

    status = preference_status(cousin_account, yahrzeit_event_type, person=uncle, channel="email")

    assert status.subscribed is False


def test_sibling_line_widening_is_yahrzeit_only(family):
    # Even an explicit direct_family_only row on another event type keeps
    # its own, narrower definition of "direct family".
    uncle, _nephew, nephew_account = _uncle_and_nephew(family)
    custom = EventType.objects.create(
        family=family,
        code="custom_remembrance",
        name="Remembrance",
        default_state=NotificationPreference.State.DIRECT_FAMILY_ONLY,
    )

    status = preference_status(nephew_account, custom, person=uncle, channel="email")

    assert status.subscribed is False


def test_yahrzeit_sibling_line_does_not_widen_immediate_family_only(family, yahrzeit_event_type):
    uncle, _nephew, nephew_account = _uncle_and_nephew(family)
    _preference(nephew_account, yahrzeit_event_type, NotificationPreference.State.IMMEDIATE_FAMILY_ONLY)

    status = preference_status(nephew_account, yahrzeit_event_type, person=uncle, channel="email")

    assert status.subscribed is False


def test_yahrzeit_sibling_line_still_respects_the_persons_visibility(family, yahrzeit_event_type):
    uncle, _nephew, nephew_account = _uncle_and_nephew(
        family, uncle_visibility=Person.Visibility.IMMEDIATE_FAMILY
    )

    status = preference_status(nephew_account, yahrzeit_event_type, person=uncle, channel="email")

    assert status.subscribed is False
    assert status.reason == "not_visible"


def test_yahrzeit_sibling_line_can_still_be_muted_per_person(family, yahrzeit_event_type):
    uncle, _nephew, nephew_account = _uncle_and_nephew(family)
    _preference(nephew_account, yahrzeit_event_type, NotificationPreference.State.MUTED, person=uncle)

    status = preference_status(nephew_account, yahrzeit_event_type, person=uncle, channel="email")

    assert status.subscribed is False
    assert status.reason == "specific_muted"


def test_resolve_audience_for_a_childless_persons_yahrzeit_includes_a_siblings_child(
    family, yahrzeit_event_type
):
    uncle, _nephew, nephew_account = _uncle_and_nephew(family)
    stranger = _member(family, email="stranger@example.com")

    audience = resolve_audience(event_type=yahrzeit_event_type, person=uncle)

    accounts = {account.id for account, _channel, _destination in audience}
    assert accounts == {nephew_account.id}
    assert stranger.id not in accounts


def test_resolve_audience_sibling_line_includes_a_nephews_spouse_and_a_widowed_siblings_spouse(
    family, yahrzeit_event_type
):
    uncle, nephew, nephew_account = _uncle_and_nephew(family)
    nephews_spouse_account = _member(family, email="nephews-spouse@example.com")
    nephews_spouse = Person.objects.create(
        family=family, first_name_en="NephewsSpouse", last_name_en="Person", account=nephews_spouse_account
    )
    Union.objects.create(person_a=nephew, person_b=nephews_spouse, status=Union.Status.MARRIED)
    sibling = nephew.father
    sibling.is_living = False
    sibling.save(update_fields=["is_living"])
    widow_account = _member(family, email="widow@example.com")
    widow = Person.objects.create(
        family=family, first_name_en="Widow", last_name_en="Person", account=widow_account
    )
    Union.objects.create(person_a=sibling, person_b=widow, status=Union.Status.WIDOWED)

    audience = resolve_audience(event_type=yahrzeit_event_type, person=uncle)

    assert {account.id for account, _channel, _destination in audience} == {
        nephew_account.id,
        nephews_spouse_account.id,
        widow_account.id,
    }


def test_resolve_audience_computes_a_childless_persons_sibling_line_once_for_many_accounts(
    family, yahrzeit_event_type, monkeypatch
):
    from notifications import audience as audience_module

    uncle, nephew, _nephew_account = _uncle_and_nephew(family)
    for index in range(3):
        account = _member(family, email=f"cousin{index}@example.com")
        Person.objects.create(
            family=family,
            first_name_en=f"Niece{index}",
            last_name_en="Person",
            father=nephew.father,
            account=account,
        )
    calls = []
    real = audience_module.childless_sibling_line_ids_many

    def counting(people):
        people = list(people)
        calls.extend(person.id for person in people)
        return real(people)

    monkeypatch.setattr(audience_module, "childless_sibling_line_ids_many", counting)

    audience = resolve_audience(event_type=yahrzeit_event_type, person=uncle)

    assert len({account.id for account, _channel, _destination in audience}) == 4
    assert calls == [uncle.id]


def test_sibling_line_does_not_apply_to_a_union_anchored_event(family):
    # A union's own subject is never the "childless person" this fallback
    # is for, even when one spouse is one - only a person-anchored Yahrzeit
    # widens.
    uncle, _nephew, nephew_account = _uncle_and_nephew(family)
    spouse = Person.objects.create(family=family, first_name_en="Spouse", last_name_en="Person")
    union = Union.objects.create(person_a=uncle, person_b=spouse, status=Union.Status.MARRIED)
    anniversary = EventType.objects.get(family=None, code=EventType.BuiltinCode.ANNIVERSARY)
    _preference(nephew_account, anniversary, NotificationPreference.State.DIRECT_FAMILY_ONLY)

    status = preference_status(nephew_account, anniversary, union=union, channel="email")

    assert status.subscribed is False


def test_yahrzeit_sibling_line_is_still_gated_by_direct_family_visibility(family, yahrzeit_event_type):
    # Visibility "direct family" means is_direct_family, which a nephew is
    # not - the sibling line widens who's *notified*, never who may *see*
    # the person, so a ceiling at this level still excludes them.
    uncle, _nephew, nephew_account = _uncle_and_nephew(
        family, uncle_visibility=Person.Visibility.DIRECT_FAMILY
    )

    status = preference_status(nephew_account, yahrzeit_event_type, person=uncle, channel="email")

    assert status.subscribed is False
    assert status.reason == "not_visible"


def test_preference_resolver_preload_sibling_lines_computes_every_subject_in_one_lookup(
    family, yahrzeit_event_type, monkeypatch
):
    from notifications import audience as audience_module

    uncle, nephew, nephew_account = _uncle_and_nephew(family)
    other_subjects = []
    for index in range(2):
        other_uncle = Person.objects.create(
            family=family,
            first_name_en=f"OtherUncle{index}",
            last_name_en="Person",
            father=nephew.father.father,
            is_living=False,
        )
        other_subjects.append(other_uncle)
    subjects = [uncle, *other_subjects]
    calls = []
    real = audience_module.childless_sibling_line_ids_many

    def counting(people):
        people = list(people)
        calls.append([person.id for person in people])
        return real(people)

    monkeypatch.setattr(audience_module, "childless_sibling_line_ids_many", counting)
    resolver = PreferenceResolver(account_ids=[nephew_account.id], family_ids=[family.id])

    resolver.preload_sibling_lines(subjects)
    statuses = [
        resolver.preference_status(nephew_account, yahrzeit_event_type, person=subject, channel="email")
        for subject in subjects
    ]

    assert all(status.subscribed for status in statuses)
    assert calls == [[subject.id for subject in subjects]]
