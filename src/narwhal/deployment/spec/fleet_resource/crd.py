"""NarwhalFleet CustomResourceDefinition builder, schema digest, and defaults."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

from ....contracts import API_GROUP as GROUP
from .identity import (
    CRD_LABELS,
    CRD_NAME,
    KIND,
    LIST_KIND,
    PLURAL,
    SCHEMA_SHA256,
    SINGULAR,
    VERSION,
)
from .schema import PRINTER_COLUMNS, SCHEMA


def crd_spec() -> dict:
    """Build the NarwhalFleet CustomResourceDefinition spec."""
    return {
        "group": GROUP,
        "names": {
            "kind": KIND,
            "listKind": LIST_KIND,
            "plural": PLURAL,
            "singular": SINGULAR,
            "categories": ["narwhal"],
        },
        "scope": "Namespaced",
        "versions": [
            {
                "name": VERSION,
                "served": True,
                "storage": True,
                "schema": {"openAPIV3Schema": SCHEMA},
                "subresources": {"status": {}},
                "additionalPrinterColumns": PRINTER_COLUMNS,
            }
        ],
    }


def canonical(document: Any) -> bytes:
    """Serialize a document to canonical UTF-8 JSON bytes."""
    return json.dumps(document, sort_keys=True, separators=(",", ":")).encode()


def schema_digest() -> str:
    """Return the SHA-256 hex digest of the canonical CRD spec."""
    return hashlib.sha256(canonical(crd_spec())).hexdigest()


def stored_digest(stored: Mapping[str, Any]) -> str:
    """Hash the Narwhal-managed CRD spec fields stored in the cluster."""
    spec = block(stored, "spec")
    return hashlib.sha256(canonical({key: spec.get(key) for key in crd_spec()})).hexdigest()


def crd_current(stored: Mapping[str, Any]) -> bool:
    """Return True when the cluster CRD matches the current name and schema digest."""
    return (
        block(stored, "metadata").get("name") == CRD_NAME
        and stored_digest(stored) == schema_digest()
    )


def crd() -> dict:
    """Build the NarwhalFleet CustomResourceDefinition manifest."""
    return {
        "apiVersion": "apiextensions.k8s.io/v1",
        "kind": "CustomResourceDefinition",
        "metadata": {
            "name": CRD_NAME,
            "labels": dict(CRD_LABELS),
            "annotations": {SCHEMA_SHA256: schema_digest()},
        },
        "spec": crd_spec(),
    }


def with_defaults(value: Any, schema: Mapping[str, Any] = SCHEMA) -> Any:
    """Return a copy of `value` populated with defaults from `schema`."""
    if isinstance(value, Mapping) and schema.get("type", "object") == "object":
        filled = dict(value)
        for name, child in (schema.get("properties") or {}).items():
            if name not in filled and "default" in child:
                filled[name] = json.loads(json.dumps(child["default"]))
            if name in filled:
                filled[name] = with_defaults(filled[name], child)
        return filled
    if isinstance(value, list) and schema.get("type") == "array":
        return [with_defaults(item, schema["items"]) for item in value]
    return value


def block(document: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    """Return the mapping stored at `name`, or an empty dict when absent."""
    value = document.get(name)
    return value if isinstance(value, Mapping) else {}
