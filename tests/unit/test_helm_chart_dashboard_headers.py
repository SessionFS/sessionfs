"""Dashboard security headers: Helm nginx config and the hosted vercel.json.

The Helm test is skipped when ``helm`` is not on PATH.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CHART_DIR = str(ROOT / "charts" / "sessionfs")
VERCEL = ROOT / "dashboard" / "vercel.json"

needs_helm = pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")


def _nginx_conf(*extra: str) -> str:
    result = subprocess.run(
        ["helm", "template", "sessionfs", CHART_DIR, *extra], capture_output=True, text=True, check=True
    )
    for doc in yaml.safe_load_all(result.stdout):
        if doc and doc.get("kind") == "ConfigMap" and doc["metadata"]["name"].endswith("-dashboard-nginx"):
            return doc["data"]["default.conf"]
    raise AssertionError("dashboard nginx ConfigMap not rendered")


def _headers(conf: str) -> dict[str, str]:
    return {m.group(1): m.group(2) for m in re.finditer(r'add_header (\S+) "([^"]*)" always;', conf)}


def _directives(csp: str) -> dict[str, str]:
    out = {}
    for part in csp.split(";"):
        part = part.strip()
        if part:
            name, _, value = part.partition(" ")
            out[name] = value
    return out


@needs_helm
def test_default_headers_are_sent() -> None:
    headers = _headers(_nginx_conf())
    assert headers["X-Frame-Options"] == "DENY"
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
    assert "camera=()" in headers["Permissions-Policy"]
    assert headers["Strict-Transport-Security"] == "max-age=31536000"
    csp = _directives(headers["Content-Security-Policy"])
    assert csp["script-src"] == "'self'"
    assert csp["connect-src"] == "'self'"
    assert csp["frame-ancestors"] == "'none'"
    assert csp["object-src"] == "'none'"
    assert "unsafe-inline" not in headers["Content-Security-Policy"]
    assert "unsafe-eval" not in headers["Content-Security-Policy"]


@needs_helm
def test_extra_connect_origins_and_hsts_off() -> None:
    conf = _nginx_conf(
        "--set-json", 'dashboard.securityHeaders.connectSrc=["https://api.example.com"]',
        "--set", "dashboard.securityHeaders.hsts=",
    )
    headers = _headers(conf)
    assert _directives(headers["Content-Security-Policy"])["connect-src"] == "'self' https://api.example.com"
    assert "Strict-Transport-Security" not in headers


@needs_helm
def test_csp_override_and_disable() -> None:
    conf = _nginx_conf("--set", "dashboard.securityHeaders.contentSecurityPolicy=default-src 'none'")
    assert _headers(conf)["Content-Security-Policy"] == "default-src 'none'"
    conf = _nginx_conf("--set", "dashboard.securityHeaders.enabled=false")
    assert "add_header" not in conf


@needs_helm
def test_no_location_drops_the_server_headers() -> None:
    """nginx only inherits server-level add_header into a location that sets
    none of its own, so no location may add a header."""
    code = [ln for ln in _nginx_conf().splitlines() if not ln.strip().startswith("#")]
    first = next(i for i, ln in enumerate(code) if re.match(r"\s*location\s", ln))
    assert any("add_header" in ln for ln in code[:first])
    assert not any("add_header" in ln for ln in code[first:])


def test_vercel_headers_match_the_chart_policy() -> None:
    config = json.loads(VERCEL.read_text())
    assert {"source": "/(.*)", "destination": "/index.html"} in config["rewrites"]
    headers = {h["key"]: h["value"] for block in config["headers"] for h in block["headers"]}
    assert headers["X-Frame-Options"] == "DENY"
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
    assert "includeSubDomains" in headers["Strict-Transport-Security"]
    csp = _directives(headers["Content-Security-Policy"])
    assert csp["connect-src"] == "'self' https://api.sessionfs.dev"
    assert csp["script-src"] == "'self'"
    assert csp["frame-ancestors"] == "'none'"
    if shutil.which("helm"):
        chart = _directives(_headers(_nginx_conf())["Content-Security-Policy"])
        # Same policy everywhere except where the API lives (and the hosted
        # dashboard is HTTPS-only, so it may upgrade requests).
        hosted = {k: v for k, v in csp.items() if k not in ("connect-src", "upgrade-insecure-requests")}
        assert hosted == {k: v for k, v in chart.items() if k != "connect-src"}
