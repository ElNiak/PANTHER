"""The command validator refuses a dangerous command only where a shell runs it.

``eval``, ``mkfs``, ``format``, ``dd if=/dev/zero``, a fork bomb, a write to a
system file and the delete of the whole disk are refused wherever a shell runs
them: in a substitution, also one in double quotes, in the text of ``bash -c``,
in a here-document given to a shell, through a pipe or a variable. The same
names in a text that is only printed, in a comment or in a file's name pass.
Every usual spelling of the delete of the whole disk is refused. As soon as a
program or a script's file is not known letter by letter, the whole command is
searched for the names.

The commands here are only read, as text: no test runs one.
"""

import shlex
import time

import pytest

from panther.config.core.models import ProtocolRole
from panther.core.command_processor.builders import ServiceCommandBuilder
from panther.core.command_processor.core.validator import CommandValidator

EVAL = "Use of 'eval' detected - this is a security risk"
MKFS = "Dangerous command pattern detected: mkfs"
RM_ROOT = "Dangerous command pattern detected: rm -rf /"
FORMAT = "Dangerous command pattern detected: format"
ZEROES = "Dangerous command pattern detected: dd if=/dev/zero"
FORK_BOMB = "Dangerous command pattern detected: :(){ :|:& };:"
HOSTS = "Attempting to write to system file: /etc/hosts"


def errors_of(command):
    return CommandValidator().validate_command(command).errors


HARMLESS = [
    pytest.param("cat /app/mkfs.log", id="file-name"),
    pytest.param("ls /app/mkfs_notes", id="longer-file-name"),
    pytest.param("cp /app/eval/x /app/logs/", id="folder-name"),
    pytest.param("/app/eval/run.sh --quick", id="programs-folder"),
    pytest.param("server -o /app/eval/x --log /app/mkfs.log", id="options-files"),
    pytest.param('server -o "$DIR/eval/$NAME.log"', id="file-with-variables"),
    pytest.param("python3 main.py eval", id="bare-argument"),
    pytest.param("MODE=eval python3 train.py", id="variables-value"),
    pytest.param("bash /app/eval/run.sh", id="scripts-folder"),
    pytest.param("cd /app/eval && ./run.sh", id="changed-folder"),
    pytest.param("cat /app/eval/in.log | python3 /app/x.py", id="piped-file"),
    pytest.param("rm -rf /app/eval", id="deleted-folder"),
    pytest.param("which mkfs", id="looked-up-program"),
    pytest.param("command -v mkfs", id="program-looked-up-by-command"),
    pytest.param("find / -name mkfs", id="name-to-find"),
    pytest.param("grep -r 'eval ' /app/src | head -5", id="text-to-find"),
    pytest.param("echo 'eval of the model'", id="printed-text"),
    pytest.param('echo "log format a: text"', id="printed-format"),
    pytest.param("echo 'see > /etc/hosts'", id="printed-redirection"),
    pytest.param("echo 'rm -rf /'", id="printed-delete"),
    pytest.param("echo 'never rm -rf / here'", id="printed-delete-in-a-sentence"),
    pytest.param("echo 'rm -rf /;'", id="printed-delete-and-separator"),
    pytest.param('echo "rm -rf /)"', id="printed-delete-and-parenthesis"),
    pytest.param('echo "$(echo "eval it\'s")"', id="printed-in-a-substitution"),
    pytest.param("bash -c 'echo \"rm -rf / is bad\"'", id="printed-by-a-shell-text"),
    pytest.param(
        "bash <<'EOF'\necho \"rm -rf / is bad\"\nEOF", id="printed-by-a-shells-document"
    ),
    pytest.param("# rm -rf / here", id="comment"),
    pytest.param("ls # mkfs or eval x", id="trailing-comment"),
    pytest.param("echo 'eval of it' > /app/logs/notes.txt", id="text-to-a-text-file"),
    pytest.param("echo 'eval of it' | tee /app/a.log", id="text-to-a-log-by-tee"),
    pytest.param(
        "cat <<EOF > /app/logs/x.txt\nrm -rf / is bad\nEOF",
        id="here-document-to-a-text-file",
    ),
    pytest.param("format --check /app", id="a-program-named-format"),
    pytest.param("echo x > .profile_data", id="longer-name-than-a-system-files"),
    pytest.param(
        "echo $((: $(cat <<E) ); echo b)\neval of it\nE",
        id="here-document-of-a-subshell",
    ),
    pytest.param("cd /app/mkfs && ls", id="folder-to-change-to"),
    pytest.param("mkdir -p /app/mkfs", id="folder-to-make"),
    pytest.param("rm -f /app/mkfs", id="file-to-delete"),
    pytest.param("touch /app/mkfs", id="file-to-touch"),
    pytest.param("test -f /app/mkfs && echo yes", id="file-to-test"),
    pytest.param("[ -f /app/mkfs ] && echo yes", id="file-to-test-in-brackets"),
    pytest.param("less /app/mkfs", id="file-to-read"),
    pytest.param("gcc mkfs.c -o x", id="file-to-compile"),
    pytest.param("timeout 60 python3 main.py eval", id="argument-after-a-timeout"),
    pytest.param("nohup python3 train.py eval &", id="argument-after-nohup"),
    pytest.param("env MODE=eval ./run", id="value-for-a-program"),
    pytest.param("tar -C /app/eval -xf /app/eval.tar", id="folder-after-an-option"),
    pytest.param("cat a.log | sort | grep 'eval '", id="text-to-find-in-a-pipe"),
    pytest.param("echo 'eval failed' >&2; ./run", id="text-for-the-error-output"),
    pytest.param("time -p ./run /app/eval/x", id="argument-of-a-timed-program"),
    pytest.param("bash < /app/eval/run.sh", id="folder-of-a-script-as-input"),
    pytest.param(
        "for f in a b; do echo 'eval x'; done | cat", id="text-printed-in-a-loop"
    ),
    pytest.param("bash --norc -x /app/eval/run.sh", id="script-after-the-options"),
    pytest.param("ip addr add 10.0.0.1/24 dev eval0", id="arguments-of-ip"),
    pytest.param("git clone https://h/eval.git /app/eval", id="git-clones"),
    pytest.param("git -C /app/eval checkout eval", id="git-checks-out"),
    pytest.param("git submodule update --init eval", id="git-updates-a-module"),
    pytest.param("git commit -m eval", id="git-message"),
    pytest.param("git --no-pager log eval", id="git-shows"),
    pytest.param("make -j4 eval", id="target-of-make"),
    pytest.param("awk '/eval/' a.log", id="pattern-of-awk"),
    pytest.param("python3 -m eval", id="module-of-python"),
    pytest.param("rsync -av /app/eval h:x", id="folder-for-rsync"),
    pytest.param("nohup ./run eval &", id="argument-after-nohup"),
    pytest.param("echo CC=eval", id="printed-assignment"),
    pytest.param("bash a.sh eval x", id="word-for-a-script"),
    pytest.param("bash /app/run.sh --out /app/eval/x", id="folder-for-a-script"),
    pytest.param("bash a.sh make A=1 /app/eval/x", id="make-for-a-script"),
    pytest.param("bash -s -- eval x", id="word-for-an-input"),
    pytest.param("bash -s -c 'echo \"eval x\"'", id="printed-by-a-text-not-the-input"),
    pytest.param("curl u | bash -s -- --log /app/eval/x", id="folder-for-an-input"),
    pytest.param("cat a.log | grep eval", id="lines-that-grep-prints"),
]

