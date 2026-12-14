from pathlib import Path

import pytest
from dotenv import dotenv_values

from backend.core.settings import EmbeddingSettings, ModelSettings, RerankSettings


@pytest.mark.parametrize("value", [None, "", "  "])
def test_optional_roles_follow_the_answer_model(monkeypatch, value):
    monkeypatch.setenv("MODEL", "  chat  ")
    for name in ("FAST_MODEL", "GRADE_MODEL", "SYSTEM_ONE_MODEL"):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)

    settings = ModelSettings(_env_file=None)
    assert (
        settings.answer_model == settings.fast_model == settings.grade_model == "chat"
    )
    assert settings.system_one_model == ""


def test_explicit_models_are_independent():
    settings = ModelSettings(
        _env_file=None,
        MODEL="chat",
        FAST_MODEL="  planner ",
        GRADE_MODEL="reviewer",
        SYSTEM_ONE_MODEL=" decider ",
    )
    assert settings.fast_model == "planner"
    assert settings.grade_model == "reviewer"
    assert settings.system_one_model == "decider"


def test_example_does_not_choose_remote_models_or_disable_local_embedding(monkeypatch):
    example = Path(__file__).parents[1] / ".env.example"
    env = dotenv_values(example)
    for name in (
        "MODEL",
        "FAST_MODEL",
        "GRADE_MODEL",
        "SYSTEM_ONE_MODEL",
        "RERANK_MODEL",
        "EMBEDDING_MODEL",
    ):
        assert env[name] == ""
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MODEL", "one-model")
    models = ModelSettings(_env_file=example)
    assert models.fast_model == models.grade_model == "one-model"
    assert not models.system_one_model
    assert not RerankSettings(_env_file=example).model
    embedding = EmbeddingSettings(_env_file=example)
    assert embedding.model == "ibm-granite/granite-embedding-97m-multilingual-r2"
    assert embedding.dimension == 384


def test_only_chat_model_in_environment_does_not_replace_embedding_or_reranker(
    monkeypatch,
):
    monkeypatch.setenv("MODEL", "chat")
    monkeypatch.delenv("EMBEDDING_MODEL", raising=False)
    monkeypatch.delenv("RERANK_MODEL", raising=False)
    assert EmbeddingSettings(_env_file=None).model.startswith("ibm-granite/")
    assert not RerankSettings(_env_file=None).model
    monkeypatch.setenv("EMBEDDING_MODEL", "embedding")
    monkeypatch.setenv("RERANK_MODEL", "rerank")
    assert EmbeddingSettings(_env_file=None).model == "embedding"
    assert RerankSettings(_env_file=None).model == "rerank"


def test_configuration_does_not_create_http_routes_or_tables():
    from backend.app import create_app
    from backend.db.models import Base, Run

    assert not any(
        path.startswith("/v1/models") for path in create_app().openapi()["paths"]
    )
    assert not ({"model_profiles", "model_assignments"} & set(Base.metadata.tables))
    assert not any(c.name.startswith("model_") for c in Run.__table__.columns)
