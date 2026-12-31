"""Tests for LsquicConfig hierarchy (PR2)."""

import pytest
from pydantic import ValidationError

from panther.config.core.models.service import ImplementationType, ServiceConfig


class TestLsquicConfigHierarchy:
    def test_isinstance_service_config(self):
        from panther.plugins.services.iut.quic.lsquic.config_schema import LsquicConfig

        lc = LsquicConfig()
        assert isinstance(lc, ServiceConfig)

    def test_implementation_defaults(self):
        from panther.plugins.services.iut.quic.lsquic.config_schema import LsquicConfig

        lc = LsquicConfig()
        assert lc.implementation.name == "lsquic"
        assert lc.implementation.type == ImplementationType.IUT

    def test_protocol_defaults(self):
        from panther.plugins.services.iut.quic.lsquic.config_schema import LsquicConfig

        lc = LsquicConfig()
        assert lc.protocol.name == "quic"

    def test_plugin_specific_fields(self):
        from panther.plugins.services.iut.quic.lsquic.config_schema import LsquicConfig

        lc = LsquicConfig()
        assert lc.doc_root == "/var/www"
        assert lc.enable_push is True

    def test_inherits_docker_fields(self):
        from panther.plugins.services.iut.quic.lsquic.config_schema import LsquicConfig

        lc = LsquicConfig()
        assert hasattr(lc, "docker_image")
        assert hasattr(lc, "build_from_source")

    def test_no_plugin_config_dict(self):
        from panther.plugins.services.iut.quic.lsquic.config_schema import LsquicConfig

        assert "plugin_config" not in LsquicConfig.model_fields


class TestLsquicConfigValues:
    """LsquicConfig refuses, when it loads, a value lsquic cannot take."""

    @pytest.mark.parametrize("value", [0, -1, -16])
    def test_a_handshake_timeout_below_one_second_is_refused(self, value):
        from panther.plugins.services.iut.quic.lsquic.config_schema import LsquicConfig

        with pytest.raises(ValidationError, match="handshake_timeout"):
            LsquicConfig(handshake_timeout=value)

    def test_a_one_second_handshake_timeout_is_accepted(self):
        from panther.plugins.services.iut.quic.lsquic.config_schema import LsquicConfig

        assert LsquicConfig(handshake_timeout=1).handshake_timeout == 1

    def test_a_negative_stream_data_limit_is_refused(self):
        from panther.plugins.services.iut.quic.lsquic.config_schema import LsquicConfig

        with pytest.raises(ValidationError, match="initial_max_stream_data"):
            LsquicConfig(initial_max_stream_data=-1)

    def test_a_zero_stream_data_limit_is_accepted(self):
        from panther.plugins.services.iut.quic.lsquic.config_schema import LsquicConfig

        assert LsquicConfig(initial_max_stream_data=0).initial_max_stream_data == 0

    @pytest.mark.parametrize("value", [-1, 8, 100])
    def test_a_debug_level_outside_zero_to_seven_is_refused(self, value):
        from panther.plugins.services.iut.quic.lsquic.config_schema import LsquicConfig

        with pytest.raises(ValidationError, match="debug_level"):
            LsquicConfig(debug_level=value)

    @pytest.mark.parametrize("value", range(8))
    def test_each_syslog_debug_level_is_accepted(self, value):
        from panther.plugins.services.iut.quic.lsquic.config_schema import LsquicConfig

        assert LsquicConfig(debug_level=value).debug_level == value


class TestLsquicConfigRemovedFields:
    """The fields that no lsquic option reads are not part of the config."""

    @pytest.mark.parametrize(
        "field", ["headers", "output_file", "max_conns", "verbose"]
    )
    def test_the_field_is_gone(self, field):
        from panther.plugins.services.iut.quic.lsquic.config_schema import LsquicConfig

        assert field not in LsquicConfig.model_fields

    def test_a_stale_key_loads_as_an_extra(self):
        # The base config allows extra keys, so an old YAML still loads; the key
        # reaches no lsquic option.
        from panther.plugins.services.iut.quic.lsquic.config_schema import LsquicConfig

        config = LsquicConfig(max_conns=3, verbose=True)

        assert config.model_extra == {"max_conns": 3, "verbose": True}