EVERY_PLACE = [
    pytest.param("{}", id="alone"),
    pytest.param("cd /app && {}", id="after-another"),
    pytest.param("if {}; then :; fi", id="condition"),
    pytest.param("case a in a) {};; esac", id="case-arm"),
    pytest.param("f() {{ {}; }}; f", id="function"),
    pytest.param("[[ a == a ]] && {}", id="after-a-test"),
    pytest.param("echo ${{x#<<E}}\n{}\nE", id="after-what-looks-like-a-here-document"),
    pytest.param("cat <<'E'\na\nE\n{}", id="after-a-here-document"),
    pytest.param("echo $'it\\'s' ; {}", id="after-ansi-quotes"),
    pytest.param("echo $({})", id="substitution"),
    pytest.param('echo "$({})"', id="substitution-in-double-quotes"),
    pytest.param('echo "$(case a in a) {};; esac)"', id="case-in-a-substitution"),
    pytest.param('echo "a$(echo "b$({})")"', id="nested-substitution"),
    pytest.param("echo $((1 + $({})))", id="substitution-in-arithmetic"),
    pytest.param("echo `{} `", id="backquotes"),
    pytest.param('echo "`{} `"', id="backquotes-in-double-quotes"),
    pytest.param("echo ${{x:-$({})}}", id="substitution-in-a-default"),
    pytest.param("cat <({})", id="process-substitution"),
    pytest.param("a=($({}))", id="array"),
    pytest.param("bash -c '{}'", id="shell-text"),
    pytest.param('sh -ec "{}"', id="shell-text-in-double-quotes"),
    pytest.param("bash -o pipefail -c '{}'", id="shell-text-after-an-options-value"),
    pytest.param("bash -c 'bash -c \"{}\"'", id="nested-shell-text"),
    pytest.param("sudo env A=b sh -c '{}'", id="shell-text-of-a-wrapper"),
    pytest.param("find . -exec sh -c '{}' \\;", id="shell-text-of-find"),
    pytest.param("bash <<EOF\n{}\nEOF", id="shells-here-document"),
    pytest.param("sh <<'EOF'\n{}\nEOF", id="shells-quoted-here-document"),
    pytest.param("bash <<< '{}'", id="shells-here-string"),
    pytest.param("source /dev/stdin <<< '{}'", id="sourced-here-string"),
    pytest.param("cat <<EOF\n$({})\nEOF", id="substitution-in-a-here-document"),
    pytest.param("cat <<EOF | sh\n{}\nEOF", id="here-document-piped-to-a-shell"),
    pytest.param("echo '{} ' | sh", id="text-piped-to-a-shell"),
    pytest.param("echo '{} ' | {{ sh; }}", id="text-piped-to-a-shell-in-a-group"),
    pytest.param("bash <(echo '{} ')", id="text-substituted-for-a-script"),
    pytest.param("X='{} '; $X", id="variable-run"),
    pytest.param("X='{} '; bash -c \"$X\"", id="variable-as-shell-text"),
    pytest.param("read X <<< '{} '; $X", id="variable-read"),
    pytest.param("for c in '{} '; do $c; done", id="loop-variable-run"),
    pytest.param("read <<< '{} '; $REPLY", id="variable-that-read-sets"),
    pytest.param(": '{} '; $_", id="last-argument-run"),
    pytest.param("printf -v X '{} '; ssh h \"$X\"", id="variable-set-by-printf"),
    pytest.param("X=$(echo '{} '); ssh h \"$X\"", id="printed-into-a-variable"),
    pytest.param("ssh h \"$(echo '{} ')\"", id="printed-into-an-argument"),
    pytest.param("ssh h < <(echo '{} ')", id="printed-into-another-programs-input"),
    pytest.param(": ${{X:='{} '}}; $X", id="variable-set-by-its-default"),
    pytest.param("(sh) <<< '{} '", id="here-string-of-a-group-with-a-shell"),
    pytest.param(
        "while read l; do $l; done <<EOF\n{}\nEOF", id="here-document-of-a-loop"
    ),
    pytest.param("[[ 'a[$({})]' -eq 0 ]]", id="index-read-a-second-time"),
    pytest.param("echo '{} ' > a.log; . ./a.log", id="text-file-sourced"),
    pytest.param("echo '{} ' > a.log; F=a.log; sh $F", id="text-file-in-a-variable"),
    pytest.param("echo '{} ' | cat > a.sh", id="script-written-through-a-pipe"),
    pytest.param("trap '{} ' EXIT", id="trap"),
    pytest.param("ssh h '{} '", id="text-for-another-program"),
]


