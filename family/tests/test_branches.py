import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from family.branches import BRANCH_COLORS, branch_color, compute_branches, compute_family_numbers
from family.models import Person, Union
from family.tests.helpers import make_person

pytestmark = pytest.mark.django_db


def test_compute_branches_returns_nothing_without_a_tree_root(family):
    make_person(family, first_name_en="Someone")

    assert compute_branches(family) == {}


def test_compute_branches_excludes_the_tree_root_itself(family):
    root = make_person(family, first_name_en="Root")
    family.tree_root = root
    family.save(update_fields=["tree_root"])

    branches = compute_branches(family)

    assert root.id not in branches


def test_compute_branches_color_is_stable_when_a_new_earlier_sorting_child_is_added_later(family):
    # A later-added child named to sort alphabetically before an
    # existing one must not reshuffle the existing child's own branch
    # index (and so its export color) - see compute_branches's own
    # docstring on why this orders by pk, not name.
    root = make_person(family, first_name_en="Root")
    existing_child = make_person(family, first_name_en="Zev", father=root)
    family.tree_root = root
    family.save(update_fields=["tree_root"])
    before = compute_branches(family)
    existing_index = before[existing_child.id]

    make_person(family, first_name_en="Aaron", father=root)
    after = compute_branches(family)

    assert after[existing_child.id] == existing_index


def test_compute_branches_assigns_each_child_its_own_branch(family):
    root = make_person(family, first_name_en="Root")
    child_a = make_person(family, first_name_en="ChildA", father=root)
    child_b = make_person(family, first_name_en="ChildB", father=root)
    family.tree_root = root
    family.save(update_fields=["tree_root"])

    branches = compute_branches(family)

    assert branches[child_a.id] != branches[child_b.id]


def test_compute_branches_assigns_blood_descendants_to_their_ancestors_branch(family):
    root = make_person(family, first_name_en="Root")
    child = make_person(family, first_name_en="Child", father=root)
    grandchild = make_person(family, first_name_en="Grandchild", father=child)
    family.tree_root = root
    family.save(update_fields=["tree_root"])

    branches = compute_branches(family)

    assert branches[grandchild.id] == branches[child.id]


def test_compute_branches_gives_an_untracked_spouse_their_married_in_branch(family):
    root = make_person(family, first_name_en="Root")
    child = make_person(family, first_name_en="Child", father=root, gender=Person.Gender.FEMALE)
    spouse = make_person(family, first_name_en="Spouse", gender=Person.Gender.MALE)
    family.tree_root = root
    family.save(update_fields=["tree_root"])
    Union.objects.create(person_a=child, person_b=spouse, status=Union.Status.MARRIED)

    branches = compute_branches(family)

    assert branches[spouse.id] == branches[child.id]


def test_compute_branches_spouse_inheritance_stops_at_one_hop(family):
    root = make_person(family, first_name_en="Root")
    child = make_person(family, first_name_en="Child", father=root, gender=Person.Gender.FEMALE)
    in_law_a = make_person(family, first_name_en="InLawA", gender=Person.Gender.MALE)
    in_law_b = make_person(family, first_name_en="InLawB", gender=Person.Gender.FEMALE)
    family.tree_root = root
    family.save(update_fields=["tree_root"])
    Union.objects.create(person_a=child, person_b=in_law_a, status=Union.Status.MARRIED)
    # in_law_b has no blood or direct-marriage path to root - only a
    # second marriage hop, through in_law_a, which doesn't count (see
    # compute_branches's own docstring).
    Union.objects.create(person_a=in_law_a, person_b=in_law_b, status=Union.Status.MARRIED)

    branches = compute_branches(family)

    assert in_law_a.id in branches
    assert in_law_b.id not in branches


def test_compute_branches_blood_wins_over_a_spouses_branch(family):
    root = make_person(family, first_name_en="Root")
    child_a = make_person(family, first_name_en="ChildA", father=root, gender=Person.Gender.MALE)
    child_b = make_person(family, first_name_en="ChildB", father=root, gender=Person.Gender.FEMALE)
    grandchild = make_person(family, first_name_en="Grandchild", father=child_a, gender=Person.Gender.MALE)
    Union.objects.create(person_a=grandchild, person_b=child_b, status=Union.Status.MARRIED)
    family.tree_root = root
    family.save(update_fields=["tree_root"])

    branches = compute_branches(family)

    # grandchild is blood-descended from child_a, not child_b, even
    # though married to child_b - blood wins (see compute_branches).
    assert branches[grandchild.id] == branches[child_a.id]


def test_compute_branches_leaves_an_unreachable_person_uncolored(family):
    root = make_person(family, first_name_en="Root")
    unrelated = make_person(family, first_name_en="Unrelated")
    family.tree_root = root
    family.save(update_fields=["tree_root"])

    branches = compute_branches(family)

    assert unrelated.id not in branches


def test_branch_color_cycles_past_the_palette_length():
    assert branch_color(0) == branch_color(len(BRANCH_COLORS))


