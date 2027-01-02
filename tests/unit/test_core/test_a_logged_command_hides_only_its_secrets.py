"""The text a log shows for a command hides its secrets and keeps its other words.

``CommandSummarizer``'s patterns read a name that ends in password, token, key
or secret and hide the value after it. A variable with any other sensitive name,
an option such as ``--passwd``, the password of ``-u user:password`` and the word
after ``Authorization: Bearer`` are hidden too, and a quoted value with its
blanks. A bare word that ends in ``.key`` is a
file's name, so the word after it shows. An option with two dashes, or a
variable in capitals, that has a secret's name is never another word's value, so
its own value is hidden. The helpers built on the patterns mask nested commands,
a container's log and the text of an entrypoint's log lines.
"""

import shlex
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


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        # A variable whose name ends in another word for a secret
        ("DB_PASSWD=X ./run -v", "DB_PASSWD=<REDACTED> ./run -v"),
        ("export DB_PASS=X", "export DB_PASS=<REDACTED>"),
        ("SSHPASS=X sshpass -e ssh h", "SSHPASS=<REDACTED> sshpass -e ssh h"),
        ("PASS=X ./run", "PASS=<REDACTED> ./run"),
        ("DB_PASSPHRASE=X", "DB_PASSPHRASE=<REDACTED>"),
        ("AWS_CREDENTIAL=X", "AWS_CREDENTIAL=<REDACTED>"),
        ("AWS_CREDENTIALS=X", "AWS_CREDENTIALS=<REDACTED>"),
        ("API_TOKENS=X", "API_TOKENS=<TOKEN>"),
        ("strace -E MYSQL_PWD=X -- ./run", "strace -E MYSQL_PWD=<REDACTED> -- ./run"),
        ("DB_PASS+=X", "DB_PASS+=<REDACTED>"),
        ("set environment DB_PASSWD=X", "set environment DB_PASSWD=<REDACTED>"),
        ("{'pre': ['DB_PASS=X']}", "{'pre': ['DB_PASS=<REDACTED>']}"),
        # An option
        ("./run --passwd X -v", "./run --passwd=<MASKED> -v"),
        ("./run --db-passwd=X -v", "./run --db-passwd=<MASKED> -v"),
        ("./run --pass X", "./run --pass=<MASKED>"),
        ("./run --passphrase X", "./run --passphrase=<MASKED>"),
        ("./run --mysql-pwd X", "./run --mysql-pwd=<MASKED>"),
        ("./run --credentials X", "./run --credentials=<MASKED>"),
        ("--password --passwd X", "--password --passwd=<MASKED>"),
        # The password of a user
        ("curl -u bob:X https://h/", "curl -u bob:<MASKED> https://h/"),
        ("curl -u 'bob:X X' h", "curl -u 'bob:<MASKED>' h"),
        ('curl --user "bob:X" h', 'curl --user "bob:<MASKED>" h'),
        ("curl --user=bob:X h", "curl --user=bob:<MASKED> h"),
        ('sh -c "curl -u \\"bob:X\\" h"', 'sh -c "curl -u \\"bob:<MASKED>\\" h"'),
        # Another program's -u, which takes no value, before it
        ("client -u --user bob:X h", "client -u --user bob:<MASKED> h"),
        ("client -u -u='bob:X X' h", "client -u -u='bob:<MASKED>' h"),
        # A user name that only starts as the format of a date does
        ("curl -u +bob%40corp:X h", "curl -u +bob%40corp:<MASKED> h"),
        # In single quotes a dollar is a part of the password
        ("curl -u 'bob:$X' h", "curl -u 'bob:<MASKED>' h"),
        # A header
        (
            "curl -H 'Authorization: Bearer X' h",
            "curl -H 'Authorization: Bearer <MASKED>' h",
        ),
        ('-H "authorization: basic X" h', '-H "authorization: basic <MASKED>" h'),
        ("{'Authorization': 'Bearer X'}", "{'Authorization': 'Bearer <MASKED>'}"),
        # The later words of a quoted value
        ('DB_PASSWORD="a b X" ./run', "DB_PASSWORD=<MASKED> ./run"),
        ("DB_PASS='a b X' ./run", "DB_PASS=<REDACTED> ./run"),
        ("export 'DB_PASSWORD=a b X' y", "export 'DB_PASSWORD=<MASKED>' y"),
        ('docker run -e "DB_PASS=a X" i', 'docker run -e "DB_PASS=<REDACTED>" i'),
        ("sh -c 'DB_PASS=X ./run -v'", "sh -c 'DB_PASS=<REDACTED> ./run -v'"),
        ('./run --password "a b X" -v', "./run --password=<MASKED> -v"),
        ("./run --passwd='a b X' -v", "./run --passwd=<MASKED> -v"),
        ('./run --token "a \\"b\\" X" -v', "./run --token=<MASKED> -v"),
        ('sh -c "run --password \\"a X\\" -v"', 'sh -c "run --password=<MASKED> -v"'),
        (
            'sh -c "run -e \\"DB_PASS=a X\\" i"',
            'sh -c "run -e \\"DB_PASS=<REDACTED>\\" i"',
        ),
        ('run -e "DB_PASS=a \\"b\\" X" i', 'run -e "DB_PASS=<REDACTED>" i'),
        # A value with an apostrophe, in the two ways a shell's word holds one
        (""" -E 'DB_PASS=it'"'"'sX' y""", " -E 'DB_PASS=<REDACTED>' y"),
        (""" -E 'DB_PASSWORD=it'"'"'s X' y""", " -E 'DB_PASSWORD=<MASKED>' y"),
        (r" -E 'DB_PASS=it'\''s X' y", " -E 'DB_PASS=<REDACTED>' y"),
        (
            r"""sh -c "run -E 'DB_PASS=it'\"'\"'s X' y" """,
            """sh -c "run -E 'DB_PASS=<REDACTED>' y" """,
        ),
        ("""DB_PASS='it'"'"'s X' y""", "DB_PASS=<REDACTED> y"),
        (r"./run --password 'it'\''s X' -v", "./run --password=<MASKED> -v"),
        ("""curl -u 'bob:it'"'"'s X' h""", "curl -u 'bob:<MASKED>' h"),
        # The rest of a whole command in quotes stays
        (
            'bash -lc "DB_PASS=X ./run --port 4443 && ./next"',
            'bash -lc "DB_PASS=<REDACTED> ./run --port 4443 && ./next"',
        ),
        ("sh -ec 'DB_PASS=X ./run -v'", "sh -ec 'DB_PASS=<REDACTED> ./run -v'"),
        ("sh -c  'DB_PASS=X ./run -v'", "sh -c  'DB_PASS=<REDACTED> ./run -v'"),
        ("eval 'DB_PASS=X ./run -v'", "eval 'DB_PASS=<REDACTED> ./run -v'"),
        # gdb takes the rest of the line, blanks and all
        ("set environment DB_PASS a X\nrun", "set environment DB_PASS <REDACTED>\nrun"),
        ("set environment DB_PASS=a X\nrun", "set environment DB_PASS=<REDACTED>\nrun"),
        ("set env DB_PASSWORD = a X", "set env DB_PASSWORD=<REDACTED>"),
        (
            "gdb -ex 'set environment API_TOKEN a X' -ex run",
            "gdb -ex 'set environment API_TOKEN <TOKEN>' -ex run",
        ),
        (
            ["set environment DB_PASS a X", "run", "set environment DB_PASS=a X", "bt"],
            "['set environment DB_PASS <REDACTED>', 'run',"
            " 'set environment DB_PASS=<REDACTED>', 'bt']",
        ),
        # A harmless setting before it on the same line
        (
            "gdb -ex set environment MODE a -ex set environment DB_PASS a X",
            "gdb -ex set environment MODE a -ex set environment DB_PASS <REDACTED>",
        ),
        (
            "gdb -ex 'set env MODE=a b' -ex 'set env DB_PASS=a X' -ex run",
            "gdb -ex 'set env MODE=a b' -ex 'set env DB_PASS=<REDACTED>' -ex run",
        ),
        # A line end written as a backslash and an n
        (
            r"'run\nset environment DB_PASS a X\nbt\n'",
            r"'run\nset environment DB_PASS <REDACTED>\nbt\n'",
        ),
        # A sensitive name in the value of a harmless one
        ('OPTS="-e DB_PASS=X -v" ./run', 'OPTS="-e DB_PASS=<REDACTED> -v" ./run'),
        ("CMD='DB_PASS=X ./run' sh", "CMD='DB_PASS=<REDACTED> ./run' sh"),
        ('export RUN="./a DB_PASS=X"', 'export RUN="./a DB_PASS=<REDACTED>"'),
        ("run -e 'OPTS=-e DB_PASS=X -v'", "run -e 'OPTS=-e DB_PASS=<REDACTED> -v'"),
        (
            """OPTS="-e 'DB_PASS=a X' -v" ./run""",
            """OPTS="-e 'DB_PASS=<REDACTED>' -v" ./run""",
        ),
        # Single quotes in a text that is in single quotes itself
        (
            """bash -c 'DB_PASS='"'"'a b X'"'"' ./run'""",
            "bash -c 'DB_PASS=<REDACTED> ./run'",
        ),
        (
            r"bash -c 'DB_PASS='\''a b X'\'' ./run'",
            "bash -c 'DB_PASS=<REDACTED> ./run'",
        ),
        (
            r"bash -c 'run --password '\''a b X'\'' -v'",
            "bash -c 'run --password=<MASKED> -v'",
        ),
        (
            "bash -c " + shlex.quote("run -e " + shlex.quote("DB_PASS=it's X") + " -v"),
            """bash -c 'run -e '"'"'DB_PASS=<REDACTED>'"'"' -v'""",
        ),
        (
            r"bash -c 'DB_PASS='\''it'\''\'\'''\''s X'\'' ./run'",
            "bash -c 'DB_PASS=<REDACTED> ./run'",
        ),
        (
            r"bash -c 'run -e '\''DB_PASS=a b X'\'' -v'",
            r"bash -c 'run -e '\''DB_PASS=<REDACTED>'\'' -v'",
        ),
        (
            """bash -c 'curl -u '"'"'bob:a X'"'"' h'""",
            """bash -c 'curl -u '"'"'bob:<MASKED>'"'"' h'""",
        ),
    ],
)
def test_the_other_common_ways_to_give_a_secret_are_hidden(text, shown):
    # The value is one letter, which no other word of a row holds in capitals
    assert masked_command_text(text) == shown
    assert "X" not in shown
    assert masked_command_text(shown) == shown


