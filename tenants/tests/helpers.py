from django.utils import timezone

from accounts.models import Account
from tenants.models import Family, FamilyMembership


def make_member(family: Family, role: str) -> Account:
    """Creates an account that belongs to `family` with the given role."""
    account = Account.objects.create_user(email=f"{role}@example.com")
    FamilyMembership.objects.create(account=account, family=family, role=role)
    return account


def login_as(client, account: Account, family: Family) -> None:
    """Signs `account` in and makes `family` the client's active workspace.

    Also marks the account as already "recently seen", which keeps a test's
    query/outbox capture from picking up TrackLastSeenMiddleware's own
    one-time update (see that class's docstring).
    """
    client.force_login(account)
    session = client.session
    session["family_id"] = family.id
    session.save()
    Account.objects.filter(pk=account.pk).update(last_seen_at=timezone.now())
