"""Deprecated alias: the assistant tool library moved into the MCP server add-on.

REMOVE IN v0.7.0. ``erp_assist`` is now
``golden_erp.addons.mcp_server.tools``. This package exists through the 0.5.x and 0.6.x
releases so that code written against the old name
(``from erp_assist.core import orders``, ``from erp_assist import mcp_adapter``)
keeps working while it is updated.

``import erp_assist`` emits one ``DeprecationWarning`` and installs an alias
finder at the front of ``sys.meta_path``. Every ``erp_assist.<x>[.<y>…]``
import is answered with the module object registered under the new name, so
both names point at one object in ``sys.modules``. It aliases and never
re-imports: loading the files a second time under the old name would register
every tool twice. Same mechanism as the top-level ``addons`` alias.

Two things the alias does not cover: ``python -m erp_assist.mcp_adapter``
(run ``python -m golden_erp.addons.mcp_server.tools.mcp_adapter``), and
``mock.patch("erp_assist…")`` targets resolve to the same objects, so they
keep working.
"""

from __future__ import annotations

import importlib
import importlib.abc
import importlib.machinery
import importlib.util
import sys
import warnings

OLD = "erp_assist"
NEW = "golden_erp.addons.mcp_server.tools"

warnings.warn(
    "The top-level 'erp_assist' package is deprecated and will be removed in "
    "v0.7.0; import 'golden_erp.addons.mcp_server.tools' instead.",
    DeprecationWarning,
    stacklevel=2,
)


def canonical(dotted: str) -> str:
    """``erp_assist.x.y`` -> ``golden_erp.addons.mcp_server.tools.x.y``."""
    if dotted == OLD or dotted.startswith(OLD + "."):
        return NEW + dotted[len(OLD):]
    return dotted


class _AliasLoader(importlib.abc.Loader):
    def __init__(self, target: str) -> None:
        self.target = target

    def create_module(self, spec):
        # The real module, imported (or reused) under its new name. importlib
        # then stores it in sys.modules under the old name too.
        return importlib.import_module(self.target)

    def exec_module(self, module) -> None:
        pass  # already executed under its new name


class _AliasFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if not fullname.startswith(OLD + "."):
            return None
        new_name = canonical(fullname)
        try:
            real = importlib.util.find_spec(new_name)
        except (ImportError, ValueError):
            return None
        if real is None:
            return None  # ModuleNotFoundError names the old spelling
        return importlib.machinery.ModuleSpec(
            fullname,
            _AliasLoader(new_name),
            is_package=real.submodule_search_locations is not None,
        )


def _install() -> None:
    if not any(isinstance(f, _AliasFinder) for f in sys.meta_path):
        sys.meta_path.insert(0, _AliasFinder())


_install()
