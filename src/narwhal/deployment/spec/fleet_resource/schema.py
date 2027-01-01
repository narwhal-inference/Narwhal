"""OpenAPI v3 schema and `kubectl` printer columns for NarwhalFleet."""

from __future__ import annotations

from .. import router_settings
from .engines import ENGINES
from .identity import (
    CONDITIONS,
    EXPORT_REQUEST,
    FLEET_REQUEST,
    KIND,
    MAX_RETAINED_RUNS,
    NAME,
    READY,
    ROUTER_TOKEN_SECRET,
    SHARED_SECRET,
    STAGES,
    WATCH_REQUEST,
)
from .patterns import DNS_SUBDOMAIN, SHA256, TIME, UID
from .rules import (
    array_field,
    boolean_field,
    cel_rule,
    decimal_field,
    integer_field,
    object_field,
    string_field,
)
from .serving import (
    AUTOSCALING,
    CALIBRATION,
    FABRIC,
    HAPROXY,
    IMAGES,
    PROFILING,
    RELEASE,
    ROUTERS,
    SLO,
    TIMEOUTS,
)
from .targets import SSH

KUBERNETES_REQUIRED = (
    ("has(self.engines.modelVolume)", "spec.engines.modelVolume is required on Kubernetes"),
    (
        "!has(self.engines.image) || !self.engines.image.startsWith('sha256:')",
        "a cluster pulls spec.engines.image, so name it by registry digest, not image ID",
    ),
    (
        "!has(self.images.haproxy) || !self.images.haproxy.startsWith('sha256:')",
        "a cluster pulls spec.images.haproxy, so name it by registry digest, not image ID",
    ),
)


KUBERNETES_REQUIRED_FIELDS = ("spec.engines.modelVolume",)


SSH_REQUIRED_FIELDS = ("spec.engines.image", "spec.engines.model.treeSha256")


TARGET_ONLY = {
    "spec.ssh": "SSH",
    "spec.engines.modelVolume": "Kubernetes",
    "spec.engines.resources": "Kubernetes",
    "spec.engines.nodeCount": "Kubernetes",
    "spec.engines.nodeSelector": "Kubernetes",
    "spec.engines.tolerations": "Kubernetes",
    "spec.engines.apiKeySecret": "Kubernetes",
    "spec.engines.model.fetch.tokenSecret": "Kubernetes",
    "spec.images.host": "Kubernetes",
    "spec.routers": "Kubernetes",
    "spec.controlTokenSecret": "Kubernetes",
    "spec.haproxy": "Kubernetes",
    "spec.until": "Kubernetes",
    "spec.stopped": "Kubernetes",
    "spec.retainRuns": "Kubernetes",
    "spec.reuseFrom": "Kubernetes",
}


_SPEC = object_field(
    "The deployment inputs of the fleet",
    {
        "release": RELEASE,
        "images": IMAGES,
        "engines": ENGINES,
        "slo": {**SLO, "default": {}},
        "firstTokenMarginS": decimal_field(
            "Seconds the first-token deadline adds to the calibrated candidate", default="0.1"
        ),
        "controller": router_settings.schema(
            "controller",
            "The role controller of the routers. An omitted field keeps the router's default",
        ),
        "serving": router_settings.schema(
            "serving",
            "Admission, the queue, retries and request limits of the routers. An omitted field "
            "keeps the router's default",
        ),
        "recovery": router_settings.schema(
            "recovery",
            "Rules for ejecting and readmitting failing engines. Omitted fields keep the "
            "router's defaults",
        ),
        "autoscaling": AUTOSCALING,
        "profiling": PROFILING,
        "profiles": router_settings.schema(
            "profiles",
            "Maximum fit errors accepted by the profile stage. Omitted fields keep the "
            "router's defaults",
        ),
        "calibration": CALIBRATION,
        "fabric": FABRIC,
        "routers": ROUTERS,
        "controlTokenSecret": object_field(
            "Secret holding the routers' control token (at least 32 random bytes as 64 hex digits "
            "or 43 base64url characters). Name a new Secret to rotate it. Defaults to the "
            f"controller-generated Secret `{ROUTER_TOKEN_SECRET['name']}` "
            f"(key `{ROUTER_TOKEN_SECRET['key']}`)",
            {
                "name": string_field("The Secret's name", 253, pattern=DNS_SUBDOMAIN),
                "key": string_field("The key in the Secret", 253, pattern=r"^[-._A-Za-z0-9]+$"),
            },
            required=["name", "key"],
        ),
        "haproxy": HAPROXY,
        "timeouts": TIMEOUTS,
        "ssh": SSH,
        "until": string_field("Last stage to run (default: every stage)", 63, enum=STAGES),
        "stopped": boolean_field(
            "Stop the routers, HAProxy, engines and Jobs, keeping the volumes", default=False
        ),
        "retainRuns": integer_field(
            "Run directories kept, the current one included", 1, MAX_RETAINED_RUNS, default=3
        ),
        "reuseFrom": string_field(
            "The fleet UID of an earlier run directory of the namespace, from "
            "status.previousRuns, whose profiles and calibration a pass copies while every input "
            "they depend on matches. Pruning keeps that directory",
            36,
            pattern=UID,
        ),
    },
    required=["engines"],
    rules=[
        *(cel_rule(rule, message) for rule, message in KUBERNETES_REQUIRED),
        cel_rule(
            "!has(self.engines.apiKeySecret) || !has(self.controlTokenSecret) || "
            "self.engines.apiKeySecret.name != self.controlTokenSecret.name || "
            "self.engines.apiKeySecret.key != self.controlTokenSecret.key",
            SHARED_SECRET,
        ),
        cel_rule(
            "!has(self.autoscaling) || !has(self.autoscaling.minEngines) || "
            "self.autoscaling.minEngines >= "
            "((has(self.controller) && has(self.controller.minPrefill) "
            "? self.controller.minPrefill : 1) + "
            "(has(self.controller) && has(self.controller.minDecode) "
            "? self.controller.minDecode : 1))",
            "autoscaling.minEngines must be at least controller.minPrefill plus "
            "controller.minDecode",
        ),
        cel_rule(
            "!has(self.autoscaling) || !has(self.autoscaling.maxEngines) || "
            "self.autoscaling.maxEngines >= "
            "((has(self.controller) && has(self.controller.minPrefill) "
            "? self.controller.minPrefill : 1) + "
            "(has(self.controller) && has(self.controller.minDecode) "
            "? self.controller.minDecode : 1))",
            "autoscaling.maxEngines must be at least controller.minPrefill plus "
            "controller.minDecode",
        ),
    ],
)