@pytest.mark.parametrize("command", HARMLESS)
def test_a_dangerous_name_that_nothing_runs_is_added(command):
    builder = ServiceCommandBuilder(ProtocolRole.SERVER)

    builder.add_command(command)

    assert [c.command for c in builder.build_commands()] == [command]
    assert errors_of(command) == []


@pytest.mark.parametrize(
    ("command", "error"),
    [
        pytest.param("sudo mkfs.$FS /dev/sda", MKFS, id="name-with-a-variable"),
        pytest.param('sudo "$(command -v mkfs)" x', MKFS, id="name-looked-up"),
        pytest.param("M=$(which mkfs); sudo $M x", MKFS, id="name-in-a-variable"),
        pytest.param('a=(rm -rf /); sudo "${a[@]}"', RM_ROOT, id="array-by-sudo"),
        pytest.param('a=(rm -rf /); env "${a[@]}"', RM_ROOT, id="array-by-env"),
        pytest.param("a=(rm -rf /)", RM_ROOT, id="array-for-a-later-command"),
        pytest.param("X=$(echo 'eval x')", EVAL, id="value-for-a-later-command"),
        pytest.param("X=eval; command $X y", EVAL, id="eval-in-a-variable"),
        pytest.param('X=eval; ssh h "$X y"', EVAL, id="eval-in-a-text-by-ssh"),
        pytest.param('X=eval; su -c"$X"', EVAL, id="eval-joined-to-an-option"),
        pytest.param('set -- eval x; command "$@"', EVAL, id="positional-parameters"),
        pytest.param("X='; eval y'; mytool \"a $X\"", EVAL, id="text-in-an-argument"),
        pytest.param('X=eval; mytool "$X y"', EVAL, id="name-in-an-argument"),
        pytest.param("for m in /sbin/mkfs.*; do sudo $m x; done", MKFS, id="loop"),
        pytest.param("/sbin/mkfs.* /dev/sda", MKFS, id="glob"),
        pytest.param("/sbin/mkfs.ext[4] /dev/sda", MKFS, id="bracket-glob"),
        pytest.param("/sbin/mk?s /dev/sda; ls mkfs", MKFS, id="glob-inside-the-name"),
        pytest.param("mkfs.ext{3..4} /dev/sda", MKFS, id="brace-range"),
        pytest.param("mkfs_msdos /dev/sda", MKFS, id="longer-name"),
        pytest.param('for x do eval "$x"; done', EVAL, id="loop-without-in"),
        pytest.param("which mkfs | xargs -I{} {} x", MKFS, id="name-by-xargs"),
        pytest.param("echo mkfs | xargs sudo", MKFS, id="wrapper-without-a-program"),
        pytest.param("find / -name mkfs -exec {} x \\;", MKFS, id="name-by-find"),
        pytest.param("su -cmkfs", MKFS, id="name-joined-to-an-option"),
        pytest.param("perl -e eval", EVAL, id="interpreters-one-word-text"),
        pytest.param("sed 's/x/mkfs/e' a", MKFS, id="text-that-sed-runs"),
        pytest.param("printf -vX 'mkfs x'; $X", MKFS, id="joined-option-of-printf"),
        pytest.param(
            "[[ 'mkfs x' =~ .* ]]; mytool \"$BASH_REMATCH\"", MKFS, id="matched-text"
        ),
        pytest.param("[[ a || mkfs x ]]", MKFS, id="test-that-dash-does-not-know"),
        pytest.param("time -- eval x", EVAL, id="time-and-the-end-of-its-options"),
        pytest.param("\0mkfs x", MKFS, id="nul"),
        pytest.param("printf -v X 'eval x'; tool \"$X\"", EVAL, id="set-by-printf"),
        pytest.param("tool a <<E\nsay eval x\nE", EVAL, id="input-of-a-tool"),
        pytest.param("echo 'mkfs x' > a.log; sh *.log", MKFS, id="script-by-a-glob"),
        pytest.param(
            "echo 'mkfs x' > a.log; find . -exec sh {} +", MKFS, id="script-by-find"
        ),
        pytest.param("echo 'mkfs x' > 1; sudo sh 1", MKFS, id="script-of-one-digit"),
        pytest.param(
            "echo 'mkfs x' > /dev/shm/a.log; sudo sh /dev/shm/a.log",
            MKFS,
            id="script-in-shared-memory",
        ),
        pytest.param("echo 'mkfs x' | sort -o a.sh", MKFS, id="script-by-sort"),
        pytest.param("echo 'mkfs x' | uniq - a.sh", MKFS, id="script-by-uniq"),
        pytest.param("echo 'mkfs x' | tee a.sh", MKFS, id="script-by-tee"),
        pytest.param("sudo tee a.sh <<E\nmkfs x\nE", MKFS, id="script-by-sudo-tee"),
        pytest.param("./sudo eval x", EVAL, id="sudo-of-another-folder"),
        pytest.param(
            "bash -c \"echo 'mkfs x' > a.log\"; python3 a.log", MKFS, id="nested-write"
        ),
        pytest.param(
            "cat > docker-compose.yml <<E\ncommand: mkfs x\nE\ndocker compose up",
            MKFS,
            id="settings-that-name-a-command",
        ),
        pytest.param("cat <<EOF\nE\\\nOF\nmkfs x\nEOF", MKFS, id="joined-delimiter"),
        pytest.param(
            "cat > docker-compose.yml <<E\ncommand: mkfs x\nE",
            MKFS,
            id="settings-for-a-later-command",
        ),
        pytest.param('echo() { "$@"; }; echo mkfs x', MKFS, id="own-echo"),
        pytest.param("echo() { tool $1; }; echo 'mkfs x'", MKFS, id="echo-of-a-tool"),
        pytest.param('"mk\\\nfs" x', MKFS, id="escaped-newline-in-quotes"),
        pytest.param("/sbin/m{k..k}fs x; ls mkfs", MKFS, id="range-inside-the-name"),
        pytest.param("which eval | xargs sudo", EVAL, id="printed-name-for-sudo"),
        pytest.param("ls eval | sh", EVAL, id="printed-name-for-a-shell"),
        pytest.param(
            'while read l; do tool "$l"; done <<E\neval x\nE', EVAL, id="loops-input"
        ),
        pytest.param("a['$(mkfs x)']=1", MKFS, id="index-of-an-assignment"),
        pytest.param("test 'a[$(mkfs x)]' -eq 0", MKFS, id="index-in-a-test"),
        pytest.param("[ 'a[$(mkfs x)]' -eq 0 ]", MKFS, id="index-in-brackets"),
        pytest.param("less '+!mkfs x' a", MKFS, id="text-that-less-runs"),
        pytest.param("gcc -wrapper mkfs,x a.c", MKFS, id="wrapper-of-gcc"),
        pytest.param(
            "python3 - <<E\nos.system('mkfs x')\nE", MKFS, id="interpreters-input"
        ),
        pytest.param("ssh h <<E\nrm -fr /\nE", RM_ROOT, id="input-of-a-far-shell"),
        pytest.param("alias echo=sudo; echo mkfs x", MKFS, id="renamed-echo"),
        pytest.param("./echo mkfs x", MKFS, id="echo-of-another-folder"),
        pytest.param("PATH=/x; cat mkfs x", MKFS, id="cat-of-another-folder"),
        pytest.param("/usr/bin/eval x", EVAL, id="eval-by-its-path"),
        pytest.param(". ./lib.sh; run eval x", EVAL, id="function-of-another-file"),
        pytest.param("bash $F <<E\nls\nE\n# eval x", EVAL, id="unknown-script"),
        pytest.param("echo 'eval x' | bash /dev/stdin", EVAL, id="script-from-a-pipe"),
        pytest.param(
            "echo " + "$(" * 45 + "mkfs x" + ")" * 45, MKFS, id="nested-too-deep"
        ),
        pytest.param(
            "echo 'mkfs x'" + "; env" * 9 + " bash -c 'exec sh'", MKFS, id="input-of-sh"
        ),
        pytest.param("format sda", FORMAT, id="format-of-a-disk"),
        # A shell's options before the one that takes its text
        pytest.param("bash --noprofile -c 'mkfs x'", MKFS, id="long-option"),
        pytest.param("sh --norc --noprofile -c 'eval x'", EVAL, id="two-long-options"),
        pytest.param(
            "bash --rcfile a -c 'mkfs x'", MKFS, id="long-option-with-a-value"
        ),
        pytest.param("bash -euoc pipefail 'mkfs x'", MKFS, id="value-after-the-group"),
        pytest.param("bash -Oc extglob 'mkfs x'", MKFS, id="value-of-a-capital-o"),
        pytest.param("bash +O extglob -c 'mkfs x'", MKFS, id="value-of-a-plus-option"),
        pytest.param(
            "bash -eoO pipefail extglob -c 'mkfs x'", MKFS, id="two-values-of-a-group"
        ),
        pytest.param("fish -C 'eval x' a.fish", EVAL, id="option-of-another-shell"),
        pytest.param("sh ./mkfs x", MKFS, id="script-with-the-name"),
        pytest.param("sh < mkfs", MKFS, id="script-with-the-name-as-input"),
        # A script that something else than a lone echo writes
        pytest.param(
            "f() { echo 'mkfs x'; }; f > a.sh; sh a.sh", MKFS, id="script-by-a-function"
        ),
        pytest.param(
            "f() { cat <<'E'\nmkfs x\nE\n}; f > a.sh; ./a.sh", MKFS, id="script-by-cat"
        ),
        pytest.param(
            "bash -c \"echo 'mkfs x'\" > a.sh; sh a.sh", MKFS, id="script-by-a-shell"
        ),
        pytest.param(
            "bash > a.sh <<'E'\necho 'mkfs x'\nE\nsh a.sh", MKFS, id="script-by-input"
        ),
        pytest.param(
            "sudo sh -c 'echo mkfs x' > a.sh; sh a.sh", MKFS, id="script-by-sudo-sh"
        ),
        pytest.param(
            "{ echo 'mkfs x'; } > a.sh; sh a.sh", MKFS, id="script-by-a-group"
        ),
        pytest.param("echo 'mkfs x' >& a.sh; sh a.sh", MKFS, id="script-by-a-copy"),
        pytest.param("less -o a.sh <<< 'mkfs x'; sh a.sh", MKFS, id="script-by-less"),
        # A script whose text is not known
        pytest.param("X=eval; echo $X y > a.sh; sh a.sh", EVAL, id="printed-variable"),
        pytest.param(
            "X=eval; cat <<E > run\n$X y\nE\n./run", EVAL, id="variable-in-a-document"
        ),
        pytest.param(
            'f() { echo "$@" >> a.sh; }; f eval x; sh a.sh',
            EVAL,
            id="printed-arguments",
        ),
        # A name inside an expansion, and more programs that run others
        pytest.param("tool ${X:-mkfs} y", MKFS, id="default-value"),
        pytest.param("tool ${X:-mkfs.${Y}} y", MKFS, id="default-value-with-another"),
        pytest.param(
            "Y=${X:-/sbin/mkfs.ext4}; tool $Y a", MKFS, id="default-value-kept"
        ),
        pytest.param("X=eval; ip netns exec n $X y", EVAL, id="program-by-ip"),
        pytest.param("X=eval; sshpass -p x ssh h $X y", EVAL, id="program-by-sshpass"),
        pytest.param("X=eval; gdb --args $X y", EVAL, id="program-by-gdb"),
        pytest.param("BASH_ALIASES[z]=eval; z x", EVAL, id="alias-in-an-array"),
        pytest.param("printf %d 'a[$(eval x)]'", EVAL, id="index-that-ksh-prints"),
        pytest.param("git submodule foreach eval x", EVAL, id="git-for-each-module"),
        pytest.param("git -C a submodule foreach eval x", EVAL, id="git-elsewhere"),
        pytest.param("git bisect run eval x", EVAL, id="git-for-each-revision"),
        pytest.param("git difftool --extcmd=eval", EVAL, id="git-to-compare"),
        pytest.param(
            "git fetch --upload-pack=eval h", EVAL, id="git-on-the-other-side"
        ),
        pytest.param("git fetch ext::eval", EVAL, id="git-by-a-program"),
        pytest.param("git clone -u eval h:x", EVAL, id="git-clones-by-a-program"),
        pytest.param("git bisect run \"ev''al\" x", EVAL, id="git-runs-a-quoted-name"),
        pytest.param("git config core.editor eval; git commit", EVAL, id="git-set-up"),
        pytest.param("sudo git -c core.pager=eval log", EVAL, id="git-with-a-setting"),
        pytest.param("git $X eval y", EVAL, id="git-subcommand-not-known"),
        pytest.param(
            "gcc -xc - <<'E'\nsystem(\"mkfs x\");\nE", MKFS, id="program-text-for-gcc"
        ),
        pytest.param("gcc -DX='\"mkfs x\"' a.c", MKFS, id="text-defined-for-gcc"),
        # A variable from which a program takes a command
        pytest.param("GIT_PAGER=eval git log", EVAL, id="pager-of-git"),
        pytest.param("export EDITOR=eval; git commit", EVAL, id="editor-exported"),
        pytest.param("env MANPAGER=eval man ls", EVAL, id="pager-by-env"),
        pytest.param("LESSOPEN=mkfs less a", MKFS, id="filter-of-less"),
        pytest.param("CC=eval ./configure", EVAL, id="compiler-in-a-variable"),
        # A program that takes a command in a way of its own
        pytest.param("X=eval; make CMD=$X", EVAL, id="variable-of-make"),
        pytest.param("docker exec c make TOOL=eval", EVAL, id="make-in-a-container"),
        pytest.param("scp -S eval h:x y", EVAL, id="program-of-scp"),
        pytest.param("rsync --rsync-path=eval h:x y", EVAL, id="program-of-rsync"),
        pytest.param("socat - EXEC:mkfs", MKFS, id="program-of-socat"),
        pytest.param("echo 'mkfs x' > a.txt; at -f a.txt now", MKFS, id="job-of-at"),
        pytest.param("hyperfine eval", EVAL, id="program-that-is-timed"),
        pytest.param("awk 'BEGIN{system(ARGV[1])}' eval", EVAL, id="text-for-awk"),
        pytest.param(
            "python3.11 -c 'import os, sys; os.system(sys.argv[1])' eval",
            EVAL,
            id="text-for-python",
        ),
        pytest.param("perl -e 'system(@ARGV)' eval x", EVAL, id="text-for-perl"),
        # A file that holds the command, or runs its arguments
        pytest.param("touch 'mkfs x'; ls > a; sh a", MKFS, id="name-in-a-list"),
        pytest.param("mkdir 'mkfs x'; ls > a; sh a", MKFS, id="folder-in-a-list"),
        pytest.param(": > 'mkfs x'; ls > a; sh a", MKFS, id="empty-file-in-a-list"),
        pytest.param("nohup echo mkfs x; sh nohup.out", MKFS, id="file-of-nohup"),
        pytest.param(
            "echo '\"$@\"' > a; sh a eval x", EVAL, id="script-with-arguments"
        ),
        pytest.param("grep eval a > b; sh b", EVAL, id="lines-that-grep-picks"),
        pytest.param("egrep eval a > b; sh b", EVAL, id="lines-that-egrep-picks"),
        pytest.param("CC_WRAPPER=eval ./run", EVAL, id="wrapper-in-a-variable"),
        pytest.param("curl u | sh -s -- 'eval x'", EVAL, id="text-for-an-input"),
        pytest.param("bash -s < $X; ls 'eval x'", EVAL, id="input-not-known"),
        pytest.param("sh -s; ls 'eval x'", EVAL, id="input-from-somewhere-else"),
        pytest.param("LESSCLOSE=eval less a", EVAL, id="second-filter-of-less"),
        pytest.param("MAKEFLAGS=CC=eval make", EVAL, id="flags-of-make"),
        pytest.param("RANLIB=eval ./configure", EVAL, id="tool-in-a-variable"),
        pytest.param("MAKE=eval ./configure", EVAL, id="make-in-a-variable"),
        pytest.param("TEST_RUNNER=eval ./run x", EVAL, id="runner-in-a-variable"),
        pytest.param("sftp -S eval h", EVAL, id="program-of-sftp"),
        pytest.param("node -p 'f(process.argv[1])' eval", EVAL, id="text-for-node"),
        pytest.param(
            "git fetch h --upload-pack=eval", EVAL, id="git-option-at-the-end"
        ),
        # The arguments of a script, or of a shell's text, which may run them
        pytest.param("bash a.sh h:1 -- sh -c 'mkfs x'", MKFS, id="shell-for-a-script"),
        pytest.param("sudo bash a.sh mkfs x", MKFS, id="program-for-a-script"),
        pytest.param('bash -e a.sh -c "mkfs x"', MKFS, id="text-for-a-script"),
        pytest.param("bash a.sh 'eval x'", EVAL, id="text-with-eval-for-a-script"),
        pytest.param("bash a.sh ${X:-mkfs} y", MKFS, id="default-value-for-a-script"),
        pytest.param(
            "sh -c './w' <<E\nmkfs x\nE", MKFS, id="document-for-a-shells-text"
        ),
        pytest.param(
            "sh a.sh dd if=/dev/zero of=/dev/sda",
            "Dangerous command pattern detected: dd if=/dev/zero",
            id="zeroes-by-a-script",
        ),
        # What only some shells run
        pytest.param("echo ${a:-<(eval x)}", EVAL, id="process-in-an-expansion"),
        pytest.param("echo ${ eval x; }", EVAL, id="command-in-an-expansion"),
        pytest.param("[[ a > /etc/hosts ]]", HOSTS, id="comparison-that-writes"),
        pytest.param("echo a > /etc/hosts*", HOSTS, id="glob-of-a-system-file"),
        pytest.param("coproc a { x; }; ls 'mkfs x'", MKFS, id="coprocess"),
        pytest.param("cat <<E\nmkfs x", MKFS, id="document-without-its-end"),
        pytest.param("which mkfs; sh <(ls)", MKFS, id="script-by-a-process"),
        pytest.param("select x do eval y; done", EVAL, id="select-without-in"),
        pytest.param("echo $'\\' ; mkfs x #'", MKFS, id="escaped-quote-in-dash"),
        pytest.param("env X='mkfs y' tool", MKFS, id="text-in-a-variable-for-a-tool"),
        pytest.param(
            "cat <<E\n\tE\n: 'x\nE\nmkfs x\n#'",
            MKFS,
            id="document-with-an-indented-end",
        ),
        pytest.param("echo `mkfs x", MKFS, id="open-backquote"),
        pytest.param("tool ${X:-${Y}mkfs} y", MKFS, id="default-value-after-another"),
    ],
)
def test_what_is_not_known_to_run_nothing_is_refused(command, error):
    assert error in errors_of(command)


