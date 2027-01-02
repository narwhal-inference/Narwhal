"""Build, verify, and record SPDX SBOM entries for the bundled Ink terminal app."""

from __future__ import annotations

import argparse
import base64
import binascii
import contextlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
OLDEST_NODE = 22
INSTALL_HOOKS = frozenset(
    {
        "preinstall",
        "install",
        "postinstall",
        "prepublish",
        "preprepare",
        "prepare",
        "postprepare",
    }
)
NOTICE_HEADING = "Bundled JavaScript packages"
NOTICE_LINE = re.compile(
    r"^(?P<name>@?[a-z0-9._-]+(?:/[a-z0-9._-]+)?)\s+"
    r"(?P<version>\S+)\s+"
    r"\((?P<license>[^)]+)\)\s+-\s+"
    r"(?P<url>https://\S+)$"
)
UI_FILES = ("package.json", "package-lock.json", "tsconfig.json", "build.mjs", "stub.mjs")
UI_DIRS = ("src", "test")
NPM_CI = ("ci", "--ignore-scripts", "--no-audit", "--no-fund")


@dataclass(frozen=True, order=True)
class BundledPackage:
    """Metadata for one third-party npm package bundled into `app.mjs`."""

    name: str
    version: str
    license: str
    resolved: str
    sha512_hex: str

    @property
    def purl(self) -> str:
        """Package URL (`pkg:npm/...`) for this npm package version."""
        encoded = f"%40{self.name[1:]}" if self.name.startswith("@") else self.name
        return f"pkg:npm/{encoded}@{self.version}"

    @property
    def spdx_id(self) -> str:
        """Valid SPDX element identifier (`SPDXRef-...`) for this package version."""
        slug = re.sub(r"[^A-Za-z0-9.-]+", "-", f"{self.name}-{self.version}").strip("-")
        return f"SPDXRef-Package-npm-{slug}"

    @property
    def spdx_license(self) -> str:
        """Normalized SPDX license expression string."""
        text = self.license.strip()
        if text.startswith("(") and text.endswith(")"):
            return text[1:-1].strip()
        return text


@dataclass(frozen=True, order=True)
class NoticeEntry:
    """JavaScript package row parsed from the `NOTICE` file."""

    name: str
    version: str
    license: str
    url: str


def decode_sha512_integrity(integrity: object, label: str) -> str:
    """Lowercase SHA-512 hex digest decoded from a `sha512-<base64>` lockfile string."""
    if not isinstance(integrity, str) or not integrity.startswith("sha512-"):
        raise ValueError(f"{label} must carry a sha512- integrity digest in package-lock.json")
    encoded = integrity.removeprefix("sha512-").strip()
    try:
        digest = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"{label} has invalid base64 in sha512- integrity: {exc}") from None
    if len(digest) != 64:
        raise ValueError(f"{label} sha512- integrity decoded to {len(digest)} bytes, expected 64")
    return digest.hex()


def validate_lockfile(ui_dir: Path) -> tuple[dict[str, Any], dict[str, BundledPackage]]:
    """Validate `package.json` and `package-lock.json` and return locked package metadata."""
    package_path = ui_dir / "package.json"
    lock_path = ui_dir / "package-lock.json"
    pkg_doc = json.loads(package_path.read_text(encoding="utf-8"))
    scripts = pkg_doc.get("scripts")
    if isinstance(scripts, Mapping):
        hooks = sorted(INSTALL_HOOKS & set(scripts))
        if hooks:
            raise ValueError(f"{package_path} defines forbidden install hooks: {', '.join(hooks)}")
    lock_doc = json.loads(lock_path.read_text(encoding="utf-8"))
    if lock_doc.get("lockfileVersion") != 3 or not isinstance(lock_doc.get("packages"), Mapping):
        raise ValueError(f"{lock_path} must be an npm lockfileVersion 3 document")
    packages: Mapping[str, Any] = lock_doc["packages"]
    if len(packages) <= 1:
        raise ValueError(f"{lock_path} lists no locked packages")
    by_key: dict[str, BundledPackage] = {}
    for key, raw in packages.items():
        if key == "":
            if isinstance(raw, Mapping):
                root_scripts = raw.get("scripts")
                if isinstance(root_scripts, Mapping) and (INSTALL_HOOKS & set(root_scripts)):
                    raise ValueError(f"{lock_path} root entry defines forbidden install hooks")
            continue
        if not isinstance(raw, Mapping):
            raise ValueError(f"{lock_path}: {key} must be an object")
        if not key.startswith("node_modules/"):
            raise ValueError(f"{lock_path}: {key} is outside node_modules/")
        if not raw.get("dev") and not raw.get("devOptional") and raw.get("hasInstallScript"):
            raise ValueError(f"{lock_path}: runtime package {key} defines an install script")
        version = str(raw.get("version") or "").strip()
        license_id = str(raw.get("license") or "").strip()
        if not version:
            raise ValueError(f"{lock_path}: {key} is missing version")
        if not license_id:
            raise ValueError(f"{lock_path}: {key} is missing license")
        sha512_hex = decode_sha512_integrity(raw.get("integrity"), f"{lock_path}: {key}")
        name = key.rsplit("node_modules/", 1)[1]
        resolved = str(raw.get("resolved") or "").strip()
        by_key[key] = BundledPackage(
            name=name,
            version=version,
            license=license_id,
            resolved=resolved,
            sha512_hex=sha512_hex,
        )
    return lock_doc, by_key


