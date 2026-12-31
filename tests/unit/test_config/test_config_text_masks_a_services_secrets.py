"""A config's own text masks the secrets in a service's environment.

``str`` and ``repr`` of a loaded TestConfig, of its ServiceConfig and of a test
case that holds it (the text the DEBUG lines print when a test case is created
and when a plugin is built in its context) mask the value of each sensitive
environment key and keep the other values. ``model_dump`` keeps every value,
so the saved run configuration and the containers still get them.

The masking also reaches a plugin's typed version (a plain pydantic model, not
a config) and the tuples, sets, frozensets and other mappings a config holds,
an OmegaConf DictConfig unresolved; a plain model with nothing to mask prints
the text pydantic gives it. A container that holds itself prints as Python
prints it.
"""

from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Dict

import pytest
import yaml
from omegaconf import OmegaConf
from pydantic import BaseModel, ConfigDict, Field

from panther.config import ConfigurationManager
from panther.config.core.base import BaseConfig
from panther.config.core.models.experiment import TestConfig as PantherTestConfig
from panther.config.core.models.service import ServiceConfig, VersionBase
from panther.config.core.utils.sensitive_keys import mask_sensitive
from panther.core.test_cases.test_case_impl import TestCase as PantherTestCase

MINIMAL_CONFIG = (
    Path(__file__).resolve().parents[3]
    / "experiment-config"
    / "base"
    / "experiment_config_example_minimal.yaml"
)
SECRETS = {
    "SECRET_KEY": "canary-sk-c",
    "API_TOKEN": "canary-tk-b",
    "DB_PASSWORD": "canary-pw-a",
}
READABLE_VALUE = "rlog-visible"
SERVICE = "picoquic_client"


@pytest.fixture
def test_config(tmp_path):
    """Load the minimal config with secrets in its client's environment."""
    data = yaml.safe_load(MINIMAL_CONFIG.read_text())
    data["tests"][0]["services"][SERVICE]["environment"] = {
        **SECRETS,
        "RUST_LOG": READABLE_VALUE,
    }
    path = tmp_path / "experiment.yaml"
    path.write_text(yaml.safe_dump(data))
    _, experiment = ConfigurationManager().load_full_config(str(path))
    return experiment.tests[0]


def _texts(obj):
    return [str(obj), repr(obj), f"{obj}", "%s" % (obj,)]


def test_a_test_configs_text_masks_its_services_secrets(test_config):
    """No text of the TestConfig holds a secret; the readable value is there."""
    for text in _texts(test_config):
        assert not [value for value in SECRETS.values() if value in text]
        assert READABLE_VALUE in text


def test_a_configs_text_hides_a_password_typed_in_an_address(test_config):
    """The text shows the address's host only; the dump keeps the whole address."""
    service = test_config.services[SERVICE]
    service.environment = {"DSN": "pg://admin:canary-typed@db/x"}

    for text in _texts(service):
        assert "canary-typed" not in text
        assert "pg://<REDACTED>@db/x" in text
    assert service.model_dump()["environment"]["DSN"] == "pg://admin:canary-typed@db/x"


def test_a_service_configs_text_masks_its_secrets(test_config):
    """No text of the ServiceConfig holds a secret; the readable value is there."""
    service = test_config.services[SERVICE]

    for text in _texts(service):
        assert not [value for value in SECRETS.values() if value in text]
        assert READABLE_VALUE in text


def test_a_test_cases_text_masks_its_services_secrets(test_config, tmp_path):
    """The text of a test case holding the config holds no secret."""
    test_case = PantherTestCase.__new__(PantherTestCase)
    test_case.test_config = test_config
    test_case.services = test_config.services
    test_case.test_experiment_dir = str(tmp_path)

    text = str(test_case)

    assert SERVICE in text
    assert not [value for value in SECRETS.values() if value in text]
    assert READABLE_VALUE in text