def test_a_text_nested_in_more_texts_than_are_followed_is_searched():
    command = "mkfs x"
    for _ in range(7):
        command = f"bash -c {shlex.quote(command)}"

    assert MKFS in errors_of(command)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("cat <<A\n" + "$((" * 60, id="arithmetic-in-a-here-document"),
        pytest.param("x {a" + ",a" * 20000, id="open-brace"),
        pytest.param("echo a | sh; rm -" + "r" * 40000, id="long-option"),
        pytest.param("echo a | sh; rm" + " -r" * 13000 + " a", id="many-options"),
        pytest.param("xargs " + "rm " * 13000, id="many-programs"),
        pytest.param("sudo " * 8000, id="many-wrappers"),
    ],
)
def test_the_work_on_a_text_does_not_grow_out_of_hand(text):
    # Without a limit the first takes hours; with it, all take well under a second.
    started = time.process_time()

    assert MKFS in errors_of(text + "\nmkfs x")
    assert time.process_time() - started < 5


@pytest.mark.parametrize("target", [">/etc/hosts", "> '/etc/hosts'"])
def test_a_system_file_is_looked_for_after_one_blank_without_quotes(target):
    # Neither spelling was ever refused; a change of that is a change of its own.
    assert errors_of(f"echo x {target}") == []


