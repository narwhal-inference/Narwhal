"""Pinned Kubernetes JSON schemas for offline kubeconform validation in make chart-check."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

DESCRIPTION = (
    "Fetch the pinned Kubernetes v1.35.0 standalone-strict JSON schemas from "
    "yannh/kubernetes-json-schema and check each file against its pinned SHA-256. Write each "
    "schema to <directory>/v1.35.0-standalone-strict/<kind><suffix>.json and reuse verified "
    "files on disk so make chart-check validates rendered manifests offline."
)

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.maintenance import operator_schemas

KUBE_VERSION = "v1.35.0"
COMMIT = "e62c03bd5a52fd34ff6ac28d083e2a300e0ae7c1"
VARIANT = f"{KUBE_VERSION}-standalone-strict"
BASE_URL = f"https://raw.githubusercontent.com/yannh/kubernetes-json-schema/{COMMIT}/{VARIANT}"
SCHEMAS = {
    "clusterrole-rbac-v1.json": "0777f91c4fa08bd3989b6db8c59dad0429a63dec8f59e883ff55c947a14d0d5f",
    "clusterrolebinding-rbac-v1.json": (
        "e2d0471b444cf7ea4fd69d7eba1b16e06215503bfbc650450c2b6ad9b40f863c"
    ),
    "configmap-v1.json": "e0eaddebd677c08aa092b2da2264d86ac4fc34eed112b9fac2945b3f00c1e9b1",
    "deployment-apps-v1.json": "46dc7cc4bec2c9a62400491e2b8057635afbfa6838999c518f7bea5c621a989b",
    "job-batch-v1.json": "514d04ed5540a4d6354bff1ace0bd5155c98c58bcd33a030d1500427387fa97f",
    "lease-coordination-v1.json": (
        "aad2ed7cc103e999e3e195a575545a5b5259e9b165da6d15aeef13a388fd7f95"
    ),
    "networkpolicy-networking-v1.json": (
        "f6324cc464f62228b0418f438d167208e4f86c7e3677ba30f608e79a8b26ba79"
    ),
    "persistentvolumeclaim-v1.json": (
        "6136871ac0337f11a48da5231a2807407c7386967e3432f344141b902f6a538c"
    ),
    "pod-v1.json": "ab3eec94c85e6b166a62312ddb919fb747a53d1f5701a77befb17419361b52b0",
    "poddisruptionbudget-policy-v1.json": (
        "da73f50ad0264d73f668eecaa9959da65afe2846602a7a5c8fd51f7799d6a258"
    ),
    "role-rbac-v1.json": "dfe8fb03b1642f985b57b12edd1727b6867c13ed4b6761ef81bdd51b1d236711",
    "rolebinding-rbac-v1.json": "87ab620d0adddcd2803b92357fce2854af752326df8c5408a7588aae98b3031d",
    "secret-v1.json": "de761ccb06bd1d2c641fb57397f61b68e7ff53a384f0817ce40e5ded8cee86f3",
    "service-v1.json": "8bf019854daed511e7c174896a898173fa65d88ec5937c687a37303d4cc9351b",
    "serviceaccount-v1.json": "8193d6c3561475c6d3d5c44e1faedb1df53905373d904bc17015694326d659cf",
    "statefulset-apps-v1.json": "da78ed86dce07983c3e54c565def2c2e478fd458155ac7cd56cf671e88e16ee2",
    "validatingadmissionpolicy-admissionregistration-v1.json": (
        "4b8b5f0e0e383363ee248095abe0ba0fd8b79da64d755c68632cbec9617697d9"
    ),
    "validatingadmissionpolicybinding-admissionregistration-v1.json": (
        "a705eb1d0de6d38132435c8df35b33097456012b2cd7d92d685442386d1d5db5"
    ),
}


def install(directory: Path) -> list[Path]:
    """Download each missing or stale pinned Kubernetes schema into directory and return paths."""
    target_dir = directory / VARIANT
    paths = []
    for name, pinned in sorted(SCHEMAS.items()):
        path = target_dir / name
        if not (
            path.is_file()
            and not path.is_symlink()
            and operator_schemas.sha256(path.read_bytes()) == pinned
        ):
            url = f"{BASE_URL}/{name}"
            data = operator_schemas.download(url)
            observed = operator_schemas.sha256(data)
            if observed != pinned:
                raise SystemExit(f"{url} has SHA-256 {observed}, not the pinned one")
            operator_schemas.write(path, data)
        paths.append(path)
    return paths


def main() -> None:
    """Fetch and verify the pinned Kubernetes schemas in the directory on the command line."""
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    parser.add_argument(
        "directory", type=Path, help="directory that receives the verified Kubernetes schemas"
    )
    args = parser.parse_args()
    written = install(args.directory)
    print(f"wrote {len(written)} Kubernetes {KUBE_VERSION} schemas in {args.directory}")


if __name__ == "__main__":
    main()
