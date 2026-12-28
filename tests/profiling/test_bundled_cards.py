"""Tests for the bundled profile card catalog and wheel packaging."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import tomllib
import zipfile
from collections.abc import Mapping
from importlib import resources
from pathlib import Path
from typing import Any

import pytest

from narwhal.contracts import PROFILE_CARD
from narwhal.redaction import REDACTED
from narwhal.simulation.cards import (
    CARD_SUFFIX,
    SLUG_PATTERN,
    BundledCard,
    bundled_card_paths,
    bundled_card_slugs,
    card_slug,
    list_bundled_cards,
    load_bundled_card,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
FILENAME_PARTS = re.compile(
    r"^([a-z0-9]+)-tp([1-9]\d*)-([a-z0-9]+)-([a-z0-9]+(?:-[a-z0-9]+)*)\.card\.json$"
)
URL_SCHEME = re.compile(r"\b[a-zA-Z][a-zA-Z0-9+.-]*://")
IPV4_CANDIDATE = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
IPV6_CANDIDATE = re.compile(r"(?<![\w:])(?:[0-9a-fA-F]{0,4}:){2,7}[0-9a-fA-F]{0,4}(?![\w:])")
GPU_UUID = re.compile(r"\bGPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4,})+\b")
PRIVATE_KEY = re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----")
API_TOKEN = re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")
MODEL_REPO = re.compile(r"^[A-Za-z0-9][\w.-]*(?:/[A-Za-z0-9][\w.-]*)?$")


@pytest.fixture(scope="module")
def bundled_catalog() -> tuple[BundledCard, ...]:
    """Verified bundled profile card catalog."""
    return list_bundled_cards()


def _normalized_model_slug(model: str) -> str:
    """Lowercase kebab-case slug derived from a public model identifier."""
    repo_name = model.rsplit("/", 1)[-1]
    return re.sub(r"[^a-z0-9]+", "-", repo_name.lower()).strip("-")


def _assert_zero_private_strings(node: Any, *, field_path: str = "") -> None:
    """Assert recursively that no string value leaks a URL, IP, UUID, secret, or path."""
    if isinstance(node, Mapping):
        for key, value in node.items():
            next_path = f"{field_path}.{key}" if field_path else str(key)
            _assert_zero_private_strings(value, field_path=next_path)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            _assert_zero_private_strings(value, field_path=f"{field_path}[{index}]")
    elif isinstance(node, str):
        assert not URL_SCHEME.search(node), f"URL in {field_path}: {node!r}"
        assert not GPU_UUID.search(node), f"GPU UUID in {field_path}: {node!r}"
        assert not PRIVATE_KEY.search(node), f"private key in {field_path}"
        assert not API_TOKEN.search(node), f"API token in {field_path}"
        assert REDACTED not in node, f"redaction placeholder in {field_path}"
        assert "\\" not in node, f"backslash path in {field_path}: {node!r}"
        for candidate in IPV4_CANDIDATE.findall(node):
            with pytest.raises(ipaddress.AddressValueError):
                ipaddress.IPv4Address(candidate)
        for candidate in IPV6_CANDIDATE.findall(node):
            with pytest.raises(ipaddress.AddressValueError):
                ipaddress.IPv6Address(candidate)
        if field_path == "environment.model":
            assert MODEL_REPO.fullmatch(node), f"invalid model identifier: {node!r}"
            assert not node.startswith(("/", "~", ".")), f"filesystem path in model: {node!r}"
        else:
            assert "/" not in node, f"filesystem path in {field_path}: {node!r}"


def test_bundled_catalog_is_nonempty_and_covers_qualification_shapes(
    bundled_catalog: tuple[BundledCard, ...],
):
    paths = bundled_card_paths()
    slugs = bundled_card_slugs()

    assert len(paths) >= 6
    assert len(paths) == len(slugs) == len(bundled_catalog)
    assert [item.slug for item in bundled_catalog] == list(slugs)
    assert [item.filename for item in bundled_catalog] == [path.name for path in paths]

    assert "b200-tp1-vllm-qwen4-35b-a3b-fp8" in slugs
    tp_sizes = {item.card.environment.tp_size for item in bundled_catalog}
    backends = {item.card.environment.backend for item in bundled_catalog}
    assert {1, 2, 4}.issubset(tp_sizes)
    assert len(backends) >= 2


def test_every_bundled_card_passes_verify_slug_and_redaction_checks(
    bundled_catalog: tuple[BundledCard, ...],
):
    resource_root = resources.files("narwhal.simulation.cards")
    resource_names = sorted(
        entry.name
        for entry in resource_root.iterdir()
        if entry.name not in ("__init__.py", "__pycache__")
        and not entry.name.endswith((".pyc", ".pyo"))
    )
    paths = bundled_card_paths()
    assert resource_names == [path.name for path in paths]

    for item, path in zip(bundled_catalog, paths, strict=True):
        assert SLUG_PATTERN.fullmatch(item.slug)
        assert path.name == f"{item.slug}{CARD_SUFFIX}"
        match = FILENAME_PARTS.fullmatch(path.name)
        assert match is not None, f"card filename does not match convention: {path.name}"
        gpu_token, tp_token, backend_token, model_slug = match.groups()

        raw_text = path.read_text(encoding="utf-8")
        assert not URL_SCHEME.search(raw_text)
        assert not GPU_UUID.search(raw_text)
        assert not PRIVATE_KEY.search(raw_text)
        assert not API_TOKEN.search(raw_text)
        assert REDACTED not in raw_text

        document = json.loads(raw_text)
        assert document["schema"] == "narwhal.profile-card"
        _assert_zero_private_strings(document)

        verified = item.card
        assert gpu_token in verified.environment.gpu_model.lower()
        assert int(tp_token) == verified.environment.tp_size
        assert backend_token == verified.environment.backend
        assert model_slug.startswith(_normalized_model_slug(verified.environment.model))

        summary = item.to_dict()
        assert summary["slug"] == item.slug
        assert summary["model"] == verified.environment.model
        assert summary["tp_size"] == verified.environment.tp_size
        assert PROFILE_CARD == "profile_card"

    first = bundled_catalog[0]
    assert load_bundled_card(first.slug) == first.card
    assert load_bundled_card(first.filename) == first.card


def test_catalog_rejects_empty_directory_bad_filenames_and_tampered_cards(tmp_path: Path):
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    with pytest.raises(ValueError, match="empty"):
        list_bundled_cards(root=empty_dir)
    with pytest.raises(ValueError, match="empty"):
        bundled_card_paths(root=empty_dir)

    bad_file_dir = tmp_path / "stray"
    bad_file_dir.mkdir()
    (bad_file_dir / "notes.txt").write_text("stray", encoding="utf-8")
    with pytest.raises(ValueError, match="unexpected file"):
        list_bundled_cards(root=bad_file_dir)

    bad_slug_dir = tmp_path / "bad_slug"
    bad_slug_dir.mkdir()
    source_card = bundled_card_paths()[0]
    shutil.copyfile(source_card, bad_slug_dir / "B200_Bad.card.json")
    with pytest.raises(ValueError, match="lowercase kebab-case"):
        list_bundled_cards(root=bad_slug_dir)

    tampered_dir = tmp_path / "tampered"
    tampered_dir.mkdir()
    tampered_doc = json.loads(source_card.read_text(encoding="utf-8"))
    tampered_doc["profile"]["tpot_intercept"] += 1e-4
    (tampered_dir / source_card.name).write_text(json.dumps(tampered_doc), encoding="utf-8")
    with pytest.raises(ValueError, match="tpot_intercept"):
        list_bundled_cards(root=tampered_dir)
    with pytest.raises(ValueError, match="tpot_intercept"):
        load_bundled_card(source_card.name, root=tampered_dir)


@pytest.mark.parametrize(
    "bad_slug",
    ["", "../outside", "dir/slug", "UPPERCASE-SLUG", "dots.in.slug"],
)
def test_card_slug_and_loader_reject_invalid_or_unknown_slugs(bad_slug: str):
    with pytest.raises(ValueError, match="slug"):
        card_slug(bad_slug)
    with pytest.raises(ValueError, match="slug"):
        load_bundled_card(bad_slug)

    with pytest.raises(ValueError, match="unknown bundled profile card"):
        load_bundled_card("b200-tp9-nonexistent-model")


def test_pyproject_manifest_and_built_wheel_package_every_bundled_card(
    bundled_catalog: tuple[BundledCard, ...],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from setuptools import build_meta

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    package_data = pyproject["tool"]["setuptools"]["package-data"]
    assert package_data.get("narwhal.simulation.cards") == ["*.card.json"]

    manifest_text = (REPO_ROOT / "MANIFEST.in").read_text(encoding="utf-8")
    assert "recursive-include src/narwhal/simulation/cards *.card.json" in manifest_text

    staged = tmp_path / "checkout"
    (staged / "src" / "narwhal").mkdir(parents=True)
    for top_file in (
        "pyproject.toml",
        "MANIFEST.in",
        "README.md",
        "CHANGELOG.md",
        "LICENSE",
        "NOTICE",
    ):
        os.link(REPO_ROOT / top_file, staged / top_file)
    for pkg_file in ("__init__.py", "py.typed", "fleet.example.json"):
        os.link(REPO_ROOT / "src" / "narwhal" / pkg_file, staged / "src" / "narwhal" / pkg_file)
    shutil.copytree(
        REPO_ROOT / "src" / "narwhal" / "simulation",
        staged / "src" / "narwhal" / "simulation",
        copy_function=os.link,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )

    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    monkeypatch.chdir(staged)
    wheel_name = build_meta.build_wheel(str(dist_dir))
    wheel_path = dist_dir / wheel_name
    assert wheel_path.is_file()

    expected = {path.name: path.read_bytes() for path in bundled_card_paths()}
    with zipfile.ZipFile(wheel_path) as archive:
        archived_cards = {
            Path(member).name: archive.read(member)
            for member in archive.namelist()
            if member.startswith("narwhal/simulation/cards/") and member.endswith(CARD_SUFFIX)
        }
        assert archived_cards == expected
        compressed_bytes = sum(
            info.compress_size
            for info in archive.infolist()
            if info.filename.startswith("narwhal/simulation/cards/")
            and info.filename.endswith(CARD_SUFFIX)
        )
        assert compressed_bytes <= 200 * 1024
        assert "narwhal/simulation/cards/__init__.py" in archive.namelist()

        zip_cards_root = zipfile.Path(archive, "narwhal/simulation/cards/")
        assert bundled_card_slugs(root=zip_cards_root) == bundled_card_slugs()
        first = bundled_catalog[0]
        assert load_bundled_card(first.slug, root=zip_cards_root) == first.card

    import tarfile

    sdist_name = build_meta.build_sdist(str(dist_dir))
    sdist_path = dist_dir / sdist_name
    assert sdist_path.is_file()
    with tarfile.open(sdist_path, "r:gz") as tar:
        sdist_cards = {
            Path(member.name).name
            for member in tar.getmembers()
            if "/src/narwhal/simulation/cards/" in f"/{member.name}"
            and member.name.endswith(CARD_SUFFIX)
        }
    assert sdist_cards == set(expected)
