# Changelog

All notable changes to this project will be documented in this file. Dates are displayed in UTC.

> [!NOTE]
> "Version History"
> The entries of the versions up to 1.2.1 were generated from Git commits. For detailed technical changes, see the commit history on GitHub.

#### Unreleased

- Change: `iterations: N` in a test, from 1 to 1000, now runs the whole test N times, one after the other, each time with new services, a folder of its own and a result of its own. Before, it had no effect.
- Migration: set `iterations: 1`, or remove the line, to keep the old duration.
- Change: The execution environments `memcheck`, `helgrind`, `gperf_cpu` and `gperf_heap` now wrap the program under test, and `iterations`, which repeats a command inside its container, works. Before, the program ran without them.
- Change: A test under `localhost_single_container` or `shadow_ns` that has an enabled `execution_environment` of any type (`strace`, `gdb`, `memcheck`, `helgrind`, `gperf_cpu`, `gperf_heap`, `iterations`) is now refused when the configuration is loaded, because these two cannot apply one.
- Migration: run such a test under `docker_compose`, or remove its `execution_environment`.
- Change: `docker.user_mapping` no longer has any effect. A value that names another user than root is told in a WARNING.
- Change: These settings of a service, which had no effect, now work: `command_override`, `working_directory`, `volumes` (under Docker Compose only), `source_repository` and `build_from_source: false`.
- Migration: remove such a setting where its effect is not wanted. The first word of `command_override` must hold a `/`, and `working_directory` and the container path of a volume must start with one.
- Known limit: `source_repository` has no effect for `quant`, `ping_pong`, `frr_bgp` and the Ivy tester, whose images clone no such repository. A WARNING says so.
- Change: `network_name` now names the Docker Compose project of a test. Under `docker_compose` it takes lowercase letters and digits in groups joined by single hyphens, at most 64 characters, and not `default`, `host`, `bridge` or `none`; another name is refused when the configuration is loaded. `panther_network`, the default that earlier versions wrote into each saved configuration, still loads and counts as not set.
- Change: Among the values that loaded before and are now refused when the configuration is loaded are: `sqlite` as `observers.storage.storage_format`, `html` as `observers.experiment.report_format`, `prometheus` as `metrics.export_format`, an `output_format` other than `normal`, `raw` and `verbose` for `strace`, `minimal`, `standard` and `detailed` for `gdb`, or `text` and `xml` for `helgrind`, an unknown `timestamp_format` or a negative `timeout` for `strace`, an unknown `history_level` for `helgrind`, `iterations: 0` for the `iterations` environment, `enabled: false` on a network environment, two enabled execution environments of one type in a test, an unknown implementation or execution environment, a `protocol.version` that the implementation does not have or whose image can no longer be built (the drafts of aioquic), an unknown service or a cycle in `depends_on`, a named volume such as `data:/b`, and a service named `experiment` or `tester_analysis`. The message names the value.
- Change: `output_format: json`, a default that earlier versions wrote into each saved configuration, still loads for `strace`, `gdb`, `helgrind` and `memcheck`, and counts as not set.
- Migration: write `json` or `csv` for the storage and the metrics, `markdown` or `json` for the report, and the path of a folder in place of a volume's name. Remove `enabled: false`, keep one environment of each type, and rename the service.
- Change: `strace` has new defaults: no `timeout` (before, 100), no `string_limit` (before, 32, which is also strace's own), `timestamp_format: us` (before, `relative`) and `output_format: normal` (before, `verbose`).
- Change: `panther run --metrics-interval` takes 1 to 3600 seconds.
- Change: `panther admin docker`, `panther admin teardown` and the clean-up at the end of a run now remove only what carries PANTHER's label. What an earlier version made has no label and stays. An image that you built `FROM` one of PANTHER's inherits the label and counts as PANTHER's.
- Migration: remove the images of an earlier version once by name: `docker images` lists them, `docker rmi <name>` removes one.
- Change: The example `quic_demo.yaml` moved from the repository's root to `experiment-config/protocols/quic/quic_demo_quickstart.yaml`.
- Change: Many Python helpers for plugins have been removed or have other parameters, among them `get_service_name`, `add_output_pattern`, `build_env_vars`, `render_template_with_structured_args` and `BaseConfig.update_from_dict`. `ExecutionEnvironmentCommandBuilder.add_wrapper_command` takes `main_command_wrapper` first, and no longer `wrapper_command` or `additional_env_vars`. These helpers are not a stable interface.
- Migration: run a plugin of your own with this version before you rely on it.
- Change: The web interface has a read-only Topology page: it draws the services of a configuration, and a click on one opens it in the Config Builder.
- Change: `panther web` warns when `--host` lets other computers reach it, because it has no login.
- Change: The `web` extra needs NiceGUI 3.7.0 or later, because an older one shows the HTML in a run's report unfiltered.
- Fix: `panther check --format`, `--imports` and `--all` work: before, `black` and `isort` were never started without `--fix`, and got an empty argument with it.
- Fix: PANTHER's own tests no longer remove the containers and images that were there before a test. Before, where Docker was running, each test removed every container and every image whose name or tag held `test`, so also `:latest`, or `panther`. Now only a test marked `requires_docker` removes any: what is new since its start and has PANTHER's label, or the whole word `test`, `tests` or `panther` in the container's name or in the image's name before the tag. That includes what PANTHER itself makes meanwhile. An image that lost its tag during the test gets it back, if it still exists. But when another image that stays has the tag by then, for example one that you built meanwhile, the tag stays there. A warning names the tag in both cases. A run of PANTHER inside a test can delete an older PANTHER image that it built again.
- Fix: `panther tutorial interactive` shows its menu on a terminal with colors. Before, it stopped with `Error: 'dim'`.
- Fix: The crash analysis of a `gdb` execution environment no longer stops at its line on the fault's address, so what follows it, the core file included, is reached.
- Known limit: another error in that analysis, for example in a command of `post_crash_commands`, still ends it before the core file.
- Fix: An `experiment.log` with a byte that is not UTF-8 no longer costs a run its report or its times: only that character is replaced.
- Change: `THIRD_PARTY_NOTICES.md` names the origin and the license of the files that PANTHER copied from quinn and mvfst.
- Change: The `logging.feature_levels` keys are now the logging feature registry's 27 features (`command_generation`, `template_rendering`, `docker_operations`, `config_processing`, `event_system`, `file_operations`, `service_managers`, `ivy_operations`, `quic_services`, `plugin_loading`, `network_environments`, `execution_environment`, `docker_compose`, `shadow_ns`, `localhost_container`, `certificate_management`, `network_setup`, `port_management`, `protocol_communication`, `metrics_collection`, `data_storage`, `result_processing`, `output_aggregation`, `test_execution`, `validation_checks`, `error_handling`, `experiment_workflow`). Each accepts TRACE. Before, 21 of these keys were not declared and their levels were ignored; the levels the shipped example configs set on them now take effect.
- Change: A `logging.feature_levels` key that is not one of these features (a null one included) still loads and still sets no level, but `panther run` and `panther config validate` now log a warning for it.
- Migration: rename the old `logging.feature_levels` keys, which set no level: `docker_build` becomes `docker_operations` (loggers named after the Docker builder modules take the `command_generation` level); `service_start` becomes `service_managers`; `environment_setup` becomes `network_environments`, `execution_environment`, `docker_compose`, `shadow_ns` or `localhost_container`; `event_processing`, `observer` and `state_management` become `event_system`; `configuration` becomes `config_processing`; `validation` becomes `validation_checks`; `output_collection` becomes `output_aggregation`; `fast_fail` becomes `error_handling`.
- Known limit: `network_environments`, `execution_environment`, `docker_compose`, `shadow_ns`, `localhost_container`, `certificate_management`, `protocol_communication`, `data_storage`, `output_aggregation`, `validation_checks` and `experiment_workflow` change no logger named after a PANTHER module or class yet, because an earlier, more general pattern of the registry matches those names first.
- Change: The logging feature registry now tries a feature before the more general features whose words its logger names also hold, so these `logging.feature_levels` keys now set the level of the loggers named for them: `docker_compose`, `localhost_container`, `shadow_ns` and `execution_environment` for the environment plugins (before, `plugin_loading` or `docker_operations`); `protocol_communication` for the protocol plugins (before, `plugin_loading`); `data_storage` for the storage observer (before, `event_system`); `output_aggregation` for the output aggregator (before, `file_operations`); `experiment_workflow` for the workflow tracker, whose own level stays CRITICAL (before, `event_system`); `docker_operations` for the Docker builder modules and `config_processing` for the configuration builders (both before, `command_generation`). `port_management` no longer matches the reporting modules: the experiment reporter, the status collector and the metrics exporter now take `metrics_collection`, the result serialization `result_processing`, and the `panther.core.reporting` package the global level.
- Change: A `LoggerMixin` class's logger now takes, when it is created, the feature the registry gives its `<module>.<class>` name, the same feature a later feature-level update finds for it; the mixin no longer keeps a feature table of its own. Before, 15 such classes, the Docker builder classes, the configuration builders and the plugin factory among them, were created at one feature's level and moved to another's at the next update.
- Change: The log statistics count each record under the feature the new detection gives its logger.
- Migration: loggers named after the Docker builder modules now take the `docker_operations` level, not the `command_generation` level the entry above names.
- Known limit, replacing the one above: `ivy_operations`, `network_environments`, `certificate_management`, `network_setup`, `port_management`, `test_execution` and `validation_checks` change no logger the shipped example experiments create: every Ivy tester logger's name holds `services`, which `service_managers` matches first; each shipped network environment has a key of its own; no logger handles certificates; the port manager logs through its environment's logger; and `test_execution` and `validation_checks` reach only the loggers of a test whose name holds no earlier key's word, or `validation`.
- Change: When a later step gives logging a new level, such as `-v`, `--debug` or a run's `logging.level`, the loggers already made now take it on the console too, unless a `logging.feature_levels` entry sets their level: the root logger's console, the loggers made at import, which stayed at ERROR, and the loggers made after the CLI read its flags, which stayed at the flag's level (WARNING without one). So `-v` and `--debug` now reach the loggers made at import, PANTHER's root-level warnings show at WARNING or below, and at DEBUG the DEBUG lines of libraries such as urllib3 and requests, and of the logging setup itself, reach the console. On a configuration whose `logging.level` is ERROR, the WARNING lines of the loggers made before the run starts, such as the Docker builder's "Docker daemon unavailable, running in cache-only mode", no longer show.
- Change: `--debug` and `-v` now set the console level of the loggers PANTHER's logging factory configures for the whole run: a run's `logging.level` no longer replaces it. So `panther --debug run` shows those loggers' DEBUG lines on the console, except for loggers a `logging.feature_levels` entry sets, and `panther -v run` on a configuration at DEBUG shows INFO there, where the loggers made after the run started showed DEBUG before. On a configuration whose `logging.level` is TRACE, `--debug` shows DEBUG and `-v` INFO on the console, where the loggers made after the run started showed TRACE before. The flag does not reach everything: a test case's own logger and console, and the observers a configuration at DEBUG turns on (the debug logger observer and the debug event export), still follow the configuration's `logging.level`. The log file keeps the configuration's level whatever the flag: the root logger's and the libraries' records, and with `debug_file_logging` off those of every logger no `logging.feature_levels` entry sets, reach `experiment.log` at the configuration's `logging.level` (a library's at its `logging.feature_levels` entry when that is more verbose), so `--debug` on a configuration above DEBUG writes no DEBUG lines of docker, urllib3 or requests (which can name registry users and request URLs) there, `-v` on a configuration at DEBUG still writes them, and a configuration at TRACE still writes there, under either flag, the TRACE lines of the loggers no owner raised above DEBUG, except, with `debug_file_logging` off, those of PANTHER's own loggers that a `logging.feature_levels` entry above TRACE sets. Without a flag, the configuration's level applies as before.
- Change: `logging.feature_levels.ivy_operations` now sets the console level of the Ivy tester's loggers, its service manager's among them (before, `service_managers` did); only its path template resolver still takes `template_rendering`. `port_management` now sets the console level of the Docker Compose port manager, which logs under its own name, `DockerComposePortManager`, and no longer through its environment's logger (before, `docker_compose` did). `port_management` matches only names that hold `port_manager` or `portmanager`, no longer every name that holds `ports` or `_port`.
- Change: `experiment_config_example_minimal.yaml`, `experiment_config_example_minimal_docker.yaml` and `experiment_config_example_minimal_docker_no_buildx.yaml` now set `ivy_operations` and `port_management` to DEBUG (before, ERROR), so the Ivy tester's and the port manager's lines still reach their console.
- Migration: the Ivy tester's loggers no longer follow `service_managers`, nor the port manager's `docker_compose`. A configuration that sets `ivy_operations` or `port_management` now gets those lines at that key's level; one that sets only `service_managers` or `docker_compose` gets them at `logging.level`. Set the new key to the old one's level to keep the console as it was. With `debug_file_logging` off, `experiment.log` follows the same levels.
- Known limit, replacing both `Known limit` entries above: `network_environments`, `certificate_management`, `network_setup`, `test_execution` and `validation_checks` set the level of no logger a PANTHER module or class makes in a run of a shipped configuration. All but `certificate_management` match the loggers of a few shipped tests, through words of the test's name, but the logger a test case writes its lines with has handlers of its own, at `logging.level`, so those keys do not change its lines either.
- Correction to the entry above on the order in which the registry tries its features: `protocol_communication` sets the level of no line PANTHER's own protocol plugins log. It sets the level of the loggers of the BGP and MiniP manager classes, and `quic_services` that of the QUIC one's; these classes can now be instantiated, but they log nothing, and no run instantiates them. The new order also moved loggers the entry does not name: the loggers the Docker Compose output and lifecycle managers make when they are given none (an environment gives them its own) to `docker_compose` (before, `docker_operations`), `ResultsExporter` to `result_processing` (before, `port_management`), and the build metrics collector to `metrics_collection` and the web application's configuration builder page to `config_processing` (both before, `command_generation`). A test's own loggers move too when the test's name holds `localhost` (now `localhost_container`), `build` (no longer `docker_operations`) or `port` (no longer `port_management`).
- Correction to the entry above on the log statistics: they ask the feature registry for the record's module name first, then for the logger's name, and last for the file's path, and count the record under the first feature found, so a record can count under another feature than the one that sets its logger's level.
- Correction to the same entry on the order in which the registry tries its features: it also moved the logger of the Docker Compose network resolver, `DockerComposeNetworkResolver`, which every Docker Compose environment makes, to `docker_compose` (before, `docker_operations`).
- Correction to the last `Known limit` entry above: the tests whose loggers `network_environments`, `network_setup`, `test_execution` and `validation_checks` match are not a few but 37 of the 125 tests in the shipped configurations, 36 of them by `test_execution`.
- Note on the `port_management` entry above: the port manager's console level also changes in the four shipped examples that set `port_management` and `docker_compose` apart. `test_logging_event_focus.yaml` now shows its lines from INFO up (before, from DEBUG), and `test_logging_service_focus.yaml` from DEBUG up (before, from INFO). In `test_logging_docker_focus.yaml` and `test_logging_full_debug.yaml` it goes from TRACE to DEBUG, which hides no line: the port manager logs none at TRACE.
- Change: `port_management` now matches only names that hold `compose_port_manager` or `composeportmanager`, the Docker Compose port manager's module and class. A name such as `ReportManager` or `ExportManager`, which also holds `portmanager`, now takes `service_managers`; no logger of a shipped configuration has such a name.
- Change: In a run whose `logging.level` is TRACE, the loggers a `logging.feature_levels` entry sets, a library's included, now write their TRACE lines to `experiment.log` too, except those of a logger its owner set to DEBUG or above after it was made, such as the workflow tracker's; before, they wrote none there unless the entry itself was TRACE. Their console keeps the entry's level. With `debug_file_logging` off, a PANTHER logger's lines still reach the file at its entry's level.
- Fix: On Python 3.11 and later, a TRACE line shows the module that called the logger, as a DEBUG line does (`feature_logger_mixin` for a class that logs through that mixin's methods); before, it showed `logger_factory`.
- Change: `panther tutorial run <type> --output-dir <folder>` now hands the folder to the tutorial. The service and environment tutorials write their files into it, and refuse a file or a read-only folder with exit code 2 before the first question; before, they wrote into PANTHER's own plugin folder and left the named folder empty. The protocol tutorial writes no file, says so, and no longer makes the folder.
- Change: `panther docs build`, `serve` and `deploy` and `panther build clean`, `package`, `dev`, `test` and `install` now stop with exit code 1, and change nothing, unless the nearest `pyproject.toml`, in the current folder or above it, names the project `panther-net`. Before, all but `build install` deleted generated folders (`site` and `docs_build`; the build commands also `build`, `dist` and others) of whatever project they were started in, and the build commands except `clean` could install that project. They therefore no longer build another project's MkDocs site.
- Migration: in a copy of PANTHER whose `pyproject.toml` has another project name, set the name back to `panther-net` to use these commands. On Python 3.10, an environment that has neither `tomli` nor pip needs `tomli` for them.
- Change: `panther metrics backup` saves the metrics of every experiment in the output directory (before, those of the latest one only), or of the one `--experiment-dir` names. When an experiment's metrics cannot be read, it names the experiment and ends with status 1; such a backup does not replace a file that is already there. It refuses an `--output` on a device or a pipe, in a folder that may not be written to, and inside the `metrics/` folder of an experiment in the output directory or of the one `--experiment-dir` names.
- Migration: the file `panther metrics backup` writes has a new layout, also with `--experiment-dir`. A script that reads one finds what was the whole file under `experiments`, then the name of the experiment's folder; `not_saved` names each experiment that was left out, with the reason. `panther metrics export` still writes one experiment's metrics as before.
- Change: With `output_format: xml`, the default of `memcheck` and not of `helgrind`, Valgrind now writes one XML file for each process of the service, and the summary reads them all. It names each process that did not finish; before, a program that forks could read as clean when its first process was killed. The summary now gives no clean verdict either when a second process starts another program, as `system()` does, because its report then has no end. Valgrind now ends a process made by a fork that cannot create its file, for example after the service has given up the right to write in `/app/logs`; before, that process ran on and its errors were in the one file. The summary names such a process and gives no clean verdict. Each summary list that stops at 15 or 20 lines, in both formats, now says how many lines it leaves out.
- Migration: a script that reads `<service>_memcheck_log_<timestamp>.log.xml` or `<service>_helgrind_log_<timestamp>.log.xml` now finds `<service>_memcheck_log_<timestamp>.log.<process number>.xml`, one for each process, and the same for `helgrind`.
- Change: A `gdb` execution environment now refuses, when the configuration is loaded, a line break in `run_command` and in an entry of `break_on_signals`, `init_commands` or `post_crash_commands`, `run_command` or an entry of `init_commands` that is just `EOF`, and a name in `debug_env_vars` that is not a string, is empty or only white space, or holds a space or `=`. Before, the lines after a line `EOF` went to the shell as commands, and such a name stopped gdb's setup, or the start of the program, or could set another variable.
- Migration: write a GDB block of several lines as one entry for each line, and the commands before `run` in `init_commands`. A Python block in `post_crash_commands` goes into a command that `init_commands` defines, since each line there is indented. An entry written as a YAML block (`- |`) ends in a line break: write it on the line of the dash, or use `- |-`; the same holds for `run_command: |`. Lines after `run` have no setting of their own: `post_crash_commands` are the commands gdb runs when the program has crashed, with `auto_backtrace`. Put a variable's name such as `ON`, `yes` or `42` in quotes.
- Change: The `test_config.yaml` that a run saves in each test's folder is now an experiment file with that one test, which `panther run --config` takes. The file of one replay of a repeated test runs that replay once.
- Migration: a script that reads `test_config.yaml` finds the test as the only entry of `tests` (before, under `test_config`), and each global section, such as `docker`, at the top level (before, under `global_config`). `metadata` is now the experiment's own section, or null; the run's name and the time of saving, which it held, are in the file's opening comment. That section, and a top-level key of your own that PANTHER does not know, stand in the file as you typed them, a password included, as they do in `experiment_config.yaml`: look at the file before you share it. The files of earlier runs keep the old form.
- Change: `panther config design --non-interactive` no longer asks whether to replace an output file that exists: it stops with exit code 1 and leaves the file as it is, unless the new switch `--overwrite` is given. The switch also skips the question in the designer.
- Change: The designer, which `panther tutorial run configuration` starts too, asks for the protocol and its version before the two implementations, and writes the version. The implementation it proposes is one registered for the protocol, and `picoquic_shadow` for QUIC under `shadow_ns`, with `--quick` too; before, it was `picoquic` for each protocol and environment.
- Migration: a script that answers 'y' to the question of `panther config design --non-interactive` needs `--overwrite` instead. One that feeds answers to the designer gives them in the new order: after the service timeout come the protocol, its version, the server implementation and the client implementation.
- Change: `panther tutorial interactive` exits with code 1 (before, 0) when its input ends or Ctrl-C is pressed at one of its questions, and when its menu fails with an error. After a tutorial that failed and the answer that no other one is wanted, it exits with that tutorial's code: 1, or 130 when Ctrl-C ended the service, environment or protocol tutorial (before, 0).
- Fix: With `docker.use_buildx: false`, on a machine whose platform is not the target one, an image built after one whose Dockerfile needs BuildKit, such as the Ivy tester's, could get the target platform's name (`<name>:latest-linux-amd64`) while it was built for the machine's. It now has the name of the platform it is built for (`<name>:latest-linux-arm64`), and it is given that platform's build arguments and base image.
- Migration: only where the machine's platform is not the target one. With the global `docker.use_buildx: false`, or without Buildx installed, a run uses a service's older image under the target platform's name (`<name>:latest-linux-amd64`) before the one PANTHER builds for the machine, also when that build is forced; the log then has a WARNING that names both. To replace the old one, force a build with Buildx installed and the global `docker.use_buildx: true`, which writes over it, or remove it with `docker rmi <image>`; after a removal the image under the machine's name is used, which Docker may refuse to start for the target's platform. An image that an earlier version gave a wrong name stays on the disk too, and a later run takes it as well when Buildx is on and no build is forced; Docker may refuse to start it. `docker image inspect --format '{{.Os}}/{{.Architecture}}' <image>` shows what an image was built for: where that is not what its name says, force a build with Buildx installed and the global `docker.use_buildx: true`, or remove it. The localhost environment's base image needs none of this.
- Fix: Ctrl-C, SIGTERM or SIGHUP no longer leaves `panther run` hanging while it waits for a Buildx build. Before, a signal that arrived at an unlucky moment, or a second Ctrl-C while the first one's clean-up ended the build, could leave it waiting until the build's next output, or for ever.
- Change: PANTHER's own logs hide more secrets: the values of names that end in `PASS`, `PASSWD`, `PASSPHRASE`, `PWD`, `CREDENTIALS` or `TOKENS`, the word after `--pass`, `--passwd` or `--passphrase`, the password of `-u user:password`, and a secret that Docker Compose quotes in its messages. Some harmless values are hidden too, such as the group in `-u root:root`. In rare forms a secret shows that was hidden before, for example `hunter2` in `docker run -e "DB_PASSWORD="$PW -e "OPTS=--token hunter2" image`; the docstring of `panther/core/command_processor/utils/summarizer.py` lists the limits. A new `command_audit.json` can be read only by the user who runs PANTHER.
- Change: A service that names no `protocol.version`, and whose protocol has no default version because no plugin registers that name with `@register_protocol`, now runs its plugin's only version file, which a line of the log names. Its image is asked for with that file's commit, dependencies and name, no longer as `latest` of `master`; the program changes only where the plugin's Dockerfile uses `VERSION` or `DEPENDENCIES`. When the plugin does not have just one version file, or that one cannot be built, the configuration is refused with the list of the versions, also when the service has its own `version:` block or `implementation.version_config`. Before, the service took the settings of the first version file by name, or its own settings. A misspelt name is such a protocol. For picoquic, picoquic_shadow, aioquic, lsquic, mvfst, quant, quic_go, quiche and quinn it is refused in any case: see the entry on a `protocol.name` that is not `quic`.
- Migration: for a protocol of your own that has no default version, set `protocol.version` in each service, also beside a `version:` block, or register the protocol with `@register_protocol(name=..., default_version=...)`. `panther create plugin protocol` writes a plugin without that decorator. If a service has settings in `implementation.version_config`, move them into its `version:` block, or add the same `version:` inside the `version_config`; otherwise the version file's settings replace them, with a WARNING.
- Change: `ServiceTemplateRenderer.render_structured_command` now always renders a plugin's `<role>_command.jinja`. Before, a call without `use_structured=False` rendered `<role>_command_structured.jinja` when the plugin had one, and used `<role>_command.jinja` only without it or when its rendering failed. The start commands of the programs PANTHER ships do not change: none of them came from such a file.
- Migration: if a plugin of your own takes its command from `<role>_command_structured.jinja`, move that file's content to `<role>_command.jinja`, which gets the same values. Otherwise the plugin runs the command of its ordinary template, without a warning, or stops with `TemplateNotFound` when it has none. Remove `use_structured` from its calls: passing it now raises a `TypeError`.
- Change: `experiment_summary.json`, `EXPERIMENT_REPORT.md` and the web page now show the whole error of a failed test, on several lines where it has them; of one above 12000 characters they show the first 2000 and the last 10000, and say which file holds it all. Before, they showed at most 200 characters of its first line, without the text in square brackets. A report can now hold a password that the error quotes, so read it before you share it.
- Fix: In a Docker Compose test, a service that still runs under `memcheck`, `helgrind`, `gdb` or `gperf_heap` when PANTHER collects the outputs is now asked to stop first, as its run timeout does, and PANTHER waits for the tool's reports, at most 30 seconds in all for one test. Before, the teardown killed it, and the reports that the tool writes at its end were missing. The request comes before the grades when every tester has ended and every other running service is asked too, and otherwise at the teardown. The container stays up, and the service still counts as running. After such a stop `stdout.log` and `stderr.log` in the service's `runtime` folder end where the request came; `stdout_to_the_end.log` and `stderr_to_the_end.log` hold the whole output. A WARNING names a service whose reports may be missing.
- Known limit: a server that still runs under `gdb` leaves no stack trace: its trace file says `No stack trace found` (before, there was no file). A program that has crashed and that `gdb` has finished tracing is not asked to stop; a stop that comes while `gdb` still traces the crash cuts the trace short.
- Known limit: a `gperf_heap` library that is missing from the image is not noticed at the stop. The heap report is of the last dump before the stop.
- Change: every log file PANTHER writes is plain text, also with `logging.enable_colors` on (before, `experiment.log`, `test.log` and the observers' logs held the console's color codes). Log files of earlier runs stay as they are. The console's log lines have colors only on a terminal: a pipe or a redirected file gets plain lines, unless `FORCE_COLOR` is set to any text. `NO_COLOR` set to any text turns the colors off everywhere, and wins when both are set (before, `FORCE_COLOR` won). Codes that a message itself holds, such as a container's output, are written as they are.
- Migration: a script that matches the color codes in a log file or in PANTHER's piped output must match the plain text, `[ERROR]` for one. To keep colors in a pipe, as in `panther run --config x.yaml | less -R`, set `FORCE_COLOR=1`.
- Change: A service of picoquic, picoquic_shadow, aioquic, lsquic, mvfst, quant, quic_go, quiche or quinn whose `protocol.name` is not `quic` is now refused when the configuration is loaded, by `panther config validate`, `panther run` and the web page's Validate, with the protocols that the implementation has a start command for. Before, such a file, for example with the misspelt name `quik`, counted as valid when the service named a version or its plugin has only one version file, and the test failed at the start command, after the images were built. The whole file is refused, so its other tests do not run until the name is corrected, also not with `--test`; before, they ran: a run of the whole file ended as failed, and one with `--test` for a right test succeeded. ping_pong, frr_bgp and plugins of your own are not checked.
- Migration: write `name: quic`.
- Change: In a Docker Compose test, a service's `HOME`, `DOCKER_CONFIG`, `DOCKER_HOST`, `DOCKER_CONTEXT`, `DOCKER_TLS_VERIFY` and `DOCKER_CERT_PATH` no longer change PANTHER's own `docker compose up` command, which now uses your Docker settings and the same Docker server as the rest of the run. The service still gets its own values. Before, `HOME` or `DOCKER_CONFIG` hid your Docker settings from that command, so it could not find a Compose plugin installed there. A proxy named in your Docker settings now reaches the containers of such a test too, as it does those of every other test. In a service's `volumes`, `$HOME` means what it did, but one of these `DOCKER_` names is now your computer's value there, or nothing when it sets none, and in what `docker inspect` and `docker exec` show of a variable that refers to it.
- Migration: a test that chose its Docker server with `DOCKER_HOST` in a service's `environment` names it with the global `docker.docker_host_override` instead; a service's own `docker:` section has no such setting.
- Change: Six entries of quant's version file, which nothing read before, now work. In the client's block, `protocol.alpn.value` `h3` passes `-3`, `ticket_file.file` passes `-s`, `certificates.root_cert.file` passes `-c`, and `network.destination.value` takes the place of `protocol.target` in the URL, with a warning when the two differ. In the server's block, `certificates.cert.local_file` and `certificates.key.local_file` are mounted, under Docker Compose, over the two files that the server reads. A quant client now passes `-c false`, which switches its check of the server's certificate off, unless its block names another root certificate or an empty one.
- Migration: a configuration that wrote one of these entries, without effect until now, must hold a value that can be used, or the test stops in its set-up: an ALPN of `h3` or `hq-interop`, an absolute container path for the ticket, that or `false` for the root certificate, a destination that is a host name or an address, and a certificate and key that are both files of this computer. The values shipped until now (`11.0.0.1`, `config/certs/cert.pem` and `config/certs/key.pem`) are ignored with a warning. To check the server's certificate with the system's list, as before, set `certificates.root_cert.file` to an empty text.
- Change: The client's `network.destination` in the version files of picoquic and lsquic, which nothing read before, now works: the client connects to that address or host name in the place of `protocol.target`, with a warning when the two differ. `protocol.target` still names the service that the client waits for. The entry ships empty.
- Migration: a configuration that wrote a `network.destination` for a picoquic or lsquic client, without effect until now, sends the client there: empty the entry to connect to `protocol.target` as before. It must be plain text, an IPv4 address, an IPv6 address without a zone id or a host name, without a port; any other value stops the test in its set-up. The value shipped until now, `11.0.0.1`, is ignored with a warning.
- Change: when a server under `gdb` is still running and PANTHER or a time limit ends it, its trace file now says so after `No stack trace found`: who ended it (PANTHER, the run timeout, or gdb's own `execution_timeout`), and whether `gdb` had recorded a signal such as SIGSEGV, or had begun to analyse an error, by then. There is still no stack trace of such a server. A stack trace is now also taken from a `gdb` log that holds binary bytes, where the file held `Binary file ... matches`.
- Change: Under Docker Compose, the packet capture of a QUIC program under test is now `logs/<service>/artifacts/<service>.pcap`, the file that PANTHER collects. Before, it was `logs/<service>/<service>.pcap`, and the collected file was empty. The Ivy tester's capture stays where it was. Under Localhost, where every capture was empty, each service has one capture, of the container's `lo` interface, in the same places; each file holds the packets of all services of the test. A capture without a packet is now named by one WARNING per service, with tshark's reason. The capture of a `ping_pong` program, which stays in `logs/<service>/`, is now collected, in the place of a second file that was always empty.
- Migration: a script that reads the capture of a QUIC program under test from `logs/<service>/` under Docker Compose reads it from `logs/<service>/artifacts/` now.
- Change: The container of a Localhost test has a network of its own, as those of Docker Compose and Shadow tests have. Before, it shared the computer's network. A capture therefore holds no packets of the computer's other programs, and a port that is busy on the computer no longer stops the test. A service's `ports` are not published under Localhost, and one log line says so.
- Migration: a program on the computer and a service of a Localhost test no longer reach each other through `127.0.0.1`. To reach a service from the computer, use `type: docker_compose`, which publishes its `ports`.
- Fix: The documentation check of a pull request no longer commits to the pull request's branch: it builds and checks the documentation with a token that only reads. The deployment after a push to `production` is a job of its own, with the same steps as before.
- Change: The CI workflows name two outside actions, `aquasecurity/trivy-action` and `tj-actions/changed-files`, each by the commit of a release: v0.36.0 and v47.0.6. Before, they named a branch and a tag, which can be moved to other code. The security scan therefore runs Trivy 0.70.0; the branch loaded a newer one.
- Fix: `panther ivy test` and `panther ivy run-test` now give the verdict `CRASH`, with the exit status and the signal, when the test program is ended by a signal or exits with status 128 or above; the details keep the reason that an inconclusive test gave. Before, a program that died after it had printed `test_completed` got `NO_VIOLATION_FOUND`, except with `--target host` where the computer's `sh` reports the signal itself, as on Ubuntu. A violation that the program reported before it died still gives `NON_COMPLIANT`. With `--output raw`, one line on standard error names the exit status. An exit status from 1 to 127 after `test_completed` still does not change the verdict, while an experiment calls such a run inconclusive.
- Fix: A service's `protocol.name` is now taken in any letter case on every computer, `QUIC` for `quic`: it gets the spelling of the plugin's own folder, or else of the registered protocol, when the configuration is loaded, and the protocol's parameters are then checked in the same way. Before, a QUIC implementation was refused on Linux with `has no start command for protocol 'QUIC'`; elsewhere the name was taken, but the parameters were not checked, and an Ivy tester looked for its model in a folder that its container does not have. A misspelt name is refused as before. The option `--protocol` of `panther ivy` works in the same way; before, `panther ivy list-tests --protocol QUIC` listed no test on Linux.
- Fix: `panther docs fix-links` repairs a link again in a paragraph whose first line holds only a Unicode space, such as a no-break space. markdown-it-py 4.4 keeps such a line, and 4.3 keeps some of them, where older releases drop it: the command then left the link as it was, or in a rare case changed the same text inside inline code.
- Change: `panther docs build`, `serve` and `deploy` no longer install `panther_ivy`; they convert the `.ivy` pages without it.
- Migration: where you relied on one of them to install `panther_ivy`, install it with `panther build dev`.

#### [v1.2.1](https://github.com/ElNiak/PANTHER/compare/v1.2.0...v1.2.1)

> 3 March 2026

- Documentation: Comprehensive documentation audit and fixes across all project and submodule docs
- Documentation: Fix version references, CLI command documentation, installation guides
- Documentation: Remove stale argparse CLI references, update to Click CLI
- Enhancement: Ivy LSP monitoring panel integration (in progress)

#### v1.1.5

> 24 February 2026

- Documentation: Comprehensive documentation review (P0, P1, P2 phases) with broken link fixes, accurate docstrings, and architecture sections
- Fix: Resolve P0 code bugs including fabricated docstrings, inaccurate config tables, and dual docs pipeline
- Refactor: Rewrite 10+ unit test files to test real implementations instead of fake class fallbacks
- Fix: Resolve 50+ failing core unit tests to match actual implementation APIs
- Enhancement: Add shared test fixtures for real-class testing across experiment manager, fast fail, and plugin manager
- Fix: Production bug in CommandAuditObserver.__init__ passing observer_id to no-arg super().__init__()
- Refactor: Extract PluginDirectoryMixin, promote base class helpers in execution environments and network resolvers
- Refactor: Merge event mixin methods into ServiceManagerEventMixin base class
- Fix: Resolve missing notify_test_started method in tester event chain
- Enhancement: Add empty directory cleanup, IUT health analysis, and centralized reporting
- Fix: Resolve multiple critical and important issues from PR #91 review
- Documentation: Create GDB README, plugins/core README, and configuration ADR

#### v1.1.4

> 31 May 2025

- Feature: Enhance Docker builder with BUILD_MODE/RUNTIME_MODE and fix TARGETARCH issues
- Feature: Add automatic plugin structure synchronization system
- Fix: Docker build platform parameter to use effective platform
- Fix: Service Dockerfiles -- add ARG USER_N, fix wrong repos, fix paths
- Fix: Allow use_buildx: false to bypass cross-platform build requirement
- Enhancement: Improve ARM64 buildx-aware platform detection and update configs
- Fix: Stale coordination volume causing experiment failures after crash
- Fix: CLI version mismatch, metrics commands, path conversion, and tutorial bugs
- Fix: Resolve multiple Docker shell precedence, teardown, and metrics exporter bugs
- Enhancement: Update panther_ivy submodule with Z3 4.12+ compatibility fixes
- Fix: Add missing MAX_TAG_LENGTH constant to DockerBuilder class
- Enhancement: Add .pre-commit-cache to gitignore and fix pre-commit hooks in CI

#### [v1.1.3](https://github.com/ElNiak/PANTHER/compare/v1.0.0-alpha...v1.1.3)

> 31 May 2025

- Fix: Resolve critical metrics system timing context error ('NoneType' object has no attribute 'stop')
- Fix: Resolve JSON serialization error for enum objects in metrics export
- Enhancement: Implement proper timing context management using context managers
- Enhancement: Add custom JSON serializer for enum objects in metrics exporter
- Refactor: Replace problematic timer management patterns with proper context managers
- Enhancement: Improve error handling in configuration loading methods
- Feature: Add comprehensive metrics collection and export functionality
- Enhancement: Update imports and context manager usage for better reliability

#### v1.1.2

> 29 May 2025

- Refactor: Major code structure cleanup and documentation reorganization
- Enhancement: Streamline development environment and build processes
- Feature: Add comprehensive test suite with property-based testing
- Enhancement: Improve plugin architecture and configuration management
- Refactor: Consolidate documentation generation tools and processes
- Enhancement: Update CI/CD workflows and build automation
- Feature: Add Codacy integration for code quality monitoring
- Enhancement: Improve Docker configuration and deployment processes
- Fix: Resolve various configuration and template issues
- Enhancement: Standardize plugin interfaces and development workflows
- Refactor: Clean up legacy code and unused documentation files
- Enhancement: Improve web application stability and user interface
- Feature: Add comprehensive README and installation documentation
- Enhancement: Optimize package structure and distribution management

#### v1.1.1

> 28 May 2025

- Feature: Integrate HTTP microservices architecture
- Enhancement: Add dynamic web UI with Flask and Vue.js framework
- Feature: Implement APT (Advanced Persistent Threat) module integration
- Fix: Resolve multiple Jinja2 template errors and improve error handling
- Enhancement: Add ConfigLoader class for YAML configuration management
- Feature: Configure Replit environment for web application development
- Enhancement: Improve documentation generation and cross-reference system
- Fix: Update system models and improve logging capabilities
- Enhancement: Add safe template accessors and attribute handling
- Feature: Implement experiment configuration UI with dynamic controls
- Enhancement: Improve Docker build process and dependency management
- Fix: Resolve template rendering issues and Vue.js compatibility
- Documentation: Update module documentation and parameter handling
- Enhancement: Add plugin entry points and improve package structure

#### v1.1.0

> 27 May 2025

- Packaging: Migrate to PEP-517/518 compliant configuration
- Implement single-source versioning in __init__.py and pyproject.toml
- Add entry points-based plugin discovery
- Improve dependency management with version constraints
- Create MANIFEST.in for source distribution control
- Add py.typed marker for typing support
- Create CI workflow for packaging validation
- Add version synchronization script and update documentation

#### [v1.0.0-alpha](https://github.com/ElNiak/PANTHER/compare/v1.0.0-a4...v1.0.0-alpha)

> 2 September 2024

#### [v1.0.0-a4](https://github.com/ElNiak/PANTHER/compare/v1.0.0-a3...v1.0.0-a4)

> 15 December 2024

- Bump pyyaml from 6.0.1 to 6.0.2 [`#53`](https://github.com/ElNiak/PANTHER/pull/53)
- Bump flask-cors from 4.0.1 to 5.0.0 [`#54`](https://github.com/ElNiak/PANTHER/pull/54)
- Rename LICENSE to LICENSE.md [`#60`](https://github.com/ElNiak/PANTHER/pull/60)
- update pyproject + update readmes and docs + fixing bugs + adding implementations [`21c097d`](https://github.com/ElNiak/PANTHER/commit/21c097d4749a78b80a29e3a3fe88d045b0848744)
- fixing package bugs paths [`77d2593`](https://github.com/ElNiak/PANTHER/commit/77d259364b2f66eb27e0ade4e231c1c2cf5acc5e)
- update readm [`bc61aaf`](https://github.com/ElNiak/PANTHER/commit/bc61aafe6868dc449a74d0e980bd2c5450eeea15)

#### [v1.0.0-a3](https://github.com/ElNiak/PANTHER/compare/v1.0.0-a2...v1.0.0-a3)

> 13 December 2024

- rename project for pypi [`a094620`](https://github.com/ElNiak/PANTHER/commit/a094620b9e9aa6592f23873786ef0cae98e1bae6)

#### [v1.0.0-a2](https://github.com/ElNiak/PANTHER/compare/v1.0.0-a1...v1.0.0-a2)

> 13 December 2024

- rename project for pypi [`c0d4e11`](https://github.com/ElNiak/PANTHER/commit/c0d4e1100bd7db9e0414def0b21c2a1ecabde950)

#### v1.0.0-a1

> 13 December 2024

- Development scp refactor - remove dockerfile -&gt; not ready [`#59`](https://github.com/ElNiak/PANTHER/pull/59)
- Development scp - Documentation [`#58`](https://github.com/ElNiak/PANTHER/pull/58)
- Development scp refactor [`#57`](https://github.com/ElNiak/PANTHER/pull/57)
- update ci [`#56`](https://github.com/ElNiak/PANTHER/pull/56)
- update python [`#55`](https://github.com/ElNiak/PANTHER/pull/55)
- Development scp refactor [`#52`](https://github.com/ElNiak/PANTHER/pull/52)
- Development scp refactor [`#51`](https://github.com/ElNiak/PANTHER/pull/51)
- Add qodana CI checks [`#50`](https://github.com/ElNiak/PANTHER/pull/50)
- Create LICENSE [`#49`](https://github.com/ElNiak/PANTHER/pull/49)
- Development formal attacks [`#42`](https://github.com/ElNiak/PANTHER/pull/42)
- Update README.md [`#41`](https://github.com/ElNiak/PANTHER/pull/41)
- Update README.md [`#40`](https://github.com/ElNiak/PANTHER/pull/40)
- Development formal attacks [`#39`](https://github.com/ElNiak/PANTHER/pull/39)
- Create .pre-commit-config.yaml [`#38`](https://github.com/ElNiak/PANTHER/pull/38)
- Bump flask-cors from 3.0.10 to 4.0.1 in /panther/panther_webapp [`#34`](https://github.com/ElNiak/PANTHER/pull/34)
- Development formal attacks [`#36`](https://github.com/ElNiak/PANTHER/pull/36)
- Bump flask-cors from 3.0.10 to 4.0.1 in /panther/panther_worker [`#15`](https://github.com/ElNiak/PANTHER/pull/15)
- Development formal attacks [`#33`](https://github.com/ElNiak/PANTHER/pull/33)
- Bump flask-cors from 3.0.10 to 4.0.1 [`#32`](https://github.com/ElNiak/PANTHER/pull/32)
- Development formal attacks [`#31`](https://github.com/ElNiak/PANTHER/pull/31)
- Update pr-generate-docs.yaml [`#30`](https://github.com/ElNiak/PANTHER/pull/30)
- Update pr-generate-docs.yaml [`#29`](https://github.com/ElNiak/PANTHER/pull/29)
- Update python-app.yml [`#28`](https://github.com/ElNiak/PANTHER/pull/28)
- add requrement [`#27`](https://github.com/ElNiak/PANTHER/pull/27)
- update docs [`#26`](https://github.com/ElNiak/PANTHER/pull/26)
- Update pr-generate-docs.yaml [`#25`](https://github.com/ElNiak/PANTHER/pull/25)
- Update python-app.yml [`#24`](https://github.com/ElNiak/PANTHER/pull/24)
- add documentation generation -&gt; in dev [`#23`](https://github.com/ElNiak/PANTHER/pull/23)
- Create python-app.yml [`#22`](https://github.com/ElNiak/PANTHER/pull/22)
- Create greetings.yml [`#21`](https://github.com/ElNiak/PANTHER/pull/21)
- Create codeql.yml [`#20`](https://github.com/ElNiak/PANTHER/pull/20)
- Development formal attacks [`#19`](https://github.com/ElNiak/PANTHER/pull/19)
- fix some bugs + add ref to readme [`#18`](https://github.com/ElNiak/PANTHER/pull/18)
- Development formal attacks [`#14`](https://github.com/ElNiak/PANTHER/pull/14)
- Development formal attacks  [`#13`](https://github.com/ElNiak/PANTHER/pull/13)
- Bump browserify-sign from 4.2.1 to 4.2.3 in /src/webapp/static [`#11`](https://github.com/ElNiak/PANTHER/pull/11)
- Bump @babel/traverse from 7.22.5 to 7.24.5 in /src/webapp/static [`#12`](https://github.com/ElNiak/PANTHER/pull/12)
- Bump express from 4.16.4 to 4.19.2 in /src/vizualizer/qviz-server [`#5`](https://github.com/ElNiak/PANTHER/pull/5)
- Bump follow-redirects and axios in /src/vizualizer/qviz/visualizations [`#9`](https://github.com/ElNiak/PANTHER/pull/9)
- Bump webpack-dev-middleware and @vue/cli-service in /src/vizualizer/qviz/visualizations [`#10`](https://github.com/ElNiak/PANTHER/pull/10)
- push but probably need to update submodule [`815e2c7`](https://github.com/ElNiak/PANTHER/commit/815e2c7d66fb14f21b78838523fb78b03d0d7bd8)
- refactor arch [`855b39a`](https://github.com/ElNiak/PANTHER/commit/855b39a06514dbe725b9eb7173190d352d9abdd3)
- change tool name to panther [`29b8d0b`](https://github.com/ElNiak/PANTHER/commit/29b8d0b1a813c7b6d1fd3c5c096c3fbcd9130dae)
