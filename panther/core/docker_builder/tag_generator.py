"""Docker Tag Generator - Image tag generation and sanitization.

Provides ``generate_image_tag`` for generating deterministic, Docker-compliant
image tags from build parameters (implementation name, version, build mode,
runtime mode, compile flags, platform, z3 source, the user's build arguments,
source repository).

Tag format::

    {impl_name}-{version}:{tag_version}[-{build_mode}][-{runtime_mode}][-{flags}][-z3{z3_source}][-{platform}][-args{args_hash}][-src{repo_hash}]

``flags`` is gdb's compile flags, each without its leading ``-`` and joined by
``-`` (``-g -O0`` gives ``g-o0`` once lowercased). It is present only when an
image is built with them, so the plain image of a runtime mode keeps its tag.

``args_hash`` is the first ``BUILD_ARGS_HASH_LENGTH`` hex digits of a SHA-256 of
the user's build arguments that the image's build file takes (see
``DockerBuilder.build_args_in_name``), whatever their order. Their values, which
can be secret, are never in the tag. It is present only when there are any.

``repo_hash`` is the first ``REPOSITORY_HASH_LENGTH`` hex digits of the SHA-256
of the service's source repository URL (see ``effective_source_repository``).
It is present only when a service names its repository, so a fork gets its own
image and every other tag is unchanged.

Examples:
    - ``picoquic-v1.0:latest``
    - ``picoquic-v1.0:latest-debug-asan-debug-linux-amd64``
    - ``panther_ivy-rfc9000:latest-z3pip-linux-amd64``
    - ``picoquic-rfc9000:latest-linux-amd64-src<8 hex digits>`` (a fork)
    - ``picoquic-rfc9000:latest-linux-amd64-args<8 hex digits>`` (build arguments)
    - ``picoquic-rfc9000:latest-debug-g-o0-linux-amd64`` (built with ``-g -O0``)
"""

import hashlib
import json
import logging
import re
import shlex
from collections.abc import Mapping
from typing import Optional, Set

logger = logging.getLogger(__name__)

MAX_TAG_LENGTH = 100  # Maximum Docker tag length (leave room for registry prefix)
REPOSITORY_HASH_LENGTH = 8  # Hex digits of the source repository's SHA-256 in a tag
BUILD_ARGS_HASH_LENGTH = 8  # Hex digits of the build arguments' SHA-256 in a tag
DOCKER_TAG_PART_LIMIT = 128  # Docker's limit on the part after ':'
_SEPARATORS = "._-"


def effective_source_repository(
    source_repository: object = None,
    build_args: Optional[Mapping] = None,
) -> Optional[str]:
    """Return the repository URL a service's image is built from, if any.

    The service's ``source_repository`` field comes first. A
    ``SOURCE_REPOSITORY`` entry in the build arguments the service passes
    counts when the field is unset, because Docker receives it either way.
    When both are set and differ, the field wins, for the build argument and
    for the tag. A blank or whitespace-only value, or a value that is not a
    ``str``, counts as unset. Surrounding whitespace is stripped, so the tag's
    hash and the build argument see the same URL.

    Args:
        source_repository: The service's ``source_repository`` field.
        build_args: The user build arguments that reach Docker (the resolved
            ``docker.build_args``); anything that is not a mapping is ignored.

    Returns:
        The repository URL without surrounding whitespace, or ``None`` when
        neither source names one.
    """
    candidates = [source_repository]
    if isinstance(build_args, Mapping):
        candidates.append(build_args.get("SOURCE_REPOSITORY"))
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return None


def declared_build_args(build_file: str) -> Set[str]:
    """Return the names a build file declares with ``ARG``.

    Args:
        build_file: The build file's text. An instruction can go on over several
            lines, and one ``ARG`` can declare several names.

    Returns:
        Set[str]: The names, as written: Docker tells upper from lower case in them.
    """
    text = re.sub(r"^[ \t]*#.*\n?", "", build_file, flags=re.MULTILINE)
    text = re.sub(r"\\[ \t]*\r?\n", " ", text)
    names = set()
    for given in re.findall(
        r"^[ \t]*ARG[ \t]+(.+)$", text, re.IGNORECASE | re.MULTILINE
    ):
        try:
            words = shlex.split(given)
        except ValueError:
            # A quote that is not closed: Docker refuses the file
            words = given.split()
        names.update(word.partition("=")[0] for word in words)
    return names


