"""The text a log shows for a command hides its secrets and keeps its other words.

``CommandSummarizer``'s patterns read a name that ends in password, token, key
or secret and hide the value after it. A bare word that ends in ``.key`` is a
file's name, so the word after it shows. An option with two dashes, or a
variable in capitals, that has a secret's name is never another word's value, so
its own value is hidden. The helpers built on the patterns mask nested commands,
a container's log and the text of an entrypoint's log lines.
"""

import time

import pytest

from panther.core.command_processor import (
    CommandSummarizer,
    masked_command_text,
    masked_commands,
    masked_output,
    shown_command,
)

SECRET = "pa55-hidden"


def _masked(text):
    return CommandSummarizer.summarize_single_command(text, 10_000)


@pytest.mark.parametrize(
    "text",
    [
        "--api-key {}",
        "--auth-token {}",
        "--client-secret {}",
        "--client-secret={}",
        "DB_PASSWORD={}",
        "API_KEY={}",
        "--key {}",
        "--sslkey {}",
        "password {}",
        "Authorization: token {}",
        "sudo ./set-password {}",
        "--tls.key {}",
        "app.key={}",
        "--password\n{}",
        "--token == {}",
        # The value itself ends in one of the four words
        "--password {}-key",
        "--token {}password next",
        "--key {}token next",
        "--secret {}.key next",
        "--token={}password next",
        # A word that names a secret, right after another
        "--token --secret {}",
        "--secret --token {}",
        "--password --key {}",
        "--token --secret={}",
        "--token API_KEY={}",
        "--password app.key={}",
        "-T /a/ticket.key --secret {}",
        # The value of a .key option or variable ends in one of the four words
        "--tls.key /etc/ssl/privkey secret {}",
        "app.key=monkey secret {}",
        "-T a.key --tls.key /x/ssh_key secret {}",
        # A value that only looks like a name with a value of its own
        "--password {}key=abc",
        "--password -{}key -v",
        "--token {}_token=abc",
        # The text of a dict or of a JSON object
        "{{'password': '{}'}}",
        "{{'environment': {{'API_TOKEN': '{} with a space'}}}}",
        '{{"password": "{}"}}',
        "{{'API_TOKEN': '{}",
        # A value that only starts as a placeholder does
        "private_key='<KEY>{}'",
        "--password <REDACTED>{}",
    ],
)
def test_a_secret_is_hidden(text):
    shown = _masked(text.format(SECRET))

    assert SECRET not in shown
    assert "<MASKED>" in shown or "<REDACTED>" in shown or "<TOKEN>" in shown


@pytest.mark.parametrize(
    "text",
    [
        "-T /opt/ticket/ticket.key -n servername",
        "ticket.key -n",
        "--cert=/a/server.key -n",
        "CERT=/a/server.key next",
        "dir/-odd.key next",
        "keyboard next",
        "--keylog /a/b",
        "--password",
        "{'PLAIN': 'v', 'password': ''}",
        # A placeholder that is there already
        "Files(cert='/a/cert.pem', private_key='<KEY>', port=1)",
        "Files(private_key='<KEY>')",
        "--token <TOKEN> next",
        "app.key=<KEY> next",
        "--tls.key <KEY>",
    ],
)
def test_a_command_without_a_secret_is_shown_as_it_is(text):
    assert _masked(text) == text


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("--token --secret X", "--token --secret=<MASKED>"),
        ("--token --secret", "--token=<MASKED>"),
        ("--token -abckey", "--token=<MASKED>"),
        ("--token -abckey next", "--token=<MASKED> next"),
        ("--password S3key=abc next", "--password=<MASKED> next"),
        ("--token MY_KEY=<MASKED> next", "--token=<MASKED> next"),
        ("--password api_key=abc next", "--password=<MASKED> next"),
        # A limit: such a value is read as a variable, so its start shows
        ("--password API_KEY=abc next", "--password API_key=<MASKED> next"),
        ("--tls.key /etc/ssl/privkey -n name", "--tls.key=<MASKED> -n name"),
        ("app.key=/run/tls_key --port 4443", "app.key=<MASKED> --port 4443"),
        ("--token abcKey== next", "--token=<MASKED> next"),
        # A limit, not a wish: the word after a bare word that ends in one of
        # the four words is hidden, though it is no secret here
        ("server_key -n next", "server_key=<MASKED> next"),
        ("a QUIC key update", "a QUIC key=<MASKED>"),
        # Not one of the placeholders, which are in capitals
        ("--key <key> next", "--key=<MASKED> next"),
        ("a --password X | b --token Y", "a --password=<MASKED> | b --token=<MASKED>"),
        ("{'API_TOKEN': 'X', 'PLAIN': 'v'}", "{'API_TOKEN': '<TOKEN>', 'PLAIN': 'v'}"),
    ],
)
def test_the_text_shown_for_a_command(text, shown):
    assert _masked(text) == shown


