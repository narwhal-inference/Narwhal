"""Tests for dialect-scoped render-field prefix residency and body validation."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from narwhal.backends import load as load_backend
from narwhal.engines.prefix import CacheNamespace, block_identities
from narwhal.serving.completion import cacheable_render, completion_body_error
from narwhal.types import Role

from ..conftest import CONTRACT
from .conftest import MODEL

pytestmark = pytest.mark.anyio

CHAT: dict[str, Any] = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 4}
PROMPT: dict[str, Any] = {"prompt": "hi", "max_tokens": 4}
DOCS = [{"title": "Guide", "text": "Narwhal routes prefills."}]
TOKENS = [10, 11, 12, 13, 14]


def _seed_residency(router: Any, contract: Any, tokens: list[int] = TOKENS) -> None:
    """Populate `p0` with cached blocks for `tokens[:-1]` under `contract`."""
    blocks = block_identities(CacheNamespace(MODEL, contract.fingerprint()), tokens[:-1], 2)
    view = router.residency.view("p0")
    view.known = True
    view.block_size = 2
    view.sequence = 5
    view.groups = {"0": ("full_attention", None, set(blocks))}


@pytest.mark.parametrize(
    ("backend", "body", "architecture", "expected"),
    [
        ("vllm", {**CHAT, "documents": DOCS}, "Qwen3_5ForConditionalGeneration", True),
        ("vllm", {**CHAT, "reasoning_effort": "high"}, "Qwen3_5ForConditionalGeneration", True),
        (
            "vllm",
            {**CHAT, "documents": DOCS, "reasoning_effort": "low"},
            "Qwen3_5ForConditionalGeneration",
            True,
        ),
        ("vllm", {**CHAT, "reasoning_effort": "high"}, "GptOssForCausalLM", False),
        ("vllm", {**CHAT, "documents": DOCS}, "GptOssForCausalLM", True),
        ("vllm", {**CHAT, "truncate_prompt_tokens": 128}, "Qwen3_5ForConditionalGeneration", False),
        ("vllm", {**CHAT, "documents": DOCS, "chat_template_kwargs": "bad"}, "", False),
        ("sglang", {**CHAT, "reasoning_effort": "medium"}, "Qwen3_5ForConditionalGeneration", True),
        ("sglang", {**CHAT, "documents": DOCS}, "Qwen3_5ForConditionalGeneration", False),
        ("sglang", {**CHAT, "truncate_prompt_tokens": 128}, "", False),
        ("trtllm", {**CHAT, "documents": DOCS}, "", False),
        ("llamacpp", {**CHAT, "reasoning_effort": "low"}, "", False),
        (
            "vllm",
            {
                "messages": [
                    {
                        "role": "user",
                        "content": [{"type": "image_url", "image_url": {"url": "data:a"}}],
                    }
                ],
                "documents": DOCS,
            },
            "",
            False,
        ),
    ],
    ids=[
        "vllm-documents",
        "vllm-reasoning-effort",
        "vllm-both",
        "vllm-harmony-reasoning-effort",
        "vllm-harmony-documents",
        "vllm-truncate",
        "vllm-bad-kwargs",
        "sglang-reasoning-effort",
        "sglang-documents-unsupported",
        "sglang-truncate",
        "trtllm-documents",
        "llamacpp-reasoning-effort",
        "vllm-multimodal",
    ],
)
def test_cacheable_render_checks_dialect_capability(backend, body, architecture, expected):
    dialect = load_backend(backend).dialect

    assert cacheable_render(body, dialect, architecture=architecture) is expected


def test_cacheable_render_without_dialect_bypasses_all_render_fields():
    assert cacheable_render(CHAT) is True
    assert cacheable_render({**CHAT, "documents": DOCS}) is False
    assert cacheable_render({**CHAT, "reasoning_effort": "low"}) is False
    assert cacheable_render({**CHAT, "truncate_prompt_tokens": 16}) is False


@pytest.mark.parametrize(
    ("fleet", "architecture", "extra", "expected_cached"),
    [
        ({}, "Qwen3_5ForConditionalGeneration", {"documents": DOCS}, {"p0": 4}),
        ({}, "Qwen3_5ForConditionalGeneration", {"reasoning_effort": "high"}, {"p0": 4}),
        (
            {},
            "Qwen3_5ForConditionalGeneration",
            {"documents": DOCS, "reasoning_effort": "none"},
            {"p0": 4},
        ),
        ({}, "GptOssForCausalLM", {"reasoning_effort": "high"}, {}),
        ({}, "Qwen3_5ForConditionalGeneration", {"truncate_prompt_tokens": 4}, {}),
        (
            {"backend": "sglang", "connector": "mooncake"},
            "Qwen3_5ForConditionalGeneration",
            {"reasoning_effort": "medium"},
            {"p0": 4},
        ),
        (
            {"backend": "sglang", "connector": "mooncake"},
            "Qwen3_5ForConditionalGeneration",
            {"documents": DOCS},
            {},
        ),
        (
            {"backend": "sglang", "connector": "mooncake"},
            "Qwen3_5ForConditionalGeneration",
            {"truncate_prompt_tokens": 4},
            {},
        ),
    ],
    ids=[
        "vllm-documents",
        "vllm-reasoning-effort",
        "vllm-documents-and-effort",
        "vllm-harmony-effort-cold",
        "vllm-truncate-cold",
        "sglang-reasoning-effort",
        "sglang-documents-cold",
        "sglang-truncate-cold",
    ],
)
def test_prefix_cache_evidence_respects_dialect_render_fields(
    build, make_config, attestation_key, fleet, architecture, extra, expected_cached
):
    contract = dataclasses.replace(
        CONTRACT, speculative_config="disabled", model_architecture=architecture
    )
    app = build(
        make_config(
            [("p0", Role.PREFILL), ("d0", Role.DECODE)],
            engine_contract=contract,
            attestation_key_path=attestation_key,
            **fleet,
        )
    )
    router = app.state.router
    _seed_residency(router, contract)

    cached, sequences, identities = router.sizer.prefix_cache_evidence({**CHAT, **extra}, TOKENS)

    assert cached == expected_cached
    assert sequences == ({"p0": 5} if expected_cached else {})
    assert bool(identities) is bool(expected_cached)


async def test_vllm_chat_with_documents_and_reasoning_effort_tokenizes_and_hits_prefix_cache(
    build, connect, make_config, engines, journal, attestation_key
):
    contract = dataclasses.replace(
        CONTRACT,
        speculative_config="disabled",
        model_architecture="Qwen3_5ForConditionalGeneration",
    )
    app = build(
        make_config(
            [("p0", Role.PREFILL), ("d0", Role.DECODE)],
            tokenize=True,
            engine_contract=contract,
            attestation_key_path=attestation_key,
        )
    )
    _seed_residency(app.state.router, contract)
    app.state.router.lifecycle.identities_ready = True
    for host in ("p0", "d0"):
        engines.queue(f"{host}/tokenize", (200, {"count": len(TOKENS), "tokens": TOKENS}))
    client = await connect(app)

    response = await client.post(
        "/v1/chat/completions",
        json={**CHAT, "documents": DOCS, "reasoning_effort": "high"},
    )

    assert response.status_code == 200
    tok_bodies = [body for _, path, body in engines.requests if path == "/tokenize"]
    assert len(tok_bodies) == 1
    assert tok_bodies[0]["chat_template_kwargs"] == {
        "documents": DOCS,
        "reasoning_effort": "high",
        "enable_thinking": True,
    }
    [row] = journal()
    assert row["cached_tokens"] == {"p0": 4}


async def test_sglang_chat_with_reasoning_effort_tokenizes_and_hits_prefix_cache(
    build, connect, make_config, engines, journal, attestation_key
):
    contract = dataclasses.replace(
        CONTRACT,
        speculative_config="disabled",
        model_architecture="Qwen3_5ForConditionalGeneration",
    )
    app = build(
        make_config(
            [("p0", Role.PREFILL), ("d0", Role.DECODE)],
            backend="sglang",
            connector="mooncake",
            tokenize=True,
            engine_contract=contract,
            attestation_key_path=attestation_key,
        )
    )
    _seed_residency(app.state.router, contract)
    app.state.router.lifecycle.identities_ready = True
    for host in ("p0", "d0"):
        engines.queue(f"{host}/tokenize", (200, {"count": len(TOKENS), "tokens": TOKENS}))
    client = await connect(app)

    response = await client.post(
        "/v1/chat/completions",
        json={**CHAT, "reasoning_effort": "medium"},
    )

    assert response.status_code == 200
    tok_bodies = [body for _, path, body in engines.requests if path == "/tokenize"]
    assert len(tok_bodies) == 1
    assert tok_bodies[0]["reasoning_effort"] == "medium"
    [row] = journal()
    assert row["cached_tokens"] == {"p0": 4}


@pytest.mark.parametrize(
    ("path", "base"),
    [("/v1/completions", PROMPT), ("/v1/chat/completions", CHAT)],
    ids=["completions", "chat"],
)
@pytest.mark.parametrize(
    "fleet",
    [{}, {"backend": "sglang", "connector": "mooncake"}],
    ids=["vllm", "sglang"],
)
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("documents", "not-a-list"),
        ("documents", {"title": "a"}),
        ("documents", 123),
        ("documents", True),
        ("documents", ["text"]),
        ("documents", [123]),
        ("documents", [None]),
        ("reasoning_effort", 123),
        ("reasoning_effort", 0.5),
        ("reasoning_effort", True),
        ("reasoning_effort", ["high"]),
        ("reasoning_effort", {"level": "high"}),
        ("truncate_prompt_tokens", "64"),
        ("truncate_prompt_tokens", 1.5),
        ("truncate_prompt_tokens", True),
        ("truncate_prompt_tokens", 0),
        ("truncate_prompt_tokens", -1),
        ("truncate_prompt_tokens", -100),
        ("truncate_prompt_tokens", 2**63),
    ],
    ids=[
        "documents-string",
        "documents-object",
        "documents-int",
        "documents-bool",
        "documents-string-item",
        "documents-int-item",
        "documents-null-item",
        "reasoning-int",
        "reasoning-float",
        "reasoning-bool",
        "reasoning-list",
        "reasoning-dict",
        "truncate-string",
        "truncate-float",
        "truncate-bool",
        "truncate-zero",
        "truncate-minus-one",
        "truncate-negative",
        "truncate-overflow",
    ],
)
async def test_malformed_render_fields_answer_400_without_calling_engines(
    build, connect, make_config, engines, path, base, fleet, field, value
):
    client = await connect(build(make_config(tokenize=True, **fleet)))

    response = await client.post(path, json={**base, field: value})

    error = response.json()["error"]
    assert (response.status_code, error["type"], error["param"], error["code"]) == (
        400,
        "invalid_request_error",
        field,
        None,
    )
    assert engines.requests == []


@pytest.mark.parametrize(
    "fields",
    [
        {"documents": None, "reasoning_effort": None, "truncate_prompt_tokens": None},
        {"documents": [], "reasoning_effort": "low", "truncate_prompt_tokens": 1},
        {"documents": DOCS, "reasoning_effort": "high", "truncate_prompt_tokens": 4096},
    ],
    ids=["nulls", "minimal", "populated"],
)
def test_completion_body_error_accepts_valid_render_fields(fields):
    assert completion_body_error({**CHAT, **fields}) is None
