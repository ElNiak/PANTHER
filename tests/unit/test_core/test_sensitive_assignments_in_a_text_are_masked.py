"""The sensitive ``NAME=value`` in a text, a JSON text and an ``env`` are masked.

``mask_assignments`` and ``mask_json_strings`` read the names in a text by the
rule that masks a configuration's keys, and hide the variables they are told
take in a secret, which ``secret_bearing_names`` finds. ``mask_addresses`` hides
the user name and password of an address. ``environment_dump_command`` gives the
command that prints an environment with placeholders; it runs here in each shell
this machine has.
"""

import json
import shutil
import subprocess
import time

import pytest

from panther.config.core.utils.sensitive_keys import (
    assigned_values,
    environment_dump_command,
    mask_addresses,
    mask_assignments,
    mask_json_strings,
    mask_sensitive,
    names_cut_from_secrets,
    secret_bearing_names,
)

SECRET = "pa55-hidden"


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        (f"API_TOKEN={SECRET}", "API_TOKEN=<TOKEN>"),
        (f"a DB_PASSWORD={SECRET} b", "a DB_PASSWORD=<REDACTED> b"),
        # In a log such a character may belong to the value
        (f"API_TOKEN=a;{SECRET} b", "API_TOKEN=<TOKEN> b"),
        (f"API_TOKEN=a&{SECRET}|{SECRET} b", "API_TOKEN=<TOKEN> b"),
        (f"API_TOKEN='{SECRET} b' c", "API_TOKEN=<TOKEN> c"),
        (f'API_TOKEN="{SECRET} \\" b" c', "API_TOKEN=<TOKEN> c"),
        (f"API_TOKEN=$'{SECRET}\\n b' c", "API_TOKEN=<TOKEN> c"),
        (f"API_TOKEN={SECRET}\\ b c", "API_TOKEN=<TOKEN> c"),
        (f"'API_TOKEN={SECRET} b' c", "'API_TOKEN=<TOKEN>' c"),
        (f'"API_TOKEN={SECRET} b" c', '"API_TOKEN=<TOKEN>" c'),
        (f"$'API_TOKEN={SECRET}\\' b' c", "$'API_TOKEN=<TOKEN>' c"),
        (f"'API_TOKEN={SECRET}'\\''b' c", "'API_TOKEN=<TOKEN>' c"),
        (f"""'API_TOKEN=a'"'"'{SECRET} b' c""", "'API_TOKEN=<TOKEN>' c"),
        (f"""'API_TOKEN=a'\\"'\\"'{SECRET} b' c""", "'API_TOKEN=<TOKEN>' c"),
        (f"https://h/?password={SECRET}", "https://h/?password=<REDACTED>"),
        (f"A_TOKEN={SECRET} B_TOKEN={SECRET}", "A_TOKEN=<TOKEN> B_TOKEN=<TOKEN>"),
        (f"API_TOKEN='a B_TOKEN={SECRET} b' c", "API_TOKEN=<TOKEN> c"),
        (f"API_TOKEN+={SECRET} b", "API_TOKEN+=<TOKEN> b"),
        (f"TOKENS[0]={SECRET} b", "TOKENS[0]=<TOKEN> b"),
        (f"TOKENS['a b']+={SECRET} b", "TOKENS['a b']+=<TOKEN> b"),
        (f"API_TOKENS=(a {SECRET} 'b )') c", "API_TOKENS=<TOKEN> c"),
        # What a shell puts in the word belongs to it, blanks included
        (f"API_TOKEN=$(printf %s {SECRET}) b", "API_TOKEN=<TOKEN> b"),
        (f"API_TOKEN=a$(b $(c {SECRET}) ')' {SECRET})d e", "API_TOKEN=<TOKEN> e"),
        (f"API_TOKEN=`printf %s {SECRET}` b", "API_TOKEN=<TOKEN> b"),
        (f"API_TOKEN=${{X:-a {SECRET}}} b", "API_TOKEN=<TOKEN> b"),
        (f'API_TOKEN="$(printf "%s" "a {SECRET}")" b', "API_TOKEN=<TOKEN> b"),
        (f'"API_TOKEN=$(printf "%s" "a {SECRET}")" b', '"API_TOKEN=<TOKEN>" b'),
        # One that does not close hides the rest of its line
        (f"API_TOKEN=$(printf %s {SECRET}\nb)", "API_TOKEN=<TOKEN>\nb)"),
        (f"API_TOKEN=`printf %s {SECRET}\nb`", "API_TOKEN=<TOKEN>\nb`"),
        (f"API_TOKENS=(a {SECRET}\nb)", "API_TOKENS=<TOKEN>\nb)"),
        # A lone quote ends with its line
        (f"API_TOKEN='{SECRET}\nnext 'a'", "API_TOKEN=<TOKEN>\nnext 'a'"),
        (f"API_TOKEN={SECRET}\\\nnext", "API_TOKEN=<TOKEN>\nnext"),
        # In a line bash traces, a quoted value may run over several lines
        (f"+ API_TOKEN='a\n{SECRET}' b", "+ API_TOKEN=<TOKEN> b"),
        (f"++ export 'API_TOKEN=a\n{SECRET}'\nb", "++ export 'API_TOKEN=<TOKEN>'\nb"),
        (f"+ API_TOKEN=$'a\n{SECRET}' b", "+ API_TOKEN=<TOKEN> b"),
        # bash writes no comment in a trace
        (f"+ echo # API_TOKEN='a\n{SECRET}' b", "+ echo # API_TOKEN=<TOKEN> b"),
        # A value that only starts as a placeholder does
        (f"API_TOKEN=<KEY>{SECRET} b", "API_TOKEN=<TOKEN> b"),
        (f"API_TOKEN=<KEY>,{SECRET} b", "API_TOKEN=<TOKEN> b"),
        (f"API_TOKEN=<KEY>\\{SECRET} b", "API_TOKEN=<TOKEN> b"),
        (f"API_TOKEN=<KEY>\\n{SECRET} b", "API_TOKEN=<TOKEN> b"),
    ],
)
def test_a_sensitive_value_is_masked(text, shown):
    assert mask_assignments(text) == shown
    assert mask_assignments(shown) == shown


