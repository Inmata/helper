"""A local, non-platform address for ONE physical piece of a frozen reply."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from uuid import uuid4


class PreviousPiecePending(RuntimeError):
    """No backend call yet: preceding local ledger update has not committed."""


@dataclass(frozen=True)
class Piece:
    operation: str
    ordinal: int
    retry: bool = False
    recovery: bool = False

    @classmethod
    def first(cls):
        return cls(uuid4().hex, 0)


CURRENT_PIECE = ContextVar("reply_piece", default=None)


def scoped_entry(function):
    @wraps(function)
    def run(*a, **kw):
        with piece_scope(CURRENT_PIECE.get() or Piece.first()):
            return function(*a, **kw)
    return run


@contextmanager
def piece_scope(piece):
    token = CURRENT_PIECE.set(piece)
    try:
        yield
    finally:
        CURRENT_PIECE.reset(token)

