"""Tests for `tools/maintenance/app_bundle.py`."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import shutil
from pathlib import Path

import pytest

from tools.maintenance import app_bundle

ROOT = Path(__file__).resolve().parents[2]


def _sha512_integrity(payload: bytes) -> str:
    digest = hashlib.sha512(payload).digest()
    return "sha512-" + base64.b64encode(digest).decode("ascii")


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """Minimal checkout tree containing `NOTICE`, `app.mjs`, and `app/ui` metadata files."""
    ui = tmp_path / "src" / "narwhal" / "app" / "ui"
    ui.mkdir(parents=True)
    for name in ("package.json", "package-lock.json", "tsconfig.json", "build.mjs", "stub.mjs"):
        shutil.copy2(ROOT / "src" / "narwhal" / "app" / "ui" / name, ui / name)
    shutil.copy2(ROOT / "src" / "narwhal" / "app" / "app.mjs", tmp_path / "src/narwhal/app/app.mjs")
    shutil.copy2(ROOT / "NOTICE", tmp_path / "NOTICE")
    return tmp_path


def test_real_checkout_lockfile_and_notice_match():
    ui_dir = ROOT / "src" / "narwhal" / "app" / "ui"
    _, by_key = app_bundle.validate_lockfile(ui_dir)
    entries = app_bundle.parse_notice(ROOT / "NOTICE")
    resolved = app_bundle.resolve_notice_packages(entries, by_key, ROOT / "NOTICE")

    names = {(pkg.name, pkg.version) for pkg in resolved}
    assert ("ink", "8.0.0") in names
    assert ("react", "19.3.1") in names
    assert ("@alcalzone/ansi-tokenize", "0.3.2") in names
    assert ("string-width", "8.3.0") in names
    assert ("string-width", "9.0.0") in names
    assert len(resolved) == 38


def test_validate_lockfile_rejects_install_hooks_and_missing_sha512(checkout: Path):
    ui = checkout / "src" / "narwhal" / "app" / "ui"
    pkg_path = ui / "package.json"
    pkg_doc = json.loads(pkg_path.read_text())
    pkg_doc["scripts"]["postinstall"] = "echo nope"
    pkg_path.write_text(json.dumps(pkg_doc))

    with pytest.raises(ValueError, match="forbidden install hooks: postinstall"):
        app_bundle.validate_lockfile(ui)

    shutil.copy2(ROOT / "src" / "narwhal" / "app" / "ui" / "package.json", pkg_path)
    lock_path = ui / "package-lock.json"
    lock_doc = json.loads(lock_path.read_text())
    lock_doc["packages"]["node_modules/ink"]["integrity"] = "sha1-deadbeef"
    lock_path.write_text(json.dumps(lock_doc))

    with pytest.raises(ValueError, match="sha512- integrity"):
        app_bundle.validate_lockfile(ui)


def test_validate_lockfile_rejects_runtime_package_install_script(checkout: Path):
    ui = checkout / "src" / "narwhal" / "app" / "ui"
    lock_path = ui / "package-lock.json"
    lock_doc = json.loads(lock_path.read_text())
    lock_doc["packages"]["node_modules/ink"]["hasInstallScript"] = True
    lock_path.write_text(json.dumps(lock_doc))

    with pytest.raises(ValueError, match="runtime package node_modules/ink defines an install"):
        app_bundle.validate_lockfile(ui)


def test_bundled_from_metafile_resolves_scoped_and_nested_packages():
    integrity = _sha512_integrity(b"example")
    by_key = {
        "node_modules/@alcalzone/ansi-tokenize": app_bundle.BundledPackage(
            "@alcalzone/ansi-tokenize", "0.3.2", "MIT", "https://example/a.tgz", "aa" * 64
        ),
        "node_modules/@alcalzone/ansi-tokenize/node_modules/ansi-styles": app_bundle.BundledPackage(
            "ansi-styles", "6.2.3", "MIT", "https://example/b.tgz", "bb" * 64
        ),
        "node_modules/ansi-styles": app_bundle.BundledPackage(
            "ansi-styles", "7.0.0", "MIT", "https://example/c.tgz", "cc" * 64
        ),
        "node_modules/chalk": app_bundle.BundledPackage(
            "chalk",
            "6.0.1",
            "MIT",
            "https://example/d.tgz",
            app_bundle.decode_sha512_integrity(integrity, "chalk"),
        ),
    }
    metafile = {
        "inputs": {
            "src/index.tsx": {"bytes": 10},
            "node_modules/@alcalzone/ansi-tokenize/build/index.js": {"bytes": 20},
            "node_modules/@alcalzone/ansi-tokenize/node_modules/ansi-styles/index.js": {
                "bytes": 30
            },
            "node_modules/ansi-styles/index.js": {"bytes": 40},
            "node_modules/chalk/source/vendor/ansi-styles/index.js": {"bytes": 50},
        }
    }

    bundled = app_bundle.bundled_from_metafile(metafile, by_key)

    assert [(p.name, p.version) for p in bundled] == [
        ("@alcalzone/ansi-tokenize", "0.3.2"),
        ("ansi-styles", "6.2.3"),
        ("ansi-styles", "7.0.0"),
        ("chalk", "6.0.1"),
    ]


def test_notice_mismatch_is_caught(checkout: Path):
    notice = checkout / "NOTICE"
    lines = [line for line in notice.read_text().splitlines() if not line.startswith("ink 8.0.0 ")]
    notice.write_text("\n".join(lines) + "\n")
    _, by_key = app_bundle.validate_lockfile(checkout / "src" / "narwhal" / "app" / "ui")
    entries = app_bundle.parse_notice(notice)
    listed = app_bundle.resolve_notice_packages(entries, by_key, notice)

    assert ("ink", "8.0.0") not in {(p.name, p.version) for p in listed}

    notice.write_text(
        notice.read_text() + "unknown-pkg 1.0.0 (MIT) - https://www.npmjs.com/package/unknown-pkg\n"
    )
    with pytest.raises(
        ValueError, match=r"unknown-pkg 1\.0\.0, which is not in package-lock\.json"
    ):
        app_bundle.resolve_notice_packages(app_bundle.parse_notice(notice), by_key, notice)


def test_check_skips_cleanly_without_npm_unless_required(checkout: Path, monkeypatch, capsys):
    monkeypatch.setattr(app_bundle, "_find_node_and_npm", lambda: None)
    monkeypatch.delenv("NARWHAL_REQUIRE_TOOLS", raising=False)

    assert app_bundle.main(["--root", str(checkout), "check"]) == 0
    assert "skipping npm types/tests/rebuild" in capsys.readouterr().out

    monkeypatch.setenv("NARWHAL_REQUIRE_TOOLS", "helm,npm")
    assert app_bundle.main(["--root", str(checkout), "check"]) == 1
    assert "NARWHAL_REQUIRE_TOOLS includes npm" in capsys.readouterr().err


def test_sbom_enriches_spdx_document_idempotently(checkout: Path, tmp_path: Path):
    spdx = tmp_path / "distributions-sbom.spdx.json"
    spdx.write_text(
        json.dumps(
            {
                "spdxVersion": "SPDX-2.3",
                "dataLicense": "CC0-1.0",
                "SPDXID": "SPDXRef-DOCUMENT",
                "name": "narwhal-inference",
                "documentNamespace": "https://anchore.com/syft/dir/installed",
                "packages": [
                    {
                        "SPDXID": "SPDXRef-Package-python-narwhal-inference",
                        "name": "narwhal-inference",
                        "versionInfo": "0.68.0",
                    }
                ],
                "relationships": [
                    {
                        "spdxElementId": "SPDXRef-DOCUMENT",
                        "relationshipType": "DESCRIBES",
                        "relatedSpdxElement": "SPDXRef-Package-python-narwhal-inference",
                    }
                ],
            }
        )
    )

    assert app_bundle.main(["--root", str(checkout), "sbom", "--spdx", str(spdx)]) == 0
    first = json.loads(spdx.read_text())
    assert app_bundle.main(["--root", str(checkout), "sbom", "--spdx", str(spdx)]) == 0
    second = json.loads(spdx.read_text())

    assert first == second
    assert len(first["packages"]) == 1 + 38
    scoped = next(p for p in first["packages"] if p["name"] == "@alcalzone/ansi-tokenize")
    assert re.fullmatch(r"SPDXRef-[A-Za-z0-9.-]+", scoped["SPDXID"])
    assert scoped["versionInfo"] == "0.3.2"
    assert scoped["licenseDeclared"] == "MIT"
    assert scoped["filesAnalyzed"] is False
    assert len(scoped["checksums"][0]["checksumValue"]) == 128
    assert scoped["checksums"][0]["algorithm"] == "SHA512"
    assert scoped["externalRefs"] == [
        {
            "referenceCategory": "PACKAGE-MANAGER",
            "referenceType": "purl",
            "referenceLocator": "pkg:npm/%40alcalzone/ansi-tokenize@0.3.2",
        }
    ]
    assert {
        "spdxElementId": "SPDXRef-Package-python-narwhal-inference",
        "relationshipType": "CONTAINS",
        "relatedSpdxElement": scoped["SPDXID"],
    } in first["relationships"]