@pytest.mark.parametrize(
    "text",
    [
        "",
        "PLAIN=v",
        "API_TOKEN=",
        "API_TOKEN= next",
        "API_TOKEN=<TOKEN> next",
        "DB_PASSWORD=<MASKED> next",
        "API_TOKEN=<TOKEN>;ls && A_TOKEN=<TOKEN>&&ls",
        "(API_TOKEN=<TOKEN>), [API_TOKEN=<TOKEN>, 'API_TOKEN=<TOKEN>']",
        '{\\"Env\\": \\"API_TOKEN=<TOKEN>\\", 1}',
        "$API_TOKEN=x",
        # Options, which the command summarizer's patterns read
        "--api_token=x -token=x",
        "SSLKEYLOGFILE=/app/logs/keys.txt",
    ],
)
def test_a_text_without_a_sensitive_value_is_kept(text):
    assert mask_assignments(text) == text


@pytest.mark.parametrize("start", ["", "+ "], ids=["a command", "a trace"])
@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("API_TOKEN=X;ls -l", "API_TOKEN=<TOKEN>;ls -l"),
        ("API_TOKEN=X&&./run -v", "API_TOKEN=<TOKEN>&&./run -v"),
        ("API_TOKEN=X|cat", "API_TOKEN=<TOKEN>|cat"),
        ("curl h/?token=X&user=bob", "curl h/?token=<TOKEN>&user=bob"),
        # Inside quotes, or after a backslash, it belongs to the value
        ("API_TOKEN='a;X' b", "API_TOKEN=<TOKEN> b"),
        ("API_TOKEN=a\\;X b", "API_TOKEN=<TOKEN> b"),
        (
            'login "user=bob;db_password=a;X" b',
            'login "user=bob;db_password=<REDACTED>',
        ),
        ("API_TOKEN=$(a; b | c X) b", "API_TOKEN=<TOKEN> b"),
        ("'API_TOKEN=a;X' b", "'API_TOKEN=<TOKEN>' b"),
    ],
)
def test_in_a_shells_words_an_unquoted_value_ends_with_its_command(start, text, shown):
    # The value is one letter, which no other word of a row holds
    masked = mask_assignments(start + text, command=not start)

    assert masked == start + shown
    assert "X" not in masked


