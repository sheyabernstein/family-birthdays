from accounts.models import Account
from tenants.models import Family, FamilyMembership


def member(family: Family, email: str = "member@example.com") -> Account:
    """Creates a plain MEMBER-role account in `family`."""
    account = Account.objects.create_user(email=email)
    FamilyMembership.objects.create(account=account, family=family, role=FamilyMembership.Role.MEMBER)
    return account
