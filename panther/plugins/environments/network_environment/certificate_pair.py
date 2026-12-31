"""The certificate pair PANTHER makes for the services of a test.

One rule says which services are given the pair and one generator makes it, for
Docker Compose, which mounts it at /opt/certs in the containers of those
services, and for Localhost and Shadow, whose one container holds every service.
"""

import logging
import posixpath
import re
import shlex
import subprocess
from pathlib import Path
from typing import List

from panther.config.core.models.service import (
    CERTIFICATE_MOUNT_TARGET,
    normalised_container_path,
    volume_mount_target,
)
from panther.plugins.services.services_interface import IServiceManager

# What parts a run command's text into the words a path can be: whitespace,
# the separators of lists and key=value options, the quotes, the shell's
# operators, brackets, braces and '@'.
_COMMAND_WORD_BREAKS = re.compile(r"""[\s,;:='"`()<>|&{}\[\]@]+""")


def _is_in_the_certificate_folder(path: str) -> bool:
    """Return whether a folded container path is /opt/certs or lies in it."""
    return path == CERTIFICATE_MOUNT_TARGET or path.startswith(
        f"{CERTIFICATE_MOUNT_TARGET}/"
    )


def _command_names_the_certificate_folder(service: IServiceManager) -> bool:
    """Return whether a service's run command names /opt/certs or a path in it.

    The path must stand as a word of its own, between two word breaks. The
    value of a variable, a relative path and a path glued to a short option
    (``-c/opt/certs/cert.pem``) are not seen.

    Args:
        service: The service manager, whose binary and arguments are read.

    Returns:
        True when a word of either is such a path once '.', '..' and repeated
        '/' are folded; False otherwise, and for a manager that holds no run
        command.
    """
    commands = getattr(service, "run_cmd", None)
    run_cmd = commands.get("run_cmd") if isinstance(commands, dict) else None
    if not isinstance(run_cmd, dict):
        return False
    text = f"{run_cmd.get('command_binary', '')} {run_cmd.get('command_args', '')}"
    return any(
        _is_in_the_certificate_folder(normalised_container_path(word))
        for word in _COMMAND_WORD_BREAKS.split(text)
    )


def _covers_the_certificate_folder(target: str) -> bool:
    """Return whether a volume's folded container path covers /opt/certs.

    Docker Compose expands a variable in the path at deploy, so a path holding
    one counts when the text before it could lead to the folder.

    Args:
        target: The container path, as volume_mount_target returns it.

    Returns:
        True for /opt/certs, a path in it, /opt, and a path holding a '$' whose
        text before the first one is a start of ``/opt/certs/``.
    """
    literal, variable, _ = target.partition("$")
    return (
        target == posixpath.dirname(CERTIFICATE_MOUNT_TARGET)
        or _is_in_the_certificate_folder(target)
        or (bool(variable) and f"{CERTIFICATE_MOUNT_TARGET}/".startswith(literal))
    )


def _volumes_over_the_certificate_folder(service: IServiceManager) -> List[str]:
    """Return the volumes of a service that mount where the pair would.

    Args:
        service: The service manager, whose ``volumes`` are read.

    Returns:
        Each volume, as text, for whose container path
        _covers_the_certificate_folder holds; none for a manager that holds no
        list of volumes.
    """
    volumes = getattr(service, "volumes", None)
    if not isinstance(volumes, (list, tuple)):
        return []
    return [
        str(volume)
        for volume in volumes
        if _covers_the_certificate_folder(volume_mount_target(volume))
    ]


def services_given_the_pair(
    services_managers: List[IServiceManager], *, volumes_are_mounted: bool
) -> List[IServiceManager]:
    """Return the services given PANTHER's certificate pair.

    A service, a tester included, is given the pair when it sets
    ``generate_new_certificates``, or when its run command names /opt/certs or a
    path in it. Where the environment mounts the services' volumes, a volume on
    /opt/certs, on a path in it or on /opt, or that could be once a variable in
    its path is expanded, withholds the pair from a service without the setting.

    Args:
        services_managers: The test's service managers. Their commands are read
            as the managers wrote them, with /opt/certs not yet moved.
        volumes_are_mounted: Whether the environment mounts the services'
            volumes, as only Docker Compose does.

    Returns:
        The managers, in their order. A manager without a service config, or
        whose config is None, is not among them.
    """
    return [
        service
        for service in services_managers
        if getattr(service, "service_config_to_test", None) is not None
        and (
            getattr(service.service_config_to_test, "generate_new_certificates", False)
            or (
                _command_names_the_certificate_folder(service)
                and not (
                    volumes_are_mounted
                    and _volumes_over_the_certificate_folder(service)
                )
            )
        )
    ]


