"""One error type for the Studio services; the API answers {code, message} with its status."""

from __future__ import annotations


class StudioError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
