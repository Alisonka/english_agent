"""The process's logging: the project handler on the root logger, one line per record."""

from __future__ import annotations

import logging
from collections.abc import Iterator

import pytest

from english_agent.config import Settings
from english_agent.logs import configure_logging


@pytest.fixture
def root() -> Iterator[logging.Logger]:
    """The root logger, with its handlers and level put back afterwards (pytest's capture lives there)."""
    logger = logging.getLogger()
    handlers, level = list(logger.handlers), logger.level
    yield logger
    logger.handlers[:] = handlers
    logger.setLevel(level)


def test_a_worker_keeps_only_the_project_handler(root: logging.Logger) -> None:
    foreign = logging.StreamHandler()  # what `taskiq worker` installs before our startup hook runs
    root.addHandler(foreign)

    configure_logging(Settings(_env_file=None))
    assert foreign in root.handlers  # a command-line run leaves the handlers of others alone

    configure_logging(Settings(_env_file=None), exclusive=True)
    assert [type(handler).__name__ for handler in root.handlers] == ["_StderrHandler"]
