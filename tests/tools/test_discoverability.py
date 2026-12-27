"""Tests for machine-readable documentation, crawler directives, and structured metadata."""

from __future__ import annotations

import fnmatch
import json
import re
import tomllib
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs"
MKDOCS = ROOT / "mkdocs.yml"
OVERRIDES = ROOT / "overrides" / "main.html"
CITATION = ROOT / "CITATION.cff"
PYPROJECT = ROOT / "pyproject.toml"


def _load_mkdocs() -> dict[str, Any]:
    data = yaml.safe_load(MKDOCS.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _llmstxt_config() -> dict[str, Any]:
    config = _load_mkdocs()
    for plugin in config["plugins"]:
        if isinstance(plugin, dict) and "llmstxt" in plugin:
            settings = plugin["llmstxt"]
            assert isinstance(settings, dict)
            return settings
    raise AssertionError("llmstxt plugin not found in mkdocs.yml")


def _nav_pages(items: list[Any]) -> list[str]:
    pages: list[str] = []
    for item in items:
        if isinstance(item, str):
            pages.append(item)
        elif isinstance(item, dict):
            for value in item.values():
                if isinstance(value, str):
                    pages.append(value)
                elif isinstance(value, list):
                    pages.extend(_nav_pages(value))
    return pages


def _section_patterns(sections: dict[str, list[Any]]) -> list[str]:
    patterns: list[str] = []
    for entries in sections.values():
        for entry in entries:
            if isinstance(entry, str):
                patterns.append(entry)
            elif isinstance(entry, dict) and len(entry) == 1:
                patterns.append(next(iter(entry)))
            else:
                raise AssertionError(f"Unsupported llmstxt section entry: {entry!r}")
    return patterns


def test_docs_robots_txt_allows_crawlers_and_declares_sitemap() -> None:
    robots = DOCS / "robots.txt"
    assert robots.is_file()
    raw_lines = robots.read_text(encoding="utf-8").splitlines()
    lines = [line.strip() for line in raw_lines if line.strip()]
    assert "User-agent: *" in lines
    assert "Allow: /" in lines
    assert "Sitemap: https://docs.narwhal-inference.com/sitemap.xml" in lines


def test_llmstxt_config_is_curated_complete_and_builds_full_output() -> None:
    settings = _llmstxt_config()
    assert settings["full_output"] == "llms-full.txt"
    assert settings["preprocess"] == "overrides/llmstxt_preprocess.py"
    assert (ROOT / settings["preprocess"]).is_file()

    description = settings["markdown_description"]
    assert isinstance(description, str)
    assert description.strip()
    for expected in (
        "https://narwhal-inference.com/",
        "https://narwhal-inference.com/faq",
        "https://github.com/narwhal-inference/Narwhal",
        "https://pypi.org/project/narwhal-inference/",
        "https://docs.narwhal-inference.com/llms-full.txt",
        "Apache 2.0",
    ):
        assert expected in description

    sections = settings["sections"]
    section_names = list(sections)
    assert section_names[0] == "Get started"
    assert section_names[1] == "Concepts"
    assert section_names[-1] == "Optional"

    patterns = _section_patterns(sections)
    for pattern in patterns:
        if "*" not in pattern:
            assert (DOCS / pattern).is_file(), f"Missing doc page in llmstxt.sections: {pattern}"

    nav_pages = _nav_pages(_load_mkdocs()["nav"])
    uncovered = [
        page for page in nav_pages if not any(fnmatch.fnmatch(page, pat) for pat in patterns)
    ]
    assert not uncovered, f"nav pages missing from llmstxt.sections: {uncovered}"


def test_overrides_main_emits_valid_homepage_json_ld() -> None:
    template = OVERRIDES.read_text(encoding="utf-8")
    match = re.search(
        r'<script type="application/ld\+json">\s*(.*?)\s*</script>',
        template,
        flags=re.S,
    )
    assert match is not None, "Missing JSON-LD script block in overrides/main.html"
    payload = json.loads(match.group(1))
    assert payload["@context"] == "https://schema.org"
    graph = payload["@graph"]
    assert isinstance(graph, list)
    assert len(graph) == 2

    by_id = {node["@id"]: node for node in graph}
    assert "https://docs.narwhal-inference.com/#website" in by_id
    software = by_id["https://narwhal-inference.com/#software"]
    assert set(software["@type"]) == {"SoftwareApplication", "SoftwareSourceCode"}
    assert software["codeRepository"] == "https://github.com/narwhal-inference/Narwhal"
    assert software["downloadUrl"] == "https://pypi.org/project/narwhal-inference/"
    assert software["license"] == "https://www.apache.org/licenses/LICENSE-2.0"
    assert "softwareVersion" not in software


def test_citation_cff_has_enriched_metadata_and_synced_version() -> None:
    citation = yaml.safe_load(CITATION.read_text(encoding="utf-8"))
    pyproject = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    assert citation["title"] == "Narwhal"
    assert citation["version"] == pyproject["project"]["version"]
    assert citation["repository-artifact"] == "https://pypi.org/project/narwhal-inference/"
    abstract = citation.get("abstract")
    assert isinstance(abstract, str)
    assert len(abstract) >= 40
    keywords = set(citation.get("keywords", []))
    assert {"llm-inference", "disaggregated-inference", "vllm", "kubernetes"} <= keywords


def test_llmstxt_preprocess_injects_canonical_urls() -> None:
    import importlib.util

    script = ROOT / "overrides" / "llmstxt_preprocess.py"
    spec = importlib.util.spec_from_file_location("llmstxt_preprocess", script)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module.canonical_url("index.md") == "https://docs.narwhal-inference.com/"
    assert (
        module.canonical_url("concepts/role-control/index.md")
        == "https://docs.narwhal-inference.com/concepts/role-control/"
    )
    assert (
        module.canonical_url("concepts/role-control.md")
        == "https://docs.narwhal-inference.com/concepts/role-control/"
    )
    rendered = module.preprocess("<h1>Role control</h1><p>Body</p>", "concepts/role-control.md")
    assert (
        "</h1>\n<p>Canonical URL: https://docs.narwhal-inference.com/concepts/role-control/</p>"
        in rendered
    )


def test_technical_faq_is_wired_into_nav_llmstxt_and_entry_pages() -> None:
    faq = DOCS / "concepts" / "faq.md"
    assert faq.is_file()
    nav_pages = _nav_pages(_load_mkdocs()["nav"])
    assert "concepts/faq.md" in nav_pages
    patterns = _section_patterns(_llmstxt_config()["sections"])
    assert "concepts/faq.md" in patterns
    assert "(concepts/faq.md)" in (DOCS / "index.md").read_text(encoding="utf-8")
    assert "(faq.md)" in (DOCS / "concepts" / "index.md").read_text(encoding="utf-8")
