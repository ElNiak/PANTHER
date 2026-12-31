"""Admin Command.

Administrative and system management commands with enhanced user experience.
"""

from datetime import timedelta
from pathlib import Path

import click
from termcolor import colored

from panther.cli.core.base import (
    error_message,
    featured_example,
    handle_errors,
    info_message,
    pass_context_and_setup_logging,
    success_message,
)


def _teardown_docker_step(list_args, act_args, together=False):
    """Run a docker command on each object that carries PANTHER's project label.

    The objects are listed here, so that each step sees what the one before it
    left. With none, the docker command is not run.

    Args:
        list_args: The docker arguments that list one kind of object.
        act_args: The docker arguments that act on the ids given after them.
        together: Give every id to one command instead of one id to each.

    Returns:
        How many objects docker was done with, and the error line of the first
        refusal whose object is still there, None when there is none. A run that
        teardown stops may remove its objects itself meanwhile.

    Raises:
        OSError: docker cannot be run.
    """
    import subprocess

    from panther.core.docker_builder.caching.docker_image_cache import (
        PANTHER_PROJECT_LABEL,
    )
    from panther.plugins.environments.network_environment.utils import first_error_line

    list_command = ["docker", *list_args, "-q"]
    list_command += ["--filter", f"label={PANTHER_PROJECT_LABEL}"]
    listing = subprocess.run(list_command, capture_output=True, text=True)
    if listing.returncode != 0:
        return 0, first_error_line(listing)
    found = listing.stdout.split()
    if not found:
        return 0, None

    done = 0
    refusals = []
    for batch in [found] if together else [[one] for one in found]:
        result = subprocess.run(
            ["docker", *act_args, *batch], capture_output=True, text=True
        )
        if result.returncode == 0:
            done += len(batch)
        else:
            # Docker prints each id it is done with, also when it refuses another
            done += len(set(batch) & set(result.stdout.split()))
            refusals.append((batch, first_error_line(result)))
    if not refusals:
        return done, None

    listing = subprocess.run(list_command, capture_output=True, text=True)
    left = set(listing.stdout.split() if listing.returncode == 0 else found)
    return done, next((error for batch, error in refusals if left & set(batch)), None)


@featured_example("panther admin status")
@click.group()
def admin():
    """Administrative and system management commands.

    Provides comprehensive system management capabilities including:
    • System teardown and cleanup
    • Docker resource management
    • Health status monitoring
    • Temporary file cleanup
    • Cache management

    \b
    Examples:

    \b
        panther admin status                    # Show system status
        panther admin teardown --force         # Clean up PANTHER's Docker resources
        panther admin clean --all              # Clean temporary files
        panther admin docker --images-all      # Remove Docker images
    """  # noqa: D301
    pass


@admin.command()
@click.option("--force", is_flag=True, help="Force cleanup without confirmation")
@handle_errors
@pass_context_and_setup_logging
def teardown(ctx, force):
    """Clean up PANTHER's Docker resources.

    Removes the Docker objects PANTHER made, those of a run still going too:
    • Containers; the running ones are stopped first
    • Networks
    • Volumes, with what they hold

    \b
    Examples:

    \b
        panther admin teardown              # Interactive cleanup
        panther admin teardown --force     # Force cleanup without prompts
    """  # noqa: D301
    try:
        info_message("Starting system teardown and cleanup...")

        if not force:
            if not click.confirm(
                colored(
                    "This will stop PANTHER's running Docker containers and remove "
                    "its containers, networks and volumes. Continue?",
                    "yellow",
                )
            ):
                info_message("Teardown cancelled")
                return

        cleanup_steps = [
            (
                "Stopping containers",
                "containers stopped",
                lambda: _teardown_docker_step(["ps"], ["stop"], together=True),
            ),
            (
                "Removing containers",
                "containers removed",
                lambda: _teardown_docker_step(["ps", "-a"], ["rm"]),
            ),
            (
                "Removing networks",
                "networks removed",
                lambda: _teardown_docker_step(["network", "ls"], ["network", "rm"]),
            ),
            (
                "Cleaning volumes",
                "volumes removed",
                lambda: _teardown_docker_step(["volume", "ls"], ["volume", "rm"]),
            ),
        ]
        counts = []
        unfinished = []

        with click.progressbar(
            length=len(cleanup_steps), label="Cleaning system", show_eta=True
        ) as bar:
            for step_name, counted, run_step in cleanup_steps:
                click.echo(f"\n🧹 {step_name}...")

                try:
                    done, problem = run_step()
                except Exception as e:
                    done, problem = 0, e

                counts.append(f"{counted}: {done}")
                if problem is None:
                    click.echo(f"  ✅ {step_name} completed")
                else:
                    unfinished.append(step_name)
                    click.echo(f"  ⚠️ {step_name} not finished: {problem}")

                bar.update(1)

        # Echoed, since success_message shows only with --verbose
        summary = ", ".join(counts)
        if unfinished:
            click.echo(f"\nTeardown not finished ({', '.join(unfinished)}). {summary}")
        else:
            click.echo(f"\nTeardown completed successfully. {summary}")

    except Exception as e:
        error_message(f"Teardown failed: {e}")
        if ctx.obj.get("debug", False):
            import traceback

            click.echo(traceback.format_exc(), err=True)
        raise click.Abort()


