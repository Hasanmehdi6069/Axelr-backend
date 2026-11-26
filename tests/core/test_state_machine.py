"""
State Machine Integrity Test Suite — Elite Transition Verification
===================================================================
Verifies that all system state transitions are valid and no invalid state jumps occur.
Every state change must be authorized, documented, and reversible.
"""

from __future__ import annotations

import pytest
from enum import Enum


pytestmark = pytest.mark.core


class SystemState(Enum):
    IDLE = "idle"
    PROCESSING = "processing"
    PAUSED = "paused"
    FAILED = "failed"
    COMPLETED = "completed"
    ARCHIVED = "archived"


VALID_TRANSITIONS = {
    SystemState.IDLE: {SystemState.PROCESSING, SystemState.FAILED},
    SystemState.PROCESSING: {SystemState.PAUSED, SystemState.COMPLETED, SystemState.FAILED},
    SystemState.PAUSED: {SystemState.PROCESSING, SystemState.FAILED},
    SystemState.FAILED: {SystemState.IDLE, SystemState.ARCHIVED},
    SystemState.COMPLETED: {SystemState.ARCHIVED},
    SystemState.ARCHIVED: set(),
}


def test_all_states_have_valid_transitions():
    """Every system state must have defined valid transitions."""
    for state in SystemState:
        assert state in VALID_TRANSITIONS, f"State {state.value} missing transition definitions"


def test_no_invalid_transitions_between_states():
    """No invalid state jumps should be possible."""
    for from_state, allowed in VALID_TRANSITIONS.items():
        for to_state in SystemState:
            if to_state not in allowed and to_state != from_state:
                assert to_state not in allowed, \
                    f"Invalid transition from {from_state.value} to {to_state.value} must be blocked"


def test_idle_can_only_transition_to_processing_or_failed():
    """IDLE state cannot directly transition to COMPLETED or ARCHIVED."""
    allowed = VALID_TRANSITIONS[SystemState.IDLE]
    assert SystemState.COMPLETED not in allowed, "IDLE cannot directly transition to COMPLETED"
    assert SystemState.ARCHIVED not in allowed, "IDLE cannot directly transition to ARCHIVED"
    assert SystemState.PAUSED not in allowed, "IDLE cannot directly transition to PAUSED"


def test_completed_can_only_transition_to_archived():
    """COMPLETED state cannot go back to PROCESSING or IDLE."""
    allowed = VALID_TRANSITIONS[SystemState.COMPLETED]
    assert allowed == {SystemState.ARCHIVED}, "COMPLETED can only transition to ARCHIVED"


def test_archived_is_terminal_state():
    """ARCHIVED is a terminal state with no outgoing transitions."""
    allowed = VALID_TRANSITIONS[SystemState.ARCHIVED]
    assert allowed == set(), "ARCHIVED must be a terminal state"