@pytest.mark.parametrize(
    "value",
    [
        f"abc'd\n{SECRET}'",
        f"\"a b\"'c\n{SECRET}'",
        f"$(printf %s \\\n  {SECRET}\n)",
        f"(\n  a\n  {SECRET}\n)",
        f"abc\\\n{SECRET}",
    ],
    ids=["a quote", "a second quote", "a substitution", "an array", "a joined line"],
)
def test_a_commands_value_runs_to_the_end_of_its_word(value):
    text = f"export API_TOKEN={value} b\nnext"

    assert mask_assignments(text, command=True) == "export API_TOKEN=<TOKEN> b\nnext"


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        (
            f"# don't log\nexport API_TOKEN=$(printf %s \\\n  {SECRET}\n)\ntrue",
            "# don't log\nexport API_TOKEN=<TOKEN>\ntrue",
        ),
        (
            f"true;# it's a list\nAPI_TOKENS=(a\n  {SECRET}\n)\ntrue",
            "true;# it's a list\nAPI_TOKENS=<TOKEN>\ntrue",
        ),
        ("# don't\nAPI_TOKEN=a;ls -l", "# don't\nAPI_TOKEN=<TOKEN>;ls -l"),
        (f"# API_TOKEN=a;{SECRET} b\nc", "# API_TOKEN=<TOKEN> b\nc"),
        # A value in a comment ends with its line, and the comment goes on after it
        (
            f"# API_TOKEN=it's\nexport B_TOKEN='{SECRET} b' c",
            "# API_TOKEN=<TOKEN>\nexport B_TOKEN=<TOKEN> c",
        ),
        (
            f"# API_TOKEN='a\nexport B_TOKEN='{SECRET} b' c",
            "# API_TOKEN=<TOKEN>\nexport B_TOKEN=<TOKEN> c",
        ),
        (
            f"# set API_TOKEN=a, it's bad\nexport B_TOKEN=a$(b\n{SECRET}) c",
            "# set API_TOKEN=<TOKEN> it's bad\nexport B_TOKEN=<TOKEN> c",
        ),
        # A comment in a value
        (f"API_TOKEN=$(a # it's )\n  {SECRET}) b", "API_TOKEN=<TOKEN> b"),
        (f"API_TOKENS=(a # it's )\n  {SECRET}) b", "API_TOKENS=<TOKEN> b"),
        # A # inside a word or quotes starts none
        (f"echo a#b A_TOKEN=$(a\n{SECRET}) c", "echo a#b A_TOKEN=<TOKEN> c"),
        (f"a#'b;A_TOKEN=a;{SECRET}\nc", "a#'b;A_TOKEN=<TOKEN>\nc"),
        (f"echo ' # ' A_TOKEN=$(a\n{SECRET}) c", "echo ' # ' A_TOKEN=<TOKEN> c"),
    ],
)
def test_a_comments_quote_opens_nothing_in_a_command(text, shown):
    assert mask_assignments(text, command=True) == shown
    assert mask_assignments(shown, command=True) == shown


def test_values_that_close_do_not_count_as_open_ones():
    # Many more than the open values that a text is read on for
    closed = "A_TOKEN=$(a\n)\n" * 50

    shown = mask_assignments(f"{closed}B_TOKEN=$(a\n{SECRET}) b", command=True)

    assert shown == "A_TOKEN=<TOKEN>\n" * 50 + "B_TOKEN=<TOKEN> b"


@pytest.mark.parametrize("after", ['echo "next"', 'echo " next"'])
def test_a_quote_around_an_assignment_does_not_run_over_lines(after):
    # The quote after the value closes the word that holds the assignment
    text = f'sh -c "run API_TOKEN={SECRET}"\n{after}'

    shown = mask_assignments(text, command=True)

    assert shown == f'sh -c "run API_TOKEN=<TOKEN>\n{after}'


def test_a_quote_left_open_in_a_trace_line_ends_with_the_line():
    text = f"+ echo 'a A_TOKEN={SECRET}\n+ B_TOKEN={SECRET};ls -l"

    shown = mask_assignments(text)

    assert shown == "+ echo 'a A_TOKEN=<TOKEN>\n+ B_TOKEN=<TOKEN>;ls -l"


