"""JSON profile store and measurement-evidence sidecar reader."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable, Iterable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, NoReturn

from narwhal.files import digest as file_digest
from narwhal.files import replace_private

from ..contracts import (
    CONTRACTS,
    PROFILE_CARD,
    PROFILES,
    ContractVersionError,
    validate_document,
    versioned,
)
from ..provenance import stamp
from ..types import Role
from .model import (
    _FIELD_NAMES,
    _REQUIRED_FIELDS,
    Profile,
    evidence_matches,
    profile_row,
    profiles_homogeneous,
)

# Increment when `narwhal-profile` measurements change so deployments reprofile.
METHOD_VERSION = 3
HOMOGENEOUS_LATENCY_RATIO = 1.25


def _within_ratio(values: list[float], max_ratio: float) -> bool:
    lo, hi = min(values), max(values)
    if lo <= 0.0:
        return hi <= 1e-6
    return hi <= lo * max_ratio


def _homogeneous_domain(profiles: Sequence[Profile]) -> tuple[int, int, int, int, int, int]:
    lo_p = max(1, *(p.prefill_min_tokens or 1 for p in profiles))
    hi_p = min(p.prefill_max_tokens or 4096 for p in profiles)
    if hi_p < lo_p:
        hi_p = max(lo_p, 4096)
    lo_r = max(1, *(p.decode_min_requests or 1 for p in profiles))
    hi_r = min(p.decode_max_requests or 32 for p in profiles)
    if hi_r < lo_r:
        hi_r = max(lo_r, 32)
    lo_kv = max(1, *(p.decode_min_kv_tokens or 1024 for p in profiles))
    hi_kv = min(p.decode_max_kv_tokens or p.kv_capacity_tokens or 65536 for p in profiles)
    if hi_kv < lo_kv:
        hi_kv = max(lo_kv, 65536)
    return lo_p, hi_p, lo_r, hi_r, lo_kv, hi_kv


def _reusable_homogeneous(profiles: Sequence[Profile]) -> bool:
    if len(profiles) <= 1 or profiles_homogeneous(profiles):
        return True

    def structure(p: Profile) -> tuple[object, ...]:
        return (
            p.kv_capacity_tokens,
            p.decode_max_requests,
            p.prefill_min_tokens,
            p.prefill_max_tokens,
            p.ttft_block_tokens,
            p.cached_ttft_a is not None,
            p.host_cached_ttft_a is not None,
            p.decode_prefill_slowdown is not None,
            p.ttft_queue_c is not None,
            p.decode_max_kv_tokens is not None if p.kv_capacity_tokens is None else True,
        )

    first_structure = structure(profiles[0])
    if any(structure(p) != first_structure for p in profiles[1:]):
        return False
    if (
        profiles[0].kv_capacity_tokens is None
        and profiles[0].decode_max_kv_tokens is not None
        and not _within_ratio(
            [float(p.decode_max_kv_tokens) for p in profiles if p.decode_max_kv_tokens is not None],
            HOMOGENEOUS_LATENCY_RATIO,
        )
    ):
        return False
    lo_p, hi_p, lo_r, hi_r, lo_kv, hi_kv = _homogeneous_domain(profiles)
    mid_p = (lo_p + hi_p) // 2
    for tokens in {lo_p, mid_p, hi_p}:
        if not _within_ratio([p.prefill_time(tokens) for p in profiles], HOMOGENEOUS_LATENCY_RATIO):
            return False
    mid_r = max(lo_r, (lo_r + hi_r) // 2)
    mid_kv = max(lo_kv, (lo_kv + hi_kv) // 2)
    for kv_tokens, reqs in {(lo_kv, lo_r), (mid_kv, mid_r), (hi_kv, hi_r)}:
        if not _within_ratio(
            [p.token_interval(kv_tokens, reqs) for p in profiles], HOMOGENEOUS_LATENCY_RATIO
        ):
            return False
    return True


def _conservative_template(profiles: Sequence[Profile]) -> Profile:
    _, hi_p, _, hi_r, _, hi_kv = _homogeneous_domain(profiles)
    max_p = max(p.prefill_time(hi_p) for p in profiles) or 1.0
    max_d = max(p.token_interval(hi_kv, hi_r) for p in profiles) or 1.0
    return min(
        profiles,
        key=lambda p: (
            -(p.prefill_time(hi_p) / max_p + p.token_interval(hi_kv, hi_r) / max_d),
            p.iid,
        ),
    )


def _reject_constant(name: str) -> NoReturn:
    raise ValueError(f"non-finite JSON constant {name}")


def measured_evidence(
    samples: Path,
) -> tuple[dict[str, list[dict[str, object]]], list[OSError | ValueError]]:
    """Load per-engine measurement evidence from `samples` and return `(evidence, errors)`."""
    found: dict[str, list[dict[str, object]]] = {}
    problems: list[OSError | ValueError] = []
    if not samples.is_file():
        problems.append(FileNotFoundError(f"missing source measurement sidecar: {samples}"))
    else:
        _read_evidence(samples, found, problems)
    return found, problems


def flatten_samples(
    profiles_path: Path, samples_path: Path, output_path: Path | None = None
) -> None:
    """Rewrite a merged measurement sidecar into one self-contained `engines` mapping."""
    store = ProfileStore(profiles_path)
    evidence, problems = measured_evidence(samples_path)
    if problems:
        raise problems[0]
    engines: dict[str, dict[str, object]] = {}
    for row in store.all_profiles():
        if row.colocated_group is not None:
            return
        matched = next(
            (
                saved
                for saved in reversed(evidence.get(row.iid, ()))
                if evidence_matches(saved.get("profile"), row)
            ),
            None,
        )
        if matched is None:
            raise ValueError(
                f"{samples_path}: profile {row.iid} has no matching measurement evidence"
            )
        engines[row.iid] = matched
    replace_private(
        samples_path if output_path is None else output_path,
        (
            json.dumps({"method_version": METHOD_VERSION, "engines": engines}, indent=2) + "\n"
        ).encode(),
    )


def _read_evidence(
    samples: Path,
    found: dict[str, list[dict[str, object]]],
    problems: list[OSError | ValueError],
) -> None:
    """Read engine evidence from `samples` and recurse into merged source sidecars."""
    try:
        record = json.loads(samples.read_text())
    except (OSError, ValueError) as exc:
        problems.append(exc)
        return
    if isinstance(record, dict) and isinstance(record.get("engines"), dict):
        for iid, evidence in record["engines"].items():
            if isinstance(evidence, dict):
                found.setdefault(iid, []).append(evidence)
        return
    if not isinstance(record, dict) or not isinstance(record.get("sources"), list):
        problems.append(ValueError(f"invalid source measurement sidecar: {samples}"))
        return
    for source in record["sources"]:
        if not isinstance(source, dict) or not isinstance(source.get("samples"), str):
            problems.append(ValueError(f"invalid source measurement sidecar: {samples}"))
            continue
        recorded = Path(source["samples"])
        candidates = [
            path for path in dict.fromkeys((samples.parent / recorded, recorded)) if path.is_file()
        ]
        if not candidates:
            problems.append(
                FileNotFoundError(
                    f"{samples}: missing merged source sidecar {samples.parent / recorded}"
                )
            )
            continue
        try:
            path = next(
                (path for path in candidates if file_digest(path) == source.get("samples_sha256")),
                None,
            )
        except OSError as exc:
            problems.append(exc)
            continue
        if path is None:
            problems.append(ValueError(f"{samples}: merged source sidecar {candidates[0]} changed"))
            continue
        _read_evidence(path, found, problems)


class ProfileStore:
    """Engine profiles loaded from and saved to one JSON file."""

    def __init__(self, path: Path, *, load: bool = True) -> None:
        self.path = path
        self._by_id: dict[str, Profile] = {}
        self._by_mix: dict[tuple[str, str, int, int, str], Profile] = {}
        self._mix_iids: set[str] = set()
        self._group_by_id: dict[str, str] = {}
        self._cloned_ids: set[str] = set()
        self._unbound_cloned_ids: set[str] = set()
        self._mix_for_group: Callable[[str], tuple[int, int]] | None = None
        self._role_for_id: Callable[[str], Role] | None = None
        if load and path.exists():
            document = json.loads(path.read_text(), parse_constant=_reject_constant)
            if (
                isinstance(document, dict)
                and document.get("schema") == CONTRACTS[PROFILE_CARD].schema
            ):
                raise ContractVersionError(
                    f"{path}: narwhal.profile-card files omit live generation digests and "
                    "cannot be loaded as a narwhal.profiles store"
                )
            validate_document(document, PROFILES)
            unknown = sorted(set(document) - {"schema", "schema_version", "meta", "profiles"})
            if unknown:
                raise ValueError(f"unknown profile-store field(s): {', '.join(unknown)}")
            rows = document.get("profiles")
            if not isinstance(rows, list):
                raise ValueError("profile store requires a profiles list")
            for index, raw in enumerate(rows):
                profile = self._load_row(index, raw)
                self._insert(profile, duplicate_error=True)

    @staticmethod
    def _mix_key(profile: Profile) -> tuple[str, str, int, int, str] | None:
        if profile.colocated_group is None:
            return None
        if (
            profile.colocated_prefill_engines is None
            or profile.colocated_decode_engines is None
            or profile.colocated_target_role is None
        ):
            raise ValueError(f"{profile.iid}: colocated role mix is incomplete")
        return (
            profile.iid,
            profile.colocated_group,
            profile.colocated_prefill_engines,
            profile.colocated_decode_engines,
            profile.colocated_target_role,
        )

    def _insert(self, profile: Profile, *, duplicate_error: bool = False) -> None:
        key = self._mix_key(profile)
        if key is None:
            if duplicate_error and profile.iid in self._by_id:
                raise ValueError(f"{self.path}: duplicate profile id {profile.iid!r}")
            self._by_id[profile.iid] = profile
            return
        prior_group = self._group_by_id.get(profile.iid)
        if prior_group is not None and prior_group != key[1]:
            raise ValueError(
                f"{self.path}: profile {profile.iid} has conflicting shared-device groups"
            )
        if duplicate_error and key in self._by_mix:
            raise ValueError(f"{self.path}: duplicate profile role mix {key!r}")
        self._group_by_id[profile.iid] = key[1]
        self._by_mix[key] = profile
        self._mix_iids.add(profile.iid)

    def adopt(self, other: ProfileStore) -> None:
        """Copy profiles from `other` while preserving current role-mix lookup callbacks."""
        self._by_id = dict(other._by_id)
        self._by_mix = dict(other._by_mix)
        self._mix_iids = set(other._mix_iids)
        self._cloned_ids = set(other._cloned_ids)
        self._unbound_cloned_ids = set(other._unbound_cloned_ids)
        for iid, group in other._group_by_id.items():
            self._group_by_id.setdefault(iid, group)

    @property
    def cloned_ids(self) -> frozenset[str]:
        """Engine IDs synthesized in memory from homogeneous fleet profiles."""
        return frozenset(self._cloned_ids)

    @property
    def unbound_cloned_ids(self) -> frozenset[str]:
        """Cloned engine IDs awaiting first contract-verified generation digest binding."""
        return frozenset(self._unbound_cloned_ids)

    def rebind_cloned(self, iid: str, generation: str) -> Profile | None:
        """Bind a cloned profile for `iid` to its attested `generation` digest."""
        if iid not in self._cloned_ids or not generation:
            return None
        current = self._by_id.get(iid)
        if current is None:
            return None
        rebound = replace(current, generation_digest=generation)
        self._by_id[iid] = rebound
        self._unbound_cloned_ids.discard(iid)
        return rebound

    def is_homogeneous(self) -> bool:
        """Return True when stored profiles are non-empty, measured, dedicated, and homogeneous."""
        profiles = self.all_profiles()
        return (
            bool(profiles)
            and not self._by_mix
            and all(profile.colocated_group is None and not profile.nominal for profile in profiles)
            and _reusable_homogeneous(profiles)
        )

    def clone_homogeneous(self, iid: str, *, generation: str = "") -> Profile | None:
        """Clone a conservative homogeneous fleet profile in memory for `iid`, or return None."""
        if not self.is_homogeneous():
            return None
        profiles = self.all_profiles()
        measured = [p for p in profiles if p.iid not in self._cloned_ids] or profiles
        template = copy.deepcopy(_conservative_template(measured))
        digest = generation if generation else template.generation_digest
        cloned = replace(template, iid=iid, generation_digest=digest)
        self._insert(cloned)
        self._cloned_ids.add(iid)
        if generation:
            self._unbound_cloned_ids.discard(iid)
        else:
            self._unbound_cloned_ids.add(iid)
        return cloned

    def bind_role_mix(
        self,
        group_by_id: dict[str, str],
        mix_for_group: Callable[[str], tuple[int, int]],
        role_for_id: Callable[[str], Role] | None = None,
    ) -> None:
        """Configure callbacks that select shared-device profiles by live role mix."""
        self._group_by_id.update(group_by_id)
        self._mix_for_group = mix_for_group
        self._role_for_id = role_for_id

    def _load_row(self, index: int, raw: Any) -> Profile:
        if not isinstance(raw, dict):
            raise ValueError(f"{self.path}: profile row {index} must be an object")
        iid = raw.get("iid")
        if not isinstance(iid, str) or not iid:
            raise ValueError(f"{self.path}: profile row {index}: iid must be a nonempty string")
        unknown = sorted(set(raw) - _FIELD_NAMES)
        if unknown:
            raise ValueError(
                f"{self.path}: profile {iid}: unknown profile field(s): {', '.join(unknown)}"
            )
        missing = sorted(name for name in _REQUIRED_FIELDS if name not in raw)
        if missing:
            raise ValueError(
                f"{self.path}: profile {iid}: missing profile field(s): {', '.join(missing)}"
            )
        try:
            return Profile(**raw)
        except ValueError as exc:
            raise ValueError(f"{self.path}: {exc}") from exc

    def get(
        self,
        iid: str,
        *,
        role_mix: tuple[int, int] | None = None,
        role: Role | None = None,
    ) -> Profile | None:
        """Return the profile for `iid`, matched by role mix and role on shared devices."""
        group = self._group_by_id.get(iid)
        if group is not None and iid in self._mix_iids:
            mix = role_mix
            if mix is None and self._mix_for_group is not None:
                mix = self._mix_for_group(group)
            if mix is None:
                return None
            target_role = role
            if target_role is None and self._role_for_id is not None:
                target_role = self._role_for_id(iid)
            if target_role is None:
                return None
            return self._by_mix.get((iid, group, *mix, target_role.value))
        return self._by_id.get(iid)

    def profiles_for_split(
        self,
        iids: Iterable[str],
        prefill: int,
        decode: int,
        roles: dict[str, Role] | None = None,
    ) -> tuple[Profile, ...]:
        """Return profiles for `iids` at a `(prefill, decode)` split, or `()` if incomplete."""
        selected = tuple(dict.fromkeys(iids))
        groups = {self._group_by_id.get(iid) for iid in selected if iid in self._group_by_id}
        if len(groups) > 1 and not self._mix_iids.isdisjoint(selected):
            return ()
        rows = tuple(
            self.get(iid, role_mix=(prefill, decode), role=roles.get(iid) if roles else None)
            for iid in selected
        )
        return tuple(row for row in rows if row is not None) if all(rows) else ()

    def put(self, profile: Profile) -> None:
        """Add or replace a profile and write the store file."""
        try:
            profile.validate()
        except ValueError as exc:
            raise ValueError(f"{self.path}: {exc}") from exc
        self._insert(profile)
        self._cloned_ids.discard(profile.iid)
        self._unbound_cloned_ids.discard(profile.iid)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        profiles = [*self._by_id.values(), *self._by_mix.values()]
        rows = [
            profile_row(profile)
            for profile in sorted(
                profiles,
                key=lambda p: (
                    p.iid,
                    p.colocated_group or "",
                    p.colocated_prefill_engines or 0,
                    p.colocated_decode_engines or 0,
                    p.colocated_target_role or "",
                ),
            )
        ]
        body = {"meta": stamp()["meta"], "profiles": rows}
        self.path.write_text(json.dumps(versioned(PROFILES, body), indent=2) + "\n")

    def all_profiles(self) -> tuple[Profile, ...]:
        """Return all stored profiles, including shared-device role-mix variants."""
        return (*self._by_id.values(), *self._by_mix.values())

    def profiles_for_engine(self, iid: str) -> tuple[Profile, ...]:
        """Return all stored profiles for engine `iid`."""
        return tuple(profile for profile in self.all_profiles() if profile.iid == iid)

    def engine_set_diff(self, iids: Iterable[str]) -> tuple[list[str], list[str]]:
        """Compare `iids` against stored profiles and return `(missing, extra)` engine IDs."""
        fleet = set(iids)
        stored = set(self._by_id) | self._mix_iids
        return sorted(fleet - stored), sorted(stored - fleet)

    def _rows_for(self, iids: Iterable[str] | None) -> list[Profile]:
        if iids is None:
            iids = set(self._by_id) | self._mix_iids
        return [profile for iid in dict.fromkeys(iids) if (profile := self.get(iid)) is not None]

    def mean_max_tokens(
        self, tpot_slo_s: float, batch_requests: float = 0.0, iids: Iterable[str] | None = None
    ) -> float | None:
        """Compute the mean KV token batch sustainable within `tpot_slo_s` across `iids`."""
        profiles = self._rows_for(iids)
        if not profiles:
            return None
        caps = [p.max_tokens(tpot_slo_s, batch_requests) for p in profiles]
        return sum(caps) / len(caps)

    def mean_token_interval(
        self, batch_tokens: float, batch_requests: float = 0.0, iids: Iterable[str] | None = None
    ) -> float | None:
        """Compute the mean token interval across `iids` at `(batch_tokens, batch_requests)`."""
        profiles = self._rows_for(iids)
        if not profiles:
            return None
        intervals = [p.token_interval(batch_tokens, batch_requests) for p in profiles]
        return sum(intervals) / len(intervals)

    def mean_decode_rps(
        self,
        tpot_slo_s: float,
        context_tokens: float,
        output_tokens: float,
        *,
        correction: float = 1.0,
        iids: Iterable[str] | None = None,
    ) -> float | None:
        """Compute the mean sustainable decode request rate within `tpot_slo_s` across `iids`."""
        profiles = self._rows_for(iids)
        if not profiles:
            return None
        capacities = [
            profile.decode_rps(
                tpot_slo_s,
                context_tokens,
                output_tokens,
                correction=correction,
            )
            for profile in profiles
        ]
        return sum(capacities) / len(capacities)

    def covers_decode(
        self, batch_requests: float, batch_tokens: float, iids: Iterable[str] | None = None
    ) -> bool:
        """Return True when every selected profile covers `(batch_requests, batch_tokens)`."""
        profiles = self._rows_for(iids)
        return bool(profiles) and all(
            profile.covers_decode(batch_requests, batch_tokens) for profile in profiles
        )

    def __len__(self) -> int:
        return len(set(self._by_id) | self._mix_iids)
