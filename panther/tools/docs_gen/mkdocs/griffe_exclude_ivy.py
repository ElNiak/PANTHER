"""Griffe extension to exclude panther_ivy submodule from API docs."""

import griffe


class ExcludeIvyExtension(griffe.Extension):
    """Keep the panther_ivy submodule out of the API docs.

    panther_ivy is a separate git submodule, documented in its own
    repository. griffe fires ``on_package`` once it has loaded the whole
    package and expanded its exports and wildcard imports; the extension then
    deletes every module member named ``panther_ivy``, in every module of the
    package (a class attribute of that name is kept), so the later load
    events, alias resolution and the rendered pages never see that subtree.

    An alias into panther_ivy cannot be resolved once the subtree is gone,
    so a panther module must not list a name it imports from panther_ivy
    in its ``__all__``.
    """

    def on_package(self, *, pkg: griffe.Module, **kwargs: object):
        """Prune panther_ivy from the loaded package.

        Args:
            pkg: The package griffe just finished loading.
            **kwargs: Other event arguments (``loader``), unused.
        """
        self._remove_panther_ivy(pkg)

    def _remove_panther_ivy(self, mod: griffe.Module):
        if "panther_ivy" in mod.members:
            mod.del_member("panther_ivy")
        for member in list(mod.members.values()):
            if isinstance(member, griffe.Module):
                self._remove_panther_ivy(member)