WORDS = ("password", "token", "key", "secret")


@pytest.mark.parametrize("value", [" X", "=X", "  X", " = X", " =<X>"])
@pytest.mark.parametrize("word", WORDS)
@pytest.mark.parametrize(
    "before",
    [f"--mode=abc{word}" for word in WORDS] + [f"--{word}" for word in WORDS],
)
def test_an_option_with_one_dash_keeps_its_own_value(before, word, value):
    text = f"{before} -{word}{value} next"
    shown = f"{before} -{word}=<MASKED> next"

    assert _masked(text) == shown
    assert _masked(shown) == shown
    assert masked_output(text) == shown
    assert masked_output(shown) == shown


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("--password -token X", "--password -token=<MASKED>"),
        ("secret =a.key -v=bkey -key =X", "secret=<MASKED> -v=bkey -key=<MASKED>"),
        ("--password -key -token X", "--password -key -token=<MASKED>"),
        # With nothing after it, or with more than the word, it is a value
        ("--password -key", "--password=<MASKED>"),
        ("--password -Xkey next", "--password=<MASKED> next"),
        ("--password -key-X next", "--password=<MASKED> next"),
        ("--password -key.X next", "--password=<MASKED> next"),
        ("--password=-key next", "--password=<MASKED> next"),
    ],
)
def test_only_such_a_word_with_a_value_is_an_option(text, shown):
    assert _masked(text) == shown
    assert _masked(shown) == shown


@pytest.mark.parametrize(
    "word",
    ["a" * 200_000, "-" * 200_000, "key." * 50_000, "a-key=" * 40_000],
    ids=["letters", "dashes", "key and a dot", "key and an equals sign"],
)
def test_a_long_word_is_read_in_a_short_time(word):
    start = time.process_time()
    masked_output(f"--password {word} --token {word}")
    masked_output(f"API_TOKEN=X --password {word} {word}a_token=X")

    assert time.process_time() - start < 5


# The helpers that mask nested commands.


@pytest.mark.parametrize(
    ("program", "arguments"),
    [("executable", "arguments"), ("command_binary", "command_args")],
)
@pytest.mark.parametrize("words", [f"{SECRET} -v", [SECRET, "-v"], (SECRET, "-v")])
def test_the_argument_of_a_program_that_sets_a_secret_is_masked(
    program, arguments, words
):
    command = {program: "sudo ./set-password", arguments: words}

    shown = masked_commands(command)

    assert shown == {program: "sudo ./set-password", arguments: "<MASKED> -v"}
    assert command[arguments] is words


@pytest.mark.parametrize("words", ["-v X", ["-v", "X"], [], "", None])
def test_the_arguments_of_another_program_are_kept(words):
    command = {"command_binary": "./server", "command_args": words}

    assert masked_commands(command) == command


