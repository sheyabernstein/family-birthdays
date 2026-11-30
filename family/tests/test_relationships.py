import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from family.models import Person, Union
from family.relationships import (
    childless_sibling_line_ids,
    childless_sibling_line_ids_many,
    is_ancestor,
    is_descendant,
    is_direct_family,
    is_immediate_family,
    memoize_by_person,
)

pytestmark = pytest.mark.django_db


def test_parent_and_child_are_immediate_family(family):
    parent = Person.objects.create(family=family, first_name_en="Parent", last_name_en="Person")
    child = Person.objects.create(family=family, first_name_en="Child", last_name_en="Person", father=parent)

    assert is_immediate_family(parent, child) is True
    assert is_immediate_family(child, parent) is True


def test_siblings_sharing_one_parent_are_immediate_family(family):
    parent = Person.objects.create(family=family, first_name_en="Parent", last_name_en="Person")
    a = Person.objects.create(family=family, first_name_en="A", last_name_en="Person", father=parent)
    b = Person.objects.create(family=family, first_name_en="B", last_name_en="Person", father=parent)

    assert is_immediate_family(a, b) is True


@pytest.mark.parametrize(
    ["status", "expected"],
    [
        [Union.Status.MARRIED, True],
        [Union.Status.DIVORCED, False],
    ],
    ids=[
        "married spouses are immediate family",
        "unmarried partners are not immediate family",
    ],
)
def test_spouse_status_determines_immediate_family(family, status, expected):
    a = Person.objects.create(family=family, first_name_en="A", last_name_en="Person")
    b = Person.objects.create(family=family, first_name_en="B", last_name_en="Person")
    Union.objects.create(person_a=a, person_b=b, status=status)

    assert is_immediate_family(a, b) is expected


def test_grandparent_is_not_immediate_family(family):
    grandparent = Person.objects.create(family=family, first_name_en="G", last_name_en="Person")
    parent = Person.objects.create(
        family=family, first_name_en="Parent", last_name_en="Person", father=grandparent
    )
    grandchild = Person.objects.create(
        family=family, first_name_en="Child", last_name_en="Person", father=parent
    )

    assert is_immediate_family(grandparent, grandchild) is False


def test_cousin_is_not_immediate_family(family):
    grandparent = Person.objects.create(family=family, first_name_en="G", last_name_en="Person")
    parent_a = Person.objects.create(
        family=family, first_name_en="ParentA", last_name_en="Person", father=grandparent
    )
    parent_b = Person.objects.create(
        family=family, first_name_en="ParentB", last_name_en="Person", father=grandparent
    )
    cousin_a = Person.objects.create(
        family=family, first_name_en="CousinA", last_name_en="Person", father=parent_a
    )
    cousin_b = Person.objects.create(
        family=family, first_name_en="CousinB", last_name_en="Person", father=parent_b
    )

    assert is_immediate_family(cousin_a, cousin_b) is False


def test_parent_is_an_ancestor(family):
    parent = Person.objects.create(family=family, first_name_en="Parent", last_name_en="Person")
    child = Person.objects.create(family=family, first_name_en="Child", last_name_en="Person", father=parent)

    assert is_ancestor(child, parent) is True
    assert is_ancestor(parent, child) is False


def test_grandparent_via_mother_line_is_an_ancestor(family):
    grandparent = Person.objects.create(family=family, first_name_en="G", last_name_en="Person")
    parent = Person.objects.create(
        family=family, first_name_en="Parent", last_name_en="Person", mother=grandparent
    )
    grandchild = Person.objects.create(
        family=family, first_name_en="Child", last_name_en="Person", mother=parent
    )

    assert is_ancestor(grandchild, grandparent) is True


def test_sibling_is_not_an_ancestor(family):
    parent = Person.objects.create(family=family, first_name_en="Parent", last_name_en="Person")
    a = Person.objects.create(family=family, first_name_en="A", last_name_en="Person", father=parent)
    b = Person.objects.create(family=family, first_name_en="B", last_name_en="Person", father=parent)

    assert is_ancestor(a, b) is False


def test_person_is_not_their_own_ancestor(family):
    person = Person.objects.create(family=family, first_name_en="Solo", last_name_en="Person")

    assert is_ancestor(person, person) is False