@admin.command()
@handle_errors
@pass_context_and_setup_logging
def status(ctx):
    """Show comprehensive system status and health information.

    Displays:
    • Python and Docker versions
    • PANTHER installation status
    • Running containers
    • System health indicators

    \b
    Examples:

    \b
        panther admin status    # Show complete system status
    """  # noqa: D301
    try:
        import subprocess
        import sys

        from panther.core.docker_builder.caching.docker_image_cache import (
            PANTHER_PROJECT_LABEL,
        )

        info_message("Checking PANTHER system status...")

        click.echo(colored("🔍 PANTHER System Status Report", "blue", attrs=["bold"]))
        click.echo(colored("=" * 40, "blue"))
        click.echo()

        # Check Python version
        python_version = sys.version.split()[0]
        click.echo(f"🐍 Python: {python_version}")

        # Check Docker
        try:
            result = subprocess.run(
                ["docker", "--version"], capture_output=True, text=True
            )
            if result.returncode == 0:
                docker_version = result.stdout.strip()
                click.echo(f"🐳 Docker: {docker_version}")

                # Check running containers
                containers_result = subprocess.run(
                    [
                        "docker",
                        "ps",
                        "--filter",
                        f"label={PANTHER_PROJECT_LABEL}",
                        "--format",
                        "table {{.Names}}\t{{.Status}}",
                    ],
                    capture_output=True,
                    text=True,
                )

                if containers_result.returncode == 0:
                    container_lines = containers_result.stdout.strip().split("\n")
                    if len(container_lines) > 1:  # More than just header
                        click.echo(
                            f"📦 PANTHER Containers: {len(container_lines) - 1} running"
                        )
                        for line in container_lines[1:]:  # Skip header
                            click.echo(f"   • {line}")
                    else:
                        click.echo("📦 PANTHER Containers: None running")
            else:
                click.echo("🐳 Docker: Not available")
        except FileNotFoundError:
            click.echo("🐳 Docker: Not installed")

        # Check disk space
        try:
            result = subprocess.run(["df", "-h", "."], capture_output=True, text=True)
            if result.returncode == 0:
                lines = result.stdout.strip().split("\n")
                if len(lines) > 1:
                    disk_info = lines[1].split()
                    click.echo(
                        f"💾 Disk Space: {disk_info[3]} available of {disk_info[1]}"
                    )
        except (OSError, subprocess.SubprocessError):
            click.echo("💾 Disk Space: Unable to check")

        # Check PANTHER installation
        try:
            import panther  # noqa: F401 - the import is the check

            click.echo(f"🐾 PANTHER: Installed and importable")
        except ImportError:
            click.echo(f"🐾 PANTHER: Import issues detected")

        # Check network connectivity
        try:
            result = subprocess.run(
                ["ping", "-c", "1", "google.com"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if result.returncode == 0:
                click.echo("🌐 Network: Connected")
            else:
                click.echo("🌐 Network: Limited connectivity")
        except (OSError, subprocess.SubprocessError):
            click.echo("🌐 Network: Unable to test")

        click.echo()
        success_message("System status check completed")

    except Exception as e:
        error_message(f"Status check failed: {e}")
        if ctx.obj.get("debug", False):
            import traceback

            click.echo(traceback.format_exc(), err=True)
        raise click.Abort()


@admin.command()
@click.option("--logs", is_flag=True, help="Clean log files")
@click.option("--cache", is_flag=True, help="Clean cache files")
@click.option("--all", is_flag=True, help="Clean all temporary files")
@handle_errors
@pass_context_and_setup_logging
def clean(ctx, logs, cache, all):
    """Clean up temporary files, logs, and cache.

    Removes various temporary files and directories to free up space:
    • Log files and directories
    • Python cache files (__pycache__)
    • Test cache (.pytest_cache)
    • Coverage files
    • Temporary files (*.tmp, *.temp)

    \b
    Examples:

    \b
        panther admin clean --all           # Clean everything
        panther admin clean --logs          # Clean only logs
        panther admin clean --cache         # Clean only cache files
        panther admin clean --logs --cache  # Clean logs and cache
    """  # noqa: D301
    if not any([logs, cache, all]):
        error_message("No cleanup options specified")
        info_message("Available options: --logs, --cache, --all")
        raise click.Abort()

    try:
        import glob
        import shutil

        info_message("Starting cleanup operations...")

        cleanup_operations = []

        if logs or all:
            cleanup_operations.extend(
                [
                    (
                        "Removing log files",
                        lambda: _clean_pattern(["*.log", "logs/*", "*.log.*"]),
                    ),
                    (
                        "Cleaning log directories",
                        lambda: _clean_directories(["logs", "log", ".logs"]),
                    ),
                ]
            )

        if cache or all:
            cleanup_operations.extend(
                [
                    (
                        "Removing Python cache",
                        lambda: _clean_pattern(
                            ["**/__pycache__", "**/*.pyc", "**/*.pyo"]
                        ),
                    ),
                    (
                        "Cleaning pytest cache",
                        lambda: _clean_directories(
                            [".pytest_cache", "**/.pytest_cache"]
                        ),
                    ),
                    (
                        "Removing coverage files",
                        lambda: _clean_pattern([".coverage", ".coverage.*", "htmlcov"]),
                    ),
                ]
            )

        if all:
            cleanup_operations.extend(
                [
                    (
                        "Removing temp files",
                        lambda: _clean_pattern(["*.tmp", "*.temp", "*~", "*.swp"]),
                    ),
                    (
                        "Cleaning build artifacts",
                        lambda: _clean_directories(["build", "dist", "*.egg-info"]),
                    ),
                    (
                        "Removing editor files",
                        lambda: _clean_pattern([".DS_Store", "Thumbs.db", "*.bak"]),
                    ),
                ]
            )

        def _clean_pattern(patterns):
            """Helper to clean files matching patterns."""
            removed_count = 0
            for pattern in patterns:
                try:
                    files = glob.glob(pattern, recursive=True)
                    for file_path in files:
                        if Path(file_path).is_file():
                            Path(file_path).unlink()
                            removed_count += 1
                        elif Path(file_path).is_dir():
                            shutil.rmtree(file_path)
                            removed_count += 1
                except OSError as e:
                    click.echo(f"  Warning: Could not clean {pattern}: {e}")
            return removed_count

        def _clean_directories(dir_names):
            """Helper to clean specific directories."""
            removed_count = 0
            for dir_name in dir_names:
                try:
                    dirs = glob.glob(dir_name, recursive=True)
                    for dir_path in dirs:
                        if Path(dir_path).is_dir():
                            shutil.rmtree(dir_path)
                            removed_count += 1
                except OSError as e:
                    click.echo(f"  Warning: Could not clean {dir_name}: {e}")
            return removed_count

        total_removed = 0

        with click.progressbar(
            cleanup_operations, label="Cleaning files", show_eta=True
        ) as bar:
            for operation_name, operation_func in bar:
                click.echo(f"\n🧹 {operation_name}...")
                try:
                    removed = operation_func()
                    total_removed += removed
                    click.echo(f"  ✅ {operation_name}: {removed} items removed")
                except Exception as e:
                    click.echo(f"  ⚠️ {operation_name}: {e}")

        success_message(
            f"Cleanup completed successfully - {total_removed} items removed"
        )
        info_message("All temporary files and cache have been cleaned")

    except Exception as e:
        error_message(f"Cleanup failed: {e}")
        if ctx.obj.get("debug", False):
            import traceback

            click.echo(traceback.format_exc(), err=True)
        raise click.Abort()


@admin.command()
@click.option(
    "--images-all",
    is_flag=True,
    help="Remove every Docker image PANTHER built",
)
@click.option(
    "--images-services",
    is_flag=True,
    help="Remove the tagged images PANTHER built, except its base service image",
)
@click.option(
    "--system-all",
    is_flag=True,
    help="Remove PANTHER's stopped containers, volumes and all its images",
)
@click.option(
    "--system-services",
    is_flag=True,
    help="Remove PANTHER's stopped containers, volumes and the tagged images "
    "PANTHER built, except its base service image",
)
@click.option(
    "--volumes",
    is_flag=True,
    help="Remove the unused Docker volumes PANTHER made; a run still going is not "
    "spared",
)
@click.option(
    "--containers",
    is_flag=True,
    help="Remove the stopped containers PANTHER made; a run still going is not spared",
)
@click.option("--show-registry", is_flag=True, help="Show Docker registry statistics")
@click.option(
    "--prune-cache",
    is_flag=True,
    help="Prune PANTHER's Docker data and registry entries older than --cache-max-age",
)
@click.option(
    "--export-registry", type=click.Path(), help="Export Docker registry to file"
)
@click.option(
    "--cache-max-age",
    type=int,
    default=7,
    help="Maximum age in days for --prune-cache (default: 7)",
)
@handle_errors
@pass_context_and_setup_logging
def docker(
    ctx,
    images_all,
    images_services,
    system_all,
    system_services,
    volumes,
    containers,
    show_registry,
    prune_cache,
    export_registry,
    cache_max_age,
):
    """Manage Docker resources and cleanup.

    Comprehensive Docker resource management including:
    • Image cleanup and removal
    • Container management
    • Volume cleanup
    • System pruning
    • Registry operations
    • Cache management

    The cleanups see only what carries PANTHER's label. An image, container or
    volume made before PANTHER set that label stays.

    \b
    Image Management:
      --images-all          Remove every image PANTHER built
      --images-services     Remove the tagged images PANTHER built, except its
                            base service image
      --system-all          --containers, --volumes and --images-all
      --system-services     --containers, --volumes and --images-services

    \b
    Resource Management:
      --volumes             Remove the unused volumes PANTHER made
      --containers          Remove the stopped containers PANTHER made
      Neither spares a run that is still going.

    \b
    Registry Operations:
      --show-registry       Display registry statistics
      --export-registry     Export registry to file
      --prune-cache         Prune PANTHER's Docker data and registry entries
                            older than --cache-max-age days (default: 7)

    \b
    Examples:

    \b
        panther admin docker --images-all          # Remove all PANTHER images
        panther admin docker --system-all          # Full system cleanup
        panther admin docker --show-registry       # Show registry stats
        panther admin docker --prune-cache         # Prune old Docker data
    """  # noqa: D301
    # Check if any options are specified
    operations = [
        images_all,
        images_services,
        system_all,
        system_services,
        volumes,
        containers,
        show_registry,
        prune_cache,
        bool(export_registry),
    ]

    if not any(operations):
        error_message("No Docker operations specified")
        info_message("Use 'panther admin docker --help' for available options")
        raise click.Abort()

    # Check Docker availability via DockerBuilder
    try:
        from docker.errors import APIError, DockerException

        from panther.core.docker_builder import DockerBuilder
        from panther.core.docker_builder.caching.docker_image_cache import (
            PANTHER_BUILT_LABEL,
            PANTHER_PROJECT_LABEL,
            is_older_than,
        )

        builder = DockerBuilder.get_instance()
        if not builder.is_docker_available():
            raise RuntimeError("Docker not available")
    except (RuntimeError, DockerException) as exc:
        error_message(f"Docker is not available or not installed: {exc}")
        raise click.Abort()
    except ImportError as exc:
        error_message(f"Docker SDK not installed: {exc}")
        raise click.Abort()

    try:
        import json

        info_message("Starting Docker resource management...")

        # What PANTHER built, and the containers and volumes it made
        built = {"label": f"{PANTHER_BUILT_LABEL}=true"}
        ours = {"label": PANTHER_PROJECT_LABEL}

        def _show_docker_registry():
            """Show Docker registry statistics."""
            try:
                all_images = builder.client.images.list()
                panther_images = builder.client.images.list(filters=built)

                click.echo(f"\n📊 Docker Registry Statistics:")
                click.echo(f"   🐳 Total images: {len(all_images)}")
                click.echo(f"   🐾 PANTHER images: {len(panther_images)}")

                if panther_images:
                    total_size = sum(img.attrs.get("Size", 0) for img in panther_images)
                    total_size_mb = total_size / (1024 * 1024)
                    click.echo(
                        f"   💾 PANTHER image size: {total_size_mb:.1f} MB (estimated)"
                    )

                return len(panther_images)
            except (DockerException, APIError) as e:
                click.echo(f"   ⚠️ Registry info error: {e}")
                return 0

        def _export_docker_registry(path):
            """Export Docker registry to file."""
            try:
                all_images = builder.client.images.list()
                image_data = []
                for img in all_images:
                    image_data.append(
                        {
                            "Id": img.id,
                            "Tags": img.tags or [],
                            "Size": img.attrs.get("Size", 0),
                            "Created": img.attrs.get("Created", ""),
                            "Architecture": img.attrs.get("Architecture", ""),
                            "Os": img.attrs.get("Os", ""),
                        }
                    )
                with open(path, "w") as f:
                    json.dump(image_data, f, indent=2)
                return 1
            except (DockerException, APIError, OSError):
                return 0

        def _remove_images(images):
            """Remove ``images`` and their registry entries; return how many went."""
            removed = 0
            for img in images:
                try:
                    builder.client.images.remove(img.id, force=True)
                    removed += 1
                    builder.docker_registry.unregister_resource(img.id)
                except (DockerException, APIError) as e:
                    click.echo(f"  Warning: Could not remove image {img.id[:12]}: {e}")
            return removed

        def _remove_panther_images_all():
            """Remove every Docker image PANTHER built."""
            try:
                return _remove_images(builder.client.images.list(filters=built))
            except (DockerException, APIError):
                return 0

        def _remove_panther_images_services():
            """Remove the tagged images PANTHER built, except its base service image."""
            try:
                return _remove_images(
                    [
                        img
                        for img in builder.client.images.list(filters=built)
                        if img.tags
                        and "panther_base_service"
                        not in [tag.rpartition(":")[0] for tag in img.tags]
                    ]
                )
            except (DockerException, APIError):
                return 0

        def _remove_panther_containers():
            """Remove the stopped containers PANTHER made."""
            try:
                stopped = builder.client.containers.list(
                    all=True,
                    ignore_removed=True,
                    filters={**ours, "status": ["exited", "dead"]},
                )
                removed = 0
                for container in stopped:
                    try:
                        # No force: Docker refuses one that has started again since
                        container.remove()
                        removed += 1
                    except (DockerException, APIError) as e:
                        click.echo(f"  Warning: Could not remove container: {e}")
                return removed
            except (DockerException, APIError):
                return 0

        def _remove_panther_volumes():
            """Remove the volumes PANTHER made; Docker refuses one in use."""
            try:
                return _remove_volumes(builder.client.volumes.list(filters=ours))
            except (DockerException, APIError):
                return 0

        def _remove_volumes(panther_volumes):
            """Remove ``panther_volumes``; return how many went."""
            removed = 0
            for volume in panther_volumes:
                try:
                    volume.remove()
                    removed += 1
                except (DockerException, APIError) as e:
                    click.echo(f"  Warning: Could not remove volume: {e}")
            return removed

        def _prune_docker_cache(max_age):
            """Prune PANTHER's old Docker data and stale registry entries.

            Args:
                max_age: The age in days above which they go.

            Returns:
                1, or 0 when Docker refused to prune one of the three kinds.
            """
            stale = builder.docker_registry.cleanup_stale_resources(max_age)
            click.echo(
                f"  Registry: {len(stale)} entries older than {max_age} days removed"
            )
            client = builder.client
            old = {"until": f"{max_age * 24}h"}
            limit = timedelta(days=max_age)
            prunes = [
                (
                    "containers",
                    lambda: client.containers.prune(filters={**old, **ours}),
                ),
                ("images", lambda: client.images.prune(filters={**old, **built})),
                # Not by "until", so each volume's age is compared here
                (
                    "volumes",
                    lambda: _remove_volumes(
                        volume
                        for volume in client.volumes.list(filters=ours)
                        if is_older_than(volume.attrs.get("CreatedAt"), limit)
                    ),
                ),
            ]
            pruned_all = 1
            for kind, prune in prunes:
                try:
                    prune()
                except (DockerException, APIError) as e:
                    click.echo(f"  Warning: Could not prune {kind}: {e}")
                    pruned_all = 0
            return pruned_all

        def _system_cleanup_all():
            """Remove PANTHER's stopped containers, all its images and its volumes."""
            operations = [
                _remove_panther_containers,
                _remove_panther_images_all,
                _remove_panther_volumes,
            ]
            return sum(op() for op in operations)

        def _system_cleanup_services():
            """Do the system cleanup, but keep the base and the untagged images."""
            operations = [
                _remove_panther_containers,
                _remove_panther_images_services,
                _remove_panther_volumes,
            ]
            return sum(op() for op in operations)

        docker_operations = []

        # Registry operations (informational)
        if show_registry:
            docker_operations.append(("Showing registry info", _show_docker_registry))

        if export_registry:
            docker_operations.append(
                ("Exporting registry", lambda: _export_docker_registry(export_registry))
            )

        # Cleanup operations
        if images_all:
            docker_operations.append(
                ("Removing all PANTHER images", _remove_panther_images_all)
            )

        if images_services:
            docker_operations.append(
                ("Removing service images", _remove_panther_images_services)
            )

        if containers:
            docker_operations.append(
                ("Removing PANTHER containers", _remove_panther_containers)
            )

        if volumes:
            docker_operations.append(
                ("Removing PANTHER volumes", _remove_panther_volumes)
            )

        if prune_cache:
            docker_operations.append(
                ("Pruning build cache", lambda: _prune_docker_cache(cache_max_age))
            )

        if system_all:
            docker_operations.append(("Full system cleanup", _system_cleanup_all))

        if system_services:
            docker_operations.append(
                ("Service system cleanup", _system_cleanup_services)
            )

        total_processed = 0

        if docker_operations:
            if any(
                [
                    images_all,
                    images_services,
                    system_all,
                    system_services,
                    volumes,
                    containers,
                ]
            ):
                # Show progress for cleanup operations
                with click.progressbar(
                    docker_operations, label="Managing Docker resources", show_eta=True
                ) as bar:
                    for operation_name, operation_func in bar:
                        click.echo(f"\n🐳 {operation_name}...")
                        try:
                            processed = operation_func()
                            total_processed += processed
                            click.echo(
                                f"  ✅ {operation_name}: {processed} items processed"
                            )
                        except Exception as e:
                            click.echo(f"  ⚠️ {operation_name}: {e}")
            else:
                # For registry operations, no progress bar needed
                for operation_name, operation_func in docker_operations:
                    click.echo(f"\n🐳 {operation_name}...")
                    try:
                        processed = operation_func()
                        total_processed += processed
                        click.echo(
                            f"  ✅ {operation_name}: {processed} items processed"
                        )
                    except Exception as e:
                        click.echo(f"  ⚠️ {operation_name}: {e}")

        success_message(
            f"Docker operations completed successfully - {total_processed} items processed"
        )
        info_message("All Docker resources have been managed as requested")

    except Exception as e:
        error_message(f"Docker operations failed: {e}")
        if ctx.obj.get("debug", False):
            import traceback

            click.echo(traceback.format_exc(), err=True)
        raise click.Abort()


@admin.command("archive-outputs")
@click.option(
    "--output-dir",
    type=click.Path(),
    default="outputs",
    help="Directory to archive (default: outputs)",
)
@handle_errors
@pass_context_and_setup_logging
def archive_outputs(ctx, output_dir):
    """Create a zip archive of the outputs directory and clean it.

    Archives experiment outputs to a timestamped zip file, then clears the
    outputs directory.

    \b
    Examples:

    \b
        panther admin archive-outputs
        panther admin archive-outputs --output-dir custom_outputs
    """  # noqa: D301
    import shutil
    from datetime import datetime

    project_root = Path.cwd()
    outputs_dir = project_root / output_dir
    if not outputs_dir.exists() or not any(outputs_dir.iterdir()):
        info_message("No outputs directory found or it's empty. Nothing to zip.")
        return

    timestamp = datetime.now().strftime("%Y%m%d")
    zip_filename = f"{output_dir}_{timestamp}.zip"
    zip_path = project_root / zip_filename

    info_message(f"Creating zip archive: {zip_filename}")
    import subprocess

    result = subprocess.run(["zip", "-r", str(zip_path), output_dir], cwd=project_root)

    if result.returncode == 0:
        shutil.rmtree(outputs_dir)
        outputs_dir.mkdir(exist_ok=True)
        success_message(f"Outputs archived to {zip_filename} and directory cleaned")
    else:
        error_message("Failed to create zip archive")


if __name__ == "__main__":
    admin()
