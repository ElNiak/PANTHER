"""The command validator reads shell quoting the way bash reads it.

A quote inside the other kind of quote, an escaped quote, a quote in a
comment and a quote in a here-document's body are text, so a correctly quoted
command passes; a quote that is really left open is still refused, and the
command builder raises. A '#' right after the ')' of a command substitution,
an arithmetic expansion, an array or a process substitution is part of the
word, not a comment; a case pattern's ')' closes no substitution. Each
redirection operator needs a word: another operator right after a '<<<', such
as the fourth '<' of '<<<<', a separator, a comment or the end is refused, as
bash refuses it, while a process substitution is a word. What only looks like
an operator or an open quote, in '${ }', '(( ))', '[[ ]]', "$'...'" or quotes
nested in an expansion, is text. The builder's advisory checks name only what
is there: a version directory or a timeout's seconds are no malformed
redirection, a digit run before '/dev/null' right after a redirection, a
separator or an '=' is, a variable inside quotes is not unquoted, '||' is one
separator, only a quote left open gets the quote hint, and only a one-line
here-document is called one.
"""

import logging
import resource
import shlex
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from panther.config.core.models import ProtocolRole
from panther.config.core.models.experiment import TestConfig
from panther.config.core.models.global_config import GlobalConfig
from panther.core.command_processor.builders import (
    ServiceCommandBuilder,
    service_builder,
)
from panther.core.command_processor.core.validator import CommandValidator
from panther.core.command_processor.utils.shell_utils import validate_redirection_syntax
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.execution_environment.gdb.config_schema import (
    GdbConfig,
)
from panther.plugins.environments.execution_environment.gdb.gdb import GdbEnvironment
from panther.plugins.environments.execution_environment.helgrind.config_schema import (
    HelgrindConfig,
)
from panther.plugins.environments.execution_environment.helgrind.helgrind import (
    HelgrindEnvironment,
)
from panther.plugins.environments.execution_environment.memcheck.config_schema import (
    MemcheckConfig,
)
from panther.plugins.environments.execution_environment.memcheck.memcheck import (
    MemcheckEnvironment,
)
from panther.plugins.environments.execution_environment.strace.config_schema import (
    StraceConfig,
)
from panther.plugins.environments.execution_environment.strace.strace import (
    StraceEnvironment,
)

SERVICE = "server"
TIMESTAMP = "ts1"
QUOTE_HINT = "Check for unmatched quotes"
REDIRECTION_ERROR = "REDIRECTION ERROR"
SEPARATOR_WARNING = "possible injection attempt"
HERE_DOCUMENT_ADVICE = "Using HEREDOC for single-line command"