def test_child_is_a_descendant(family):
    parent = Person.objects.create(family=family, first_name_en="Parent", last_name_en="Person")
    child = Person.objects.create(family=family, first_name_en="Child", last_name_en="Person", father=parent)

    assert is_descendant(parent, child) is True
    assert is_descendant(child, parent) is False


def test_great_grandchild_is_a_descendant(family):
    grandparent = Person.objects.create(family=family, first_name_en="G", last_name_en="Person")
    parent = Person.objects.create(
        family=family, first_name_en="Parent", last_name_en="Person", father=grandparent
    )
    grandchild = Person.objects.create(
        family=family, first_name_en="Grandchild", last_name_en="Person", father=parent
    )

    assert is_descendant(grandparent, grandchild) is True


def test_person_is_not_their_own_descendant(family):
    person = Person.objects.create(family=family, first_name_en="Solo", last_name_en="Person")

    assert is_descendant(person, person) is False


# --- is_direct_family unions immediate family, the whole ancestor/
# descendant line, and the same again through one marriage hop - see
# that function's own docstring and AGENTS.md. These trace through the
# exact worked examples from the design discussion: a grandmother's
# yahrzeit reaches every descendant (any depth) and their spouses, but a
# spouse's grandmother's yahrzeit only reaches the couple and their own
# shared descendants, not the viewer's own separate blood relatives. ---


def test_direct_family_reaches_a_spouse_of_a_descendant(family):
    # "my grandmother is sent to ... my spouse" - my spouse isn't my
    # grandmother's own descendant, but *I* am, and my spouse merges
    # with me through our own marriage.
    grandmother = Person.objects.create(family=family, first_name_en="G", last_name_en="Person")
    me = Person.objects.create(family=family, first_name_en="Me", last_name_en="Person", father=grandmother)
    spouse = Person.objects.create(family=family, first_name_en="Spouse", last_name_en="Person")
    Union.objects.create(person_a=me, person_b=spouse, status=Union.Status.MARRIED)

    assert is_direct_family(spouse, grandmother) is True


def test_direct_family_reaches_a_nephews_spouse_down_the_chain(family):
    # "... and my nephews/nieces too down the chain" - a niece is a
    # blood descendant of the same grandmother (via a sibling), and her
    # own husband merges with her the same way any spouse does.
    grandmother = Person.objects.create(family=family, first_name_en="G", last_name_en="Person")
    sibling = Person.objects.create(
        family=family, first_name_en="Sibling", last_name_en="Person", father=grandmother
    )
    niece = Person.objects.create(family=family, first_name_en="Niece", last_name_en="Person", father=sibling)
    niece_husband = Person.objects.create(family=family, first_name_en="Husband", last_name_en="Person")
    Union.objects.create(person_a=niece, person_b=niece_husband, status=Union.Status.MARRIED)

    assert is_direct_family(niece_husband, grandmother) is True


def test_direct_family_reaches_a_spouses_grandmother_through_marriage(family):
    # "my spouse's grandmother is sent to me/my spouse" - the in-law
    # case: I'm not my spouse's grandmother's own descendant, but my
    # spouse is, and merges with me.
    spouses_grandmother = Person.objects.create(family=family, first_name_en="G", last_name_en="Person")
    spouse = Person.objects.create(
        family=family, first_name_en="Spouse", last_name_en="Person", father=spouses_grandmother
    )
    me = Person.objects.create(family=family, first_name_en="Me", last_name_en="Person")
    Union.objects.create(person_a=me, person_b=spouse, status=Union.Status.MARRIED)

    assert is_direct_family(me, spouses_grandmother) is True


def test_direct_family_reaches_shared_descendants_of_an_in_laws_grandmother(family):
    # "... and my/our descendants" - our shared child is a blood
    # descendant of my spouse's grandmother even without any marriage
    # merge at all.
    spouses_grandmother = Person.objects.create(family=family, first_name_en="G", last_name_en="Person")
    spouse = Person.objects.create(
        family=family, first_name_en="Spouse", last_name_en="Person", father=spouses_grandmother
    )
    me = Person.objects.create(family=family, first_name_en="Me", last_name_en="Person")
    our_child = Person.objects.create(
        family=family, first_name_en="Child", last_name_en="Person", father=me, mother=spouse
    )

    assert is_direct_family(our_child, spouses_grandmother) is True