@pytest.mark.parametrize(
    "text",
    [
        "PWD=/app OLDPWD=/ ./run",
        "SAVED_PWD=/app",
        "GIT_ASKPASS=/usr/bin/askpass git fetch",
        "BYPASS=1 COMPASS=north ./run",
        "pass=3 fail=0",
        "--pwd /app --bypass cache",
        "ffmpeg --single-pass -v",
        "./run --single-pass film.mp4 --num-pass=2 --build-pwd /app -v",
        "TESTS_PASS=3 NUM_TESTS_PASS=3 XPASS=1 MULTIPASS=1 ./run",
        "HOST_PWD=/app WORK_PWD=/app ./run",
        "set environment LD_LIBRARY_PATH /opt/a b\nset environment MODE=a b",
        "bash -lc 'MODE=a ./run -v'",
        "--passwd-file /etc/passwd",
        "DB_PASS_FILE=/run/secrets/db",
        "docker run -u 1000:1000 image",
        "docker run -u $(id -u):$(id -g) image",
        "docker run --user $UID:${GID} image",
        # A variable shows by name and never by value
        'curl -u "bob:$DB_PASS" h',
        "sudo -u bob ls a:b",
        "client -u https://server:4443/index.html",
        "sort -u names.txt",
        "date -u +%H:%M:%S",
        "date -u '+%H:%M:%S'",
        "date -u +T%H:%M:%S",
        "date -u +%Y-%m-%dT%H:00:00Z",
        'OPTS="-e MODE=a -v" ./run',
        "Authorization: Bearer",
        "DB_PASS= ./run",
        """docker run -e "DB_PASS=" -e 'MODE=' image""",
        "DB_PASS=<REDACTED>;ls",
    ],
)
def test_a_text_that_only_looks_like_a_secret_is_kept(text):
    assert masked_command_text(text) == text