CORRECTLY_QUOTED = [
    pytest.param("echo " + shlex.quote("it's"), id="quoted-apostrophe"),
    pytest.param("echo " + shlex.quote('say "hi'), id="quoted-double-quote"),
    pytest.param('echo "it\'s"', id="apostrophe-in-double-quotes"),
    pytest.param("echo it\\'s", id="escaped-apostrophe"),
    pytest.param("# don't\necho ok", id="apostrophe-in-a-comment"),
    pytest.param("echo ok # don't", id="apostrophe-in-a-trailing-comment"),
    pytest.param(
        "cat > /tmp/script << 'EOF'\nset environment GREETING=it's\nEOF",
        id="apostrophe-in-a-here-document",
    ),
    pytest.param(
        'cat > /tmp/script <<-EOF\n\tsay "hi\n\tEOF\necho done',
        id="double-quote-in-a-tab-stripped-here-document",
    ),
    pytest.param("echo $# ${#x} a#b", id="hash-inside-a-word"),
    pytest.param('echo "a\\"b"', id="escaped-double-quote-in-double-quotes"),
    pytest.param("(echo a)#it's", id="apostrophe-in-a-comment-after-a-subshell"),
    pytest.param(
        "echo $(date) #it's", id="apostrophe-in-a-comment-after-a-substitution"
    ),
    pytest.param("cat <<<<(echo a)", id="string-from-a-process-substitution"),
    pytest.param("cat <<<>(cat)", id="string-from-an-output-process-substitution"),
    pytest.param("echo '<<<<x'", id="operators-in-single-quotes"),
    pytest.param('echo "<<<<x"', id="operators-in-double-quotes"),
    pytest.param("echo ok # <<<<x", id="operators-in-a-comment"),
    pytest.param(
        "cat <<EOF\n<<<<<<< HEAD\n<<<>\nEOF", id="operators-in-a-here-document"
    ),
    pytest.param("echo $((1 <<<< 2))", id="operators-in-arithmetic"),
    pytest.param("echo ${x#<<<<}", id="operators-in-a-prefix"),
    pytest.param("echo ${line##<<<<<<< }", id="a-merge-marker-in-a-prefix"),
    pytest.param("echo ${x/<<</z}", id="operators-in-a-replacement"),
    pytest.param("echo ${x:-<<<>}", id="operators-in-a-default"),
    pytest.param("echo ${x%<;*}", id="operator-and-separator-in-a-suffix"),
    pytest.param(
        "cat <<<<\\\n(echo a)", id="escaped-newline-in-a-process-substitution"
    ),
    pytest.param(
        "cat <<<>\\\n(cat)", id="escaped-newline-in-an-output-process-substitution"
    ),
    pytest.param("cat <\\\n<EOF\nit's\nEOF", id="escaped-newline-in-an-operator"),
    pytest.param("cat < \\\n/dev/null", id="escaped-newline-before-the-word"),
    pytest.param('echo "$(echo "it\'s")"', id="quotes-in-a-quoted-substitution"),
    pytest.param(
        'echo "$(echo "<<<<x")"', id="operators-in-a-quoted-substitutions-quotes"
    ),
    pytest.param(
        'echo "$(echo "<<<>x")"', id="output-operator-in-a-substitutions-quotes"
    ),
    pytest.param('echo "`echo "<<<<x"`"', id="operators-in-a-quoted-backquotes-quotes"),
    pytest.param('echo "${y:-"<<<<"}"', id="operators-in-a-quoted-defaults-quotes"),
    pytest.param("echo $'it\\'s'", id="escaped-apostrophe-in-ansi-quotes"),
    pytest.param("printf %s $'it\\'s <<<<'", id="operators-in-ansi-quotes"),
    pytest.param("echo $'it\\'s <<<<' # don't", id="ansi-quotes-then-a-comment"),
    pytest.param("echo \"$'it's\"", id="ansi-quotes-sign-in-double-quotes"),
    pytest.param(
        "(( y = 1 << n ))\necho 'a\nn\nb'", id="shift-in-an-arithmetic-command"
    ),
    pytest.param(
        "for ((i = 1; i << 2 < 9; i++)); do\necho 'a\n2\nb'\ndone",
        id="shift-in-an-arithmetic-loop",
    ),
    pytest.param("echo $((echo a); echo b)", id="subshell-first-in-a-substitution"),
    pytest.param("[[ a < b && b > a ]]", id="comparisons-in-a-test"),
    pytest.param("(( a < b || a > b ))", id="comparisons-in-arithmetic"),
    pytest.param("cat <<''\nit's\n\necho a", id="here-document-up-to-an-empty-line"),
    pytest.param("echo a >> b", id="append"),
    pytest.param("echo a >| b", id="write-over"),
    pytest.param("echo a >& b", id="both-streams-by-descriptor"),
    pytest.param("cat <& 0", id="copied-input"),
    pytest.param("cat <> b", id="read-and-write"),
    pytest.param("echo a &> b", id="both-streams"),
    pytest.param("echo a 2>&1", id="joined-streams"),
    pytest.param("cat <&-", id="closed-input"),
    pytest.param("echo a > $(echo b)", id="target-from-a-substitution"),
    pytest.param("echo a > <(cat)", id="target-from-a-process-substitution"),
    pytest.param("echo $(case x in (x) echo a;; esac)", id="case-in-a-substitution"),
]

# Read so by a later bash than the 3.2 of macOS, which refuses them
CORRECT_FOR_A_NEWER_BASH = [
    pytest.param("echo a &>> b", id="both-streams-appended"),
    pytest.param("echo $(case x in x) echo a;; esac)", id="case-pattern"),
    pytest.param(
        'echo "$(case x in x) echo "it\'s";; esac)"', id="case-pattern-in-quotes"
    ),
    pytest.param(
        "echo $(case x in x) echo a;; esac)#it", id="case-pattern-then-a-hash"
    ),
    pytest.param('echo "${x:-it\'s}"', id="apostrophe-in-a-quoted-default"),
    pytest.param(
        "echo \"$(cat <<'EOF'\nit's\nEOF\n)\"", id="here-document-in-a-substitution"
    ),
]