def test_direct_family_does_not_reach_my_own_relatives_for_a_spouses_grandmother(family):
    # The asymmetry that matters: my own sibling has no blood relation to
    # my spouse's grandmother, and didn't marry into that family either -
    # only *I* did, through my own marriage.
    spouses_grandmother = Person.objects.create(family=family, first_name_en="G", last_name_en="Person")
    spouse = Person.objects.create(
        family=family, first_name_en="Spouse", last_name_en="Person", father=spouses_grandmother
    )
    me = Person.objects.create(family=family, first_name_en="Me", last_name_en="Person")
    Union.objects.create(person_a=me, person_b=spouse, status=Union.Status.MARRIED)
    my_parent = Person.objects.create(family=family, first_name_en="Parent", last_name_en="Person")
    me.father = my_parent
    me.save(update_fields=["father"])
    my_sibling = Person.objects.create(
        family=family, first_name_en="Sibling", last_name_en="Person", father=my_parent
    )

    assert is_direct_family(my_sibling, spouses_grandmother) is False


def test_memoize_by_person_returns_the_computed_value(family):
    person = Person.objects.create(family=family, first_name_en="Test", last_name_en="Person")
    cached = memoize_by_person(lambda p: {p.id})

    assert cached(person) == {person.id}


def test_memoize_by_person_only_computes_once_per_person(family):
    person = Person.objects.create(family=family, first_name_en="Test", last_name_en="Person")
    calls = []
    cached = memoize_by_person(lambda p: calls.append(p.id) or {p.id})

    cached(person)
    cached(person)

    assert calls == [person.id]


def test_memoize_by_person_computes_separately_per_person(family):
    a = Person.objects.create(family=family, first_name_en="A", last_name_en="Person")
    b = Person.objects.create(family=family, first_name_en="B", last_name_en="Person")
    cached = memoize_by_person(lambda p: {p.id})

    assert cached(a) == {a.id}
    assert cached(b) == {b.id}


# --- childless_sibling_line_ids: who a childless person's yahrzeit
# falls back to when there's no recorded line down.


def _person(family, name, **kwargs):
    return Person.objects.create(family=family, first_name_en=name, last_name_en="Person", **kwargs)


def test_childless_sibling_line_reaches_a_siblings_whole_tree(family):
    # The uncle shape: no account/line of his own, but his sibling's
    # child (and theirs, and their spouses) are the ones who remember him.
    grandparent = _person(family, "Grandparent")
    uncle = _person(family, "Uncle", father=grandparent)
    sibling = _person(family, "Sibling", father=grandparent)
    sibling_spouse = _person(family, "SiblingSpouse")
    Union.objects.create(person_a=sibling, person_b=sibling_spouse, status=Union.Status.MARRIED)
    nephew = _person(family, "Nephew", father=sibling)
    nephew_spouse = _person(family, "NephewSpouse")
    Union.objects.create(person_a=nephew, person_b=nephew_spouse, status=Union.Status.MARRIED)
    grandnephew = _person(family, "Grandnephew", father=nephew)

    assert childless_sibling_line_ids(uncle) == {
        sibling.id,
        sibling_spouse.id,
        nephew.id,
        nephew_spouse.id,
        grandnephew.id,
    }


def test_childless_sibling_line_includes_a_half_sibling_through_either_parent(family):
    father = _person(family, "Father")
    mother = _person(family, "Mother")
    subject = _person(family, "Subject", father=father, mother=mother)
    paternal_half = _person(family, "PaternalHalf", father=father)
    maternal_half = _person(family, "MaternalHalf", mother=mother)

    assert childless_sibling_line_ids(subject) == {paternal_half.id, maternal_half.id}


def test_childless_sibling_line_is_empty_when_the_subject_has_children(family):
    grandparent = _person(family, "Grandparent")
    subject = _person(family, "Subject", father=grandparent)
    _person(family, "Sibling", father=grandparent)
    _person(family, "Child", father=subject)

    assert childless_sibling_line_ids(subject) == set()