def test_masked_commands_keeps_a_mapping_and_its_text():
    commands = {
        "pre_run_cmds": ["echo hello", {"command": f"./login --password {SECRET}"}],
        "run_cmd": {"environment": {"API_TOKEN": SECRET, "PLAIN": "v"}, "timeout": 5},
    }

    shown = masked_commands(commands)

    assert shown == {
        "pre_run_cmds": ["echo hello", {"command": "./login --password=<MASKED>"}],
        "run_cmd": {
            "environment": {"API_TOKEN": "<TOKEN>", "PLAIN": "v"},
            "timeout": 5,
        },
    }
    assert masked_command_text(commands) == str(shown)


# The words of a configuration's text.


@pytest.mark.parametrize(
    "value",
    [
        "QUIC key update test",
        "Key update",
        {"tags": ["quic", "key", "exchange", "test"]},
        {"description": "QUIC key update test", "words": ("key", "update")},
        {"command_binary": "./run", "command_args": "QUIC key update"},
        {"executable": "./run", "arguments": ["key", "update"]},
        # With no blank after the colon it is no pair of a name and a value
        "a key:value store",
    ],
)
def test_the_word_key_is_ordinary_text_in_a_configuration(value):
    assert masked_commands(value, configuration=True) == value
    assert masked_command_text(value, configuration=True) == str(value)


@pytest.mark.parametrize(
    "text",
    [
        "--key {}",
        "--api-key {}",
        "--tls.key {}",
        "key={}",
        "a key = {}",
        "API_KEY={}",
        "api_key {}",
        "key: {}",
        "--password {}",
        "password {}",
        "token {}",
        "the secret {}",
    ],
)
def test_a_secret_in_a_configurations_text_is_hidden(text):
    shown = masked_command_text(text.format(SECRET), configuration=True)

    assert SECRET not in shown
    assert "<MASKED>" in shown


# A container's log.


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        # A value that holds an assignment is one value
        ("--password my_token=X -v", "--password=<MASKED> -v"),
        ("--password=a&my_token=X -v", "--password=<MASKED> -v"),
        ("--tls.key my_token=X -v", "--tls.key=<MASKED> -v"),
        ("--password API_KEY=X -v", "--password API_KEY=<KEY> -v"),
        ("--tls.key=Xkey secret  X", "--tls.key=<MASKED> secret=<MASKED>"),
        ("A_TOKEN=X;a b_key=X", "A_TOKEN=<TOKEN> b_key=<KEY>"),
        ("{'password': 'a b_token=X c'}", "{'password': '<REDACTED>'}"),
        # A value that ends in one of the words is no name for the next word
        ("--token Xkey token=X", "--token=<MASKED> token=<TOKEN>"),
        ("x.token  Xkey a.key=X", "x.token=<MASKED> a.key=<KEY>"),
        ("--tls.key =Xkey secret=X", "--tls.key=<MASKED> secret=<SECRET>"),
        ("a --key '<KEY>', b_token=X", "a --key '<KEY>', b_token=<TOKEN>"),
        # A value that only starts as a placeholder does
        ("--api-key=<KEY>X -v", "--api-key=<MASKED> -v"),
        ("--api-key=<KEY> -v API_TOKEN=<KEY>X", "--api-key=<KEY> -v API_TOKEN=<TOKEN>"),
    ],
)
def test_a_logs_option_hides_its_whole_value(text, shown):
    assert masked_output(text) == shown
    assert masked_output(shown) == shown


def test_a_long_value_that_holds_an_assignment_is_hidden_whole():
    text = f"--password {'x' * 5000}{SECRET};{'y' * 5000}_token=X -v"

    assert masked_output(text) == "--password=<MASKED> -v"
    assert masked_output(text, command=True) == "--password=<MASKED> -v"


def test_a_logs_lines_are_masked_one_by_one():
    log = "\n".join(
        [
            f"+ export 'API_TOKEN={SECRET} two words'",
            f"+ export 'DB_PASSWORD={SECRET}",
            f"{SECRET} on a second line'",
            f"server --password {SECRET} -v",
            "the key",
            "next line",
            f"DB_PASSWORD={SECRET}",
        ]
    )

    shown = masked_output(log)

    assert shown.split("\n") == [
        "+ export 'API_TOKEN=<TOKEN>'",
        "+ export 'DB_PASSWORD=<REDACTED>'",
        "server --password=<MASKED> -v",
        "the key",
        "next line",
        "DB_PASSWORD=<REDACTED>",
    ]
    assert masked_output(shown) == shown