def generate_image_tag(
    impl_name: str,
    version: str,
    tag_version: str,
    build_mode: str = "",
    runtime_mode: str = "minimal",
    target_platform: str = "",
    z3_source: str = "",
    source_repository: Optional[str] = None,
    debug_cflags: str = "",
    build_args: Optional[Mapping] = None,
) -> str:
    """Generate Docker image tag with build and runtime mode differentiation.

    Args:
        impl_name: Implementation name (e.g., 'picoquic')
        version: Version string (e.g., 'v1.0' or 'latest')
        tag_version: Tag version (e.g., 'latest', 'stable')
        build_mode: Build mode ('', 'debug-asan', 'rel-lto', 'release-static-pgo')
        runtime_mode: Runtime mode ('minimal', 'debug', 'profile')
        target_platform: Target platform (e.g., 'linux/amd64', 'linux/arm64')
        z3_source: Z3 build source ('', 'local', 'pip'). Default 'local' produces no suffix.
        source_repository: The repository URL the service's image is built
            from. When set, ``-src<hash>`` (a short SHA-256 of the URL) ends the
            tag; a tag too long for ``MAX_TAG_LENGTH`` is cut as
            ``_fit_suffixed_tag`` describes, and the suffix stays last. When unset,
            blank or not a ``str``, the tag carries no repository part.
        debug_cflags: The compile flags the image is built with (gdb's
            ``-g`` and ``-O<level>``, space-separated). Each flag, without its
            leading ``-``, follows the runtime mode, so the image gets its own
            tag; empty adds nothing.
        build_args: The user's build arguments that make this image another one,
            by name. When there are any, ``-args<hash>`` (a short SHA-256 of the
            names and values in name order) follows the platform and is kept
            when the tag is cut; None or empty adds nothing.

    Returns:
        str: Complete sanitized image tag
    """
    # Build mode suffix (empty string results in no suffix)
    build_suffix = f"-{build_mode}" if build_mode else ""

    # Runtime mode suffix (minimal is default, so no suffix needed)
    runtime_suffix = (
        f"-{runtime_mode}" if runtime_mode and runtime_mode != "minimal" else ""
    )

    # Compile flags suffix (an image built without them has none)
    flags_suffix = "".join(f"-{flag.lstrip('-')}" for flag in debug_cflags.split())

    # Z3 source suffix (local is default, so no suffix needed)
    z3_suffix = f"-z3{z3_source}" if z3_source and z3_source != "local" else ""

    platform_suffix = f"-{target_platform}" if target_platform else ""

    # Construct base name with version
    base_name = f"{impl_name}-{version}" if version else impl_name
    # Combine all parts
    full_tag = (
        f"{base_name}:{tag_version}{build_suffix}{runtime_suffix}{flags_suffix}"
        f"{z3_suffix}{platform_suffix}"
    )

    suffix = ""
    if build_args:
        pairs = json.dumps(sorted([str(k), str(v)] for k, v in build_args.items()))
        args_hash = hashlib.sha256(pairs.encode("utf-8")).hexdigest()
        suffix = f"-args{args_hash[:BUILD_ARGS_HASH_LENGTH]}"
    source_repository = effective_source_repository(source_repository)
    if source_repository is not None:
        repository_hash = hashlib.sha256(source_repository.encode("utf-8")).hexdigest()
        suffix += f"-src{repository_hash[:REPOSITORY_HASH_LENGTH]}"
    if not suffix:
        # Sanitize tag (Docker tags have character restrictions)
        return sanitize_docker_tag(full_tag)
    return _fit_suffixed_tag(_sanitize_characters(full_tag), suffix)


def _fit_suffixed_tag(sanitized: str, suffix: str) -> str:
    """End a sanitized tag with the hashes of its inputs, cutting it to fit.

    A tag that fits in ``MAX_TAG_LENGTH`` with the suffix is the tag plus the
    suffix. Such a tag gets no grammar repair, as a plain tag gets none: a
    registry port's ``:``, a bad separator run or an empty tag version stays
    invalid, and Docker refuses it. A longer tag is cut so that it stays a
    valid Docker reference:

    - Only the last ``:`` separates the tag part; an earlier ``:`` (a
      registry port) becomes ``-``, and every separator run the name grammar
      refuses becomes ``-``.
    - The part after ``:`` keeps its start (version tag, modes, platform)
      within Docker's ``DOCKER_TAG_PART_LIMIT``, followed by the suffix.
    - The name is cut from its end and followed by ``-`` and the first
      ``REPOSITORY_HASH_LENGTH`` hex digits of the uncut tag's SHA-256, so two
      long tags that differ only in the text the cut drops (two versions of a
      long name, say) stay two tags.
    - No cut piece ends in a separator.

    The result is at most ``MAX_TAG_LENGTH`` characters while the part after
    ``:`` leaves room for at least one character of the name; past that, the
    name is the digest alone and the result can pass ``MAX_TAG_LENGTH``,
    while the part after ``:`` stays within ``DOCKER_TAG_PART_LIMIT``.

    Args:
        sanitized: Output of ``_sanitize_characters``.
        suffix: ``-args`` and ``-src``, each with its hash, or one of them.

    Returns:
        The tag, ending with ``suffix``.
    """
    if len(sanitized) + len(suffix) <= MAX_TAG_LENGTH:
        return sanitized + suffix

    digest = hashlib.sha256(sanitized.encode("utf-8")).hexdigest()
    digest = digest[:REPOSITORY_HASH_LENGTH]
    name, _, tag = sanitized.rpartition(":")

    # Docker's tag part starts with a letter, digit or underscore.
    tag = tag.lstrip(".-")
    tag = tag[: DOCKER_TAG_PART_LIMIT - len(suffix)].rstrip(_SEPARATORS)
    tag_part = f"{tag}{suffix}" if tag else suffix.lstrip("-")

    # One '-' before the digest, one ':' before the tag part.
    name_room = MAX_TAG_LENGTH - len(tag_part) - len(digest) - 2
    name = _docker_name(name)[: max(name_room, 0)].rstrip(_SEPARATORS)
    name = f"{name}-{digest}" if name else digest
    return f"{name}:{tag_part}"


