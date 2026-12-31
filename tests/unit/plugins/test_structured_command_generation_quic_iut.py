# Under test: the shell and YAML quoting helpers
from panther.plugins.services.services_interface import quote_shell, quote_yaml


class TestStructuredCommandGenerationQuicIUT:
    """Test the shell and YAML quoting helpers."""

    def test_command_quoting_functions(self):
        """Test the command quoting functions."""
        import shlex

        # Test shell quoting
        test_string = "arg with spaces and 'quotes'"
        quoted = quote_shell(test_string)
        # shlex.quote wraps strings with special chars; verify round-trip
        assert shlex.quote(test_string) == quoted
        # Verify the quoted string is not identical to the original (it is quoted)
        assert quoted != test_string

        # Test yaml quoting
        test_string = "value with: yaml special chars"
        quoted = quote_yaml(test_string)
        assert isinstance(quoted, str)