@pytest.mark.parametrize(
    "value",
    [
        "$(" * 50_000,
        "`$(" * 30_000,
        "a[" * 50_000,
        "'\"" * 50_000,
        "x A_TOKEN=" * 30_000,
        "x;A_TOKEN='a' " * 30_000,
        # Without its bound this one takes some 25 seconds on a fast computer
        "\n+ A_TOKEN=''\"$(" * 2_000,
        "+ A_TOKEN=x 1%\r" * 8_000,
    ],
    # Without them a test's name is its whole value, and a log with such a line
    # is cut off there by some tools
    ids=[
        "open-substitutions",
        "backquotes-and-substitutions",
        "open-indexes",
        "alternating-quotes",
        "names-after-a-blank",
        "names-after-a-semicolon",
        "trace-lines-with-open-quotes",
        "progress-lines",
    ],
)
def test_a_value_with_many_marks_is_read_in_a_short_time(value):
    start = time.process_time()
    mask_assignments(f"+ API_TOKEN={value}\nTOKENS[{value}", command=False)
    mask_assignments(f"API_TOKEN={value}\nTOKENS[{value}", command=True)

    # One of these took 3.5 seconds on a computer of GitHub
    assert time.process_time() - start < 15


@pytest.mark.parametrize(
    ("command", "names"),
    [
        ("A=1 B+=2 C[0]=3 D=(4)", ["A", "B", "C", "D"]),
        ("export A B=2 'C'; echo D", ["A", "B", "C"]),
        ("read -r -p 'the; prompt' A B <<< C", ["A", "B"]),
        ("printf -v A '%s' B; printf -vC x", ["A", "C"]),
        ("printf -v \"A\" %s B; printf -v 'C[0]' x", ["A", "C"]),
        ("echo $A ${B} --c=d -De=f my-name=1 my.name=2", []),
    ],
)
def test_the_variables_a_command_sets(command, names):
    assert sorted({name for name, _ in assigned_values(command)}) == names


def test_only_a_commands_quoted_value_runs_over_lines_without_a_trace():
    text = f"export API_TOKEN='a\n{SECRET}'\nnext"

    assert mask_assignments(text, command=True) == "export API_TOKEN=<TOKEN>\nnext"
    assert mask_assignments(text) == f"export API_TOKEN=<TOKEN>\n{SECRET}'\nnext"


def test_an_inspect_copy_stays_json_and_hides_the_sensitive_variables():
    inspected = [
        {
            "Config": {
                "Env": [
                    f'API_TOKEN={SECRET} "two" words\nand lines \\ \u2713',
                    "PLAIN=a \u2713",
                ],
                "Cmd": ["sh", "-c", f"cd /a && DB_PASSWORD='{SECRET} b' ./run"],
            },
            "State": {"ExitCode": 0},
        }
    ]
    text = json.dumps(inspected, indent=4, ensure_ascii=False)

    shown = json.loads(mask_json_strings(text))

    assert shown == [
        {
            "Config": {
                "Env": ["API_TOKEN=<TOKEN>", "PLAIN=a \u2713"],
                "Cmd": ["sh", "-c", "cd /a && DB_PASSWORD=<REDACTED> ./run"],
            },
            "State": {"ExitCode": 0},
        }
    ]


@pytest.mark.parametrize("ensure_ascii", [True, False])
def test_a_json_text_without_a_secret_is_kept_byte_for_byte(ensure_ascii):
    text = json.dumps(
        {"Env": ['PLAIN=a \u2713 \\ "b"', "API_TOKEN="], "n": 1.50},
        indent=2,
        ensure_ascii=ensure_ascii,
    )

    assert mask_json_strings(text) == text


@pytest.mark.parametrize("cut", ['["API_TOKEN={}', '["\\q API_TOKEN={}"]'])
def test_a_json_text_that_cannot_be_read_is_masked_too(cut):
    assert SECRET not in mask_json_strings(cut.format(SECRET))


SHELLS = [path for path in map(shutil.which, ("bash", "dash", "sh")) if path]