def test_compute_branches_query_count_does_not_scale_with_generation_depth(family):
    # Two queries total (people, unions), regardless of how many
    # generations deep the tree goes - see compute_branches's own
    # docstring on why this matters for an export someone clicks
    # repeatedly.
    root = make_person(family, first_name_en="Root")
    parent = root
    for i in range(10):
        parent = make_person(family, first_name_en=f"Gen{i}", father=parent)
    family.tree_root = root
    family.save(update_fields=["tree_root"])

    with CaptureQueriesContext(connection) as captured:
        compute_branches(family)

    assert len(captured.captured_queries) == 2


def _root(family):
    root = make_person(family, first_name_en="Root")
    family.tree_root = root
    family.save(update_fields=["tree_root"])
    return root


def test_compute_family_numbers_returns_nothing_without_a_tree_root(family):
    make_person(family, first_name_en="Someone")

    assert compute_family_numbers(family) == {}


def test_compute_family_numbers_numbers_the_tree_root_one(family):
    root = _root(family)

    assert compute_family_numbers(family) == {root.id: "01"}


def test_compute_family_numbers_numbers_descendants_by_path_in_creation_order(family):
    root = _root(family)
    first = make_person(family, first_name_en="Zev", father=root)
    second = make_person(family, first_name_en="Aaron", mother=root)
    grandchild = make_person(family, first_name_en="Grandchild", father=first)

    numbers = compute_family_numbers(family)

    assert numbers[first.id] == "01.01"
    assert numbers[second.id] == "01.02"
    assert numbers[grandchild.id] == "01.01.01"


def test_compute_family_numbers_keeps_an_existing_number_when_a_sibling_is_added_later(family):
    root = _root(family)
    existing = make_person(family, first_name_en="Zev", father=root)
    before = compute_family_numbers(family)[existing.id]

    make_person(family, first_name_en="Aaron", father=root)

    assert compute_family_numbers(family)[existing.id] == before


def test_compute_family_numbers_sorts_as_plain_text_in_tree_order(family):
    # What Excel does on an A-Z sort: a tenth child must land after the
    # second, with each child's own descendants right under them.
    root = _root(family)
    children = [make_person(family, first_name_en=f"Child{n}", father=root) for n in range(11)]
    grandchild = make_person(family, first_name_en="Grandchild", father=children[1])

    numbers = compute_family_numbers(family)

    expected_order = [root.id, children[0].id, children[1].id, grandchild.id, *[c.id for c in children[2:]]]
    assert sorted(numbers, key=numbers.get) == expected_order
    assert numbers[children[10].id] == "01.11"


def test_compute_family_numbers_gives_a_married_in_spouse_their_spouses_number(family):
    root = _root(family)
    child = make_person(family, first_name_en="Child", father=root, gender=Person.Gender.FEMALE)
    spouse = make_person(family, first_name_en="Spouse", gender=Person.Gender.MALE)
    Union.objects.create(person_a=child, person_b=spouse, status=Union.Status.MARRIED)

    numbers = compute_family_numbers(family)

    assert numbers[spouse.id] == numbers[child.id] == "01.01"


def test_compute_family_numbers_gives_the_tree_roots_spouse_the_root_number(family):
    root = _root(family)
    spouse = make_person(family, first_name_en="Spouse")
    Union.objects.create(person_a=root, person_b=spouse, status=Union.Status.MARRIED)

    assert compute_family_numbers(family)[spouse.id] == "01"


def test_compute_family_numbers_does_not_number_a_married_in_spouse_as_a_descendant(family):
    root = _root(family)
    child = make_person(family, first_name_en="Child", father=root, gender=Person.Gender.FEMALE)
    spouse = make_person(family, first_name_en="Spouse", gender=Person.Gender.MALE)
    Union.objects.create(person_a=child, person_b=spouse, status=Union.Status.MARRIED)
    sibling = make_person(family, first_name_en="Sibling", father=root)

    # The in-law takes no slot among root's children.
    assert compute_family_numbers(family)[sibling.id] == "01.02"


def test_compute_family_numbers_leaves_an_unreachable_person_unnumbered(family):
    _root(family)
    unrelated = make_person(family, first_name_en="Unrelated")

    assert unrelated.id not in compute_family_numbers(family)


def test_compute_family_numbers_numbers_a_child_of_two_branches_once(family):
    root = _root(family)
    child_a = make_person(family, first_name_en="ChildA", father=root, gender=Person.Gender.MALE)
    child_b = make_person(family, first_name_en="ChildB", father=root, gender=Person.Gender.FEMALE)
    grandchild = make_person(family, first_name_en="Grandchild", father=child_a, mother=child_b)

    numbers = compute_family_numbers(family)

    assert numbers[grandchild.id] == "01.01.01"


def test_compute_family_numbers_query_count_does_not_scale_with_generation_depth(family):
    root = _root(family)
    parent = root
    for n in range(6):
        parent = make_person(family, first_name_en=f"Gen{n}", father=parent)

    with CaptureQueriesContext(connection) as queries:
        compute_family_numbers(family)

    assert len(queries) == 2
