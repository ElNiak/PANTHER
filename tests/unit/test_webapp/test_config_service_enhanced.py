"""Tests for ConfigService file I/O, merge, and field-level validation."""

import pytest
import yaml


@pytest.fixture
def _patch_project_root(tmp_path, monkeypatch):
    """Patch _PROJECT_ROOT so ConfigService accepts tmp_path-based paths."""
    monkeypatch.setattr(
        "panther.webapp.services.config_service._PROJECT_ROOT", tmp_path
    )
    return tmp_path


class TestConfigServiceFileIO:
    def test_load_config_returns_dict(self, tmp_path, _patch_project_root):
        from panther.webapp.services.config_service import ConfigService

        cfg_file = tmp_path / "test.yaml"
        cfg_file.write_text("logging:\n  level: DEBUG\ntests:\n  - name: t1\n")
        svc = ConfigService()
        data = svc.load_config(cfg_file)
        assert isinstance(data, dict)
        assert data["logging"]["level"] == "DEBUG"

    def test_load_config_file_not_found(self, tmp_path, _patch_project_root):
        from panther.webapp.services.config_service import ConfigService

        svc = ConfigService()
        with pytest.raises(FileNotFoundError):
            svc.load_config(tmp_path / "nonexistent.yaml")

    def test_save_config_creates_file(self, tmp_path, _patch_project_root):
        from panther.webapp.services.config_service import ConfigService

        svc = ConfigService()
        out = tmp_path / "sub" / "out.yaml"
        svc.save_config(out, {"logging": {"level": "INFO"}})
        assert out.exists()
        loaded = yaml.safe_load(out.read_text())
        assert loaded["logging"]["level"] == "INFO"

    def test_load_save_roundtrip(self, tmp_path, _patch_project_root):
        from panther.webapp.services.config_service import ConfigService

        svc = ConfigService()
        original = {"logging": {"level": "WARNING"}, "tests": [{"name": "round"}]}
        path = tmp_path / "roundtrip.yaml"
        svc.save_config(path, original)
        loaded = svc.load_config(path)
        assert loaded == original

    def test_list_configs_returns_list(self, tmp_path):
        from panther.webapp.services.config_service import ConfigService

        (tmp_path / "a.yaml").write_text("x: 1")
        (tmp_path / "b.yml").write_text("y: 2")
        (tmp_path / "c.txt").write_text("z: 3")  # Not YAML extension
        svc = ConfigService()
        results = svc.list_configs(tmp_path)
        names = [r["name"] for r in results]
        assert "a.yaml" in names
        assert "b.yml" in names
        assert "c.txt" not in names

    def test_list_configs_leaves_out_hidden_files(self, tmp_path):
        from panther.webapp.services.config_service import ConfigService

        for name in (".draft.yaml", ".b.yml", "a.yaml"):
            (tmp_path / name).write_text("x: 1")

        results = ConfigService().list_configs(tmp_path)

        assert [r["name"] for r in results] == ["a.yaml"]

    def test_list_configs_leaves_out_a_file_that_vanishes_meanwhile(
        self, tmp_path, monkeypatch
    ):
        """The file goes right after the listing saw that it is one."""
        from pathlib import Path

        from panther.webapp.services.config_service import ConfigService

        for name in ("a.yaml", "b.yaml", "c.yaml"):
            (tmp_path / name).write_text("x: 1")
        is_file = Path.is_file

        def is_file_then_gone(path):
            answer = is_file(path)
            if path.name == "b.yaml":
                path.unlink()
            return answer

        monkeypatch.setattr(Path, "is_file", is_file_then_gone)

        results = ConfigService().list_configs(tmp_path)

        assert [r["name"] for r in results] == ["a.yaml", "c.yaml"]

    def test_list_configs_nonexistent_dir(self):
        from panther.webapp.services.config_service import ConfigService

        svc = ConfigService()
        assert svc.list_configs("/nonexistent/dir") == []

    def test_list_configs_has_modified_datetime(self, tmp_path):
        from datetime import datetime

        from panther.webapp.services.config_service import ConfigService

        (tmp_path / "test.yaml").write_text("a: 1")
        svc = ConfigService()
        results = svc.list_configs(tmp_path)
        assert len(results) == 1
        assert isinstance(results[0]["modified"], datetime)


