"""Inject each page's canonical URL into Zensical's Markdown and llms-full.txt exports."""

from __future__ import annotations

import re

SITE_URL = "https://docs.narwhal-inference.com/"
H1_END = re.compile(r"</h1>", re.IGNORECASE)


def canonical_url(output: str) -> str:
    """Canonical HTML URL for a site-relative exported Markdown path."""
    normalized = output.replace("\\", "/").lstrip("/")
    if normalized == "index.md":
        return SITE_URL
    if normalized.endswith("/index.md"):
        return f"{SITE_URL}{normalized.removesuffix('index.md')}"
    if normalized.endswith(".md"):
        return f"{SITE_URL}{normalized.removesuffix('.md')}/"
    return f"{SITE_URL}{normalized}"


def preprocess(html: str, output: str) -> str:
    """Insert a canonical source URL paragraph directly after the first H1 heading."""
    url = canonical_url(output)
    marker = f"<p>Canonical URL: {url}</p>"
    if H1_END.search(html):
        return H1_END.sub(f"</h1>\n{marker}", html, count=1)
    return f"{marker}\n{html}"
