"""Tests for the JSON schemas of the pinned Prometheus Operator and Gateway CRD bundles."""

from __future__ import annotations

import hashlib
import json
import re
import urllib.error
import urllib.request

import pytest

from tools.maintenance import gateway_crds, kubernetes_schemas, operator_schemas
from tools.maintenance.operator_schemas import schemas, strict

BUNDLE = b"""\
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
spec:
  group: monitoring.example.com
  names: {kind: ServiceMonitor}
  versions:
  - name: v1
    schema:
      openAPIV3Schema:
        type: object
        properties:
          spec:
            type: object
            properties:
              op: {type: string, enum: [=, "!="]}
  - name: v0
    served: false
    schema: {openAPIV3Schema: {type: object}}
---
apiVersion: v1
kind: ConfigMap
---
"""
SCHEMA = "monitoring.example.com/servicemonitor_v1.json"


@pytest.fixture
def operator(monkeypatch, web):
    """Fake web that serves the pinned Prometheus Operator CRD bundle."""
    monkeypatch.setattr(operator_schemas, "URL", "https://example.com/crds.yaml")
    monkeypatch.setattr(operator_schemas, "SHA256", hashlib.sha256(BUNDLE).hexdigest())
    web.serve("https://example.com/crds.yaml", BUNDLE)
    return web


def test_strict_closes_each_object_that_lists_its_properties():
    schema = {
        "type": "object",
        "properties": {
            "open": {
                "type": "object",
                "x-kubernetes-preserve-unknown-fields": True,
                "properties": {},
            },
            "map": {"type": "object", "properties": {}, "additionalProperties": {"type": "string"}},
            "items": {"type": "array", "items": {"anyOf": [{"properties": {}}]}},
        },
    }

    found = strict(schema)

    assert found["additionalProperties"] is False
    assert "additionalProperties" not in found["properties"]["open"]
    assert found["properties"]["map"]["additionalProperties"] == {"type": "string"}
    assert found["properties"]["items"]["items"]["anyOf"][0]["additionalProperties"] is False


def test_schemas_names_each_served_crd_version_by_group_kind_and_version():
    documents = [
        None,
        {"kind": "ConfigMap"},
        {
            "kind": "CustomResourceDefinition",
            "spec": {
                "group": "g.example.com",
                "names": {"kind": "Pool"},
                "versions": [
                    {"name": "v1", "schema": {"openAPIV3Schema": {"type": "object"}}},
                    {"name": "v2", "served": False},
                ],
            },
        },
    ]

    assert schemas(documents) == {"g.example.com/pool_v1.json": {"type": "object"}}


def test_install_writes_the_schemas_and_keeps_the_bundle(operator, tmp_path):
    written = operator_schemas.install(tmp_path)

    assert written == [tmp_path / SCHEMA]
    schema = json.loads(written[0].read_text())
    assert schema["additionalProperties"] is False
    assert schema["properties"]["spec"]["properties"]["op"]["enum"] == ["=", "!="]
    assert (tmp_path / operator_schemas.BUNDLE).read_bytes() == BUNDLE


def test_install_reads_a_kept_bundle_without_a_download(operator, tmp_path):
    (tmp_path / operator_schemas.BUNDLE).write_bytes(BUNDLE)

    operator_schemas.install(tmp_path)

    assert operator.requested == []
    assert (tmp_path / SCHEMA).is_file()


def test_install_downloads_again_over_a_kept_bundle_that_differs(operator, tmp_path):
    (tmp_path / operator_schemas.BUNDLE).write_bytes(b"stale")

    operator_schemas.install(tmp_path)

    assert operator.requested == ["https://example.com/crds.yaml"]
    assert (tmp_path / operator_schemas.BUNDLE).read_bytes() == BUNDLE


def test_install_refuses_a_download_that_differs_from_its_pin(operator, tmp_path):
    operator.serve("https://example.com/crds.yaml", BUNDLE + b"# changed\n")

    with pytest.raises(SystemExit, match=r"example\.com/crds\.yaml"):
        operator_schemas.install(tmp_path)

    assert list(tmp_path.iterdir()) == []


def test_operator_main_reports_the_schema_count(operator, argv, tmp_path, capsys):
    argv(str(tmp_path))

    operator_schemas.main()

    assert "wrote 1 Prometheus Operator" in capsys.readouterr().out


@pytest.fixture
def gateway(monkeypatch, web):
    """Fake web that serves two pinned Gateway CRD bundles."""
    second = BUNDLE.replace(b"ServiceMonitor", b"InferencePool")
    bundles = {}
    for name, data in (("a.yaml", BUNDLE), ("b.yaml", second)):
        bundles[name] = (f"https://example.com/{name}", hashlib.sha256(data).hexdigest())
        web.serve(f"https://example.com/{name}", data)
    monkeypatch.setattr(gateway_crds, "BUNDLES", bundles)
    return web


def test_gateway_install_keeps_every_bundle_and_writes_their_schemas(gateway, tmp_path):
    paths = gateway_crds.install(tmp_path)

    assert paths == [tmp_path / "a.yaml", tmp_path / "b.yaml"]
    assert (tmp_path / SCHEMA).is_file()
    assert (tmp_path / "monitoring.example.com/inferencepool_v1.json").is_file()


def test_gateway_install_reads_kept_bundles_without_a_download(gateway, tmp_path):
    gateway_crds.install(tmp_path)
    gateway.requested.clear()

    gateway_crds.install(tmp_path)

    assert gateway.requested == []


