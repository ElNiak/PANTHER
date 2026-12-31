"""log_omega_config_summary reads a pydantic config through model_dump().

The execution and network environments log their test and global configs, both
pydantic models, through ``log_omega_config_summary``. Pydantic 2 deprecates
``.dict()`` with ``PydanticDeprecatedSince20``; read through ``model_dump()``,
a model gives the same summary and no such warning, so a run that turns
deprecation warnings into errors still logs the summary instead of
``<summarization failed: ...>``. An OmegaConf ``DictConfig`` and a plain dict
are summarized as before.
"""

import logging
import uuid
import warnings

import pytest
from omegaconf import OmegaConf
from pydantic import PydanticDeprecatedSince20

from panther.config.core.models.experiment import TestConfig
from panther.config.core.models.global_config import GlobalConfig
from panther.core.utils import ConfigSummarizer, log_omega_config_summary


class _LineCollector(logging.Handler):
    """Keep every formatted message a logger emits."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


@pytest.fixture
def summary_logger():
    """Return a DEBUG logger and the list of the lines it emits."""
    logger = logging.getLogger(f"config_summary_check.{uuid.uuid4().hex}")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    collector = _LineCollector()
    logger.addHandler(collector)
    yield logger, collector.lines
    logger.removeHandler(collector)


def _test_config():
    return TestConfig(
        name="model_dump_probe",
        network_environment={"type": "docker_compose"},
        services={
            "server": {
                "name": "server",
                "implementation": {"name": "picoquic", "type": "iut"},
                "protocol": {"name": "quic", "role": "server"},
            }
        },
    )


MODELS = [
    pytest.param("Global Config", GlobalConfig, id="global_config"),
    pytest.param("Test Config", _test_config, id="test_config"),
]


@pytest.mark.parametrize("config_name, make_model", MODELS)
def test_model_summary_survives_deprecation_warnings_as_errors(
    summary_logger, config_name, make_model
):
    """With the pydantic 2 deprecation as an error, the summary is still logged."""
    logger, lines = summary_logger
    model = make_model()
    expected = ConfigSummarizer.summarize(model.model_dump(), max_depth=3)

    with warnings.catch_warnings():
        warnings.simplefilter("error", PydanticDeprecatedSince20)
        log_omega_config_summary(logger, config_name, model)

    assert lines == [f"{config_name}: {expected}"]
    assert expected.startswith("Config: ")


@pytest.mark.parametrize("config_name, make_model", MODELS)
def test_model_summary_emits_no_pydantic_deprecation(
    summary_logger, config_name, make_model
):
    """Summarizing a model raises no PydanticDeprecatedSince20 warning."""
    logger, lines = summary_logger
    model = make_model()

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        log_omega_config_summary(logger, config_name, model)

    assert len(lines) == 1
    assert not [w for w in caught if issubclass(w.category, PydanticDeprecatedSince20)]


def test_dictconfig_and_plain_dict_are_summarized_as_before(summary_logger):
    """The DictConfig branch and the plain-dict branch keep their summaries."""
    logger, lines = summary_logger
    data = {"name": "probe", "timeout": 120, "nested": {"retries": 5}}
    expected = ConfigSummarizer.summarize(data, max_depth=3)

    log_omega_config_summary(logger, "Dict Config", OmegaConf.create(data))
    log_omega_config_summary(logger, "Plain Config", data)

    assert lines == [f"Dict Config: {expected}", f"Plain Config: {expected}"]
    assert expected == "Config: name=probe, timeout=120, nested(retries=5)"
