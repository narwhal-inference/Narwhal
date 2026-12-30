"""Tests for the HTTP dialect of each backend."""

from __future__ import annotations

import pytest

from narwhal.backends import load


def dialect(name):
    """Dialect of a backend."""
    return load(name).dialect


@pytest.mark.parametrize(
    ("name", "headers", "fields"),
    [
        ("vllm", {"x-request-id": "r1"}, {}),
        ("sglang", {}, {"rid": "r1"}),
        ("trtllm", {"x-request-id": "r1"}, {}),
        ("llamacpp", {"x-request-id": "r1"}, {}),
    ],
)
def test_request_id_travels_where_the_engine_reads_it(name, headers, fields):
    assert dialect(name).request_id("r1") == (headers, fields)


@pytest.mark.parametrize(
    ("name", "fields"),
    [
        ("vllm", {"return_token_ids": True, "stream_interval": 1}),
        ("sglang", {"return_token_ids": True}),
        ("trtllm", {}),
        ("llamacpp", {}),
    ],
)
def test_token_id_fields_ask_for_per_chunk_token_ids_where_the_engine_streams_them(name, fields):
    assert dialect(name).token_id_fields() == fields


@pytest.mark.parametrize(
    ("endpoint", "refused", "streams"),
    [
        ("/v1/chat/completions",
         ("return_token_ids", "return_prompt_token_ids", "return_meta_info"), False),
        ("/v1/completions", (), True),
    ],
)  # fmt: skip
def test_sglang_streams_token_ids_on_completions_and_refuses_them_on_chat(
    endpoint, refused, streams
):
    assert dialect("sglang").stream_refused_fields(endpoint) == refused
    assert dialect("sglang").streams_token_ids(endpoint) is streams


def server_info(model="m", context=4096, inputs=4090):
    """SGLang server information of a model."""
    return {"served_model_name": model, "context_length": context, "max_req_input_len": inputs}


@pytest.mark.parametrize(
    ("payload", "limit"),
    [
        pytest.param(server_info(), 4090, id="input-cap"),
        pytest.param(server_info(context=2048), 2048, id="context"),
        pytest.param(server_info(model="other"), None, id="other-model"),
        pytest.param(server_info(context=0), None, id="zero"),
        pytest.param(server_info(context="4096"), None, id="string"),
    ],
)
def test_sglang_context_limit_is_the_smaller_of_context_and_input_cap(payload, limit):
    assert dialect("sglang").context_limit(payload, "m") == limit


def test_sglang_peerless_fields_name_the_fake_bootstrap_host_and_a_fresh_room():
    first, second = dialect("sglang").peerless_fields(), dialect("sglang").peerless_fields()

    assert first["bootstrap_host"] == "2.2.2.2"
    assert first["bootstrap_room"] != second["bootstrap_room"]


@pytest.mark.parametrize(
    ("payloads", "seconds"),
    [
        pytest.param([{"Server-Timing": "gen_kv_transfer;dur=250"}], 0.25, id="duration"),
        pytest.param([{}, {"Server-Timing": "q;dur=5, ctx_kv_transfer;desc=x;dur=40"}], 0.04,
                     id="among-others"),
        pytest.param([{"Server-Timing": "gen_kv_transfer;dur=abc, kv_transfer;dur=0"}], None,
                     id="unreadable"),
        pytest.param([{"Server-Timing": "gen_kv_transfer;desc=1"}], None, id="no-duration"),
        pytest.param([{"Server-Timing": 3}], None, id="not-text"),
    ],
)  # fmt: skip
def test_trtllm_leg_transfer_seconds_reads_the_kv_transfer_timing(payloads, seconds):
    assert dialect("trtllm").leg_transfer_seconds(payloads) == seconds


@pytest.mark.parametrize(
    ("name", "payload", "count"),
    [
        ("trtllm", {"usage": {"completion_tokens": 12}}, 12),
        ("trtllm", {"usage": {"completion_tokens": -1}}, None),
        ("trtllm", {"choices": []}, None),
        ("llamacpp", {"timings": {"predicted_n": 16}}, 16),
        ("llamacpp", {"timings": {"predicted_n": 1.5}}, None),
        ("llamacpp", {}, None),
    ],
)
def test_stream_output_tokens_reads_the_engines_own_count(name, payload, count):
    assert dialect(name).stream_output_tokens(payload) == count


def test_llamacpp_tokenize_requests_parse_special_tokens_as_a_completion_does():
    expected = {"content": "hi", "add_special": True, "parse_special": True}

    assert dialect("llamacpp").tokenize_request("m", {"prompt": "hi"}) == expected
    assert dialect("llamacpp").rendered_tokenize_request("m", "hi", {}) == expected


@pytest.mark.parametrize(
    ("payload", "count"), [({"tokens": [1, 2, 3]}, 3), ({"tokens": 3}, None), ([], None)]
)
def test_llamacpp_tokenize_response_counts_the_returned_tokens(payload, count):
    assert dialect("llamacpp").tokenize_response(payload) == count


