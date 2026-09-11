"""Public exception types for CDP automation."""


class CDPError(Exception):
    """An error returned by Chrome DevTools Protocol."""

    def __init__(self, message: str, *, code: int | None = None, method: str | None = None) -> None:
        self.code = code
        self.message = message
        self.method = method
        details = f" [{method}]" if method else ""
        if code is not None:
            details += f" (code {code})"
        super().__init__(f"{message}{details}")


class CDPConnectionError(CDPError):
    """The CDP transport is unavailable."""


class CDPTimeoutError(CDPError):
    """A CDP command or high-level operation timed out."""


class TargetClosedError(CDPError):
    """The target or its session was closed."""


class ElementNotFoundError(CDPTimeoutError):
    """An element was not found before the timeout."""


class StrictModeViolationError(CDPError):
    """A strict locator operation matched more than one element."""


class StaleElementError(CDPError):
    """A remote element no longer belongs to the current document."""


class NavigationError(CDPError):
    """Navigation failed."""
