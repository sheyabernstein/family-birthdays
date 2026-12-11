from family.models import Person
from tenants.models import Family


def make_person(family: Family, **kwargs) -> Person:
    """Creates a Person in `family`, defaulting to a placeholder Hebrew first name."""
    kwargs.setdefault("first_name_he", "פלוני")
    return Person.objects.create(family=family, **kwargs)