def _docker_name(name: str) -> str:
    """Rewrite a sanitized name into Docker's name grammar.

    Docker's name is runs of ``[a-z0-9]`` joined by ``.``, ``_``, ``__`` or a
    run of ``-``. A ``:`` becomes ``-``, every other separator run becomes
    ``-``, and leading and trailing separators go.

    Args:
        name: The part of a sanitized tag before its last ``:``.

    Returns:
        The name in Docker's grammar; empty when no letter or digit is left.
    """
    name = name.replace(":", "-")
    name = re.sub(
        r"[._-]{2,}",
        lambda run: (
            run.group() if run.group() == "__" or set(run.group()) == {"-"} else "-"
        ),
        name,
    )
    return name.strip(_SEPARATORS)


def _sanitize_characters(tag: str) -> str:
    """Lowercase a tag, replace the characters Docker refuses, drop a bad start.

    Args:
        tag: Raw tag string.

    Returns:
        The tag with only ``[a-z0-9._:-]``, not starting with ``.`` or ``-``;
        ``unknown`` when nothing is left.
    """
    # Convert to lowercase and replace invalid characters (allow colon for tag separator)
    sanitized = re.sub(r"[^a-z0-9._:-]", "-", tag.lower())

    # Ensure doesn't start with period or dash
    sanitized = re.sub(r"^[.-]+", "", sanitized)

    if not sanitized:
        logger.warning(
            "Docker tag '%s' became empty after sanitization, using 'unknown'",
            tag,
        )
        sanitized = "unknown"
    return sanitized


def sanitize_docker_tag(tag: str) -> str:
    """Sanitize a Docker tag's characters and cut it to ``MAX_TAG_LENGTH``.

    - The tag is lowercased, and every character other than ``a-z``,
      ``0-9``, ``.``, ``_``, ``-`` or ``:`` becomes ``-``. A leading ``.`` or
      ``-`` is dropped, and an empty result becomes ``unknown``.
    - A tag longer than ``MAX_TAG_LENGTH`` with a single ``:`` keeps the part
      after ``:`` whole. While that part is shorter than ``MAX_TAG_LENGTH``,
      the name is cut from its end so that the result has at most
      ``MAX_TAG_LENGTH`` characters (an empty name when that part has
      ``MAX_TAG_LENGTH - 1`` characters).
      When that part has ``MAX_TAG_LENGTH`` characters or more, only the
      name's last ``len(part) - MAX_TAG_LENGTH + 1`` characters go (the
      whole name, if it is that short), so the result is longer than
      ``MAX_TAG_LENGTH``. Any other long tag keeps its first
      ``MAX_TAG_LENGTH`` characters.

    The result is not always a valid Docker reference. A name that starts
    with ``_`` or ends in a separator, a separator run such as ``..`` or
    ``._``, several ``:``, a part after ``:`` that starts with ``.`` or ``-``
    or is longer than 128 characters, and a final ``:`` pass through; a cut
    can also leave a name that ends in a separator, an empty name, or a final
    ``:``. Such a tag is returned as it is, not repaired into a tag that
    another input could share.

    Args:
        tag: Raw tag string to sanitize

    Returns:
        Sanitized tag string
    """
    sanitized = _sanitize_characters(tag)

    # Truncate if too long (leave room for registry prefix)
    if len(sanitized) > MAX_TAG_LENGTH:
        # Keep the tag version part intact
        parts = sanitized.split(":")
        if len(parts) == 2:
            name_part, tag_part = parts
            max_name_length = MAX_TAG_LENGTH - len(tag_part) - 1  # -1 for ':'
            if len(name_part) > max_name_length:
                name_part = name_part[:max_name_length]
            sanitized = f"{name_part}:{tag_part}"
        else:
            sanitized = sanitized[:MAX_TAG_LENGTH]

    return sanitized