_CONDITION = object_field(
    "One condition of the fleet",
    {
        "type": string_field(
            "The condition's type",
            316,
            pattern=r"^([a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*/)?"
            r"(([A-Za-z0-9][-A-Za-z0-9_.]*)?[A-Za-z0-9])$",
        ),
        "status": string_field("True, False or Unknown", 7, enum=["True", "False", "Unknown"]),
        "observedGeneration": {
            "type": "integer",
            "format": "int64",
            "minimum": 0,
            "description": "The generation the condition was set from",
        },
        "lastTransitionTime": string_field(
            "When the status last changed", TIME, format="date-time"
        ),
        "reason": string_field(
            "A CamelCase reason",
            1024,
            min_length=1,
            pattern=r"^[A-Za-z]([A-Za-z0-9_,:]*[A-Za-z0-9_])?$",
        ),
        "message": string_field("Meaning of the reason for this fleet", 32768),
    },
    required=["type", "status", "lastTransitionTime", "reason", "message"],
)


_STAGE_STATUS = object_field(
    "One stage's instances",
    {
        "passed": integer_field("Instances that passed", 0, 1_000_000),
        "total": integer_field("Instances the stage runs", 0, 1_000_000),
        "lastPassedTime": string_field("When an instance last passed", TIME, format="date-time"),
    },
)