def make_the_pair(output_dir: Path, logger: logging.Logger) -> Path:
    """Make a self-signed certificate and its key in a test's output folder.

    They are ``cert.pem`` and ``key.pem`` in its ``certs`` folder. A pair already
    there is kept.

    Args:
        output_dir: The test's output folder, which exists.
        logger: Where what is done is logged.

    Returns:
        The ``certs`` folder.

    Raises:
        RuntimeError: When openssl cannot be run, fails, or does not end
            within 30 seconds.
        OSError: When the certs folder cannot be made or read.
    """
    # Create certificate directory in output directory
    cert_dir = output_dir / "certs"
    cert_dir.mkdir(exist_ok=True)

    cert_file = cert_dir / "cert.pem"
    key_file = cert_dir / "key.pem"

    # Generate certificates if they don't exist
    if not cert_file.exists() or not key_file.exists():
        logger.info("Generating self-signed certificates for services")

        # Use the certificate generation utility
        from panther.core.command_processor.utils import CommandUtils

        cert_gen_cmd = CommandUtils.create_certificate_generation_command(
            cert_dir=str(cert_dir),
            cert_name="cert",
            key_name="key",
            common_name="panther.local",
            days=365,
        )

        try:
            # Execute certificate generation command with safer approach
            # Use shlex.split to safely parse the command and avoid shell=True
            cmd_parts = shlex.split(cert_gen_cmd)
            result = subprocess.run(
                cmd_parts,
                shell=False,  # Explicitly set shell=False for security
                capture_output=True,
                text=True,
                timeout=30,
                check=False,  # Handle errors explicitly
            )

            if result.returncode == 0:
                logger.info(f"Generated certificates in {cert_dir}")
                logger.debug(f"Certificate: {cert_file}")
                logger.debug(f"Private key: {key_file}")
            else:
                logger.error(f"Failed to generate certificates: {result.stderr}")
                raise RuntimeError(f"Certificate generation failed: {result.stderr}")

        except subprocess.TimeoutExpired:
            logger.error("Certificate generation timed out")
            raise RuntimeError("Certificate generation timed out")
        except Exception as e:
            logger.error(f"Error generating certificates: {e}")
            raise RuntimeError(f"Certificate generation error: {e}")
    else:
        logger.info(f"Using existing certificates in {cert_dir}")
    return cert_dir


def _folder_in_the_one_container(service: IServiceManager) -> str:
    """Return where a service reads /opt/certs in a container it shares.

    Localhost's and Shadow's templates move each /opt/ in a service's command to
    /opt/<service>/, where the image holds its files, and leave the paths of a
    formal verification tester as they are.

    Args:
        service: The service manager.

    Returns:
        The container path the pair is mounted on for this service.
    """
    is_formal_tester = getattr(service, "is_formal_verification_tester", None)
    if is_formal_tester is not None and is_formal_tester():
        return CERTIFICATE_MOUNT_TARGET
    parent, folder = posixpath.split(CERTIFICATE_MOUNT_TARGET)
    return f"{parent}/{service.service_name}/{folder}"


def mounts_in_the_one_container(
    services_managers: List[IServiceManager],
    output_dir: Path,
    environment: str,
    logger: logging.Logger,
) -> List[str]:
    """Make the pair and return its mounts, for a container all services share.

    The environments with such a container ignore the services' volumes. A volume
    that covers /opt/certs therefore does not withhold the pair: one WARNING for
    each service given the pair names its volumes that do. A WARNING also names
    the mounts of a service's own certificate files that this one does not.

    Args:
        services_managers: The test's service managers, before the environment
            resolves and moves what their commands name.
        output_dir: The test's output folder, which exists.
        environment: The environment's name, for the WARNING.
        logger: Where the WARNINGs and the making of the pair are logged.

    Returns:
        The ``-v`` values for ``docker run``, one for each container folder; none
        when no service is given the pair, and nothing is then made.

    Raises:
        RuntimeError: When openssl cannot be run, fails, or does not end
            within 30 seconds.
        OSError: When the certs folder cannot be made or read.
    """
    given = services_given_the_pair(services_managers, volumes_are_mounted=False)
    for service in services_managers:
        if not hasattr(service, "own_certificate_mounts"):
            continue
        # Its volumes hold the files once its commands are made, and the setting
        # above gives it the pair without a look at them
        getattr(service, "run_cmd", None)
        own = service.own_certificate_mounts
        if not isinstance(own, list):
            continue
        named = (
            _volumes_over_the_certificate_folder(service) if service in given else ()
        )
        if ignored := [mount for mount in own if mount not in named]:
            logger.warning(
                f"The {environment} environment ignores the volumes of service "
                f"{service.service_name}: its own certificate files are not mounted: "
                f"{', '.join(ignored)}"
            )
    if not given:
        logger.debug("No services require certificate generation")
        return []
    for service in given:
        if ignored := _volumes_over_the_certificate_folder(service):
            logger.warning(
                f"The {environment} environment ignores the volumes of service "
                f"{service.service_name}: PANTHER's certificate pair is mounted for "
                f"it, not {', '.join(ignored)}"
            )
    pair = make_the_pair(Path(output_dir).absolute(), logger)
    # Testers whose paths are not moved share one folder
    folders = dict.fromkeys(map(_folder_in_the_one_container, given))
    return [f"{pair}:{folder}" for folder in folders]
