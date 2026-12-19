import pytest

from colab_worker.models import ColabError, State
from colab_worker.state_machine import StateMachine
from tests.conftest import run


def test_state_machine_legal_transitions():
    sm = StateMachine()

    async def scenario():
        await sm.transition(State.STARTING)
        await sm.transition(State.READY)
        await sm.transition(State.BUSY)
        await sm.transition(State.READY)
        await sm.transition(State.STOPPING)
        await sm.transition(State.STOPPED)

    run(scenario())
    assert sm.state == State.STOPPED
    assert len(sm.history) == 6


def test_state_machine_illegal_transition():
    sm = StateMachine(State.STOPPED)

    async def scenario():
        with pytest.raises(ColabError):
            await sm.transition(State.READY)

    run(scenario())
    assert sm.state == State.STOPPED


def test_state_machine_error_rebuild_path():
    sm = StateMachine(State.READY)

    async def scenario():
        await sm.transition(State.ERROR)
        await sm.transition(State.STARTING)
        await sm.transition(State.READY)

    run(scenario())
    assert sm.state == State.READY
