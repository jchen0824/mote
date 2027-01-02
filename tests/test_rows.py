from dataclasses import FrozenInstanceError, asdict, fields
from datetime import UTC, datetime
from types import NoneType
from typing import get_args, get_type_hints

import pytest

from personal_agent import connectors, control, models, plugins, store

TABLES = {
    models.Job: store.jobs,
    models.PausedRun: store.paused_runs,
    models.Approval: store.approvals,
    models.Goal: control.goals,
    models.Grant: control.grants,
    models.JobBinding: control.bindings,
    models.Event: control.events,
    models.Effect: control.effects,
    models.ActionAttempt: control.attempts,
    models.Connector: connectors.connectors,
    models.SkillVersion: plugins.skills,
}


def test_every_row_class_is_checked_against_a_table():
    assert set(TABLES) == set(models.Row.__subclasses__())


@pytest.mark.parametrize("kind", TABLES, ids=lambda kind: kind.__name__)
def test_a_row_class_has_the_columns_of_its_table(kind):
    """The same order too, so the JSON that the CLI prints keeps its shape."""
    hints = get_type_hints(kind)
    assert [(f.name, NoneType in get_args(hints[f.name])) for f in fields(kind)] == [
        (column.name, column.nullable) for column in TABLES[kind].columns
    ]


def test_a_row_is_a_frozen_snapshot_that_ignores_joined_columns():
    values = {"job_id": "job", "goal_id": "goal", "revision": 2}
    binding = models.JobBinding.from_row({**values, "joined": True})
    assert asdict(binding) == values
    with pytest.raises(FrozenInstanceError):
        binding.revision = 3
    with pytest.raises(KeyError):
        models.Grant.from_row({"id": "grant", "created_at": datetime.now(UTC)})
