from __future__ import annotations

from collections.abc import Callable
from enum import StrEnum
from threading import Lock

from langchain.chat_models import init_chat_model
from langchain_core.language_models.chat_models import BaseChatModel

from backend.core.errors import AppError, ErrorCode
from backend.core.settings import ModelSettings, get_settings


class ModelRole(StrEnum):
    ANSWER = "answer"
    FAST = "fast"
    GRADER = "grader"


class ModelRegistry:
    """从服务启动时的配置按需创建客户端。同名模型在不同任务中使用各自的温度。"""

    def __init__(
        self,
        settings: ModelSettings | None = None,
        *,
        initializer: Callable[..., BaseChatModel] = init_chat_model,
    ) -> None:
        self._settings = settings or get_settings().models
        self._initializer = initializer
        self._models: dict[ModelRole, BaseChatModel] = {}
        self._lock = Lock()

    def get(self, role: ModelRole | str) -> BaseChatModel:
        role = ModelRole(role)
        with self._lock:
            if role not in self._models:
                self._models[role] = self._create(role)
            return self._models[role]

    def _create(self, role: ModelRole) -> BaseChatModel:
        settings = self._settings
        name, temperature = {
            ModelRole.ANSWER: (settings.answer_model, 0.3),
            ModelRole.FAST: (settings.fast_model, 0.2),
            ModelRole.GRADER: (settings.grade_model, 0.0),
        }[role]
        api_key = settings.api_key.get_secret_value().strip()
        if not api_key:
            raise AppError(
                ErrorCode.MODEL_UNAVAILABLE,
                "服务端尚未配置模型 API Key",
                status_code=503,
                category="model",
                stage="credential",
            )
        options = {}
        if settings.base_url.rstrip(
            "/"
        ) == "https://discovery-api.intern-ai.org.cn/v1" and name.startswith(
            "deepseek-v4.1-flash"
        ):
            options["extra_body"] = {"thinking": {"type": "disabled"}}
        return self._initializer(
            model=name,
            model_provider="openai",
            api_key=api_key,
            base_url=settings.base_url or None,
            temperature=temperature,
            stream_usage=True,
            max_retries=0,
            timeout=settings.timeout_seconds,
            **options,
        )


model_registry = ModelRegistry()
