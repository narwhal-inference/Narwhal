"""Download of the pinned Prometheus Operator CRDs and their schemas for kubeconform."""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import yaml

DESCRIPTION = (
    "Write the kubeconform schema of each served CRD version of the pinned Prometheus Operator "
    "release. make chart-check validates the monitors of the chart against the schemas. Download "
    "the CRDs of the release, check them against the pinned SHA-256 and write each schema to "
    "<directory>/<group>/<kind>_<version>.json. Reuse a download in the directory when its "
    "SHA-256 equals the pinned one. Each schema refuses a field that the CRD does not name."
)

VERSION = "v0.95.2"
URL = (
    "https://github.com/prometheus-operator/prometheus-operator/releases/download/"
    f"{VERSION}/stripped-down-crds.yaml"
)
SHA256 = "ab6e3f856ea951a34c16911eb4ea42e898046843159164d72cfd3880b358670a"
BUNDLE = f"prometheus-operator-{VERSION}-crds.yaml"


class Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):  # type: ignore[misc]
    """YAML safe loader that reads the value tag as a string."""

    pass


# YAML resolves a bare = to the value tag, which the safe loader does not construct.
Loader.add_constructor("tag:yaml.org,2002:value", yaml.SafeLoader.construct_yaml_str)


def sha256(data: bytes) -> str:
    """SHA-256 hex digest of the data."""
    return hashlib.sha256(data).hexdigest()


def strict(schema: Any) -> Any:
    """Copy of a schema that refuses the fields that its objects do not name."""
    if isinstance(schema, list):
        return [strict(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    found = {key: strict(value) for key, value in schema.items()}
    if (
        "properties" in found
        and "additionalProperties" not in found
        and not found.get("x-kubernetes-preserve-unknown-fields")
    ):
        found["additionalProperties"] = False
    return found


def schemas(documents: Iterable[Any]) -> dict[str, dict]:
    """Strict schema of each served CRD version, by kubeconform file name."""
    found = {}
    for document in documents:
        if not isinstance(document, dict) or document.get("kind") != "CustomResourceDefinition":
            continue
        spec = document["spec"]
        kind = spec["names"]["kind"].lower()
        for version in spec["versions"]:
            if not version.get("served", True):
                continue
            schema = copy.deepcopy(version["schema"]["openAPIV3Schema"])
            found[f"{spec['group']}/{kind}_{version['name']}.json"] = strict(schema)
    return found


RETRYABLE_HTTP_CODES = frozenset({408, 429, 500, 502, 503, 504})


def download(
    url: str,
    *,
    attempts: int = 5,
    backoff_s: float = 1.0,
    pause: Callable[[float], None] = time.sleep,
) -> bytes:
    """Download a URL, retrying transient HTTP and network failures with exponential backoff."""
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(url, timeout=120) as response:
                data: bytes = response.read()
                return data
        except urllib.error.HTTPError as error:
            if error.code not in RETRYABLE_HTTP_CODES or attempt + 1 >= attempts:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt + 1 >= attempts:
                raise
        pause(backoff_s * (2**attempt))
    raise AssertionError("unreachable")


def bundle(directory: Path) -> bytes:
    """CRD bundle of the pinned release, read from the directory or downloaded and checked."""
    path = directory / BUNDLE
    if path.is_file() and not path.is_symlink():
        data = path.read_bytes()
        if sha256(data) == SHA256:
            return data
    data = download(URL)
    observed = sha256(data)
    if observed != SHA256:
        raise SystemExit(f"{URL} has SHA-256 {observed}, not the pinned one")
    write(path, data)
    return data


def write(path: Path, data: bytes) -> None:
    """Write a file atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as pending:
        pending.write(data)
    os.replace(pending.name, path)


def install(directory: Path) -> list[Path]:
    """Write the schema files into the directory and return their paths."""
    documents = yaml.load_all(bundle(directory), Loader=Loader)
    written = []
    for name, schema in sorted(schemas(documents).items()):
        path = directory / name
        write(path, (json.dumps(schema, indent=2, sort_keys=True) + "\n").encode())
        written.append(path)
    return written


def main() -> None:
    """Run the schema download."""
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    parser.add_argument(
        "directory", type=Path, help="directory that receives the download and the schemas"
    )
    args = parser.parse_args()
    written = install(args.directory)
    print(f"wrote {len(written)} Prometheus Operator {VERSION} schemas in {args.directory}")


if __name__ == "__main__":
    main()
