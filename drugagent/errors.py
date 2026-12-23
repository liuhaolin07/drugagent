"""Typed domain errors safe to surface at HTTP, SSE, and CLI boundaries."""


class DrugAgentError(RuntimeError):
    """Base error with a machine-readable error code."""

    code: str = "analysis_failed"

    def __init__(self, message: str, *, code: str | None = None):
        super().__init__(message)
        if code is not None:
            self.code = code


class MissingProviderError(DrugAgentError):
    code = "missing_provider"

    def __init__(self, message: str | None = None):
        super().__init__(
            message
            or "请在环境变量或项目 .env 中配置任意 OpenAI 兼容模型（如 GLM_API_KEY、DEEPSEEK_API_KEY、OPENAI_API_KEY 或 DRUGAGENT_LLM_BASE_URL），再启动分析。"
        )


class ProviderError(DrugAgentError):
    code = "provider_unavailable"


class DataSourceError(DrugAgentError):
    code = "data_source_unavailable"


class InputValidationError(DrugAgentError):
    code = "invalid_input"
