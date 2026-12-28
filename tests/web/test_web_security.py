"""Local web security: Host allowlist, Origin check, CSRF, headers, CSP, escaping, no CORS, localhost-only bind."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.routing import APIRoute
from webhelpers import ORIGIN, PAGES, PORT, Site, add_task

from momentum import cli

WEB_SRC = Path(__file__).resolve().parents[2] / "src" / "momentum" / "web"


def iter_routes(routes: Any, prefix: str = "") -> Iterator[tuple[str, set[str]]]:
    for route in routes:
        if isinstance(route, APIRoute):
            yield prefix + route.path, set(route.methods)
        elif hasattr(route, "original_router"):  # FastAPI's lazily included routers
            yield from iter_routes(route.original_router.routes, prefix + route.include_context.prefix)


def post_paths(site: Site) -> list[str]:
    found = [re.sub(r"\{[^}]+\}", "1", path) for path, methods in iter_routes(site.app.routes) if "POST" in methods]
    return sorted(set(found))


# ------------------------------------------------------------------ Host header


@pytest.mark.parametrize("host", ["127.0.0.1:8765", "localhost:8765", "LOCALHOST:8765"])
def test_allowed_hosts_work(site: Site, host: str) -> None:
    assert site.web.get("/", headers={"Host": host}).status_code == 200


@pytest.mark.parametrize(
    "host",
    [
        "evil.example",
        "evil.example:8765",
        "127.0.0.1",
        "localhost",
        "127.0.0.1:9999",
        "127.0.0.1.evil.example:8765",
        "",
    ],
)
def test_bad_host_is_refused_everywhere(site: Site, host: str) -> None:
    for path in ("/", "/capture", "/static/app.css", "/nope"):
        resp = site.web.get(path, headers={"Host": host})
        assert resp.status_code in (400, 403), (host, path, resp.status_code)
    resp = site.web.post("/capture", {"text": "x"}, headers={"Host": host})
    assert resp.status_code in (400, 403)


# ------------------------------------------------------------------ CSRF


def test_every_post_route_needs_the_csrf_token(site: Site) -> None:
    paths = post_paths(site)
    assert len(paths) >= 25
    for path in paths:
        missing = site.web.post(path, {}, csrf=False)
        assert missing.status_code == 403, (path, missing.status_code)
        wrong = site.web.post(path, {}, csrf="not-the-token")
        assert wrong.status_code == 403, (path, wrong.status_code)


def test_csrf_token_must_match_the_cookie_not_just_exist(site: Site) -> None:
    cookie = site.web.token
    resp = site.web.post("/capture", {"text": "ring the vet"}, csrf=cookie[::-1])
    assert resp.status_code == 403
    assert site.count("captures") == 0


def test_header_token_is_accepted_like_the_form_field(site: Site) -> None:
    token = site.web.token
    resp = site.web.post("/settings/budget", {"budget": "4"}, csrf=False, headers={"X-CSRF-Token": token})
    assert resp.status_code in (302, 303)


def test_cookie_flags(site: Site) -> None:
    resp = site.web.get("/")
    cookie = resp.headers["set-cookie"].lower()
    assert "samesite=strict" in cookie and "httponly" in cookie and "path=/" in cookie


# ------------------------------------------------------------------ Origin


@pytest.mark.parametrize(
    "origin", ["http://evil.example", "https://127.0.0.1:8765", "http://127.0.0.1:9999", "null", ""]
)
def test_bad_origin_is_refused_even_with_a_valid_token(site: Site, origin: str) -> None:
    resp = site.web.post("/settings/budget", {"budget": "2"}, origin=origin)
    assert resp.status_code == 403
    resp = site.web.post("/settings/budget", {"budget": "2"}, origin=None)
    assert resp.status_code == 403, "a missing Origin on a state-changing request is refused"
    assert site.web.get("/settings").status_code == 200
    assert "Nudge budget" in site.web.get("/settings").text


@pytest.mark.parametrize("origin", [ORIGIN, "http://localhost:8765"])
def test_good_origin_passes(site: Site, origin: str) -> None:
    assert site.web.post("/settings/budget", {"budget": "2"}, origin=origin).status_code in (302, 303)


# ------------------------------------------------------------------ headers and CORS


def test_security_headers_on_pages_errors_and_static(site: Site) -> None:
    for path in (*PAGES, "/nope", "/static/app.css"):
        resp = site.web.get(path)
        h = resp.headers
        csp = h["content-security-policy"]
        assert "default-src 'self'" in csp and "script-src 'self'" in csp and "frame-ancestors 'none'" in csp, path
        assert "unsafe-inline" not in csp and "unsafe-eval" not in csp and "*" not in csp, path
        assert h["x-frame-options"] == "DENY", path
        assert h["x-content-type-options"] == "nosniff", path
        # "no-referrer" makes browsers send "Origin: null" on our own form posts, which the Origin check refuses.
        assert h["referrer-policy"] == "same-origin", path
    for path in PAGES:
        assert site.web.get(path).headers["cache-control"] == "no-store", path


def test_no_cors_at_all(site: Site) -> None:
    resp = site.web.request(
        "OPTIONS", "/capture", headers={"Origin": "http://evil.example", "Access-Control-Request-Method": "POST"}
    )
    assert resp.status_code in (400, 403, 405)
    for r in (resp, site.web.get("/", headers={"Origin": "http://evil.example"})):
        assert not any(k.lower().startswith("access-control-") for k in r.headers)


# ------------------------------------------------------------------ pages obey the CSP and stay local


def test_pages_have_no_inline_script_handlers_styles_or_external_urls(site: Site) -> None:
    add_task(site.db, "Ring the vet")
    for path in (*PAGES, "/capture/manual"):
        body = site.web.get(path).text
        for tag in re.findall(r"<script\b[^>]*>", body, flags=re.I):
            assert re.search(r"\bsrc=", tag), f"inline script on {path}"
        assert "</script>" not in re.sub(r"<script\b[^>]*\bsrc=[^>]*></script>", "", body, flags=re.I), path
        assert not re.search(r"\son[a-z]+\s*=", body, flags=re.I), f"inline handler on {path}"
        assert not re.search(r"\sstyle\s*=", body, flags=re.I), f"inline style on {path}"
        assert "javascript:" not in body.lower(), path
        for attr in re.findall(r"""(?:src|href|action)=["']([^"']*)["']""", body):
            assert not re.match(r"(?i)(https?:)?//", attr), f"external reference {attr!r} on {path}"


def test_templates_and_code_never_mark_text_safe() -> None:
    offenders: list[str] = []
    for path in WEB_SRC.rglob("*"):
        if path.suffix not in {".html", ".py", ".js"} or not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        for needle in (
            "|safe",
            "| safe",
            "Markup(",
            "markupsafe",
            "autoescape false",
            "autoescape=False",
            "{% autoescape",
        ):
            if needle in text:
                offenders.append(f"{path.name}: {needle}")
        if path.suffix == ".js" and re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval\(", text):
            offenders.append(f"{path.name}: dynamic HTML")
        if path.suffix == ".html" and re.search(r"<script\b(?![^>]*\bsrc=)", text):
            offenders.append(f"{path.name}: inline script")
    assert offenders == []
    assert not any(p.suffix == ".md" and "markdown" in p.name for p in WEB_SRC.rglob("*"))
    code = "\n".join(p.read_text(encoding="utf-8") for p in WEB_SRC.rglob("*.py"))
    assert not re.search(r"^\s*(import|from)\s+markdown|mistune|commonmark|marked", code, flags=re.M)


def test_vendored_assets_only(site: Site) -> None:
    for path in ("/static/app.css", "/static/suite-tokens.css", "/static/app.js"):
        assert site.web.get(path).status_code == 200


# ------------------------------------------------------------------ bind address


def test_serve_binds_loopback_only(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: calls.append(kw))
    assert cli.main(["serve", "--port", "8123"]) == 0
    assert calls and calls[0]["host"] == "127.0.0.1" and calls[0]["port"] == 8123
    assert calls[0].get("workers", 1) == 1
    with pytest.raises(SystemExit):
        cli.main(["serve", "--host", "0.0.0.0"])  # noqa: S104 - proving it is not accepted


def test_serve_default_port_is_the_documented_one(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: calls.append(kw))
    cli.main(["serve"])
    assert calls[0]["port"] == PORT
