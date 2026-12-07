"""The hub's one chat-model constructor (`aws_clients.build_chat_model`): a strands
`OpenAIModel` on the catalog row's endpoint (the model gateway) with the hub's key for that
provider. No other way to a model
exists: no AWS model client, no region, no bearer in the environment."""

import inspect

import pytest

from app.services import aws_clients

GLM = "modelgw.glm-5.3"
KIMI = "modelgw.kimi-k3"
SF = "litellm.zai-org/GLM-5.3"
GATEWAY_KEY = "LAUNCHPAD_MODELGW_API_KEY"


class _FakeOpenAIModel:
    def __init__(self, *, client_args=None, **config):
        self.client_args = dict(client_args or {})
        self.config = dict(config)

    def get_config(self):
        return self.config


@pytest.fixture
def fake_openai(monkeypatch):
    import strands.models.openai as openai_models

    monkeypatch.setattr(openai_models, "OpenAIModel", _FakeOpenAIModel)
    monkeypatch.setenv(GATEWAY_KEY, "gateway-api-key")
    aws_clients.invalidate_provider_api_key()
    yield _FakeOpenAIModel
    aws_clients.invalidate_provider_api_key()


def test_a_catalog_model_is_built_on_its_gateway_endpoint_with_the_providers_key(fake_openai):
    model = aws_clients.build_chat_model(GLM, max_tokens=2048, temperature=0.2,
                                         read_timeout_s=77)
    assert isinstance(model, fake_openai)
    assert model.client_args == {"base_url": "https://model-gateway.example/v1",
                                 "api_key": "gateway-api-key", "timeout": 77, "max_retries": 1}
    # the endpoint receives the upstream model name, never the Launchpad id
    assert model.config["model_id"] == "glm-5.3"
    assert model.config["params"] == {"max_tokens": 2048, "temperature": 0.2}
    assert model.config["stream"] is True
    assert "gateway-api-key" not in str(model.config)
    default = aws_clients.build_chat_model(GLM)
    assert isinstance(default, fake_openai) and default.config["params"]["max_tokens"] == 1024


def test_max_tokens_floor_is_the_catalog_minimum(fake_openai):
    from app.schemas.agent import MIN_MODEL_MAX_TOKENS

    model = aws_clients.build_chat_model(KIMI, max_tokens=8)
    assert model.config["params"]["max_tokens"] == MIN_MODEL_MAX_TOKENS


def test_kimi_k3_gets_no_temperature_and_glm_keeps_it(fake_openai):
    """a field the catalog row says the model rejects is dropped, not sent."""
    kimi = aws_clients.build_chat_model(KIMI, max_tokens=512, temperature=0.0)
    assert "temperature" not in kimi.config["params"]
    glm = aws_clients.build_chat_model(GLM, max_tokens=512, temperature=0.0)
    assert glm.config["params"]["temperature"] == 0.0


def test_refuses_models_outside_the_catalog(fake_openai):
    from app.core.errors import AppError

    with pytest.raises(AppError) as exc:
        aws_clients.build_chat_model("global.anthropic.claude-sonnet-5")
    assert exc.value.code == "model.not_allowed" and exc.value.status_code == 422


@pytest.mark.empty_registry
def test_a_fresh_environment_refuses_with_where_to_register_a_model(fake_openai):
    from app.core.errors import AppError

    with pytest.raises(AppError) as exc:
        aws_clients.build_chat_model(GLM)
    assert exc.value.code == "model.none_registered" and exc.value.status_code == 422
    assert "Model Providers" in str(exc.value)


def test_model_id_is_never_defaulted_and_there_is_no_region_or_source_argument():
    sig = inspect.signature(aws_clients.build_chat_model)
    assert sig.parameters["model_id"].default is inspect.Parameter.empty
    assert "region" not in sig.parameters and "model_source" not in sig.parameters


@pytest.mark.litellm
def test_each_provider_is_built_with_its_own_key(fake_openai, monkeypatch):
    monkeypatch.setenv("LAUNCHPAD_LITELLM_API_KEY", "sf-key-SECRET")
    model = aws_clients.build_chat_model(SF, max_tokens=2048, temperature=0.2,
                                         read_timeout_s=77)
    assert model.client_args == {"base_url": "https://api.litellm.example/v1",
                                 "api_key": "sf-key-SECRET", "timeout": 77, "max_retries": 1}
    assert model.config["model_id"] == "zai-org/GLM-5.3"
    # the other provider's model keeps the other provider's key
    assert aws_clients.build_chat_model(GLM).client_args["api_key"] == "gateway-api-key"


@pytest.mark.litellm
def test_missing_provider_key_names_the_variable_and_the_ssm_parameter(fake_openai,
                                                                       monkeypatch):
    """An unconfigured provider is a 422 `model.provider_unconfigured` (the
    console translates it) naming the SSM parameter and the variable — no RuntimeError."""
    from app.core.errors import AppError

    monkeypatch.delenv("LAUNCHPAD_LITELLM_API_KEY", raising=False)
    with pytest.raises(AppError) as exc:
        aws_clients.build_chat_model(SF)
    assert exc.value.code == "model.provider_unconfigured" and exc.value.status_code == 422
    assert "LAUNCHPAD_LITELLM_API_KEY" in str(exc.value)
    assert "launchpad-litellm-t1-api-key" in str(exc.value)
    # the hub builder answers for the hub's own environment: the key present → built
    monkeypatch.setenv("LAUNCHPAD_LITELLM_API_KEY", "k")
    assert isinstance(aws_clients.build_chat_model(SF), fake_openai)
    # a configured provider is unaffected by the other one's missing key
    monkeypatch.delenv("LAUNCHPAD_LITELLM_API_KEY")
    assert isinstance(aws_clients.build_chat_model(GLM), fake_openai)


@pytest.mark.litellm
def test_require_provider_api_key_reads_each_providers_own_variable(fake_openai, monkeypatch):
    assert aws_clients.require_provider_api_key("modelgw") == "gateway-api-key"
    monkeypatch.setenv("LAUNCHPAD_LITELLM_API_KEY", " sf ")
    assert aws_clients.require_provider_api_key("litellm") == "sf"
