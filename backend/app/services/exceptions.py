from __future__ import annotations


class ServiceError(Exception):
    """Base exception for application service layer failures."""


class NotFoundError(ServiceError):
    """Raised when a requested database entity does not exist."""


class ConflictError(ServiceError):
    """Raised when an operation violates lifecycle state or scheduling invariants."""


class ValidationError(ServiceError):
    """Raised when input dates, staff roles, or swap parameters are invalid."""