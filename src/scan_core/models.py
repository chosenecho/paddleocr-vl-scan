"""Shared values for the scanning runtime."""
from dataclasses import dataclass

FORCED_DISABLED_OPTIONS = {
    "useChartRecognition": False,
    "prettifyMarkdown": False,
    "showFormulaNumber": False,
}


@dataclass(frozen=True)
class RunClaim:
    run_id: str
    book_id: int
    owner_token: str
    mode: str
    source_fingerprint: str
    config_fingerprint: str


class LeaseLostError(RuntimeError):
    """The run no longer owns its book or its input changed."""


class BookBusyError(RuntimeError):
    """A different live owner is already processing this book."""