_STATUS = object_field(
    "State the controller observed. Per-instance detail stays in the run record.",
    {
        "observedGeneration": {
            "type": "integer",
            "format": "int64",
            "minimum": 0,
            "description": "The generation the latest pass started from",
        },
        "conditions": array_field(
            "Ready, Reconciling, Stalled, Stopped, EngineNodesReady, and one per stage",
            _CONDITION,
            len(CONDITIONS) + len(STAGES),
            map_keys=["type"],
        ),
        "serving": boolean_field("The routers serve through HAProxy"),
        "stage": string_field(
            "The stage the latest pass runs or stopped at, or `stopped` once spec.stopped took "
            "effect",
            63,
        ),
        "engines": string_field(
            "Engines checked, of those in the fleet", 16, pattern=r"^[0-9]+/[0-9]+$"
        ),
        "stages": object_field(
            "Each stage's instances",
            dict.fromkeys(STAGES, _STAGE_STATUS),
        ),
        "model": object_field(
            "The checkpoint discover pinned",
            {
                "treeSha256": string_field(
                    "Tree digest found on every engine node by the first passing discover run "
                    "when spec.engines.model.treeSha256 is unset. Later discover runs reject any "
                    "different tree",
                    64,
                    pattern=SHA256,
                )
            },
        ),
        "previousRuns": array_field(
            "The fleet UIDs of the run directories an earlier fleet of this name left",
            string_field("A fleet UID", 36, pattern=UID),
            MAX_RETAINED_RUNS,
        ),
        "exports": array_field(
            f"The export Jobs the controller made for the latest {EXPORT_REQUEST} values",
            object_field(
                "One export request's answer: its Job, plus the pod name and the log's SHA-256 "
                "and byte size once the pod succeeds, or the failure reason",
                {
                    "nonce": string_field("The request's nonce", 32, pattern=r"^[0-9a-f]{32}$"),
                    "job": string_field("The export Job's name", 63),
                    "uid": string_field("The export Job's UID", 36, pattern=UID),
                    "pod": string_field("The export Job's pod the controller read", 253),
                    "sha256": string_field(
                        "The SHA-256 of the pod's log", 64, pattern=r"^[0-9a-f]{64}$"
                    ),
                    "size": integer_field("The size of the pod's log in bytes", 0, 2**31 - 1),
                    "error": string_field("Reason the export failed", 1024),
                },
                required=["nonce"],
            ),
            4,
            map_keys=["nonce"],
        ),
        "fleetRequests": array_field(
            f"The controller's responses to the latest {FLEET_REQUEST} values",
            object_field(
                "One fleet request's answer: the router-check Job running it, followed by the "
                "outcome and JSON result document, or the failure reason",
                {
                    "nonce": string_field("The request's nonce", 32, pattern=r"^[0-9a-f]{32}$"),
                    "verb": string_field(
                        "The request's verb",
                        16,
                        enum=[
                            "status",
                            "drain",
                            "readmit",
                            "join",
                            "remove",
                            "restart",
                            "reset",
                            "cordon",
                            "restore",
                        ],
                    ),
                    "job": string_field("The router-check Job's name", 63),
                    "outcome": string_field(
                        "The result's outcome", 16, enum=["ok", "degraded", "refused", "failed"]
                    ),
                    "result": string_field("The result document, as JSON", 32 * 1024),
                    "error": string_field("Reason the request failed", 1024),
                },
                required=["nonce"],
            ),
            4,
            map_keys=["nonce"],
        ),
        "watch": array_field(
            f"The controller's responses to the latest {WATCH_REQUEST} values",
            object_field(
                "One watch request's answer: the router-check Job running it and the latest "
                "watch samples as JSON, or the failure reason",
                {
                    "nonce": string_field("The request's nonce", 32, pattern=r"^[0-9a-f]{32}$"),
                    "job": string_field("The router-check Job's name", 63),
                    "result": string_field("The latest watch samples, as JSON", 32 * 1024),
                    "error": string_field("Reason the watch request failed", 1024),
                },
                required=["nonce"],
            ),
            4,
            map_keys=["nonce"],
        ),
        "autoscaling": object_field(
            "Latest autoscaling status reported by the controller",
            {
                "mode": string_field(
                    "Active scaling mode: warmStandby or statefulSet",
                    32,
                    enum=["warmStandby", "statefulSet"],
                ),
                "activeEngines": integer_field(
                    "Number of active engines on the primary router", 0, 1024
                ),
                "desiredEngines": integer_field(
                    "Target number of active engines, clamped between minEngines and maxEngines",
                    0,
                    1024,
                ),
                "cordonedEngines": integer_field(
                    "Number of engines stopped in warm standby", 0, 1024
                ),
                "leaseHolder": string_field(
                    "Name of the router pod that holds the narwhal-router Lease", 253
                ),
                "membershipGeneration": integer_field(
                    "Latest membership generation observed on the primary router", 0, 2**31 - 1
                ),
                "lastAction": string_field("Result of the latest autoscaling check", 64),
                "lastActionTime": string_field(
                    "Timestamp of the latest fleet size change", TIME, format="date-time"
                ),
                "error": string_field("Error message from the latest autoscaling check", 1024),
            },
        ),
    },
)


SCHEMA = object_field(
    "A Narwhal fleet: the engines, routers and gate Jobs of one namespace, and the inputs of "
    "its stage graph",
    {
        "apiVersion": string_field("The resource's API version", 64),
        "kind": string_field("The resource's kind", 64),
        "metadata": {"type": "object"},
        "spec": _SPEC,
        "status": _STATUS,
    },
    required=["spec"],
    rules=[
        cel_rule(
            f"self.metadata.name == '{NAME}'",
            f"a namespace holds one {KIND}, and it is named {NAME}",
        )
    ],
)


PRINTER_COLUMNS = [
    {"name": "Serving", "type": "boolean", "jsonPath": ".status.serving"},
    {
        "name": "Ready",
        "type": "string",
        "jsonPath": f'.status.conditions[?(@.type=="{READY}")].status',
    },
    {"name": "Stage", "type": "string", "jsonPath": ".status.stage"},
    {"name": "Engines", "type": "string", "jsonPath": ".status.engines"},
    {"name": "Age", "type": "date", "jsonPath": ".metadata.creationTimestamp"},
]
