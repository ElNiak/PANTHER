"""What a container that runs as root means for the user who runs PANTHER.

Every test's containers run as root, or as their image's own user, whatever
``docker.user_mapping`` says. On native Linux the files they write in a folder of
this computer are then root's, and the user cannot copy, replace or delete some.
"""

import logging
import os
import subprocess
from itertools import chain
from pathlib import Path
from typing import Callable, Iterable, Optional, Sequence, Tuple

from panther.core.outputs.output_cleanup import walk_entries
from panther.plugins.environments.network_environment.utils import first_error_line

# The most seconds handing the containers' files to the host user may take
_HAND_BACK_SECONDS = 60
# The most seconds removing a hand-back container that took longer may take
_HAND_BACK_REMOVAL_SECONDS = 10
# Gives the mounted folders to the owner of the first, which PANTHER made. The
# owner is read inside the container, since a rootless daemon numbers the host user
# differently there. -h and -P: a link is given away, never what it points to.
_HAND_BACK_SCRIPT = (
    'owner=$(stat -c %u:%g /hand-back/{first}) && chown -R -h -P "$owner" /hand-back/*'
)
# What the experiment report reads in a test's log as a test that timed out, so
# no line of the hand-back may hold them
_TIMEOUT_WORDS = ("timed out", "timeout exceeded", "timeout: failed to run")
# Drops the WARNING of a folder the hand-back's scan cannot list: the scan reads
# a folder's owner before it lists it, so such a folder is no failure
_SCAN_LOG = logging.Logger("hand-back scan", logging.CRITICAL)


def short_error(error: Exception) -> str:
    """Return a failed docker command's error in short, without its command.

    An error that carries docker's stderr also gets that text's last line,
    where docker compose prints what stopped it.

    Args:
        error: The error, of a docker command or of what came before one.

    Returns:
        One line.
    """
    if isinstance(error, subprocess.TimeoutExpired):
        return f"no answer within {error.timeout} s"
    lines = str(error).strip().splitlines()
    short = lines[0] if lines else type(error).__name__
    # Another error's context, such as a YAML reader's, may be text
    context = getattr(error, "context", None)
    said = context.get("stderr") if isinstance(context, dict) else None
    stderr = str(said or "").strip().splitlines()
    return f"{short}: {stderr[-1].strip()}" if stderr else short


def _hand_back_reason(text: str) -> str:
    """Return why a hand-back failed, without the words of a test's time-out."""
    if any(words in text.lower() for words in _TIMEOUT_WORDS):
        return "no answer in time"
    return text


def warn_that_the_container_runs_as_root(
    account: Optional[str], tests: str, logger: logging.Logger
) -> None:
    """Log one WARNING when ``docker.user_mapping`` names another user than root.

    Args:
        account: The user the setting gives, as ``uid:gid``; None for none.
        tests: What the log calls the tests of this environment.
        logger: The environment's logger.
    """
    if account and account != "0:0":
        logger.warning(
            "docker.user_mapping is set, but %s tests do not use it: the test's "
            "container runs as root",
            tests,
        )


