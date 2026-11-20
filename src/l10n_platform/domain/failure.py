"""Diagnostics suitable for persistence without copying exception payloads."""

import errno
import traceback
from pathlib import Path

_PACKAGE = Path(__file__).resolve().parents[1]
_MESSAGES = {
    "AttributeError": "An object did not expose the expected attribute",
    "IntegrityError": "A database constraint rejected a write",
    "KeyError": "A required mapping entry was missing",
    "OperationalError": "A database operation could not complete",
    "TypeError": "An operation received an incompatible value",
    "UnicodeEncodeError": "Text could not be encoded",
    "UnicodeDecodeError": "Bytes could not be decoded",
    "ValueError": "An operation received an invalid value",
    "ZeroDivisionError": "A division used a zero denominator",
}


def safe_failure(error):
    kind = type(error).__name__
    frames = []
    for frame in traceback.extract_tb(error.__traceback__):
        path = Path(frame.filename)
        if path.is_relative_to(_PACKAGE):
            frames.append(
                {"file": str(path.relative_to(_PACKAGE)), "line": frame.lineno, "call": frame.name}
            )
    # Exception strings and SQL parameters can contain credentials or source text.
    # Report only controlled descriptions plus metadata that does not carry input.
    err_no = error.errno if isinstance(error, OSError) else None
    errno_name = (
        errno.errorcode.get(err_no)
        if isinstance(err_no, int) and not isinstance(err_no, bool)
        else None
    )
    return {
        "type": kind,
        "message": _MESSAGES.get(kind, "An unexpected operation failed"),
        "frames": frames[-8:],
        **({"errno": errno_name} if errno_name is not None else {}),
    }


class UnexpectedBatches(Exception):
    def __init__(self, round_index, failures):
        self.round_index = round_index
        self.failures = failures
        super().__init__("Unexpected translation batch failures")

    def diagnostic(self):
        return {
            "type": type(self).__name__,
            "message": str(self),
            "round": self.round_index,
            "batch_failure_count": len(self.failures),
            "batches": [
                {"batch": index, **safe_failure(error)} for index, error in self.failures[:16]
            ],
        }