class TestConfigServiceMerge:
    def test_merge_overlay_takes_precedence(self):
        from panther.webapp.services.config_service import ConfigService

        svc = ConfigService()
        base = {"logging": {"level": "INFO"}, "extra": True}
        overlay = {"logging": {"level": "DEBUG"}}
        merged = svc.merge_configs(base, overlay)
        assert merged["logging"]["level"] == "DEBUG"
        assert merged["extra"] is True


class TestFieldLevelValidation:
    def test_valid_config_returns_empty(self):
        from panther.webapp.services.config_service import ConfigService

        svc = ConfigService()
        data = {"logging": {"level": "INFO"}, "tests": [{"name": "t1"}]}
        errors = svc.validate_config_detailed(data)
        # May have errors from TestConfig requiring more fields, but logging should be ok
        logging_errors = [e for e in errors if e.path.startswith("logging")]
        assert logging_errors == []

    def test_missing_tests_returns_error(self):
        from panther.webapp.services.config_service import ConfigService

        svc = ConfigService()
        errors = svc.validate_config_detailed({"logging": {"level": "INFO"}})
        paths = [e.path for e in errors]
        assert "tests" in paths

    def test_empty_tests_returns_warning(self):
        from panther.webapp.services.config_service import ConfigService

        svc = ConfigService()
        errors = svc.validate_config_detailed({"tests": []})
        assert any(
            e.path in ("tests", "config") and e.severity == "error" for e in errors
        )

    def test_field_error_has_path_and_message(self):
        from panther.webapp.services.config_service import FieldError

        err = FieldError(path="tests[0].name", message="required")
        assert err.path == "tests[0].name"
        assert err.message == "required"
        assert err.severity == "error"


class TestAnUnknownSectionIsNamed:
    """Validate names the top-level keys that are no section in one warning."""

    @pytest.fixture(autouse=True)
    def _home_in_tmp_path(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))

    @staticmethod
    def _config(**sections):
        def service(**protocol):
            return {
                "implementation": {"name": "picoquic", "type": "iut"},
                "protocol": {"name": "quic", **protocol},
            }

        return {
            **sections,
            "tests": [
                {
                    "name": "pair",
                    "network_environment": {"type": "docker_compose"},
                    "services": {
                        "server": service(role="server"),
                        "client": service(role="client", target="server"),
                    },
                }
            ],
        }

    @staticmethod
    def _findings(data):
        """Return the findings' severities and messages, in the page's order."""
        from panther.webapp.services.config_service import ConfigService

        findings = ConfigService().validate_config_detailed(data)
        return [(finding.severity, finding.message) for finding in findings]

    @staticmethod
    def _naming(findings, *names):
        """Return the places of the findings that name exactly these keys."""
        start = f"Unknown field(s) in experiment config: {list(names)}. "
        return [
            place
            for place, (severity, message) in enumerate(findings)
            if severity == "warning" and message.startswith(start)
        ]

    def test_one_warning_names_them_all_before_the_other_warnings(self):
        data = self._config(observerz={}, logging={"level": "INFO"}, pathz={})
        # A key the build warns about, beside the business rules' warnings
        data["tests"][0]["iterationz"] = 2

        findings = self._findings(data)

        assert self._naming(findings, "observerz", "pathz") == [0], findings
        assert "'observers', 'paths'" in findings[0][1]
        assert [severity for severity, _ in findings].count("error") == 0
        assert any("iterationz" in message for _, message in findings[1:])

    def test_the_warning_adds_to_the_findings_and_changes_none(self):
        without = self._findings(self._config())

        findings = self._findings(self._config(observerz={}))

        assert self._naming(findings, "observerz") == [0]
        assert findings[1:] == without

    def test_a_misspelt_tests_section_is_named(self):
        data = self._config()
        data["testz"] = data.pop("tests")

        findings = self._findings(data)

        assert findings[0] == ("error", "'tests' section is required")
        assert self._naming(findings, "testz") == [1]
        assert len(findings) == 2

    def test_it_is_named_after_the_errors_of_a_refused_test(self):
        findings = self._findings({"observerz": {}, "tests": [{"name": "t1"}]})

        assert findings[0][0] == "error"
        assert self._naming(findings, "observerz") == [len(findings) - 1], findings

    @pytest.mark.parametrize("data", [["observerz"], "observerz"], ids=["list", "text"])
    def test_a_document_that_is_no_mapping_has_no_section_to_name(self, data):
        assert self._findings(data) == [("error", "'tests' section is required")]