@pytest.mark.parametrize(
    ("props", "limit"),
    [
        ({"default_generation_settings": {"n_ctx": 2048}}, 2048),
        ({"default_generation_settings": {"n_ctx": 0}}, None),
        ({"default_generation_settings": []}, None),
        ([], None),
    ],
)
def test_llamacpp_context_limit_is_the_context_of_one_slot(props, limit):
    assert dialect("llamacpp").context_limit(props, "m") == limit


def test_vllm_tokenize_request_merges_documents_and_reasoning_effort_into_template_kwargs():
    vllm = dialect("vllm")
    user_kwargs = {"custom": 1}
    body = {
        "messages": [{"role": "user", "content": "hi"}],
        "documents": [{"title": "a", "text": "body"}],
        "reasoning_effort": "high",
        "truncate_prompt_tokens": 64,
        "chat_template_kwargs": user_kwargs,
    }

    payload = vllm.tokenize_request("m", body)

    assert payload == {
        "model": "m",
        "messages": [{"role": "user", "content": "hi"}],
        "chat_template_kwargs": {
            "custom": 1,
            "documents": [{"title": "a", "text": "body"}],
            "reasoning_effort": "high",
            "enable_thinking": True,
        },
    }
    assert user_kwargs == {"custom": 1}
    assert "documents" not in payload
    assert "reasoning_effort" not in payload
    assert "truncate_prompt_tokens" not in payload


def test_vllm_tokenize_request_respects_explicit_enable_thinking_and_none_effort():
    vllm = dialect("vllm")

    explicit = vllm.tokenize_request(
        "m",
        {
            "messages": [{"role": "user", "content": "hi"}],
            "reasoning_effort": "low",
            "chat_template_kwargs": {"enable_thinking": False},
        },
    )
    disabled = vllm.tokenize_request(
        "m",
        {
            "messages": [{"role": "user", "content": "hi"}],
            "reasoning_effort": "none",
        },
    )
    nulls = vllm.tokenize_request(
        "m",
        {
            "messages": [{"role": "user", "content": "hi"}],
            "documents": None,
            "reasoning_effort": None,
        },
    )
    bad_kwargs = vllm.tokenize_request(
        "m",
        {
            "messages": [{"role": "user", "content": "hi"}],
            "documents": [{"title": "a", "text": "b"}],
            "chat_template_kwargs": "invalid",
        },
    )

    assert explicit["chat_template_kwargs"] == {
        "enable_thinking": False,
        "reasoning_effort": "low",
    }
    assert disabled["chat_template_kwargs"] == {
        "reasoning_effort": "none",
        "enable_thinking": False,
    }
    assert "chat_template_kwargs" not in nulls
    assert bad_kwargs["chat_template_kwargs"] == "invalid"


def test_vllm_render_fields_cacheable_scopes_harmony_and_bad_kwargs():
    vllm = dialect("vllm")
    body = {"messages": [{"role": "user", "content": "hi"}]}

    assert vllm.cacheable_render_fields == ("documents", "reasoning_effort")
    assert vllm.render_fields_cacheable(body, architecture="Qwen3_5ForConditionalGeneration") == (
        "documents",
        "reasoning_effort",
    )
    assert vllm.render_fields_cacheable(body, architecture="GptOssForCausalLM") == ("documents",)
    assert vllm.render_fields_cacheable({**body, "chat_template_kwargs": "bad"}) == ()


def test_sglang_tokenize_request_forwards_reasoning_effort_only():
    sglang = dialect("sglang")
    body = {
        "messages": [{"role": "user", "content": "hi"}],
        "documents": [{"title": "a", "text": "body"}],
        "reasoning_effort": "medium",
        "truncate_prompt_tokens": 64,
    }

    payload = sglang.tokenize_request("m", body)

    assert payload == {
        "model": "m",
        "messages": [{"role": "user", "content": "hi"}],
        "reasoning_effort": "medium",
    }
    assert sglang.cacheable_render_fields == ("reasoning_effort",)


def test_dialect_forwards_truncate_prompt_tokens_on_completions_when_listed():
    from narwhal.engines.dialect import EngineDialect

    class TruncatingDialect(EngineDialect):
        """Test dialect that forwards truncation on both chat and completion prompts."""

        name = "truncating"
        tokenize_passthrough = ("truncate_prompt_tokens",)
        render_passthrough = ("documents", "reasoning_effort")
        cacheable_render_fields = ("documents", "reasoning_effort", "truncate_prompt_tokens")

        def request_id(self, rid):
            return {}, {}

        def token_id_fields(self):
            return {}

    custom = TruncatingDialect()
    assert custom.tokenize_request("m", {"prompt": "hi", "truncate_prompt_tokens": 32}) == {
        "model": "m",
        "prompt": "hi",
        "truncate_prompt_tokens": 32,
    }
    assert custom.render_request(
        "m",
        {
            "messages": [{"role": "user", "content": "hi"}],
            "documents": [{"title": "t", "text": "x"}],
            "reasoning_effort": "low",
        },
    ) == {
        "model": "m",
        "messages": [{"role": "user", "content": "hi"}],
        "documents": [{"title": "t", "text": "x"}],
        "reasoning_effort": "low",
    }
