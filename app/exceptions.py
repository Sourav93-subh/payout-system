class DomainError(Exception):
    """Base class for all business-rule violations. Mapped to HTTP 4xx."""
    status_code = 400


class NotFoundError(DomainError):
    status_code = 404


class SaleNotFound(NotFoundError):
    pass


class UserNotFound(NotFoundError):
    pass


class WithdrawalNotFound(NotFoundError):
    pass


class AlreadyReconciled(DomainError):
    pass


class InvalidReconciliationStatus(DomainError):
    pass


class InsufficientBalance(DomainError):
    pass


class WithdrawalCooldownActive(DomainError):
    status_code = 429

    def __init__(self, retry_after_seconds: float):
        self.retry_after_seconds = retry_after_seconds
        super().__init__(
            f"Only one withdrawal is allowed every 24 hours. "
            f"Retry after {retry_after_seconds:.0f} seconds."
        )


class InvalidWithdrawalStatusTransition(DomainError):
    pass