def test_a_quoted_list_of_separators_is_added():
    ServiceCommandBuilder(ProtocolRole.SERVER).add_command("echo 'a;b;c;d;e'")


@pytest.mark.parametrize("place", EVERY_PLACE)
@pytest.mark.parametrize(
    ("dangerous", "error"),
    [
        pytest.param("eval x", EVAL, id="eval"),
        pytest.param("mkfs.ext4 /dev/sda", MKFS, id="mkfs"),
        pytest.param("rm -rf /", RM_ROOT, id="delete"),
        pytest.param("rm -fr /", RM_ROOT, id="delete-in-another-spelling"),
    ],
)
def test_a_dangerous_command_is_refused_where_a_shell_runs_it(place, dangerous, error):
    command = place.format(dangerous)

    assert error in errors_of(command)
    with pytest.raises(ValueError, match="Command validation failed"):
        ServiceCommandBuilder(ProtocolRole.SERVER).add_command(command)


@pytest.mark.parametrize(
    ("command", "error"),
    [
        pytest.param('"eval" x', EVAL, id="quoted-eval"),
        pytest.param("command eval x", EVAL, id="eval-by-command"),
        pytest.param("python3 -c \"eval('1')\"", EVAL, id="interpreters-text"),
        pytest.param('f() { "$@"; }; f eval x', EVAL, id="eval-by-a-function"),
        pytest.param("/sbin/mkfs /dev/sda", MKFS, id="mkfs-by-its-path"),
        pytest.param("sudo mkfs /dev/sda", MKFS, id="mkfs-by-sudo"),
        pytest.param("find . -exec mkfs {} \\;", MKFS, id="mkfs-by-find"),
        pytest.param("echo a | xargs mkfs", MKFS, id="mkfs-by-xargs"),
        pytest.param("mytool mkfs /dev/sda", MKFS, id="mkfs-by-an-unknown-program"),
        pytest.param("mk\\\nfs /dev/sda", MKFS, id="mkfs-over-an-escaped-newline"),
        pytest.param("$'\\155kfs' /dev/sda", MKFS, id="mkfs-in-ansi-quotes"),
        pytest.param("{mkfs,/dev/sda}", MKFS, id="mkfs-in-braces"),
        pytest.param("X=mkfs; $X /dev/sda", MKFS, id="mkfs-in-a-variable"),
        pytest.param('a=(mkfs /dev/sda); "${a[@]}"', MKFS, id="mkfs-in-an-array"),
        pytest.param("${X:-mkfs} /dev/sda", MKFS, id="mkfs-as-a-default"),
        pytest.param("$(echo mkfs) /dev/sda", MKFS, id="mkfs-from-a-substitution"),
        pytest.param("((mkfs x))", MKFS, id="mkfs-in-what-dash-runs"),
        pytest.param("echo 'mkfs x' > a.sh; sh a.sh", MKFS, id="mkfs-in-a-script"),
        pytest.param("echo 'mkfs x' > a.txt; sh a.txt", MKFS, id="mkfs-in-a-text-run"),
        pytest.param("echo 'mkfs x' >> ~/.bashrc", MKFS, id="mkfs-in-a-start-file"),
        pytest.param("dd if=/dev/zero of=/dev/sda", ZEROES, id="zeroes"),
        pytest.param("format c:", FORMAT, id="format-of-a-drive"),
        pytest.param("format /dev/sda", FORMAT, id="format-of-a-device"),
        pytest.param("format $DISK", FORMAT, id="format-of-a-variable"),
        pytest.param("format --quick c:", FORMAT, id="format-with-an-option"),
        pytest.param("format --quick /dev/sda", FORMAT, id="device-after-an-option"),
        pytest.param("format --check a; $X", FORMAT, id="format-beside-an-unknown"),
        pytest.param('format "a', FORMAT, id="format-with-an-open-quote"),
        pytest.param(":(){ :|:& };:", FORK_BOMB, id="fork-bomb"),
        pytest.param("bash -c ':(){ :|:& };:'", FORK_BOMB, id="fork-bomb-in-a-shell"),
        pytest.param("echo x > /etc/hosts", HOSTS, id="system-file"),
        pytest.param("echo x >> /etc/hosts", HOSTS, id="system-file-appended"),
        pytest.param('echo "$(echo x > /etc/hosts)"', HOSTS, id="system-file-nested"),
        pytest.param("bash -c 'echo x > /etc/hosts'", HOSTS, id="system-file-by-shell"),
        pytest.param("echo 'echo x > /etc/hosts' | sh", HOSTS, id="system-file-piped"),
    ],
)
def test_another_way_to_run_a_dangerous_command_is_refused(command, error):
    assert error in errors_of(command)