@pytest.mark.parametrize(
    "log",
    [
        "a line\n\n[10:00] key: v\r\nit's a lone quote\ttab \u2713\n",
        # Masked already
        "API_TOKEN=<TOKEN>;ls\n",
    ],
)
def test_a_log_without_a_secret_is_kept(log):
    assert masked_output(log) == log


# The text of an entrypoint's log lines.


@pytest.mark.parametrize(
    ("command", "shown"),
    [
        (f"./login --password {SECRET}", "./login --password=<MASKED>"),
        (f"export API_TOKEN='{SECRET} b'\nx", "export API_TOKEN=<TOKEN>\nx"),
        (f"export API_TOKEN='a\n{SECRET}'\nx", "export API_TOKEN=<TOKEN>\nx"),
        # The value ends where the shell ends its word
        (f"API_TOKEN={SECRET};ls -l", "API_TOKEN=<TOKEN>;ls -l"),
        (f"API_TOKEN=$(printf %s {SECRET}) true", "API_TOKEN=<TOKEN> true"),
        ("./login $API_TOKEN", "./login $API_TOKEN"),
        # No pattern reads this name, and the value is a word of the command
        ('printf -v MY_CREDENTIALS "$X"', 'printf -v MY_CREDENTIALS "$X"'),
        ("printf -v 'MY_CREDENTIALS' %s", "printf -v 'MY_CREDENTIALS' %s"),
        ('printf -v PLAIN "$X"', ""),
        ("read API_TOKEN; export API_TOKEN", ""),
        ("./login ${API_TOKEN:-none}", "./login ${API_TOKEN:-none}"),
        ("echo $API_TOKEN+x", "echo $API_TOKEN+x"),
        ("echo ${#API_TOKEN}", "echo ${#API_TOKEN}"),
        ("echo ${!API_TOKEN}", "echo ${!API_TOKEN}"),
        # Nothing here carries a secret: the log shows what runs
        ("echo $PLAIN ${HOME}", ""),
        ('env ${API_TOKEN+"API_TOKEN=<TOKEN>"} env', ""),
        ("echo ${API_TOKEN:+set}", ""),
        ("", ""),
    ],
)
def test_the_text_an_entrypoints_log_shows(command, shown):
    assert shown_command(command) == shown


@pytest.mark.parametrize(
    ("command", "shown"),
    [
        ("./login $DSN", "./login $DSN"),
        ("X=${DSN}/a true", "X=${DSN}/a true"),
        ("export DSN=$DB_PASSWORD", "export DSN=$DB_PASSWORD"),
        ('printf -v DSN %s "$X"', 'printf -v DSN %s "$X"'),
        ("./login $DSN2 ${DSN+set}", ""),
    ],
)
def test_the_text_for_a_variable_that_takes_in_a_secret(command, shown):
    assert shown_command(command, {"DSN"}) == shown


def test_an_address_in_a_command_hides_its_password_and_shows_its_host():
    command = f"./login pg://admin:{SECRET}@db/x -v"
    shown = "./login pg://<REDACTED>@db/x -v"

    # No word of it names a secret
    assert _masked(command) == shown
    assert masked_command_text({"command_args": ["a", command]}) == str(
        {"command_args": ["a", shown]}
    )
    assert masked_output(f"{command}\nsomeone@db https://db/x") == (
        f"{shown}\nsomeone@db https://db/x"
    )
    assert shown_command(command) == shown
    assert shown_command("./login https://db/x someone@db") == ""


def test_a_log_hides_a_variable_that_takes_in_a_secret():
    log = f"+ export DSN={SECRET}/x\nDSN={SECRET}\nPLAIN=v"

    assert masked_output(log, secret_bearing={"DSN"}) == (
        "+ export DSN=<REDACTED>\nDSN=<REDACTED>\nPLAIN=v"
    )
