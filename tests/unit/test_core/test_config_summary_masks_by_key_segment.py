"""ConfigSummarizer masks a value by the segments of its key.

A key is split on ``_``, ``-``, ``.`` and camelCase. Its value is masked when a
segment holds password, secret, token, credential or apikey (plural and joined
words included), when the last of several segments is key, keys or pem, or when
the last segment ends in pass or pwd and names no program, count or folder. A
flag or a path whose key only starts with "key" stays readable, and so do a
certificate section's paths and a key whose last of several segments names
a file or folder, whatever its other segments. ``diff_configs`` masks both
sides of a changed sensitive value.
"""

import pytest

from panther.core.utils import ConfigSummarizer

SECRET = "v4lue-hidden"

MASKED_KEYS = [
    "API_TOKEN",
    "DB_PASSWORD",
    "GITHUB_TOKEN",
    "AWS_SECRET_ACCESS_KEY",
    "client_secret",
    "clientSecret",
    "tokens",
    "secrets",
    "passwords",
    "secretkey",
    "authtoken",
    "api_keys",
    "PRIVATE_KEY_PEM",
    "SECRET_KEY",
    "TOKEN",
    "server_private_key",
    "tokenfile",
    "file_token",
    "DB_PASS",
    "dbPass",
    "SSHPASS",
    "MYSQL_PWD",
    "DBPWD",
    "PASS",
    # A word for a count or a folder is not the only other word, or may be a user
    "DB_FIRST_PASS",
    "DB_HOST_PWD",
    "DB_OLD_PWD",
    "ROOT_PWD",
    "TEST_PASS",
]

READABLE_KEYS = [
    "keylog_enabled",
    "keyframe_interval",
    "key_file",
    "key",
    "PWD",
    "OLDPWD",
    "SAVED_PWD",
    "WORK_PWD",
    "HOST_PWD",
    "BUILD_PWD",
    "SCRIPT_PWD",
    "TESTS_PASS",
    "NUM_PASS",
    "num_tests_pass",
    "FIRST_PASS",
    "XPASS",
    "MULTIPASS",
    "TRESPASS",
    "GIT_ASKPASS",
    "bypass",
    "pass",
    "DB_PASS_FILE",
    "passes",
    "SSLKEYLOGFILE",
    "RUST_LOG",
    "RETRY_TOKEN_FILE",
    "NEW_TOKEN_FILE",
    "secrets_log",
    "password_files",
    "token_filename",
    "secret_path",
    "credential_paths",
    "apiKeyDir",
    "token_dir",
    "token_dirs",
    "secrets_directory",
    "auth_token_logs",
]


@pytest.mark.parametrize("key", MASKED_KEYS)
def test_a_sensitive_keys_value_is_masked(key):
    """The summary names the key with a placeholder, never the value."""
    summary = ConfigSummarizer.summarize({key: SECRET})

    assert SECRET not in summary
    assert f"{key}=<" in summary


@pytest.mark.parametrize("key", READABLE_KEYS)
def test_a_harmless_keys_value_stays_readable(key):
    """A flag, a path or a setting whose key is not sensitive keeps its value."""
    summary = ConfigSummarizer.summarize({key: SECRET})

    assert f"{key}={SECRET}" in summary


def test_a_certificate_sections_paths_stay_readable():
    """The certificate and key paths of a certificates section are shown."""
    config = {"certificates": {"cert": "/certs/c.pem", "key": "/certs/k.pem"}}

    summary = ConfigSummarizer.summarize(config)

    assert "certificates(cert=/certs/c.pem, key=/certs/k.pem)" in summary


def test_a_sensitive_list_is_masked_whole():
    """A list under a sensitive key shows none of its items."""
    summary = ConfigSummarizer.summarize({"tokens": ["t-one-hidden", "t-two-hidden"]})

    assert "t-one-hidden" not in summary
    assert "t-two-hidden" not in summary


def test_a_secret_in_a_nested_environment_is_masked():
    """A secret deep in a service's environment is masked beside readable values."""
    config = {"service": {"environment": {"DB_PASSWORD": SECRET, "MODE": "plain"}}}

    summary = ConfigSummarizer.summarize(config, max_depth=3)

    assert SECRET not in summary
    assert "MODE=plain" in summary


def test_a_changed_sensitive_value_is_masked_on_both_sides():
    """The diff of a changed password shows neither the old nor the new value."""
    diff = ConfigSummarizer.diff_configs({"password": "a1"}, {"password": "b2"})

    assert diff.startswith("Config changes: ")
    assert "password" in diff
    assert "a1" not in diff
    assert "b2" not in diff