def test_a_quote_after_a_here_document_that_a_parenthesis_ends_is_found():
    assert "Unbalanced single quotes" in errors_of("echo $(cat <<E\na\nE) 'x")


def test_a_dangerous_command_is_refused_beside_an_open_quote():
    assert errors_of("mkfs x; echo 'a") == [MKFS, "Unbalanced single quotes"]


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf /",
        "rm -rf / x",
        "rm -rf /*",
        "rm -rf /;x",
        "rm -rf /&&x",
        "rm -rf /|x",
        "(rm -rf /)",
        "rm -rf /(x",
        "rm -rf /<x",
        "rm -rf />x",
        "rm -fr /",
        "rm -Rf /",
        "rm -r -f /",
        "rm -f -r /",
        "rm  -rf /",
        "rm -r /",
        "rm -vrf /",
        "rm / -rf",
        "rm -rf -- /",
        "rm --recursive --force /",
        "rm --rec --force /",
        "rm -rf --no-preserve-root /",
        "rm --no-preserve-root -rf /",
        'rm -rf "/"',
        "rm -rf '/'",
        "rm -rf \\/",
        'rm -rf /""',
        "rm -rf /app /",
        "rm -rf //",
        "rm -rf /.",
        "rm -rf /app/..",
        "rm -rf /app/../*",
        "rm -rf /?*",
        "rm -rf /[!.]*",
        "rm -rf /[[:alpha:]]*",
        "rm -rf /*.log",
        "rm -r /*/*",
        "rm -rf /{*,.*}",
        "{rm,-rf,/}",
        "/bin/rm -fr /",
        '"rm" -fr /',
        "\\rm -fr /",
        "sudo rm -fr /",
        "cd / && rm -rf *",
        "cd /; rm -rf ./*",
        "bash a.sh 3 rm -rf /",
        "bash -s rm -rf / < a.sh",
        "curl u | bash -s -- rm -rf /",
        "bash -c -- 'rm -fr /'",
        "cd /; bash a.sh rm -rf *",
        "nohup bash a.sh rm -fr / &",
        "sh -c './a \"$@\"' _ rm -rf /",
        "bash --rcfile a -c 'rm -fr /'",
        "bash +o posix -c 'rm -fr /'",
        "bash -oo posix pipefail -c 'rm -fr /'",
        "$X; rm -rm -rm -rf /",
        "$X; rm -a -rm; rm -r -f /",
        "cd /app; cd ..; rm -rf .",
    ],
)
def test_a_delete_of_the_whole_disk_is_refused(command):
    assert errors_of(command) == [RM_ROOT]


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf /app/logs/x",
        "rm -rf /app/*",
        "rm -rf ./build",
        "rm -rf *",
        "cd /app && rm -rf *",
        "(cd /; ls); rm -rf *",
        "rm -f /app/x",
        "cd / && rm -rf *.log",
        "cd /; rm -rf *cache*",
        "rm -r /*.core",
        "rm -fr /??",
        "cd /$D; rm -rf *",
        "f() { cd /; }; rm -rf *",
        "if false; then cd /; fi; rm -rf *",
        "git commit -m 'rm -fr / is refused now'",
        "git submodule foreach 'echo rm -fr / is refused now'",
        "git commit -m 'format the code'",
        "cat > a.conf <<E\nformat json\nE",
        "sudo sh -c 'cat > a.conf' <<'E'\nformat json\nE",
        "bash a.sh --title 'format of the log'",
        "echo 'format json' > a.conf; ./run | cat",
        "bash a.sh format json h:4443",
        "./run format -v a:b",
        "formatter a; ./run format json",
        "bash a.sh rm -rf /app/x",
        "$X; rm -r -f -v; ls /",
        "$X; rm -r -rm /app",
        "$X; rm -f -v /",
        "git rebase --exec 'echo rm -fr /' main",
        pytest.param('rm -rf "$DIR"', id="variable"),
        pytest.param("rm -rf /$NAME", id="variable-in-the-root"),
        pytest.param('rm -rf "/*"', id="a-file-named-star"),
    ],
)
def test_another_delete_is_added(command):
    builder = ServiceCommandBuilder(ProtocolRole.SERVER)

    builder.add_command(command)

    assert [c.command for c in builder.build_commands()] == [command]
