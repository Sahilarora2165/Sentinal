from app.core.exception.base_exception import SentinelException


class LLMInitializationError(SentinelException):
    def __init__(
        self, message: str = "Failed to initialize LLM", details: str | None = None
    ):
        super().__init__(
            message, code="LLM_INITIALIZATION_ERROR", status_code=503, details=details
        )


class LLMInvocationError(SentinelException):
    def __init__(
        self, message: str = "LLM invocation failed", details: str | None = None
    ):
        super().__init__(
            message, code="LLM_INVOCATION_ERROR", status_code=502, details=details
        )


class LLMTransientError(LLMInvocationError):
    pass


class LLMResponseValidationError(SentinelException):
    def __init__(self, message: str = "Invalid structured LLM response"):
        super().__init__(message, code="LLM_RESPONSE_VALIDATION_ERROR", status_code=502)


class EmbeddingServiceError(SentinelException):
    def __init__(
        self, message: str = "Embedding service error", details: str | None = None
    ):
        super().__init__(
            message, code="EMBEDDING_ERROR", status_code=503, details=details
        )


class PromptFetchError(SentinelException):
    def __init__(
        self, message: str = "Failed to fetch prompt", details: str | None = None
    ):
        super().__init__(
            message, code="PROMPT_FETCH_ERROR", status_code=503, details=details
        )


class LLMBudgetError(SentinelException):
    def __init__(self, message: str):
        super().__init__(message, code="LLM_BUDGET_ERROR", status_code=503)


class AnalysisTimeout(LLMBudgetError):
    pass


class LLMQuotaError(SentinelException):
    def __init__(self, retry_at: float, *, provider_attempt: bool = False):
        self.retry_at = retry_at
        self.provider_attempt = provider_attempt
        self.retry_pending = False
        super().__init__(
            "Gemini request quota is paused",
            code="LLM_QUOTA_PAUSED",
            status_code=429,
        )


class LLMInputError(SentinelException):
    def __init__(self):
        super().__init__(
            "Gemini input exceeds the configured token budget",
            code="LLM_INPUT_TOO_LARGE",
            status_code=422,
        )
