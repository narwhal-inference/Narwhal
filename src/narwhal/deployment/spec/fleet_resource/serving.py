"""OpenAPI schemas for NarwhalFleet images, release, routers, SLO, profiling, and timeouts."""

from __future__ import annotations

from collections.abc import Mapping

from ....backends import DECODE_REPEATS_SUMMARY
from ....profiling.calibration import MIN_SAMPLES_PER_GROUP
from .. import autoscaling as spec_autoscaling
from .identity import (
    HAPROXY_REPLICAS,
    HAPROXY_REQUESTS,
    MAX_ENGINES,
    MAX_ROUTER_ARGS,
    ROUTER_CLAIM_SIZE,
    ROUTER_REQUESTS,
    ROUTER_VOLUME_LIMIT,
    TIMEOUT_STAGES,
    WEEK_SECONDS,
)
from .patterns import CPU_QUANTITY, DIGEST, DNS_SUBDOMAIN, ENGINE_IMAGE, PRINTABLE, QUANTITY, SHA256
from .rules import (
    array_field,
    boolean_field,
    cel_rule,
    decimal_field,
    integer_field,
    lengths_field,
    object_field,
    string_field,
)

IMAGES = object_field(
    "The images the fleet runs besides the engine's, each in place of the release's. The "
    "routers, gate Jobs and attestation sidecars run the controller's own image on Kubernetes, "
    "which the narwhal chart's images.narwhal pins",
    {
        "haproxy": string_field(
            "The HAProxy image of a router pair, by registry digest. SSH hosts run the release "
            "manifest's, which this field may only repeat. On Kubernetes, the default is the "
            "image in the spec.release manifest, and without spec.release the narwhal chart's "
            "images.haproxy",
            512,
            pattern=ENGINE_IMAGE,
        ),
        "host": string_field(
            "The narwhal-host image by registry digest, used by fabric Jobs to run iperf3 and "
            "ib_write_bw. Defaults to the spec.release manifest image, or the narwhal chart's "
            "images.host when spec.release is unset",
            512,
            pattern=DIGEST,
        ),
    },
    default={},
)


RELEASE = object_field(
    "Narwhal release deployed by the fleet. Both `narwhal deploy` and the Kubernetes controller "
    "verify the release manifest SHA-256 and use its images wherever the fleet omits one",
    {
        "version": string_field(
            "The release, MAJOR.MINOR.PATCH",
            32,
            pattern=r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$",
        ),
        "manifestSha256": string_field(
            "The SHA-256 of the release's narwhal-release-manifest.json", 64, pattern=SHA256
        ),
    },
    required=["version", "manifestSha256"],
)


SLO = object_field(
    "The fleet's service-level objective, in seconds. Without ttftS and tpotS, fleet-limits "
    "derives both from the profiles and calibration and marks them derived",
    {
        "ttftS": decimal_field("The time-to-first-token target"),
        "tpotS": decimal_field("The time-per-output-token target"),
        "routerOverheadS": decimal_field(
            "The router's own share of each request, which router-start measures",
            positive=False,
            default="0.05",
        ),
    },
    rules=[
        cel_rule(
            "has(self.ttftS) == has(self.tpotS)",
            "set both spec.slo.ttftS and spec.slo.tpotS, or neither",
        )
    ],
)


PROFILING = object_field(
    "The profiling sweep. The sweep drops the lengths that do not fit an engine's live context",
    {
        "prefillLens": lengths_field(
            "The prompt lengths of the prefill sweep",
            default=(1024, 1300, 2300, 4096, 4300, 8192, 8300, 12300),
        ),
        "decodeInputLens": lengths_field(
            "The input lengths of the decode sweep", default=(512, 4096, 8192)
        ),
        "decodeConcurrency": lengths_field(
            "Concurrency levels for the decode sweep. Defaults to narwhal-profile's built-in levels"
        ),
        "warmupRequests": integer_field("Requests sent before measuring", 0, 100_000, default=2),
        "decodeRepeats": integer_field(
            "Number of measurements per decode sweep point. If unset, deployment uses "
            f"{DECODE_REPEATS_SUMMARY}",
            1,
            100,
        ),
    },
    default={},
)


CALIBRATION = object_field(
    "The first-token calibration",
    {
        "inputTokens": lengths_field(
            "The input lengths calibration measures. The longest must leave two output tokens "
            "within every engine's live context",
            default=(256, 1024, 4096),
        ),
        "samples": integer_field(
            f"Samples per group, at least the {MIN_SAMPLES_PER_GROUP} that preflight accepts",
            MIN_SAMPLES_PER_GROUP,
            100_000,
            default=MIN_SAMPLES_PER_GROUP,
        ),
        "observationTimeoutS": decimal_field(
            "Seconds calibration waits for one observation", default="20"
        ),
    },
    default={},
)


FABRIC = object_field(
    "Fabric qualification settings. The default workload sizes each edge for one 1024-token "
    "handoff per second. Set the workload matching your traffic",
    {
        "workload": object_field(
            "The workload the fabric budget sizes each edge for",
            {
                "promptTokens": integer_field(
                    "Prompt tokens per KV handoff", 1, 10_000_000, default=1024
                ),
                "handoffsPerS": decimal_field(
                    "Peak remote KV handoffs per second on each directed edge, for each source "
                    "cache group",
                    default="1",
                ),
                "burst": integer_field("Handoffs in a burst", 1, 1_000_000, default=1),
                "transferBudgetS": decimal_field(
                    "Seconds in which one burst must transfer", default="1"
                ),
                "headroom": decimal_field(
                    "Multiplier on the required rate", at_least_one=True, default="1.25"
                ),
            },
            default={},
        ),
        "testPort": integer_field(
            "The TCP port the fabric test listens on at each destination. The firewall between "
            "the fabric addresses must allow it",
            1,
            65535,
            default=5201,
        ),
    },
    default={},
)