LEFT_OPEN = [
    pytest.param("echo 'abc", "Unbalanced single quotes", id="single-quote"),
    pytest.param('echo "abc', "Unbalanced double quotes", id="double-quote"),
    pytest.param(
        "echo \\'x'", "Unbalanced single quotes", id="quote-after-an-escaped-one"
    ),
    pytest.param("echo a#'b", "Unbalanced single quotes", id="quote-after-a-hash"),
    pytest.param(
        "cat << EOF\nit's\nEOF\necho 'abc",
        "Unbalanced single quotes",
        id="quote-after-a-here-document",
    ),
    pytest.param(
        "echo $((1<<2)) 'abc", "Unbalanced single quotes", id="quote-after-a-shift"
    ),
    pytest.param(
        "cat <<< 'a b' 'abc", "Unbalanced single quotes", id="quote-after-a-string"
    ),
    pytest.param(
        "cat <<'EOF'\nit's\nEOF\necho 'x",
        "Unbalanced single quotes",
        id="quote-after-a-quoted-delimiters-body",
    ),
    pytest.param(
        "cat <<-EOF\n\tit's\n\tEOF\necho 'x",
        "Unbalanced single quotes",
        id="quote-after-a-tab-stripped-body",
    ),
    pytest.param(
        "echo $((1<<2))\necho 'x",
        "Unbalanced single quotes",
        id="quote-on-the-line-after-a-shift",
    ),
    pytest.param(
        "echo $(date)#'x",
        "Unbalanced single quotes",
        id="quote-after-a-substitution-and-a-hash",
    ),
    pytest.param(
        "echo $((1+2))#'x",
        "Unbalanced single quotes",
        id="quote-after-arithmetic-and-a-hash",
    ),
    pytest.param(
        "a=( 'x' )#'y", "Unbalanced single quotes", id="quote-after-an-array-and-a-hash"
    ),
    pytest.param(
        "cat <(echo a)#'x",
        "Unbalanced single quotes",
        id="quote-after-a-process-substitution-and-a-hash",
    ),
    pytest.param(
        "echo a >(cat)#'x",
        "Unbalanced single quotes",
        id="quote-after-an-output-process-substitution-and-a-hash",
    ),
    pytest.param(
        "echo $( (echo a) )#'x",
        "Unbalanced single quotes",
        id="quote-after-a-subshell-inside-a-substitution-and-a-hash",
    ),
    pytest.param(
        "echo $(case x in x) echo a;; esac)#'x",
        "Unbalanced single quotes",
        id="quote-after-a-case-pattern-in-a-substitution-and-a-hash",
    ),
    pytest.param(
        "echo $(case x in (x) echo a;; esac)#'x",
        "Unbalanced single quotes",
        id="quote-after-a-whole-case-pattern-in-a-substitution-and-a-hash",
    ),
    pytest.param(
        "(( y = 1 << 2 ))\necho 'x",
        "Unbalanced single quotes",
        id="quote-on-the-line-after-an-arithmetic-command",
    ),
    pytest.param(
        "echo ${x#<<E}\necho 'x",
        "Unbalanced single quotes",
        id="quote-on-the-line-after-a-prefix",
    ),
    pytest.param(
        "echo $'a\\'", "Unbalanced single quotes", id="ansi-quotes-escaped-end"
    ),
    pytest.param(
        'echo "$(echo "a)"',
        "Unbalanced double quotes",
        id="double-quote-in-a-quoted-substitution",
    ),
]

