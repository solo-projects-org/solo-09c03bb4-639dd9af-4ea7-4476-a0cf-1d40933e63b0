"""领域错误 -> HTTP 状态码映射。"""

from __future__ import annotations


class ApiError(Exception):
    def __init__(self, status_code: int, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}


class NotFoundError(ApiError):
    def __init__(self, what: str, ident: str):
        super().__init__(404, "not_found", f"{what}不存在: {ident}", {"what": what, "id": ident})


class ValidationError(ApiError):
    def __init__(self, message: str, details: dict | None = None):
        super().__init__(400, "validation_error", message, details)


class ConflictError(ApiError):
    def __init__(self, message: str, details: dict | None = None):
        super().__init__(409, "conflict", message, details)