class TestConfigServiceSecurity:
    def test_load_config_rejects_non_yaml(self):
        from panther.webapp.services.config_service import ConfigService

        svc = ConfigService()
        with pytest.raises(ValueError, match="must have one of these extensions"):
            svc.load_config("/etc/passwd")

    def test_save_config_rejects_non_yaml(self, tmp_path, _patch_project_root):
        from panther.webapp.services.config_service import ConfigService

        svc = ConfigService()
        with pytest.raises(ValueError, match="must have one of these extensions"):
            svc.save_config(str(tmp_path / "evil.txt"), {"x": 1})

    def test_load_config_accepts_yaml_extension(self, tmp_path, _patch_project_root):
        from panther.webapp.services.config_service import ConfigService

        cfg_file = tmp_path / "test.yaml"
        cfg_file.write_text("logging:\n  level: DEBUG\ntests:\n  - name: t1\n")
        svc = ConfigService()
        data = svc.load_config(str(cfg_file))
        assert data["logging"]["level"] == "DEBUG"

    def test_save_config_accepts_yml_extension(self, tmp_path, _patch_project_root):
        from panther.webapp.services.config_service import ConfigService

        svc = ConfigService()
        out = tmp_path / "out.yml"
        svc.save_config(str(out), {"x": 1})
        assert out.exists()

    def test_path_traversal_rejected_for_load(self):
        """Loading from outside project root must be rejected."""
        from panther.webapp.services.config_service import ConfigService

        svc = ConfigService()
        with pytest.raises(ValueError, match="within the root directory"):
            svc.load_config("/tmp/evil/attack.yaml")

    def test_path_traversal_rejected_for_save(self):
        """Saving outside project root must be rejected."""
        from panther.webapp.services.config_service import ConfigService

        svc = ConfigService()
        with pytest.raises(ValueError, match="within the root directory"):
            svc.save_config("/tmp/evil/attack.yaml", {"x": 1})

    def test_path_traversal_with_dotdot(self, tmp_path, _patch_project_root):
        """Paths with .. that resolve outside project root must be rejected."""
        from panther.webapp.services.config_service import ConfigService

        svc = ConfigService()
        # This resolves outside tmp_path (the patched _PROJECT_ROOT)
        traversal_path = str(tmp_path / "sub" / ".." / ".." / "escape.yaml")
        with pytest.raises(ValueError, match="within the root directory"):
            svc.load_config(traversal_path)

    def test_path_within_project_accepted(self, tmp_path, _patch_project_root):
        """Paths within project root should be accepted."""
        from panther.webapp.services.config_service import ConfigService

        svc = ConfigService()
        cfg = tmp_path / "configs" / "valid.yaml"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text("x: 1")
        data = svc.load_config(str(cfg))
        assert data == {"x": 1}

    def test_save_with_mkdir_within_project(self, tmp_path, _patch_project_root):
        """save_config should create subdirectories within project root."""
        from panther.webapp.services.config_service import ConfigService

        svc = ConfigService()
        out = tmp_path / "new" / "nested" / "config.yaml"
        svc.save_config(str(out), {"test": True})
        assert out.exists()
        assert yaml.safe_load(out.read_text()) == {"test": True}