MISSING_WORD = [
    pytest.param(
        "cat <<<<EOF\nit's\nEOF", "<<<", id="string-operator-then-a-redirection"
    ),
    pytest.param(
        "cat <<<<<EOF\nit's\nEOF", "<<<", id="string-operator-then-a-here-document"
    ),
    pytest.param(
        "cat <<<<EOF\nEOF", "<<<", id="string-operator-then-an-input-redirection"
    ),
    pytest.param("cat <<<>out", "<<<", id="string-operator-then-an-output-redirection"),
    pytest.param(
        "cat <<<<<(echo a)",
        "<<<",
        id="string-operator-then-a-here-document-and-a-paren",
    ),
    pytest.param("cat <<", "<<", id="here-document-at-the-end"),
    pytest.param("cat <<-", "<<-", id="tab-stripped-here-document-at-the-end"),
    pytest.param("cat << <EOF", "<<", id="here-document-then-a-redirection"),
    pytest.param("cat << # EOF", "<<", id="here-document-then-a-comment"),
    pytest.param("cat <", "<", id="input-at-the-end"),
    pytest.param("cat < >x", "<", id="input-then-an-output"),
    pytest.param("cat < # x", "<", id="input-then-a-comment"),
    pytest.param("cat <<< <EOF", "<<<", id="string-operator-blank-then-an-input"),
    pytest.param("cat <<<", "<<<", id="string-operator-at-the-end"),
    pytest.param("cat <<<(echo a)", "<<<", id="string-operator-then-a-paren"),
    pytest.param("cat <<<; echo a", "<<<", id="string-operator-then-a-semicolon"),
    pytest.param("cat <<< | cat", "<<<", id="string-operator-then-a-pipe"),
    pytest.param("cat <<< &", "<<<", id="string-operator-then-a-background-sign"),
    pytest.param("cat <<<\necho a", "<<<", id="string-operator-then-a-newline"),
    pytest.param("cat <<< # a", "<<<", id="string-operator-then-a-comment"),
    pytest.param("echo a >", ">", id="output-at-the-end"),
    pytest.param("echo a >\necho b", ">", id="output-then-a-newline"),
    pytest.param("(echo a >)", ">", id="output-then-a-closing-paren"),
    pytest.param("echo a >>", ">>", id="append-at-the-end"),
    pytest.param("echo a 2>&; echo b", ">&", id="joined-streams-then-a-semicolon"),
    pytest.param("echo a &>", "&>", id="both-streams-at-the-end"),
]


@pytest.fixture(autouse=True)
def fresh_event_manager():
    """Leave no environment subscribed to the process-wide event manager."""
    EventManager.reset_instance()
    yield
    EventManager.reset_instance()


@pytest.fixture(autouse=True)
def keep_the_core_limit(monkeypatch):
    """Keep gdb's setup from lifting the test process's own core-size limit."""
    monkeypatch.setattr(resource, "setrlimit", lambda *args: None)


@pytest.fixture
def builder_log(caplog):
    """Capture the builder's own WARNING records, whatever its propagation."""
    logger = logging.getLogger(service_builder.__name__)
    logger.addHandler(caplog.handler)
    caplog.set_level(logging.WARNING, logger=service_builder.__name__)
    yield caplog
    logger.removeHandler(caplog.handler)


def _builder_warnings(caplog):
    return [record.getMessage() for record in caplog.records]


@pytest.mark.parametrize("command", CORRECTLY_QUOTED + CORRECT_FOR_A_NEWER_BASH)
def test_a_correctly_quoted_command_is_added(command):
    builder = ServiceCommandBuilder(ProtocolRole.SERVER)

    builder.add_command(command)

    assert [c.command for c in builder.build_commands()] == [command]
    assert CommandValidator().validate_command(command).errors == []


@pytest.mark.parametrize(("command", "error"), LEFT_OPEN)
def test_a_quote_left_open_is_refused(command, error):
    assert CommandValidator().validate_command(command).errors == [error]
    with pytest.raises(ValueError, match="Command validation failed") as refusal:
        ServiceCommandBuilder(ProtocolRole.SERVER).add_command(command)
    assert error in str(refusal.value)


@pytest.mark.parametrize(
    ("command", "operator"),
    [
        *MISSING_WORD,
        # An older bash finds these only when it runs them
        pytest.param("echo $(cat <)", "<", id="input-at-a-substitutions-end"),
        pytest.param('echo "$(cat <<<)"', "<<<", id="string-operator-in-a-quoted-one"),
        pytest.param("echo `cat <`", "<", id="input-at-a-backquotes-end"),
    ],
)
def test_a_redirection_without_its_word_is_refused(command, operator):
    error = f"Missing word after '{operator}'"

    assert CommandValidator().validate_command(command).errors == [error]
    with pytest.raises(ValueError, match="Command validation failed") as refusal:
        ServiceCommandBuilder(ProtocolRole.SERVER).add_command(command)
    assert error in str(refusal.value)