def test_the_dump_keeps_every_value(test_config):
    """After the config's text was made, its dump still holds the secrets."""
    str(test_config)
    repr(test_config.services[SERVICE])

    environment = test_config.model_dump()["services"][SERVICE]["environment"]

    assert environment == {**SECRETS, "RUST_LOG": READABLE_VALUE}
    assert test_config.services[SERVICE].environment["DB_PASSWORD"] == "canary-pw-a"


VERSION_SECRET = "canary-version-pw"
NESTED_SECRET = "canary-nested-tk"


class EnvVersion(VersionBase):
    """A plugin's typed version that carries an environment, as Ivy's does."""

    env: Dict[str, str] = Field(default_factory=dict)


class VersionedService(ServiceConfig):
    """A plugin's service config, whose version is typed."""

    version: EnvVersion = Field(default_factory=EnvVersion)


class Login(BaseModel):
    """A plain, hashable model with a sensitive field."""

    model_config = ConfigDict(frozen=True)

    user: str
    password: str


def _service(**fields):
    return VersionedService(
        implementation={"name": "picoquic", "type": "iut"},
        protocol={"name": "quic", "role": "server"},
        **fields,
    )


def test_a_typed_versions_environment_is_masked():
    """The env of a service's typed version prints masked in the config texts."""
    service = _service(
        version=EnvVersion(
            env={"DB_PASSWORD": VERSION_SECRET, "RUST_LOG": READABLE_VALUE}
        )
    )
    test_config = PantherTestConfig(
        name="versioned",
        network_environment={"type": "docker_compose"},
        services={"server": service},
    )

    for obj in (service, test_config):
        for text in _texts(obj):
            assert VERSION_SECRET not in text
            assert "EnvVersion(" in text
            assert "'DB_PASSWORD': '<REDACTED>'" in text
            assert f"'RUST_LOG': '{READABLE_VALUE}'" in text


def test_a_typed_version_with_nothing_to_mask_prints_as_pydantic_prints_it():
    """A plain model's masked text is pydantic's own when nothing is sensitive."""
    version = EnvVersion(version="v1", env={"RUST_LOG": READABLE_VALUE})
    service = _service(version=version)

    assert f"version={version!r}" in str(service)
    assert repr(mask_sensitive(version)) == repr(version)
    assert str(mask_sensitive(version)) == str(version)


def test_tuples_sets_and_other_mappings_are_masked():
    """A secret inside a tuple, a set, a frozenset or a mapping is masked."""
    login = Login(user="alice", password=NESTED_SECRET)
    service = _service(
        pairs=({"API_TOKEN": NESTED_SECRET}, "plain"),
        logins={login},
        frozen_logins=frozenset({login}),
        headers=MappingProxyType({"API_TOKEN": NESTED_SECRET, "MODE": "plain"}),
    )

    text = str(service)

    assert NESTED_SECRET not in text
    assert NESTED_SECRET not in repr(service)
    assert "pairs=({'API_TOKEN': '<TOKEN>'}, 'plain')" in text
    assert "logins={Login(user='alice', password='<REDACTED>')}" in text
    assert "frozen_logins=frozenset({Login(user='alice', password='<REDACTED>')})" in (
        text
    )
    assert "headers={'API_TOKEN': '<TOKEN>', 'MODE': 'plain'}" in text


@pytest.mark.parametrize(
    "value, kind",
    [
        (({"token": NESTED_SECRET},), tuple),
        ({Login(user="alice", password=NESTED_SECRET)}, set),
        (frozenset({Login(user="alice", password=NESTED_SECRET)}), frozenset),
        (MappingProxyType({"token": NESTED_SECRET}), dict),
        ([{"token": NESTED_SECRET}], list),
    ],
    ids=["tuple", "set", "frozenset", "mapping", "list"],
)
def test_a_masked_container_keeps_its_built_in_type(value, kind):
    """Tuples, sets and frozensets stay so; another mapping becomes a dict."""
    masked = mask_sensitive(value)

    assert type(masked) is kind
    assert NESTED_SECRET not in repr(masked)


