"""Shared error types for Switcher MCP tools."""


class RequiredParameterError(ValueError):
    """Raised when a required tool parameter is missing or empty."""

    def __init__(self, parameter: str) -> None:
        super().__init__(f'{parameter} is required.')
        self.parameter = parameter
