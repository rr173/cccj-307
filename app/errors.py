"""Exception types shared by the store and the service layer."""


class DomainError(Exception):
    """A request that is structurally well-formed but violates a domain rule."""


class ConflictError(Exception):
    """Optimistic-concurrency failure: the base version is no longer head."""

    def __init__(self, expected: int, actual: int):
        super().__init__(f"expected version {expected} but head is {actual}")
        self.expected = expected
        self.actual = actual