def parse_notice(notice_path: Path) -> list[NoticeEntry]:
    """JavaScript package entries listed under `Bundled JavaScript packages` in `NOTICE`."""
    lines = notice_path.read_text(encoding="utf-8").splitlines()
    if NOTICE_HEADING not in lines:
        raise ValueError(f"{notice_path} is missing the '{NOTICE_HEADING}' section")
    start = lines.index(NOTICE_HEADING) + 1
    entries: list[NoticeEntry] = []
    for raw in lines[start:]:
        line = raw.strip()
        if not line or line.endswith(":"):
            continue
        matched = NOTICE_LINE.fullmatch(line)
        if matched is None:
            raise ValueError(f"{notice_path}: malformed bundled JavaScript entry: {line!r}")
        entries.append(
            NoticeEntry(
                name=matched["name"],
                version=matched["version"],
                license=matched["license"],
                url=matched["url"],
            )
        )
    if not entries:
        raise ValueError(f"{notice_path} lists no packages under '{NOTICE_HEADING}'")
    return entries


def resolve_notice_packages(
    entries: Sequence[NoticeEntry], by_key: Mapping[str, BundledPackage], notice_path: Path
) -> list[BundledPackage]:
    """Match `NOTICE` entries against validated `package-lock.json` package records."""
    by_pair: dict[tuple[str, str], BundledPackage] = {
        (pkg.name, pkg.version): pkg for pkg in by_key.values()
    }
    resolved: list[BundledPackage] = []
    seen: set[tuple[str, str]] = set()
    for entry in entries:
        pair = (entry.name, entry.version)
        if pair in seen:
            raise ValueError(f"{notice_path} lists duplicate package {entry.name} {entry.version}")
        seen.add(pair)
        found = by_pair.get(pair)
        if found is None:
            raise ValueError(
                f"{notice_path} lists {entry.name} {entry.version}, "
                "which is not in package-lock.json"
            )
        if found.license != entry.license:
            raise ValueError(
                f"{notice_path} lists license {entry.license!r} for {entry.name} {entry.version}, "
                f"expected {found.license!r}"
            )
        resolved.append(found)
    return sorted(resolved)


def bundled_from_metafile(
    metafile: Mapping[str, Any], by_key: Mapping[str, BundledPackage]
) -> list[BundledPackage]:
    """Distinct third-party runtime npm packages referenced in esbuild's `metafile.inputs`."""
    inputs = metafile.get("inputs")
    if not isinstance(inputs, Mapping) or not inputs:
        raise ValueError("esbuild metafile contains no inputs")
    found: dict[tuple[str, str], BundledPackage] = {}
    for raw_path in inputs:
        normalized = str(raw_path).replace("\\", "/")
        if "node_modules/" not in normalized:
            continue
        idx = normalized.index("node_modules/")
        rel = normalized[idx:]
        parts = rel.split("/")
        best: str | None = None
        pos = 0
        while pos < len(parts):
            if parts[pos] == "node_modules" and pos + 1 < len(parts):
                if parts[pos + 1].startswith("@") and pos + 2 < len(parts):
                    candidate = "/".join(parts[: pos + 3])
                    pos += 3
                else:
                    candidate = "/".join(parts[: pos + 2])
                    pos += 2
                if candidate in by_key:
                    best = candidate
            else:
                pos += 1
        if best is None:
            raise ValueError(f"bundled input {raw_path!r} matches no package in package-lock.json")
        pkg = by_key[best]
        found[(pkg.name, pkg.version)] = pkg
    return sorted(found.values())


