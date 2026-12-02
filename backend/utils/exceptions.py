"""Custom exceptions for the archive search service (Nomic-embedding backed).

Specific exception types (instead of bare `except Exception` blocks and
ad-hoc error dicts) give callers a documented contract for what can go
wrong, and let the Flask layer translate errors into correct HTTP status
codes in one place instead of guessing at every route.
"""


class AppError(Exception):
    """Base class for all application-specific errors."""


class ValidationError(AppError):
    """Raised when caller-supplied input fails validation."""


class NotFoundError(AppError):
    """Raised when a requested resource does not exist."""


class EmbeddingError(AppError):
    """Raised when an embedding provider fails to produce a vector."""


class EmbeddingServiceUnavailableError(AppError):
    """Raised when an external embedding service (e.g. Ollama) is unreachable."""


class EmptyCollectionError(AppError):
    """Raised when an operation requires data that has not been indexed yet."""


class OcrError(AppError):
    """Raised when an OCR provider fails to produce text from a page image."""


class OcrServiceUnavailableError(AppError):
    """Raised when an external OCR service (e.g. Google Cloud Vision) is unreachable."""
