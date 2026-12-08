"""Tests for Quiet Hours policy, event delivery decisions, and ProtocolManager."""

from datetime import time

import pytest

from neo_core.core.protocols import (
    ConfirmationRequiredError,
    DeliveryAction,
    EventSeverity,
    ProtocolManager,
    decide_event_delivery,
    is_quiet_time,
)


def test_is_quiet_time_midnight_wraparound() -> None:
    start = time(23, 30)
    end = time(7, 30)

    assert is_quiet_time(time(23, 30), start, end) is True
    assert is_quiet_time(time(2, 15), start, end) is True
    assert is_quiet_time(time(7, 29), start, end) is True
    assert is_quiet_time(time(7, 30), start, end) is False
    assert is_quiet_time(time(15, 0), start, end) is False


def test_is_quiet_time_same_day_and_disabled() -> None:
    assert is_quiet_time(time(3, 0), time(1, 0), time(6, 0)) is True
    assert is_quiet_time(time(7, 0), time(1, 0), time(6, 0)) is False
    assert is_quiet_time(time(12, 0), time(0, 0), time(0, 0)) is False


def test_event_delivery_respects_quiet_hours() -> None:
    assert (
        decide_event_delivery(EventSeverity.HIGH, is_quiet=True)
        == DeliveryAction.QUEUED_FOR_MORNING
    )
    assert (
        decide_event_delivery(EventSeverity.CRITICAL, is_quiet=True)
        == DeliveryAction.QUEUED_FOR_MORNING
    )
    assert (
        decide_event_delivery(
            EventSeverity.CRITICAL, is_quiet=True, emergency_override=True
        )
        == DeliveryAction.IMMEDIATE
    )
    assert (
        decide_event_delivery(EventSeverity.CRITICAL, is_quiet=True, user_away=True)
        == DeliveryAction.IMMEDIATE
    )
    assert (
        decide_event_delivery(EventSeverity.INFO, is_quiet=False)
        == DeliveryAction.SILENT_LOG
    )
    assert (
        decide_event_delivery(EventSeverity.WARNING, is_quiet=False)
        == DeliveryAction.IMMEDIATE
    )


def test_protocol_manager_confirmation_and_overrides() -> None:
    pm = ProtocolManager()
    assert pm.active_protocol == "standard"

    pm.activate("sleep_mode")
    assert pm.effective_quiet_hours(time(14, 0), time(23, 30), time(7, 30)) is True

    pm.activate("away_guard")
    assert pm.effective_quiet_hours(time(2, 0), time(23, 30), time(7, 30)) is False

    with pytest.raises(ConfirmationRequiredError):
        pm.activate("clean_slate", confirmed=False)

    spec = pm.activate("clean_slate", confirmed=True)
    assert spec.name == "clean_slate"

    with pytest.raises(KeyError):
        pm.activate("nonexistent")