@pytest.mark.parametrize("opener", ["$(", "((", "${x:-", '"$(', "a=(", "`\\`"])
def test_a_text_that_nests_too_deep_is_read_to_an_answer(opener):
    assert CommandValidator().validate_command(opener * 2000) is not None


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash reads the cases")
@pytest.mark.parametrize(
    ("command", "parses"),
    [
        *[pytest.param(p.values[0], True, id=p.id) for p in CORRECTLY_QUOTED],
        *[pytest.param(p.values[0], False, id=p.id) for p in LEFT_OPEN],
        *[pytest.param(p.values[0], False, id=p.id) for p in MISSING_WORD],
    ],
)
def test_bash_reads_each_case_the_same_way(tmp_path, command, parses):
    script = tmp_path / "case.sh"
    script.write_text(command + "\n")

    result = subprocess.run(
        ["bash", "-n", str(script)], capture_output=True, text=True, check=False
    )

    assert (result.returncode == 0) is parses, result.stderr


@pytest.mark.parametrize(
    "command",
    [
        pytest.param(
            "cp $PYTHON_IVY_DIR/ivy/include/1.7/quic_server_test_stream.h "
            "/app/logs/compile/quic_server_test_stream.h 2>&1",
            id="version-directory",
        ),
        pytest.param(
            'timeout 300 /usr/bin/gdb --batch --command /app/logs/s.gdb --args "$@"',
            id="timeout-seconds",
        ),
        pytest.param("cmd 2 /tmp/x", id="digit-then-path"),
        pytest.param("head -n 50 /f", id="count-then-path"),
        pytest.param("x2/dev/null", id="digits-inside-a-word"),
        pytest.param("cmd 22 /dev/null", id="two-digits-then-device"),
    ],
)
def test_a_valid_command_has_no_redirection_error(builder_log, command):
    assert validate_redirection_syntax(command)

    ServiceCommandBuilder(ProtocolRole.SERVER).add_command(command)

    assert not any(REDIRECTION_ERROR in w for w in _builder_warnings(builder_log))


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("cmd 2/dev/null", id="digit-slash-dev-null"),
        pytest.param("cmd 2/tmp/x", id="digit-slash-path"),
        pytest.param("cmd 2 /dev/null", id="digit-space-device"),
        pytest.param("cmd >2/dev/null", id="operator-then-digit-slash"),
        pytest.param("cmd>2/dev/null", id="word-operator-then-digit-slash"),
        pytest.param("cmd &>2/dev/null", id="both-streams-then-digit-slash"),
        pytest.param("cmd;2/dev/null", id="separator-then-digit-slash"),
        pytest.param("x=2/dev/null", id="assignment-then-digit-slash"),
        pytest.param("cmd |2/dev/null", id="pipe-then-digit-slash"),
    ],
)
def test_a_missing_redirection_operator_is_still_reported(builder_log, command):
    assert not validate_redirection_syntax(command)

    ServiceCommandBuilder(ProtocolRole.SERVER).add_command(command)

    assert any(REDIRECTION_ERROR in w for w in _builder_warnings(builder_log))


def test_an_unquoted_variable_gets_no_quote_hint(capsys):
    ServiceCommandBuilder(ProtocolRole.SERVER).add_command("cp $SOURCE /app/logs/x")

    printed = capsys.readouterr().out
    assert "Unquoted variables detected: $SOURCE" in printed
    assert QUOTE_HINT not in printed


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("cat <<< word", id="here-string"),
        pytest.param("echo 'cat <<EOF'", id="quoted"),
        pytest.param("cat <<EOF\na\nEOF", id="several-lines"),
    ],
)
def test_a_command_without_a_one_line_here_document_gets_no_such_advice(
    builder_log, command
):
    ServiceCommandBuilder(ProtocolRole.SERVER).add_command(command)

    assert not any(HERE_DOCUMENT_ADVICE in w for w in _builder_warnings(builder_log))


@pytest.mark.parametrize("command", ["cat <<EOF", "cd /app && cat <<-'EOF' > a"])
def test_a_one_line_here_document_gets_the_advice(builder_log, command):
    ServiceCommandBuilder(ProtocolRole.SERVER).add_command(command)

    assert any(HERE_DOCUMENT_ADVICE in w for w in _builder_warnings(builder_log))


