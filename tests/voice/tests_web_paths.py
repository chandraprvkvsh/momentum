"""Route enumeration shared with the web tests (copied helper, kept tiny)."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

from fastapi.routing import APIRoute
from webhelpers import Site


def iter_routes(routes: Any, prefix: str = "") -> Iterator[tuple[str, set[str]]]:
    for route in routes:
        if isinstance(route, APIRoute):
            yield prefix + route.path, set(route.methods)
        elif hasattr(route, "original_router"):
            yield from iter_routes(route.original_router.routes, prefix + route.include_context.prefix)


def post_paths(site: Site) -> list[str]:
    found = [re.sub(r"\{[^}]+\}", "1", path) for path, methods in iter_routes(site.app.routes) if "POST" in methods]
    return sorted(set(found))