def test_childless_sibling_line_never_goes_up_or_sideways_past_siblings(family):
    grandparent = _person(family, "Grandparent")
    parent = _person(family, "Parent", father=grandparent)
    parents_sibling = _person(family, "ParentsSibling", father=grandparent)
    cousin = _person(family, "Cousin", father=parents_sibling)
    subject = _person(family, "Subject", father=parent)
    sibling = _person(family, "Sibling", father=parent)

    line = childless_sibling_line_ids(subject)

    assert line == {sibling.id}
    assert not {parent.id, grandparent.id, parents_sibling.id, cousin.id} & line


def test_childless_sibling_line_is_empty_with_no_recorded_siblings(family):
    # The unlinked-person case: nothing recorded to walk from.
    assert childless_sibling_line_ids(_person(family, "Alone")) == set()
    only_child = _person(family, "OnlyChild", father=_person(family, "Father"))
    assert childless_sibling_line_ids(only_child) == set()


def test_childless_sibling_line_ignores_an_unmarried_status_spouse(family):
    grandparent = _person(family, "Grandparent")
    subject = _person(family, "Subject", father=grandparent)
    sibling = _person(family, "Sibling", father=grandparent)
    ex_spouse = _person(family, "ExSpouse")
    Union.objects.create(person_a=sibling, person_b=ex_spouse, status=Union.Status.DIVORCED)

    assert childless_sibling_line_ids(subject) == {sibling.id}


def test_childless_sibling_line_includes_a_widowed_siblings_spouse(family):
    # The sibling's widow is usually the nephews' own parent.
    grandparent = _person(family, "Grandparent")
    subject = _person(family, "Subject", father=grandparent)
    sibling = _person(family, "Sibling", father=grandparent, is_living=False)
    widow = _person(family, "Widow")
    Union.objects.create(person_a=sibling, person_b=widow, status=Union.Status.WIDOWED)

    assert childless_sibling_line_ids(subject) == {sibling.id, widow.id}


def test_childless_sibling_line_ids_many_matches_the_single_subject_answer_for_every_shape(family):
    grandparent = _person(family, "Grandparent")
    childless = _person(family, "Childless", father=grandparent)
    sibling = _person(family, "Sibling", father=grandparent)
    nephew = _person(family, "Nephew", father=sibling)
    nephew_spouse = _person(family, "NephewSpouse")
    Union.objects.create(person_a=nephew, person_b=nephew_spouse, status=Union.Status.MARRIED)
    widow = _person(family, "Widow")
    Union.objects.create(person_a=sibling, person_b=widow, status=Union.Status.WIDOWED)
    parent_with_child = _person(family, "ParentWithChild", father=grandparent)
    _person(family, "Child", father=parent_with_child)
    half_father = _person(family, "HalfFather")
    half_mother = _person(family, "HalfMother")
    half_subject = _person(family, "HalfSubject", father=half_father, mother=half_mother)
    paternal_half = _person(family, "PaternalHalf", father=half_father)
    _person(family, "PaternalHalfChild", mother=paternal_half)
    alone = _person(family, "Alone")
    subjects = [childless, parent_with_child, half_subject, alone, sibling]

    many = childless_sibling_line_ids_many(subjects)

    assert set(many) == {subject.id for subject in subjects}
    for subject in subjects:
        assert many[subject.id] == childless_sibling_line_ids(subject)
    assert many[parent_with_child.id] == set()
    assert many[alone.id] == set()


def test_childless_sibling_line_ids_many_with_no_subjects_runs_no_queries(family, django_assert_num_queries):
    with django_assert_num_queries(0):
        assert childless_sibling_line_ids_many([]) == {}


def test_childless_sibling_line_ids_many_query_count_does_not_scale_with_subject_count(family):
    def _add(count, start):
        subjects = []
        for i in range(start, start + count):
            father = _person(family, f"Father{i}")
            sibling = _person(family, f"Sibling{i}", father=father)
            _person(family, f"Nephew{i}", father=sibling)
            subjects.append(_person(family, f"Subject{i}", father=father))
        return subjects

    few_subjects = _add(2, 0)
    with CaptureQueriesContext(connection) as few:
        childless_sibling_line_ids_many(few_subjects)

    many_subjects = few_subjects + _add(10, 2)
    with CaptureQueriesContext(connection) as many:
        childless_sibling_line_ids_many(many_subjects)

    assert len(many.captured_queries) == len(few.captured_queries)