@pytest.mark.parametrize("mask", [masked_command_text, masked_output])
@pytest.mark.parametrize(
    ("before", "quote", "after"),
    [("", '"', ""), ("", "'", ""), ('sh -c "', '\\"', '"')],
    ids=["double quotes", "single quotes", "escaped quotes"],
)
@pytest.mark.parametrize(
    ("command", "shown"),
    [
        ("run -e 'API_TOKEN=' -e 'OPTS=--token X' i", "run -e 'API_"),
        ("run -e 'KEY=' -e 'OPTS=--secret X' i", "run -e '"),
        ("run -e 'MODE=' -e 'DB_PASS=X' i", "run -e 'MODE=' -e 'DB_PASS=<REDACTED>"),
        ("env 'V1=' DB_PASS='X' i", "env 'V1=' DB_PASS=<REDACTED>"),
        # The value follows the quote, or the quote closes the text before the name
        ("run -e 'DB_PASS='X i", "run -e 'DB_PASS=<REDACTED>"),
        ("echo 'a b 'DB_PASS='two X' i", "echo 'a b 'DB_PASS=<REDACTED>"),
    ],
)
def test_an_empty_value_quoted_with_its_name_hides_the_next_secret(
    command, shown, before, quote, after, mask
):
    text = mask(before + command.replace("'", quote) + after)

    assert text.startswith(before + shown.replace("'", quote))
    assert "X" not in text


