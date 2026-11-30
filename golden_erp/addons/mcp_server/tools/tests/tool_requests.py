"""Which API requests can each tool make? Read from the source, not from a run.

``erp_assist.permissions`` says which model permissions every tool needs. That
table is only worth having if it is true, so the test beside this module
derives the same answer a second way and compares:

1. :func:`tool_requests` reads ``erp_assist/core/*.py`` and ``mcp_adapter.py``
   as syntax trees and follows every call from a tool down to the
   ``client.get/post/patch/put/delete/list/iter_list`` calls it can reach. The
   result is a set of ``(METHOD, path)`` per tool, with a placeholder id where
   the code puts a record id.
2. :func:`contract_permissions` asks the API's own gate
   (``core.service_accounts.service_contract_allows``) what a service account
   needs for each of those requests.

Reading the source covers every branch of a tool (a name lookup that only
happens when the caller passes a name instead of an id), which a single run
with one set of arguments would not.

A URL the reader cannot work out is returned as :data:`UNRESOLVED` rather
than skipped, and the test fails on it.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent.parent
CORE = PACKAGE / "core"
#: Modules of ``erp_assist.core`` that hold no API calls of their own.
PLUMBING = {"__init__", "client", "callers", "_cache", "_writable_fields"}
METHODS = {
    "get": "GET", "list": "GET", "iter_list": "GET",
    "post": "POST", "patch": "PATCH", "put": "PUT", "delete": "DELETE",
}
ID = "00000000-0000-4000-8000-000000000000"
UNRESOLVED = "<unresolved>"

# A URL while it is being worked out: a tuple of parts. A part is text, the id
# placeholder, or the name of a parameter of the function being read (replaced
# with what the caller passes, when the caller passes a URL).
_ID = ("id",)


def _param(name: str):
    return ("param", name)


@dataclass
class _Function:
    module: str
    node: ast.AST
    params: list[str]
    requests: list[tuple[str, tuple]] = field(default_factory=list)
    calls: list[tuple[tuple[str, str], dict[str, list[tuple]]]] = field(default_factory=list)


@dataclass
class _Module:
    name: str
    tree: ast.Module
    consts: dict[str, list[tuple]] = field(default_factory=dict)
    names: dict[str, tuple[str, str]] = field(default_factory=dict)  # local name -> (module, name)
    aliases: dict[str, str] = field(default_factory=dict)            # local name -> module
    functions: dict[str, _Function] = field(default_factory=dict)


class _Reader:
    def __init__(self) -> None:
        self.modules: dict[str, _Module] = {}
        for path in sorted(CORE.glob("*.py")):
            if path.stem not in PLUMBING:
                self.modules[path.stem] = _Module(path.stem, ast.parse(path.read_text()))
        for module in self.modules.values():
            self._imports(module)
        # Constants may be built from another module's constants: two passes.
        for _ in range(2):
            for module in self.modules.values():
                self._constants(module)
        # Every function is known before any body is read: a body may call
        # into a module that sorts after its own.
        for module in self.modules.values():
            self._functions(module)
        for module in self.modules.values():
            for function in module.functions.values():
                self._read(function, module)

    # ---- module level ------------------------------------------------------

    def _imports(self, module: _Module) -> None:
        for node in module.tree.body:
            if not isinstance(node, ast.ImportFrom) or node.level != 1:
                continue
            for alias in node.names:
                local = alias.asname or alias.name
                if node.module is None:          # from . import parties
                    module.aliases[local] = alias.name
                else:                            # from .parties import resolve_ref
                    module.names[local] = (node.module, alias.name)

    def _constants(self, module: _Module) -> None:
        for node in module.tree.body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target, value = node.targets[0], node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                target, value = node.target, node.value
            else:
                continue
            if not isinstance(target, ast.Name):
                continue
            found = self._evaluate(value, module, {}, [])
            if found and all(_is_text(url) for url in found):
                module.consts[target.id] = found

    def _functions(self, module: _Module) -> None:
        for node in module.tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                args = node.args
                params = [a.arg for a in args.posonlyargs + args.args + args.kwonlyargs]
                module.functions[node.name] = _Function(module.name, node, params)

    # ---- expressions -------------------------------------------------------

    def _lookup_const(self, name: str, module: _Module) -> list[tuple] | None:
        if name in module.consts:
            return module.consts[name]
        if name in module.names:
            other, original = module.names[name]
            if other in self.modules:
                return self.modules[other].consts.get(original)
        return None

    def _evaluate(self, node, module: _Module, local: dict, params: list[str]) -> list[tuple]:
        """Every URL an expression can be, or ``[]`` when it is not a URL we can read."""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return [(node.value,)]
        if isinstance(node, ast.Name):
            if node.id in local:
                return local[node.id]
            if node.id in params:
                return [(_param(node.id),)]
            return self._lookup_const(node.id, module) or []
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            other = module.aliases.get(node.value.id)
            if other in self.modules:
                return self.modules[other].consts.get(node.attr, [])
            return []
        if isinstance(node, ast.JoinedStr):
            urls: list[tuple] = [()]
            for piece in node.values:
                if isinstance(piece, ast.Constant):
                    options = [(str(piece.value),)]
                else:
                    options = self._evaluate(piece.value, module, local, params) or [(_ID,)]
                urls = [url + option for url in urls for option in options]
            return urls
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left = self._evaluate(node.left, module, local, params)
            right = self._evaluate(node.right, module, local, params) or [(_ID,)]
            return [a + b for a in left for b in right]
        if isinstance(node, ast.Dict):
            urls = []
            for value in node.values:
                found = self._evaluate(value, module, local, params)
                if not found:
                    return []
                urls.extend(found)
            return urls
        if isinstance(node, (ast.Tuple, ast.List)):
            # A table row such as (URL, "label"): the URL is the entry that reads as one.
            return [url for element in node.elts
                    for url in self._evaluate(element, module, local, params) if _looks_like_url(url)]
        if isinstance(node, ast.Subscript):
            return self._evaluate(node.value, module, local, params)
        if isinstance(node, ast.IfExp):
            return (self._evaluate(node.body, module, local, params)
                    + self._evaluate(node.orelse, module, local, params))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get":
            # TABLE.get(key): any value of the table.
            return self._evaluate(node.func.value, module, local, params)
        return []

    # ---- function bodies ---------------------------------------------------

    def _target(self, node, module: _Module) -> tuple[str, str] | None:
        """The ``erp_assist.core`` function a name refers to, if it is one."""
        if isinstance(node, ast.Name):
            if node.id in module.functions:
                return (module.name, node.id)
            if node.id in module.names:
                other, original = module.names[node.id]
                if other in self.modules and original in self.modules[other].functions:
                    return (other, original)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            other = module.aliases.get(node.value.id)
            if other in self.modules and node.attr in self.modules[other].functions:
                return (other, node.attr)
        return None

    def _read(self, function: _Function, module: _Module) -> None:
        local: dict[str, list[tuple]] = {}
        # Local names bound to URLs (``url = f"{ORDERS_URL}{order_id}/"``). Two
        # passes so a name built from another local resolves.
        for _ in range(2):
            for node in ast.walk(function.node):
                if isinstance(node, ast.Assign) and len(node.targets) == 1 \
                        and isinstance(node.targets[0], ast.Name):
                    found = self._evaluate(node.value, module, local, function.params)
                    if found and any(_looks_like_url(url) for url in found):
                        name = node.targets[0].id
                        local[name] = _unique(local.get(name, []) + found)
        called: set[int] = set()
        for node in ast.walk(function.node):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) \
                    and func.value.id == "client" and func.attr in METHODS:
                first = node.args[0] if node.args else next(
                    (k.value for k in node.keywords if k.arg in ("path", "path_or_url")), None)
                urls = self._evaluate(first, module, local, function.params) if first is not None else []
                for url in urls or [(UNRESOLVED,)]:
                    function.requests.append((METHODS[func.attr], url))
                continue
            target = self._target(func, module)
            if target is None:
                continue
            called.add(id(func))
            callee = self.modules[target[0]].functions[target[1]]
            bound: dict[str, list[tuple]] = {}
            pairs = list(zip(callee.params, node.args)) + [
                (k.arg, k.value) for k in node.keywords if k.arg]
            for name, value in pairs:
                found = self._evaluate(value, module, local, function.params)
                if found and any(_looks_like_url(url) or _has_param(url) for url in found):
                    bound[name] = found
            function.calls.append((target, bound))
        # A function handed on without being called (a loader given to the cache).
        for node in ast.walk(function.node):
            if isinstance(node, (ast.Name, ast.Attribute)) and id(node) not in called:
                target = self._target(node, module)
                if target is not None and target != (function.module, getattr(function.node, "name", "")):
                    function.calls.append((target, {}))

    # ---- following calls ---------------------------------------------------

    def requests(self, key: tuple[str, str], bound: dict[str, list[tuple]] | None = None,
                 _seen: frozenset = frozenset()) -> set[tuple[str, str]]:
        """Every ``(METHOD, path)`` the function can send, callees included."""
        bound = bound or {}
        marker = (key, _freeze(bound))
        if marker in _seen:
            return set()
        seen = _seen | {marker}
        function = self.modules[key[0]].functions[key[1]]
        out: set[tuple[str, str]] = set()
        for method, url in function.requests:
            for concrete in _substitute(url, bound):
                out.add((method, _render(concrete)))
        for target, passed in function.calls:
            inner: dict[str, list[tuple]] = {}
            for name, urls in passed.items():
                resolved = [c for url in urls for c in _substitute(url, bound)]
                # Only a caller that passes a URL binds the parameter; an id stays an id.
                if any(_looks_like_url(url) for url in resolved):
                    inner[name] = resolved
            out |= self.requests(target, inner, seen)
        return out


def _is_text(url: tuple) -> bool:
    return all(isinstance(part, str) for part in url)


def _has_param(url: tuple) -> bool:
    return any(isinstance(part, tuple) and part[0] == "param" for part in url)


def _looks_like_url(url: tuple) -> bool:
    return bool(url) and isinstance(url[0], str) and url[0].startswith("/")


def _unique(urls: list[tuple]) -> list[tuple]:
    return list(dict.fromkeys(urls))


def _freeze(bound: dict[str, list[tuple]]) -> tuple:
    return tuple(sorted((name, tuple(urls)) for name, urls in bound.items()))


def _substitute(url: tuple, bound: dict[str, list[tuple]]) -> list[tuple]:
    """Replace parameter parts with what the caller passed (an id when it passed no URL)."""
    urls: list[tuple] = [()]
    for part in url:
        if isinstance(part, tuple) and part[0] == "param":
            options = bound.get(part[1]) or [(_ID,)]
        else:
            options = [(part,)]
        urls = [head + option for head in urls for option in options]
    return urls


def _render(url: tuple) -> str:
    if url == (UNRESOLVED,) or not _looks_like_url(url):
        return UNRESOLVED
    return "".join(ID if part == _ID or isinstance(part, tuple) else part for part in url)


def tool_requests() -> dict[str, set[tuple[str, str]]]:
    """``{tool name: {(METHOD, path), ...}}`` for every ``@mcp.tool`` in the adapter."""
    reader = _Reader()
    tree = ast.parse((PACKAGE / "mcp_adapter.py").read_text())
    aliases: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module == "core":
            for alias in node.names:
                aliases[alias.asname or alias.name] = alias.name
    out: dict[str, set[tuple[str, str]]] = {}
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not any(_is_tool_decorator(d) for d in node.decorator_list):
            continue
        found: set[tuple[str, str]] = set()
        for inner in ast.walk(node):
            if isinstance(inner, ast.Attribute) and isinstance(inner.value, ast.Name):
                module = aliases.get(inner.value.id)
                if module in reader.modules and inner.attr in reader.modules[module].functions:
                    found |= reader.requests((module, inner.attr))
        out[node.name] = found
    return out


def _is_tool_decorator(node) -> bool:
    func = node.func if isinstance(node, ast.Call) else node
    return isinstance(func, ast.Attribute) and func.attr == "tool"


# ---- what the API asks for ---------------------------------------------------


class _Asked:
    """Stands in for a service account and writes down each permission the gate checks."""

    is_active = True
    is_staff = False
    is_superuser = False
    is_authenticated = True
    username = "svc-permission-probe"
    pk = None

    def __init__(self) -> None:
        self.asked: list[str] = []
        self.userprofile = type("Profile", (), {"company": object()})()

    def has_perm(self, perm: str) -> bool:
        self.asked.append(perm)
        return True

    def has_usable_password(self) -> bool:
        return False


def contract_permissions(method: str, path: str) -> tuple[str, ...] | None:
    """The model permissions a service account needs for one request.

    ``None`` when no service contract can cover it: the route does not exist,
    a gate on the view refuses every service account, or the contract refuses
    it whatever the account holds (an @action its viewset has not declared).
    """
    from django.urls import Resolver404, resolve
    from rest_framework.permissions import AllowAny

    from core.permissions import PrincipalPermission
    from core.service_accounts import service_contract_allows

    try:
        match = resolve(path)
    except Resolver404:
        return None
    cls = getattr(match.func, "cls", None)
    if cls is None:
        return None
    view = cls(**getattr(match.func, "initkwargs", {}))
    actions = getattr(match.func, "actions", None)
    if actions is not None:
        view.action = actions.get(method.lower())
        if view.action is None:
            return None
    user = _Asked()
    request = type("Request", (), {"method": method, "user": user, "query_params": {}, "data": {}})()
    view.request = request
    view.kwargs = match.kwargs
    needed: list[str] = []
    for permission in view.get_permissions():
        if isinstance(permission, AllowAny):
            continue
        if not isinstance(permission, PrincipalPermission):
            # A further gate on the view (catalog writes): it either lets a
            # service account through or it does not.
            if not permission.has_permission(request, view):
                return None
            continue
        if not service_contract_allows(request, view):
            return None
    # Whatever any gate asked for, in whatever order the gates ran.
    needed.extend(user.asked)
    return tuple(sorted(set(needed)))


def derived_permissions() -> dict[str, tuple[str, ...] | None]:
    """``{tool: permissions}`` as the code and the API have it today.

    ``None`` for a tool with a request no service contract covers.
    """
    out: dict[str, tuple[str, ...] | None] = {}
    for tool, requests in tool_requests().items():
        needed: set[str] = set()
        for method, path in sorted(requests):
            perms = None if path == UNRESOLVED else contract_permissions(method, path)
            if perms is None:
                needed = None  # type: ignore[assignment]
                break
            needed.update(perms)
        out[tool] = None if needed is None else tuple(sorted(needed))
    return out