def _find_node_and_npm() -> tuple[str, str] | None:
    npm = shutil.which("npm")
    node = shutil.which("node")
    if not npm or not node:
        return None
    try:
        out = subprocess.run(
            [node, "-p", "process.versions.node"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        ).stdout.strip()
        major = int(out.split(".", 1)[0])
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if major < OLDEST_NODE:
        return None
    return node, npm


def _run_tool(argv: Sequence[str], *, cwd: Path, env: Mapping[str, str] | None = None) -> None:
    completed = subprocess.run(
        list(argv),
        cwd=cwd,
        env=None if env is None else dict(env),
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        joined = " ".join(argv)
        raise RuntimeError(f"command failed ({completed.returncode}): {joined}\n{detail}".strip())


@contextlib.contextmanager
def _prepared_ui(ui_dir: Path, npm: str) -> Iterator[Path]:
    has_modules = (ui_dir / "node_modules").is_dir()
    if has_modules:
        had_build = (ui_dir / "build").exists()
        try:
            yield ui_dir
        finally:
            if not had_build:
                shutil.rmtree(ui_dir / "build", ignore_errors=True)
        return
    with tempfile.TemporaryDirectory(prefix="narwhal-app-ui-") as scratch:
        work = Path(scratch) / "ui"
        work.mkdir(parents=True, exist_ok=True)
        for filename in UI_FILES:
            shutil.copy2(ui_dir / filename, work / filename)
        for dirname in UI_DIRS:
            shutil.copytree(ui_dir / dirname, work / dirname)
        _run_tool([npm, *NPM_CI], cwd=work)
        yield work


def _test_env(root: Path) -> dict[str, str]:
    env = dict(os.environ)
    src = str(root / "src")
    added = False
    if src not in sys.path:
        sys.path.insert(0, src)
        added = True
    try:
        from narwhal.app import look
        from narwhal.dev import watch

        rng = random.Random(1)
        series: list[list[float | None]] = [
            [],
            [None],
            [0.0, 0.0],
            [5.0],
            [1.0, 100.0],
            [1.0, 2.0, 90.0],
            [0.0, 0.0, 0.0, 0.0, 7.0],
            [*([3.0] * 9), 400.0],
        ]
        series += [
            [rng.choice([None, rng.random() * 10 ** rng.randint(-3, 3)]) for _ in range(size)]
            for size in range(3, 60)
        ]
        cases = [
            {"values": values, "slo": slo, "ticks": watch.trend(values, slo=slo)}
            for values in series
            for slo in (None, 0.5, 40)
        ]
        env["SPARKLINE_CASES"] = json.dumps(cases)
        described_look = look.describe(ascii_only=False)
        env["SPLASH_ART"] = json.dumps(described_look["splash"])
        env["HERO_ART"] = json.dumps(described_look["hero"])
    except Exception:
        pass
    finally:
        if added and src in sys.path:
            sys.path.remove(src)
    return env


def build_bundle(root: Path = ROOT) -> Path:
    """Install UI dependencies when absent and build `src/narwhal/app/app.mjs`."""
    ui_dir = root / "src" / "narwhal" / "app" / "ui"
    app_mjs = root / "src" / "narwhal" / "app" / "app.mjs"
    validate_lockfile(ui_dir)
    tools = _find_node_and_npm()
    if tools is None:
        raise RuntimeError(f"building {app_mjs} requires Node.js {OLDEST_NODE}+ and npm on PATH")
    node, npm = tools
    with _prepared_ui(ui_dir, npm) as work:
        _run_tool([node, "build.mjs", "--outfile", str(app_mjs)], cwd=work)
    return app_mjs


def check_bundle(root: Path = ROOT, *, require_npm: bool = False) -> int:
    """Verify the UI lockfile, TypeScript types, tests, bundle determinism, and `NOTICE`."""
    ui_dir = root / "src" / "narwhal" / "app" / "ui"
    app_mjs = root / "src" / "narwhal" / "app" / "app.mjs"
    notice_path = root / "NOTICE"
    _, by_key = validate_lockfile(ui_dir)
    notice_entries = parse_notice(notice_path)
    listed = resolve_notice_packages(notice_entries, by_key, notice_path)
    if not app_mjs.is_file() or app_mjs.stat().st_size == 0:
        raise ValueError(
            f"{app_mjs} is missing or empty; run tools/maintenance/app_bundle.py build"
        )

    required_tools = {
        item.strip()
        for item in os.environ.get("NARWHAL_REQUIRE_TOOLS", "").split(",")
        if item.strip()
    }
    tools = _find_node_and_npm()
    if tools is None:
        if require_npm or "npm" in required_tools:
            raise RuntimeError(
                f"Node.js {OLDEST_NODE}+ and npm are required (NARWHAL_REQUIRE_TOOLS includes npm)"
            )
        print(
            f"app_bundle: validated lockfile and NOTICE ({len(listed)} packages); "
            f"skipping npm types/tests/rebuild because Node.js {OLDEST_NODE}+ or npm is absent"
        )
        return 0

    node, npm = tools
    test_env = _test_env(root)
    with (
        _prepared_ui(ui_dir, npm) as work,
        tempfile.TemporaryDirectory(prefix="narwhal-app-verify-") as verify_dir,
    ):
        _run_tool([npm, "run", "types"], cwd=work, env=test_env)
        _run_tool([npm, "test"], cwd=work, env=test_env)
        verify = Path(verify_dir)
        first_out, first_meta = verify / "first.mjs", verify / "first.meta.json"
        second_out, second_meta = verify / "second.mjs", verify / "second.meta.json"
        _run_tool(
            [node, "build.mjs", "--outfile", str(first_out), "--metafile", str(first_meta)],
            cwd=work,
        )
        _run_tool(
            [node, "build.mjs", "--outfile", str(second_out), "--metafile", str(second_meta)],
            cwd=work,
        )
        first_bytes = first_out.read_bytes()
        if first_bytes != second_out.read_bytes():
            raise ValueError("esbuild output was not byte-for-byte deterministic across two builds")
        if first_bytes != app_mjs.read_bytes():
            raise ValueError(
                f"{app_mjs} does not match the current UI sources; "
                "rebuild it with python tools/maintenance/app_bundle.py build"
            )
        meta_doc = json.loads(first_meta.read_text(encoding="utf-8"))
        bundled = bundled_from_metafile(meta_doc, by_key)
        bundled_triples = {(p.name, p.version, p.license) for p in bundled}
        listed_triples = {(p.name, p.version, p.license) for p in listed}
        missing = sorted(bundled_triples - listed_triples)
        extra = sorted(listed_triples - bundled_triples)
        if missing or extra:
            parts: list[str] = []
            if missing:
                formatted = ", ".join(f"{n} {v} ({lic})" for n, v, lic in missing)
                parts.append(f"missing from {notice_path}: {formatted}")
            if extra:
                formatted = ", ".join(f"{n} {v} ({lic})" for n, v, lic in extra)
                parts.append(f"listed in {notice_path} but not bundled: {formatted}")
            raise ValueError("; ".join(parts))
    print(
        f"app_bundle: verified types, tests, deterministic app.mjs, and {len(listed)} NOTICE rows"
    )
    return 0


def _spdx_parent_id(document: Mapping[str, Any]) -> str:
    packages = document.get("packages")
    if isinstance(packages, list):
        for pkg in packages:
            if isinstance(pkg, Mapping) and pkg.get("name") == "narwhal-inference":
                spdx_id = pkg.get("SPDXID")
                if isinstance(spdx_id, str) and spdx_id:
                    return spdx_id
    relationships = document.get("relationships")
    doc_id = str(document.get("SPDXID") or "SPDXRef-DOCUMENT")
    if isinstance(relationships, list):
        for rel in relationships:
            if (
                isinstance(rel, Mapping)
                and rel.get("spdxElementId") == doc_id
                and rel.get("relationshipType") == "DESCRIBES"
            ):
                target = rel.get("relatedSpdxElement")
                if isinstance(target, str) and target:
                    return target
    return doc_id


def enrich_spdx_sbom(spdx_path: Path, *, root: Path = ROOT) -> list[BundledPackage]:
    """Ensure every bundled npm package from `app.mjs` is recorded in SPDX 2.3 `spdx_path`."""
    ui_dir = root / "src" / "narwhal" / "app" / "ui"
    notice_path = root / "NOTICE"
    _, by_key = validate_lockfile(ui_dir)
    bundled = resolve_notice_packages(parse_notice(notice_path), by_key, notice_path)
    document = json.loads(spdx_path.read_text(encoding="utf-8"))
    if not isinstance(document, dict) or not str(document.get("spdxVersion", "")).startswith(
        "SPDX-2."
    ):
        raise ValueError(f"{spdx_path} is not an SPDX 2.x JSON document")
    packages = document.setdefault("packages", [])
    relationships = document.setdefault("relationships", [])
    if not isinstance(packages, list) or not isinstance(relationships, list):
        raise ValueError(f"{spdx_path} packages and relationships must be JSON arrays")

    parent_id = _spdx_parent_id(document)
    existing_by_id = {
        str(pkg.get("SPDXID")): idx
        for idx, pkg in enumerate(packages)
        if isinstance(pkg, Mapping) and pkg.get("SPDXID")
    }
    existing_rels = {
        (
            str(rel.get("spdxElementId")),
            str(rel.get("relationshipType")),
            str(rel.get("relatedSpdxElement")),
        )
        for rel in relationships
        if isinstance(rel, Mapping)
    }

    for pkg in bundled:
        entry = {
            "SPDXID": pkg.spdx_id,
            "name": pkg.name,
            "versionInfo": pkg.version,
            "downloadLocation": pkg.resolved or "NOASSERTION",
            "filesAnalyzed": False,
            "licenseConcluded": pkg.spdx_license,
            "licenseDeclared": pkg.spdx_license,
            "copyrightText": "NOASSERTION",
            "checksums": [{"algorithm": "SHA512", "checksumValue": pkg.sha512_hex}],
            "externalRefs": [
                {
                    "referenceCategory": "PACKAGE-MANAGER",
                    "referenceType": "purl",
                    "referenceLocator": pkg.purl,
                }
            ],
        }
        if pkg.spdx_id in existing_by_id:
            packages[existing_by_id[pkg.spdx_id]] = entry
        else:
            existing_by_id[pkg.spdx_id] = len(packages)
            packages.append(entry)
        rel_triple = (parent_id, "CONTAINS", pkg.spdx_id)
        if rel_triple not in existing_rels:
            relationships.append(
                {
                    "spdxElementId": parent_id,
                    "relationshipType": "CONTAINS",
                    "relatedSpdxElement": pkg.spdx_id,
                }
            )
            existing_rels.add(rel_triple)

    spdx_path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    return bundled


def build_parser() -> argparse.ArgumentParser:
    """Argument parser for `tools/maintenance/app_bundle.py`."""
    parser = argparse.ArgumentParser(
        description="Build, verify, and record SPDX SBOM entries for src/narwhal/app/app.mjs."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=ROOT,
        help="repository checkout root (default: %(default)s)",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("build", help="Rebuild deterministic src/narwhal/app/app.mjs")
    check = sub.add_parser(
        "check",
        help="Verify UI lockfile, TypeScript types, tests, bundle determinism, and NOTICE",
    )
    check.add_argument(
        "--require-npm",
        action="store_true",
        help="fail instead of skipping when Node.js 22+ or npm is missing",
    )
    sbom = sub.add_parser(
        "sbom",
        help="Add bundled JavaScript packages from app.mjs to an SPDX 2.3 JSON SBOM",
    )
    sbom.add_argument(
        "--spdx",
        type=Path,
        required=True,
        metavar="FILE",
        help="existing SPDX 2.3 JSON file to enrich in place",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run `build`, `check`, or `sbom` and return an exit status."""
    args = build_parser().parse_args(argv)
    root = args.root.resolve()
    try:
        if args.command == "build":
            written = build_bundle(root)
            print(f"app_bundle: wrote {written}")
            return 0
        if args.command == "check":
            return check_bundle(root, require_npm=bool(args.require_npm))
        enriched = enrich_spdx_sbom(args.spdx, root=root)
        print(f"app_bundle: recorded {len(enriched)} bundled npm packages in {args.spdx}")
        return 0
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        print(f"app_bundle: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