@pytest.mark.parametrize("mask", [masked_command_text, masked_output])
@pytest.mark.parametrize("quote", ['"', "'"])
def test_an_empty_value_quoted_with_its_name_hides_all_words_of_the_next(quote, mask):
    command = "env 'V1=' DB_PASS='two X' i".replace("'", quote)

    assert mask(command) == f"env {quote}V1={quote} DB_PASS=<REDACTED> i"


def test_gdbs_values_are_hidden_to_the_end_in_a_text_of_many_lines():
    script = "set environment DB_PASS a X\nset environment DSN=a X\nrun a b"

    assert masked_output(script, secret_bearing={"DSN"}) == (
        "set environment DB_PASS <REDACTED>\nset environment DSN=<REDACTED>\nrun a b"
    )


def test_a_quote_that_does_not_close_hides_one_word_and_keeps_the_next_line():
    text = "--password 'abc def\nDB_PASS='abc def\nthe 'last' line"

    assert masked_command_text(text) == (
        "--password=<MASKED> def\nDB_PASS=<REDACTED> def\nthe 'last' line"
    )


@pytest.mark.parametrize(
    "command",
    [
        "/opt/picoquic/picoquicdemo -c /opt/certs/cert.pem -k /opt/certs/key.pem"
        " -T /opt/ticket/ticket.key -a hq-interop -D -L -e eth0 -v 1 server 4443",
        "python examples/http3_client.py --secrets-log /app/logs/keys.txt"
        " --session-ticket /opt/ticket/ticket.bin https://server:4443/index.html",
        "./http_server -s 0.0.0.0:4443 -c servername,/opt/certs/cert.pem,/opt/certs/k"
        " -o version=h3 -o scid_len=8",
        "./hq -host=server -port=4443 --mode=client --psk_file=/opt/tickets/psk",
        "mkdir -p /tmp/frr && /usr/lib/frr/bgpd -n -f /etc/frr/bgpd.conf"
        " --log file:/tmp/frr/bgpd.log -p 179",
        "seed=1 the_cid=0 server_port=4443 iversion=1 server_addr=0x0a000002"
        " ./quic_server_test_stream",
    ],
    ids=["picoquic", "aioquic", "lsquic", "mvfst", "frr", "the Ivy tester"],
)
def test_a_command_like_those_of_the_shipped_programs_is_shown_as_it_is(command):
    assert masked_command_text(command) == command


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
    [
        "a" * 200_000,
        "-" * 200_000,
        "key." * 50_000,
        "a-key=" * 40_000,
        "DB_PASS='" * 20_000,
        "--password \"' " * 20_000,
        '-u a:b" ' * 20_000,
        "--a_pass " * 20_000,
        'x\\"DB_PASS=a ' * 20_000,
        """ 'DB_PASS=it'"'"'s""" * 20_000,
        "set environment DB_PASS " * 20_000,
        "--a.pass." * 20_000,
        "set environment MODE " * 20_000,
        """A="B='C=a' DB_PASS=b" """ * 20_000,
        """ 'B='"'"'a""" * 20_000,
        r"'\''A=" * 20_000,
        '{"key": "' + r"\"A=\" " * 20_000,
        "set environment DB_PASS <REDACTED> " * 40_000,
        "-u=/" * 20_000,
        "A" * 120_000 + "=b token",
    ],
    ids=[
        "letters",
        "dashes",
        "key and a dot",
        "key and an equals sign",
        "variables and quotes",
        "options and quotes",
        "users",
        "options without a value",
        "quotes with a backslash",
        "apostrophes",
        "gdb's variables",
        "options and dots",
        "gdb's harmless variables",
        "quoted values in quoted values",
        "quotes in single quotes",
        "empty values in single quotes",
        "quotes with a backslash in a quote that does not close",
        "gdb's hidden variables",
        "users without a password",
        "a name in capitals",
    ],
)
def test_a_long_word_is_read_in_a_short_time(word):
    start = time.process_time()
    masked_command_text(word)
    masked_output(f"--password {word} --token {word}")
    masked_output(f"API_TOKEN=X --password {word} {word}a_token=X")

    # The slowest of these takes 2 to 3 seconds on a fast computer, and some 8 on one
    # of GitHub's with the coverage measured. Were the time to grow with the square of
    # the length, it would be far over this limit on both
    assert time.process_time() - start < 30


