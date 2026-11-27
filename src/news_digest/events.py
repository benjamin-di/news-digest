"""Small standard-logging adapter for the preserved editorial events."""

import time
from contextlib import contextmanager


def event(logger, name, **fields):
    logger.info(name, extra={"extras": fields})


@contextmanager
def step(logger, name, **fields):
    started = time.monotonic()
    event(logger, name + ".start", **fields)
    try:
        yield
    finally:
        event(logger, name + ".end", elapsed_seconds=time.monotonic() - started)