def requests_field(container: str, defaults: Mapping[str, str]) -> dict:
    """Build an OpenAPI schema for a container's CPU and memory requests."""
    return object_field(
        f"CPU and memory requests for each {container} container",
        {
            "cpu": string_field(
                f"CPU request (default {defaults['cpu']})", 32, pattern=CPU_QUANTITY
            ),
            "memory": string_field(
                f"Memory request (default {defaults['memory']})", 32, pattern=QUANTITY
            ),
        },
    )


ROUTERS = object_field(
    "The router pair on Kubernetes",
    {
        "storageClassName": string_field(
            "The storage class of a PersistentVolumeClaim for each router's journal and "
            "handoff state. Without it, each router keeps them in an emptyDir on its node",
            253,
            pattern=DNS_SUBDOMAIN,
        ),
        "size": string_field(
            "The size of each router's volume: the claim's request, or the emptyDir's size "
            f"limit, by default {ROUTER_VOLUME_LIMIT}",
            32,
            pattern=QUANTITY,
        ),
        "args": array_field(
            "More narwhal-serve options, such as --lease-ttl 6",
            string_field("One option or value", 256, pattern=PRINTABLE),
            MAX_ROUTER_ARGS,
        ),
        "requests": requests_field("router", ROUTER_REQUESTS),
    },
    rules=[cel_rule("!has(self.storageClassName) || has(self.size)", ROUTER_CLAIM_SIZE)],
)


HAPROXY = object_field(
    "The HAProxy load balancer in front of the routers on Kubernetes",
    {
        "replicas": integer_field(
            "HAProxy pods. By default, one for each node the engines run on, at most "
            f"{HAPROXY_REPLICAS}",
            1,
            16,
        ),
        "clusterDomain": string_field(
            "The cluster's DNS domain", 253, pattern=DNS_SUBDOMAIN, default="cluster.local"
        ),
        "requests": requests_field("HAProxy", HAPROXY_REQUESTS),
    },
)


TIMEOUTS = object_field(
    "Seconds a stage may run. On Kubernetes the limit covers a whole stage attempt, with its "
    "Jobs and waits. On SSH hosts it covers each command a stage runs, on a host or on the "
    "workstation",
    {
        "defaultSeconds": integer_field("Every stage's limit", 1, WEEK_SECONDS),
        "stages": object_field(
            "One stage's limit, by stage name",
            {
                stage: integer_field(f"The {stage} stage's limit", 1, WEEK_SECONDS)
                for stage in TIMEOUT_STAGES
            },
        ),
    },
)


_TARGET_UTIL = decimal_field(
    "Target utilization fraction for unpinned engines, from 0 to 1",
    positive=True,
    default=str(spec_autoscaling.DEFAULT_TARGET_UTILIZATION),
)
_TARGET_UTIL["x-kubernetes-validations"] = [
    *_TARGET_UTIL.get("x-kubernetes-validations", []),
    cel_rule("double(self) <= 1.0", "must be at most 1"),
]


AUTOSCALING = object_field(
    "Automatic scaling of unpinned engines based on router demand. On Kubernetes, the controller "
    "calls the primary router that holds the narwhal-router Lease and reuses saved profiles.",
    {
        "enabled": boolean_field(
            "Add or remove unpinned engines automatically based on router demand",
            default=False,
        ),
        "minEngines": integer_field(
            "Minimum number of active engines kept in placement. Must be at least "
            "controller.minPrefill plus controller.minDecode",
            spec_autoscaling.MIN_FLEET_ENGINES,
            MAX_ENGINES,
        ),
        "maxEngines": integer_field(
            "Maximum number of active engines allowed when demand rises",
            spec_autoscaling.MIN_FLEET_ENGINES,
            MAX_ENGINES,
        ),
        "targetUtilization": _TARGET_UTIL,
        "scaleDownStabilizationS": decimal_field(
            "Seconds that demand must stay below targetUtilization before the autoscaler cordons "
            "or removes an unpinned engine",
            positive=False,
            default=str(spec_autoscaling.DEFAULT_SCALE_DOWN_STABILIZATION_S),
        ),
        "pollIntervalS": decimal_field(
            "Seconds between autoscaling checks",
            positive=True,
            default=str(spec_autoscaling.DEFAULT_POLL_INTERVAL_S),
        ),
        "swingShapes": array_field(
            "Unpinned engine shape groups that the autoscaler can add or remove, such as gpu2",
            string_field("One engine shape group name", 32, pattern=spec_autoscaling.SHAPE_PATTERN),
            MAX_ENGINES,
        ),
    },
    rules=[
        cel_rule(
            "!(has(self.enabled) && self.enabled) || "
            "(has(self.minEngines) && has(self.maxEngines))",
            "set minEngines and maxEngines when autoscaling.enabled is true",
        ),
        cel_rule(
            "!has(self.minEngines) || !has(self.maxEngines) || self.maxEngines >= self.minEngines",
            "maxEngines must be at least minEngines",
        ),
    ],
)