@pytest.mark.parametrize("apostrophe", [r"'\''", """'"'"'"""])
def test_many_empty_values_in_a_quoted_command_hide_its_secret(apostrophe):
    # The quotes around the empty values pair up in another way than the shell's,
    # so each value seems to hold all the next ones
    empty = " ".join(f"'V{number}='" for number in range(500))
    command = f"env {empty} ./run --token {SECRET}".replace("'", apostrophe)

    for mask in (masked_command_text, masked_output):
        shown = mask(f"bash -c '{command}'")
        assert shown.startswith(f"bash -c 'env {apostrophe}V0={apostrophe} ")
        assert SECRET not in shown


# The helpers that mask nested commands.


def test_the_words_of_a_command_that_hides_a_secret_are_not_shown():
    # Split into words, a value with blanks has no quotes that tell its end
    text = "DB_PASS='a X' ./run > X # X"
    command = {
        "command": text,
        "executable": "DB_PASS=a X",
        "arguments": ["./run", "X"],
        "redirections": [(">", "X")],
        "metadata": {"comment_text": "X", "is_critical": True},
    }
    harmless = {"command": "./run 'a b'", "executable": "./run", "arguments": ["a b"]}

    shown = masked_commands([command, harmless])

    assert shown == [
        {
            "command": "DB_PASS=<REDACTED> ./run > X # X",
            "executable": "<MASKED>",
            "arguments": "<MASKED>",
            "redirections": "<MASKED>",
            "metadata": {"comment_text": "<MASKED>", "is_critical": True},
        },
        harmless,
    ]
    assert command["arguments"] == ["./run", "X"]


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
