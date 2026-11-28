#!/usr/bin/env python3
"""Scan a tree for secret-shaped strings and real-looking personal data.

Reports `file:line: rule` only. It never prints the matched text. Exit 1 on findings.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

SKIP_DIRS = {
    ".git",
    ".venv",
    "__pycache__",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
    "node_modules",
    ".hypothesis",
}
MAX_BYTES = 2_000_000
BEGIN = "-----" + "BEGIN"
ALLOW_MARKER = "secret-scan: " + "allow"  # a line carrying this marker is skipped (deliberate test data)

SECRET_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("openai-style key (sk-)", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("github token (ghp_/gho_/ghu_/ghs_/ghr_)", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}")),
    ("github fine-grained token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{30,}")),
    ("aws access key id (AKIA)", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("slack token (xox)", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("private key block", re.compile(re.escape(BEGIN) + r"[A-Z ]*(?:PRIVATE KEY|CERTIFICATE)")),
    (
        "hard-coded credential assignment",
        re.compile(r"(?i)\b(?:api[_-]?key|secret|token|passwd|password)\b\s*[:=]\s*['\"][A-Za-z0-9/+_=-]{16,}['\"]"),
    ),
]

EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})")
PHONE = re.compile(r"(?<![\d.])(?:\+\d{1,3}[\s.-]?)?\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}(?![\d-])")
ALLOWED_EMAIL_TLDS = {"example", "test", "invalid", "localhost"}
ALLOWED_EMAIL_DOMAINS = {"example.com", "example.org", "example.net"}


def email_allowed(domain: str) -> bool:
    domain = domain.lower()
    labels = domain.split(".")
    return (
        domain in ALLOWED_EMAIL_DOMAINS
        or labels[-1] in ALLOWED_EMAIL_TLDS
        or any(label.startswith("example") for label in labels)
        or domain.endswith((".example.com", ".example.org", ".example.net"))
    )


def phone_allowed(text: str) -> bool:
    digits = re.sub(r"\D", "", text)
    national = digits[-10:]
    return "555" in (national[:3], national[3:6])


def scan_text(text: str) -> list[tuple[int, str]]:
    findings: list[tuple[int, str]] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if ALLOW_MARKER in line:
            continue
        for rule, pattern in SECRET_RULES:
            if pattern.search(line):
                findings.append((number, rule))
        for match in EMAIL.finditer(line):
            if not email_allowed(match.group(1)):
                findings.append((number, "real-looking email address"))
        for match in PHONE.finditer(line):
            if not phone_allowed(match.group(0)):
                findings.append((number, "real-looking phone number"))
    return findings


def iter_files(root: Path):  # type: ignore[no-untyped-def]
    for path in sorted(root.rglob("*")):
        if any(part in SKIP_DIRS for part in path.relative_to(root).parts):
            continue
        if path.is_file() and not path.is_symlink():
            yield path


def scan_tree(root: Path) -> list[tuple[str, int, str]]:
    results: list[tuple[str, int, str]] = []
    for path in iter_files(root):
        try:
            if path.stat().st_size > MAX_BYTES:
                continue
            data = path.read_bytes()
        except OSError:
            continue
        if b"\x00" in data[:8192]:
            continue
        rel = str(path.relative_to(root))
        for number, rule in scan_text(data.decode("utf-8", errors="replace")):
            results.append((rel, number, rule))
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    args = parser.parse_args()
    findings = scan_tree(args.root.resolve())
    for rel, number, rule in findings:
        print(f"{rel}:{number}: {rule}")
    if findings:
        print(f"secret scan: {len(findings)} finding(s); matched text is deliberately not shown", file=sys.stderr)
        return 1
    print("secret scan: clean")
    return 0


if __name__ == "__main__":
    sys.exit(main())
