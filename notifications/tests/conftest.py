import pytest

from notifications.models import EventType


@pytest.fixture
def birthday_event_type():
    return EventType.objects.get(family=None, code=EventType.BuiltinCode.BIRTHDAY)


@pytest.fixture
def yahrzeit_event_type():
    return EventType.objects.get(family=None, code=EventType.BuiltinCode.YAHRZEIT)