@pytest.mark.parametrize("shell", SHELLS)
def test_env_prints_a_placeholder_for_each_sensitive_variable_that_is_set(shell):
    dump = environment_dump_command(["API_TOKEN", "PLAIN", "UNSET_SECRET", "my.token"])

    printed = subprocess.run(
        [shell, "-c", f"{dump}; echo end $API_TOKEN"],
        env={"API_TOKEN": f"{SECRET} b", "PLAIN": "v", "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()

    assert "API_TOKEN=<TOKEN>" in printed
    assert "my.token=<TOKEN>" in printed
    assert "PLAIN=v" in printed
    assert not [line for line in printed if line.startswith("UNSET_SECRET")]
    # The shell's own variable keeps the value
    assert printed[-1] == f"end {SECRET} b"


@pytest.mark.parametrize(
    ("variables", "names"),
    [
        ({"DB_PASSWORD": "hunt$er2"}, {"er2"}),
        ({"DB_PASS": "hunt${er2-x}y$z"}, {"er2", "z"}),
        ({"URL": "pg://bob:hunt$er2@$HOST/x"}, {"er2"}),
        # Two dollars are one, which opens no name
        ({"DB_PASSWORD": "hunt$$er2"}, set()),
        # A value that names another variable, a sensitive name, one that is given
        ({"DB_PASSWORD": "${FROM_OUTSIDE}"}, set()),
        ({"DB_PASSWORD": "a$API_TOKEN"}, set()),
        ({"DB_PASSWORD": "a$SALT", "SALT": "b"}, set()),
        ({"PLAIN": "a$HOST", "N": 1}, set()),
    ],
)
def test_the_names_that_are_a_part_of_a_secrets_own_text(variables, names):
    assert names_cut_from_secrets(variables.items()) == names


def test_only_the_addresses_are_read_when_no_name_is_sensitive():
    assert environment_dump_command(["PLAIN", "PATH", "SSLKEYLOGFILE"]) == (
        "env | LC_ALL=C sed 's|://[^/[:space:]][^/[:space:]]*@|://<REDACTED>@|g'"
    )


ANY_BYTES = 'it\'s "q" \\ `t` $(false) $HOME é\udcff * ;&|\nnext line\ttab'


@pytest.mark.parametrize("shell", SHELLS)
def test_env_hides_what_takes_in_a_secret_and_keeps_every_other_byte(shell):
    dump = environment_dump_command(["DSN", "PLAIN", "UNSET"], {"DSN", "UNSET"})

    printed = subprocess.run(
        [shell, "-c", f'{dump}; printf %s "$DSN"'],
        env={
            "PATH": "/usr/bin:/bin",
            "DSN": f"{ANY_BYTES}{SECRET}",
            "PLAIN": ANY_BYTES,
            "NO_USER": "https://@h:4443/",
            "TYPED": f"pg://a:{SECRET}é\udcff'\"#?@h/x {ANY_BYTES}",
        },
        capture_output=True,
        encoding="utf-8",
        errors="surrogateescape",
        check=True,
    )

    assert printed.stderr == ""
    lines, held = printed.stdout.rsplit("\n", 1)[0], printed.stdout
    assert held.endswith(f"\n{ANY_BYTES}{SECRET}")
    assert "\nDSN=<REDACTED>\n" in f"\n{lines}"
    assert f"\nPLAIN={ANY_BYTES}\n" in f"\n{lines}"
    assert "\nNO_USER=https://@h:4443/\n" in f"\n{lines}"
    assert f"\nTYPED=pg://<REDACTED>@h/x {ANY_BYTES}\n" in f"\n{lines}"
    assert "UNSET" not in lines


# What takes in a secret.


@pytest.mark.parametrize(
    ("variables", "names"),
    [
        ({"DSN": "pg://$DB_PASSWORD@h"}, {"DSN"}),
        ({"DSN": "pg://${DB_PASSWORD:-x}@h"}, {"DSN"}),
        # Through others, in any order, and in a circle
        ({"C": "$B", "B": "$A", "A": "$MY_TOKEN", "D": "$E"}, {"A", "B", "C"}),
        ({"A": "$B", "B": "$A$MY_TOKEN"}, {"A", "B"}),
        ({"A": "$B", "B": "$A"}, set()),
        ({"A": "${X:+$MY_TOKEN}", "B": "$(printf %s $MY_TOKEN)"}, {"A", "B"}),
        # A harmless variable, a longer name, a dollar, the word for one that is set
        ({"A": "$PLAIN", "PLAIN": 1, "B": None}, set()),
        ({"A": "$MY_TOKEN_FILE"}, set()),
        ({"A": "$$MY_TOKEN", "B": "${MY_TOKEN+set}", "C": "MY_TOKEN"}, set()),
        ({"MY_TOKEN": "$DB_PASSWORD", "A": "x$$$MY_TOKEN"}, {"MY_TOKEN", "A"}),
    ],
)
def test_the_variables_that_take_in_a_secret(variables, names):
    assert secret_bearing_names(variables.items()) == names


def test_a_name_that_is_set_twice_takes_in_what_either_value_does():
    variables = [("A", "$MY_TOKEN"), ("A", "x"), ("B", "$A")]

    assert secret_bearing_names(variables) == {"A", "B"}


def test_a_typed_address_counts_for_the_commands_only():
    variables = {
        "TYPED": "pg://admin:x@h",
        "URL": "pg://$CRED@h",
        "CRED": "x",
        "AGAIN": "$TYPED",
        "PLAIN": "https://h/x@y",
        "A": "$MY_TOKEN",
    }

    assert secret_bearing_names(variables.items()) == {"A"}
    assert secret_bearing_names(variables.items(), addresses=True) == {
        "TYPED",
        "URL",
        "AGAIN",
        "A",
    }


@pytest.mark.parametrize(
    ("command", "names"),
    [
        ("export A=$MY_TOKEN B=x; echo $MY_TOKEN", {"A"}),
        ("A='x y' B=\"$(cat $MY_TOKEN)\" C=3", {"B"}),
        ("export B; printf -v A %s $MY_TOKEN\nread C < f", {"A"}),
        ("read A B <<< $MY_TOKEN", {"A", "B"}),
        ("A='$MY_TOKEN\nB=x", {"A"}),
    ],
)
def test_the_variables_a_command_sets_from_a_secret(command, names):
    assert secret_bearing_names(assigned_values(command)) == names


def test_a_text_hides_the_variables_that_take_in_a_secret():
    text = f"+ export 'DSN=a {SECRET}' PLAIN=v DSN2=w"
    shown = "+ export 'DSN=<REDACTED>' PLAIN=v DSN2=w"

    assert mask_assignments(text, secret_bearing={"DSN"}) == shown
    assert mask_json_strings(json.dumps([text]), secret_bearing={"DSN"}) == (
        json.dumps([shown])
    )


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("pg://admin:X@h:5432/x", "pg://<REDACTED>@h:5432/x"),
        ("pg://X@h", "pg://<REDACTED>@h"),
        # Up to the last @ before the path
        ("a http://u:X@X#?;'\"X@h/p@v1 b", "a http://<REDACTED>@h/p@v1 b"),
        ("m://u:X@h,n://v:X@i", "m://<REDACTED>@h,n://<REDACTED>@i"),
        ("m://u:X@h, n://v:X@i", "m://<REDACTED>@h, n://<REDACTED>@i"),
        ('["pg://u:X@h/a"]', '["pg://<REDACTED>@h/a"]'),
    ],
)
def test_an_address_hides_its_user_name_and_password(text, shown):
    for hides in (mask_addresses, mask_sensitive, mask_json_strings):
        assert hides(text if hides is not mask_json_strings else json.dumps(text)) == (
            shown if hides is not mask_json_strings else json.dumps(shown)
        )
    assert mask_addresses(shown) == shown


@pytest.mark.parametrize(
    "text",
    [
        "https://h:4443/a?b=c#d",
        "write to someone@h.example or https://h.example",
        "https://h/someone@h.example",
        "git+https://h/project@v1",
        "user@h:/a/b",
        "https://@{server:ip}:4443/",
        "://",
    ],
)
def test_a_text_without_a_password_in_an_address_is_kept(text):
    assert mask_addresses(text) == text
    assert mask_json_strings(json.dumps(text)) == json.dumps(text)