def test_gateway_install_refuses_a_download_that_differs_from_its_pin(gateway, tmp_path):
    gateway.serve("https://example.com/b.yaml", b"changed")

    with pytest.raises(SystemExit, match=r"example\.com/b\.yaml"):
        gateway_crds.install(tmp_path)


def test_gateway_main_names_both_pinned_versions(gateway, argv, tmp_path, capsys):
    argv(str(tmp_path))

    gateway_crds.main()

    out = capsys.readouterr().out
    assert gateway_crds.GATEWAY_API_VERSION in out
    assert gateway_crds.INFERENCE_EXTENSION_VERSION in out


def test_every_downloaded_crd_bundle_has_a_sha256_pin():
    pins = [(operator_schemas.URL, operator_schemas.SHA256), *gateway_crds.BUNDLES.values()]

    assert len(pins) == 3
    for url, digest in pins:
        assert url.startswith("https://"), url
        assert re.fullmatch(r"[0-9a-f]{64}", digest), url


def test_download_retries_transient_http_and_network_errors(monkeypatch):
    delays: list[float] = []
    outcomes: list[object] = [
        urllib.error.HTTPError("https://example.com/s.json", 503, "busy", None, None),  # type: ignore[arg-type]
        urllib.error.URLError("reset"),
        b'{"ok": true}\n',
    ]

    class Response:
        def __init__(self, payload: bytes) -> None:
            self.payload = payload

        def __enter__(self) -> Response:
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def read(self) -> bytes:
            return self.payload

    def fake_urlopen(url: str, timeout: float = 120) -> Response:
        item = outcomes.pop(0)
        if isinstance(item, BaseException):
            raise item
        assert isinstance(item, bytes)
        return Response(item)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    data = operator_schemas.download(
        "https://example.com/s.json", backoff_s=0.5, pause=delays.append
    )

    assert data == b'{"ok": true}\n'
    assert delays == [0.5, 1.0]


def test_download_does_not_retry_not_found(web):
    delays: list[float] = []

    with pytest.raises(urllib.error.HTTPError) as raised:
        operator_schemas.download("https://example.com/missing.json", pause=delays.append)

    assert raised.value.code == 404
    assert web.requested == ["https://example.com/missing.json"]
    assert delays == []


@pytest.fixture
def k8s_schemas(monkeypatch, web):
    """Fake web serving two pinned Kubernetes standalone-strict schemas."""
    first = b'{"type": "object", "title": "ConfigMap"}\n'
    second = b'{"type": "object", "title": "Service"}\n'
    pinned = {
        "configmap-v1.json": hashlib.sha256(first).hexdigest(),
        "service-v1.json": hashlib.sha256(second).hexdigest(),
    }
    monkeypatch.setattr(kubernetes_schemas, "BASE_URL", "https://example.com/k8s")
    monkeypatch.setattr(kubernetes_schemas, "SCHEMAS", pinned)
    web.serve("https://example.com/k8s/configmap-v1.json", first)
    web.serve("https://example.com/k8s/service-v1.json", second)
    return web


def test_kubernetes_install_writes_pinned_schemas_and_reuses_verified_files(k8s_schemas, tmp_path):
    written = kubernetes_schemas.install(tmp_path)

    expected = [
        tmp_path / kubernetes_schemas.VARIANT / "configmap-v1.json",
        tmp_path / kubernetes_schemas.VARIANT / "service-v1.json",
    ]
    assert written == expected
    assert all(path.is_file() for path in expected)
    assert len(k8s_schemas.requested) == 2

    k8s_schemas.requested.clear()
    kubernetes_schemas.install(tmp_path)
    assert k8s_schemas.requested == []


def test_kubernetes_install_replaces_stale_file_and_refuses_bad_pin(k8s_schemas, tmp_path):
    stale = tmp_path / kubernetes_schemas.VARIANT / "configmap-v1.json"
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"corrupted")

    kubernetes_schemas.install(tmp_path)
    assert "https://example.com/k8s/configmap-v1.json" in k8s_schemas.requested

    (tmp_path / kubernetes_schemas.VARIANT / "service-v1.json").unlink()
    k8s_schemas.serve("https://example.com/k8s/service-v1.json", b"tampered")
    with pytest.raises(SystemExit, match=r"service-v1\.json"):
        kubernetes_schemas.install(tmp_path)


def test_kubernetes_main_reports_the_schema_count(k8s_schemas, argv, tmp_path, capsys):
    argv(str(tmp_path))

    kubernetes_schemas.main()

    out = capsys.readouterr().out
    assert f"wrote 2 Kubernetes {kubernetes_schemas.KUBE_VERSION} schemas" in out


def test_every_downloaded_kubernetes_schema_has_a_sha256_pin():
    assert re.fullmatch(r"[0-9a-f]{40}", kubernetes_schemas.COMMIT)
    assert kubernetes_schemas.BASE_URL.startswith(
        f"https://raw.githubusercontent.com/yannh/kubernetes-json-schema/{kubernetes_schemas.COMMIT}/"
    )
    assert kubernetes_schemas.SCHEMAS
    for name, digest in kubernetes_schemas.SCHEMAS.items():
        assert name.endswith(".json"), name
        assert re.fullmatch(r"[0-9a-f]{64}", digest), name
