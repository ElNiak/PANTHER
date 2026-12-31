"""Tests for plugin loader relative import support."""

import sys

import pytest

from panther.plugins.core.plugin_loader_utils import PluginManagerUtils


class TestComputePackagePath:
    def test_returns_none_for_standalone_file(self, tmp_path):
        """File not in a package should return None."""
        f = tmp_path / "standalone.py"
        f.write_text("x = 1")
        assert PluginManagerUtils._compute_package_path(f) is None

    def test_returns_package_name_for_single_level(self, tmp_path):
        """File in a single package level."""
        pkg = tmp_path / "mypkg"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("")
        f = pkg / "mod.py"
        f.write_text("x = 1")
        assert PluginManagerUtils._compute_package_path(f) == "mypkg"

    def test_returns_dotted_path_for_nested_package(self, tmp_path):
        """File in a nested package."""
        outer = tmp_path / "outer"
        outer.mkdir()
        (outer / "__init__.py").write_text("")
        inner = outer / "inner"
        inner.mkdir()
        (inner / "__init__.py").write_text("")
        f = inner / "mod.py"
        f.write_text("x = 1")
        assert PluginManagerUtils._compute_package_path(f) == "outer.inner"


class TestRelativeImportSupport:
    def test_module_in_package_gets_package_set(self, tmp_path):
        """Module loaded from a package should have __package__ set."""
        pkg = tmp_path / "testpkg"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("")
        (pkg / "_helper.py").write_text("VALUE = 42")
        (pkg / "main.py").write_text("from ._helper import VALUE\nresult = VALUE")

        # Add tmp_path to sys.path temporarily so imports can resolve
        sys.path.insert(0, str(tmp_path))
        try:
            module = PluginManagerUtils.load_module_from_file(
                pkg / "main.py", "testpkg_main"
            )
            assert module.__package__ == "testpkg"
            assert module.result == 42
        finally:
            sys.path.pop(0)
            # Clean up sys.modules
            for key in list(sys.modules):
                if "testpkg" in key:
                    del sys.modules[key]

    def test_standalone_module_has_no_package(self, tmp_path):
        """Module not in a package should not have __package__ set."""
        f = tmp_path / "standalone.py"
        f.write_text("x = 1")
        try:
            module = PluginManagerUtils.load_module_from_file(f, "standalone_test")
            assert not module.__package__  # Empty string or None
            assert module.x == 1
        finally:
            sys.modules.pop("standalone_test", None)

    def test_module_registered_under_its_qualified_name_only(self, tmp_path):
        """Module in a package is in sys.modules under its dotted name, not its stem."""
        pkg = tmp_path / "regpkg"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("")
        (pkg / "regmod.py").write_text("x = 1")

        sys.path.insert(0, str(tmp_path))
        try:
            module = PluginManagerUtils.load_module_from_file(
                pkg / "regmod.py", "regmod"
            )
            assert sys.modules["regpkg.regmod"] is module
            assert "regmod" not in sys.modules
        finally:
            sys.path.pop(0)
            for key in list(sys.modules):
                if key.startswith("regpkg") or key == "regmod":
                    del sys.modules[key]


@pytest.fixture
def broken_plugin(tmp_path, monkeypatch):
    """Return a package's plugin file, and take what it loads out again."""
    package = tmp_path / "brokenpkg"
    package.mkdir()
    (package / "__init__.py").write_text("")
    monkeypatch.syspath_prepend(str(tmp_path))
    yield package / "plug.py"
    for name in [name for name in sys.modules if name.startswith("brokenpkg")]:
        del sys.modules[name]


class TestAFileThatRaises:
    @pytest.mark.parametrize(
        ("statement", "raised"),
        [("raise NameError('a typo')", NameError), ("raise SystemExit(3)", SystemExit)],
    )
    def test_it_is_run_again_once_it_is_repaired(
        self, broken_plugin, statement, raised
    ):
        broken_plugin.write_text(statement)
        for _ in range(2):
            with pytest.raises(raised):
                PluginManagerUtils.load_module_from_file(broken_plugin)
            assert "brokenpkg.plug" not in sys.modules
            assert "brokenpkg" in sys.modules  # The package itself is whole

        broken_plugin.write_text("value = 'repaired'")

        module = PluginManagerUtils.load_module_from_file(broken_plugin)
        assert module.value == "repaired"
        assert sys.modules["brokenpkg.plug"] is module

    def test_its_package_that_failed_too_is_run_again(self, broken_plugin):
        package_file = broken_plugin.with_name("__init__.py")
        package_file.write_text("from .plug import value")
        broken_plugin.write_text("raise NameError('a typo')")
        with pytest.raises(NameError):
            PluginManagerUtils.load_module_from_file(broken_plugin)
        assert "brokenpkg" not in sys.modules

        broken_plugin.write_text("value = 'repaired'")
        PluginManagerUtils.load_module_from_file(broken_plugin)

        assert sys.modules["brokenpkg"].value == "repaired"

    def test_a_package_that_exits_leaves_nothing(self, broken_plugin):
        broken_plugin.with_name("__init__.py").write_text("raise SystemExit(3)")
        broken_plugin.write_text("value = 1")

        with pytest.raises(SystemExit):
            PluginManagerUtils.load_module_from_file(broken_plugin)

        assert not [name for name in sys.modules if name.startswith("brokenpkg")]

    def test_a_module_it_put_in_its_place_stays(self, broken_plugin):
        broken_plugin.write_text(
            "import sys, types\n"
            "sys.modules[__name__] = types.ModuleType('stand_in')\n"
            "raise NameError('a typo')"
        )

        with pytest.raises(NameError):
            PluginManagerUtils.load_module_from_file(broken_plugin)

        assert sys.modules["brokenpkg.plug"].__name__ == "stand_in"