def test_a_quote_left_open_gets_the_quote_hint(capsys):
    with pytest.raises(ValueError, match="Unbalanced single quotes"):
        ServiceCommandBuilder(ProtocolRole.SERVER).add_command("echo 'abc")

    assert QUOTE_HINT in capsys.readouterr().out


@pytest.mark.parametrize(
    "command",
    [
        pytest.param('echo "Uninit: $uninit_count"', id="after-text"),
        pytest.param('echo "$uninit_count more"', id="before-text"),
        pytest.param("echo '$uninit_count'", id="single-quoted"),
        pytest.param("cat > f << 'EOF'\nx/5i $pc\nEOF", id="here-document"),
        pytest.param("echo ok # $uninit_count", id="comment"),
    ],
)
def test_a_variable_that_is_not_unquoted_is_not_reported(command):
    warnings = CommandValidator().validate_command(command).warnings

    assert not any("Unquoted variables" in w for w in warnings), warnings


def test_a_variable_in_quotes_nested_in_a_substitution_is_not_reported():
    warnings = CommandValidator().validate_command('cd "$(dirname "$tool")"').warnings

    assert not any("Unquoted variables" in w for w in warnings), warnings


def test_an_unquoted_variable_is_reported_by_its_whole_name():
    warnings = CommandValidator().validate_command("echo $uninit_count").warnings

    assert "Unquoted variables detected: $uninit_count" in warnings


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("a || b && c", id="or-and"),
        pytest.param("a | b | c || d", id="three-pipes-then-or"),
        pytest.param("a; b; c; d; e\nf", id="multi-line-script"),
    ],
)
def test_three_or_fewer_separators_or_a_script_get_no_injection_warning(command):
    warnings = CommandValidator().validate_command(command).warnings

    assert not any(SEPARATOR_WARNING in w for w in warnings), warnings


def test_four_separators_on_one_line_get_the_injection_warning():
    warnings = CommandValidator().validate_command("a; b; c; d; e").warnings

    assert any(SEPARATOR_WARNING in w for w in warnings), warnings


def _set_up(env):
    """Set the environment up for one service and return the service."""
    service = SimpleNamespace(
        service_name=SERVICE,
        role=ProtocolRole.SERVER,
        run_cmd={"pre_run_cmds": [], "post_run_cmds": []},
        environments={},
        service_config_to_test=SimpleNamespace(implementation=SimpleNamespace()),
    )
    env.setup_environment(
        services_managers=[service],
        test_config=MagicMock(spec=TestConfig),
        global_config=GlobalConfig(),
        timestamp=TIMESTAMP,
        plugin_manager=MagicMock(),
    )
    return service


ENVIRONMENTS = [
    pytest.param(GdbEnvironment, GdbConfig, "gdb", id="gdb"),
    pytest.param(MemcheckEnvironment, MemcheckConfig, "memcheck", id="memcheck"),
    pytest.param(HelgrindEnvironment, HelgrindConfig, "helgrind", id="helgrind"),
    pytest.param(StraceEnvironment, StraceConfig, "strace", id="strace"),
]


@pytest.mark.parametrize(("environment", "config", "name"), ENVIRONMENTS)
def test_an_environments_default_commands_pass_the_validator(
    tmp_path, capsys, environment, config, name
):
    env = environment(
        config(), str(tmp_path), "execution_environment", name, EventManager()
    )

    service = _set_up(env)

    commands = service.run_cmd["pre_run_cmds"] + service.run_cmd["post_run_cmds"]
    assert commands
    for command in commands:
        assert CommandValidator().validate_command(command).errors == [], command
    printed = capsys.readouterr().out
    for banner in (REDIRECTION_ERROR, QUOTE_HINT, SEPARATOR_WARNING):
        assert banner not in printed


def test_a_memcheck_comment_with_an_apostrophe_is_set_up(tmp_path):
    env = MemcheckEnvironment(
        MemcheckConfig(xml_user_comment="it's"),
        str(tmp_path),
        "execution_environment",
        "memcheck",
        EventManager(),
    )

    service = _set_up(env)

    comment = shlex.quote("--xml-user-comment=it's")
    assert any(comment in c for c in service.run_cmd["pre_run_cmds"])