class FrozenMapping(Mapping):
    """A hashable mapping, which a set can hold."""

    def __init__(self, data):
        """Keep a copy of the data."""
        self._data = dict(data)

    def __getitem__(self, key):
        """Return the value of a key."""
        return self._data[key]

    def __iter__(self):
        """Iterate over the keys."""
        return iter(self._data)

    def __len__(self):
        """Return the number of keys."""
        return len(self._data)

    def __hash__(self):
        """Hash the items."""
        return hash(tuple(sorted(self._data.items())))


def test_a_mapping_inside_a_set_is_masked_without_raising():
    """A set's mapping member is masked and shown by its text."""
    config = BaseConfig(extra={FrozenMapping({"API_TOKEN": NESTED_SECRET})})

    assert str(config) == "extra={{'API_TOKEN': '<TOKEN>'}}"


def test_an_omegaconf_mapping_is_masked_unresolved():
    """A DictConfig prints its unresolved text, masked; a missing value never raises."""
    config = BaseConfig(
        extra=OmegaConf.create(
            {
                "API_TOKEN": NESTED_SECRET,
                "required": "???",
                "copy": "${required}",
                "elsewhere": "${nowhere}",
            }
        )
    )

    assert str(config) == (
        "extra={'API_TOKEN': '<TOKEN>', 'required': '???', "
        "'copy': '${required}', 'elsewhere': '${nowhere}'}"
    )


def test_a_set_of_rebuilt_members_prints_the_same_text_each_time():
    """A set of tuples or of plain models prints one text from call to call."""
    config = BaseConfig(
        pairs={("b", 2), ("a", 1), ("c", 3), ("d", 4), ("e", 5), ("f", 6)},
        logins={Login(user=user, password=NESTED_SECRET) for user in "abcdefgh"},
    )

    texts = {str(config) for _ in range(20)}

    assert len(texts) == 1
    assert NESTED_SECRET not in texts.pop()


def test_two_set_members_with_the_same_masked_text_stay_two():
    """Members that differ only in a masked value are both shown."""
    config = BaseConfig(
        logins={
            Login(user="alice", password="one"),
            Login(user="alice", password="two"),
        }
    )

    assert str(config).count("Login(user='alice', password='<REDACTED>')") == 2


class OwnRepr(BaseModel):
    """A plain model whose repr hides a field the key rule does not catch."""

    note: str = "shown"
    blob: str = NESTED_SECRET

    def __repr__(self):
        """Hide the blob field."""
        return "OwnRepr(<hidden>)"


class OwnStr(BaseModel):
    """A plain model with its own str only, and a password field."""

    user: str = "alice"
    password: str = NESTED_SECRET

    def __str__(self):
        """Name the user only."""
        return "OwnStr for alice"


def test_a_model_with_its_own_repr_keeps_it_in_a_config():
    """A config shows a nested model whose class defines its repr by that repr."""
    config = BaseConfig(extra=OwnRepr())

    assert str(config) == "extra=OwnRepr(<hidden>)"


def test_a_model_with_its_own_str_only_stays_masked_in_a_config():
    """A config shows a nested model by its repr, so its own str leaves it masked."""
    text = str(BaseConfig(extra=OwnStr()))

    assert "password='<REDACTED>'" in text
    assert NESTED_SECRET not in text


def test_a_masked_model_keeps_its_own_str():
    """str() of a masked model whose class defines its str is that str."""
    assert str(mask_sensitive(OwnStr())) == "OwnStr for alice"


def test_a_config_inside_a_value_masks_itself():
    """mask_sensitive leaves a config as it is: its own text is masked."""
    service = _service(environment={"API_TOKEN": NESTED_SECRET})

    assert mask_sensitive(service) is service
    assert NESTED_SECRET not in repr(mask_sensitive([service]))


def test_a_container_that_holds_itself_prints_as_python_prints_it():
    """A list or dict that holds itself prints [...] or {...}; nothing raises."""
    looped_list = [1]
    looped_list.append(looped_list)
    looped_dict = {"a": 1}
    looped_dict["self"] = looped_dict

    config = BaseConfig(extra_list=looped_list, extra_dict=looped_dict)

    assert str(config) == "extra_list=[1, [...]] extra_dict={'a': 1, 'self': {...}}"
