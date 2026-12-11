import signal
from unittest.mock import patch

import pytest
from django.conf import settings
from django.utils.module_loading import autodiscover_modules
from redis.exceptions import ConnectionError as RedisConnectionError

from config.celery import ResilientRedBeatScheduler, app
from config.enums import TaskPriority


def _bare_scheduler() -> ResilientRedBeatScheduler:
    """A ResilientRedBeatScheduler with __init__ skipped - it would otherwise try to reach Redis."""
    return object.__new__(ResilientRedBeatScheduler)


def test_tick_passes_through_on_success():
    scheduler = _bare_scheduler()
    with patch("redbeat.schedulers.RedBeatScheduler.tick", return_value=5.0) as mock_tick:
        assert scheduler.tick() == 5.0
    mock_tick.assert_called_once()


def test_tick_retries_and_recovers_from_a_transient_timeout(monkeypatch):
    monkeypatch.setattr("config.celery.time.sleep", lambda seconds: None)
    scheduler = _bare_scheduler()
    attempts = []

    def flaky(*args, **kwargs):
        attempts.append(1)
        if len(attempts) < ResilientRedBeatScheduler.TICK_MAX_ATTEMPTS:
            raise RedisConnectionError("boom")
        return 5.0

    with patch("redbeat.schedulers.RedBeatScheduler.tick", side_effect=flaky):
        assert scheduler.tick() == 5.0
    assert len(attempts) == ResilientRedBeatScheduler.TICK_MAX_ATTEMPTS


def test_tick_kills_the_parent_process_once_retries_are_exhausted(monkeypatch):
    monkeypatch.setattr("config.celery.time.sleep", lambda seconds: None)
    monkeypatch.setattr("config.celery.os.getppid", lambda: 4242)
    killed = {}
    monkeypatch.setattr("config.celery.os.kill", lambda pid, sig: killed.update(pid=pid, sig=sig))
    scheduler = _bare_scheduler()

    with patch("redbeat.schedulers.RedBeatScheduler.tick", side_effect=RedisConnectionError("boom")):
        with pytest.raises(RedisConnectionError):
            scheduler.tick()

    assert killed == {"pid": 4242, "sig": signal.SIGTERM}


def _app_tasks() -> set[str]:
    """Names of every task this project defines (Celery's own `celery.*` builtins excluded)."""
    autodiscover_modules("tasks")
    return {name for name in app.tasks if not name.startswith("celery.")}


def test_every_task_has_an_explicit_queue_route():
    assert sorted(_app_tasks() - settings.CELERY_TASK_ROUTES.keys()) == []


def test_every_queue_route_names_a_registered_task():
    assert sorted(settings.CELERY_TASK_ROUTES.keys() - _app_tasks()) == []


@pytest.mark.parametrize(
    ["task_name", "expected_queue"],
    [
        ["accounts.tasks.send_magic_link_message", TaskPriority.HIGH],
        ["notifications.tasks.send_message", TaskPriority.NORMAL],
        ["family.tasks.send_suggestion_digests", TaskPriority.LOW],
        ["notifications.tasks.compute_occurrences", TaskPriority.LOW],
        ["notifications.tasks.send_due_notifications", TaskPriority.LOW],
        ["notifications.tasks.send_due_broadcasts", TaskPriority.LOW],
    ],
    ids=[
        "magic link sign-in is high priority",
        "a notification send is normal priority",
        "suggestion digests are low priority",
        "the occurrence sweep is low priority",
        "the due-notifications sweep is low priority",
        "the due-broadcasts sweep is low priority",
    ],
)
def test_task_dispatches_on_its_priority_queue(task_name, expected_queue):
    assert app.amqp.router.route({}, task_name)["queue"].name == expected_queue