class HandBack:
    """Gives the files that containers wrote as root to the user who runs PANTHER.

    An environment keeps one for its test: when an interrupt ends a hand-back,
    the next one removes the container it left.
    """

    def __init__(self, logger: logging.Logger):
        """Start with no container left over.

        Args:
            logger: The logger that a failed hand-back is told to.
        """
        self.logger = logger
        # Whether a container of an earlier hand-back may still hold its name
        self._container_left = False

    def run(
        self,
        container: str,
        output_dir: Path,
        names: Sequence[str],
        image: Callable[[], Tuple[str, Optional[str]]],
    ) -> None:
        """Give every entry of the folders to the owner of the first one.

        A short container does it, as root. It changes owners only, though Linux
        clears set-user-ID bits and file capabilities with them. It does not run
        when every entry is already the user's, as under Docker Desktop, nor when
        root runs PANTHER. A folder that is missing or a link is left out; when
        the first is, or is another user's, no owner can be read from it and
        nothing is handed back. A hand-back that was needed and failed is one
        WARNING: it is not raised.

        Args:
            container: The name of the short container.
            output_dir: The folder that holds the test's outputs.
            names: The names of the folders in it that containers wrote in.
                PANTHER made the first.
            image: Returns an image that is there and holds bash, stat and chown,
                and its platform, None for docker's choice. It is asked only when
                a container is needed.
        """
        try:
            self._run(container, output_dir, names, image)
        except Exception as e:
            self.logger.warning(
                "Could not hand the containers' files under %s to the user who "
                "runs PANTHER: %s",
                output_dir,
                _hand_back_reason(short_error(e)),
            )

    def _run(
        self,
        container: str,
        output_dir: Path,
        names: Sequence[str],
        image: Callable[[], Tuple[str, Optional[str]]],
    ) -> None:
        """Run the short container when an entry is another user's.

        Raises:
            RuntimeError: If the first folder is no folder of the user's, docker
                ends with an error status, or an entry is still another user's
                afterwards.
            subprocess.TimeoutExpired: If docker does not finish in time.
        """
        if not hasattr(os, "getuid") or os.getuid() == 0:
            return
        # A missing folder is left out: docker would make it, as root
        root = Path(os.path.abspath(output_dir))
        first = root / names[0]
        folders = [
            folder
            for folder in (root / name for name in names)
            if folder.is_dir() and not folder.is_symlink()
        ]
        if self._first_foreign_entry(folders) is None:
            return
        if first not in folders:
            raise RuntimeError(f"{first} is missing, a link or no folder")
        if os.lstat(first).st_uid != os.getuid():
            raise RuntimeError(f"{first} itself is another user's")

        image_name, platform = image()
        command = ["docker", "run", "--rm", "--pull", "never"]
        if platform:
            command += ["--platform", platform]
        command += ["--name", container, "--network", "none", "--user", "0:0"]
        for folder in folders:
            command += ["-v", f"{folder}:/hand-back/{folder.name}"]
        command += ["--entrypoint", "/bin/bash", image_name]
        command += ["-c", _HAND_BACK_SCRIPT.format(first=first.name)]
        if self._container_left:
            self._remove(container)
        # An interrupt ends the docker client, not its container
        self._container_left = True
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=_HAND_BACK_SECONDS,
            )
        except subprocess.TimeoutExpired:
            # The time limit stops the docker client, not its container
            self._remove(container)
            raise
        self._container_left = False
        if result.returncode != 0:
            raise RuntimeError(first_error_line(result))
        left = self._first_foreign_entry(folders)
        if left is not None:
            raise RuntimeError(f"{left} is still another user's")
        self.logger.debug("Handed the containers' files to the host user")

    @staticmethod
    def _first_foreign_entry(folders: Iterable[Path]) -> Optional[Path]:
        """Return the first folder, or entry in one, that is another user's."""
        user = os.getuid()
        for folder in folders:
            for entry in chain([folder], walk_entries(folder, _SCAN_LOG)):
                try:
                    if os.lstat(entry).st_uid != user:
                        return entry
                except OSError:
                    # Gone, or in a folder the user cannot search, which is
                    # itself an entry that was looked at before
                    continue
        return None

    def _remove(self, name: str) -> None:
        """Remove a hand-back container that is still running.

        A removal that fails is a DEBUG line: the WARNING of the hand-back that
        ran out of time follows. The next hand-back then tries again.
        """
        try:
            result = subprocess.run(
                ["docker", "rm", "-f", name],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=_HAND_BACK_REMOVAL_SECONDS,
            )
            error = first_error_line(result) if result.returncode != 0 else None
        except (OSError, subprocess.TimeoutExpired) as e:
            error = short_error(e)
        self._container_left = error is not None
        if error is not None:
            self.logger.debug(
                "Could not remove container %s: %s", name, _hand_back_reason(error)
            )
