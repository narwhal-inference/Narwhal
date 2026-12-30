"""Tests for `narwhal config validate` and `narwhal config inspect`."""

from __future__ import annotations

import json
import re

import pytest

from narwhal import command
from narwhal.config.cli import main
from narwhal.config.inspection import inspect_config
from narwhal.config.loading import load


@pytest.mark.parametrize("entry", [main, command.main], ids=["config", "narwhal-root"])
def test_validate_reports_the_absolute_fleet_path_and_engine_count(
    fleet, write_fleet, tmp_path, monkeypatch, capsys, entry
):
    path = write_fleet(fleet)
    monkeypatch.chdir(tmp_path)
    argv = ["validate", "--fleet", path.name]

    status = entry(argv if entry is main else ["config", *argv])

    out, err = capsys.readouterr()
    assert (status, err) == (0, "")
    assert str(path.resolve()) in out
    assert "2 engines" in out


def test_inspect_prints_the_effective_configuration(fleet, write_fleet, capsys):
    path = write_fleet(fleet)

    status = main(["inspect", "--fleet", str(path)])

    out = capsys.readouterr().out
    unwrapped = re.sub(r"[│\s]+", "", out)
    assert status == 0
    assert "Effective configuration" in out
    assert str(path.resolve()) in unwrapped
    assert "2 engines" in out
    assert "SLO targets" in out
    assert "Artifacts" in out


@pytest.mark.parametrize("action", ["validate", "inspect"])
@pytest.mark.parametrize("placement", ["first", "last"])
def test_json_format_writes_one_result_holding_the_effective_configuration(
    fleet, write_fleet, capsys, action, placement
):
    path = write_fleet(fleet)
    argv = [action, "--fleet", str(path)]

    status = main(
        ["--format", "json", *argv] if placement == "first" else [*argv, "--format", "json"]
    )

    result = json.loads(capsys.readouterr().out)
    assert (status, result["status"], result["errors"]) == (0, "success", [])
    assert result["operation"] == f"config {action}"
    assert result["data"] == inspect_config(load(path), path)


@pytest.mark.parametrize("action", ["validate", "inspect"])
@pytest.mark.parametrize(
    ("settings", "cause"),
    [(None, "missing.json"), ({"slo.ttft_s": 0}, "slo.ttft_s"), ({"engines": []}, "engines")],
    ids=["missing", "out-of-range", "no-engines"],
)
def test_a_fleet_file_that_fails_to_load_exits_with_status_2_naming_the_path_and_cause(
    fleet_with, tmp_path, capsys, action, settings, cause
):
    path = tmp_path / "missing.json" if settings is None else fleet_with(settings)

    status = main([action, "--fleet", str(path)])

    out, err = capsys.readouterr()
    assert (status, out) == (2, "")
    assert f"config {action}" in err
    assert str(path) in err
    assert cause in err


def test_validate_needs_neither_the_engines_nor_the_engine_key(
    complete_fleet, write_fleet, monkeypatch
):
    monkeypatch.delenv("NARWHAL_TEST_ENGINE_KEY", raising=False)

    assert main(["validate", "--fleet", str(write_fleet(complete_fleet))]) == 0


@pytest.mark.parametrize(
    ("settings", "code"),
    [({"slo.ttft_s": 0}, "invalid_input"), (None, "input_missing")],
    ids=["invalid", "missing"],
)
def test_json_format_reports_a_fleet_that_fails_to_load_as_invalid_input(
    fleet_with, tmp_path, capsys, settings, code
):
    path = tmp_path / "missing.json" if settings is None else fleet_with(settings)

    status = main(["validate", "--fleet", str(path), "--format", "json"])

    result = json.loads(capsys.readouterr().out)
    assert (status, result["status"], result["errors"][0]["code"]) == (2, "invalid_input", code)
    assert not result["data"]


@pytest.mark.parametrize(
    ("argv", "code"),
    [(["inspect", "--help"], 0), ([], 2), (["frobnicate"], 2), (["validate"], 2)],
    ids=["help", "no-action", "unknown-action", "no-fleet"],
)
def test_help_and_argument_errors_exit_with_a_usage_message(capsys, argv, code):
    with pytest.raises(SystemExit) as excinfo:
        main(argv)

    assert excinfo.value.code == code
    assert "usage:" in "".join(capsys.readouterr())


def test_yaml_syntax_and_field_errors_render_left_gutter_snippets_and_redact_secrets(
    tmp_path, monkeypatch, capsys
):
    syntax_yaml = tmp_path / "broken.yaml"
    syntax_yaml.write_text(
        "apiVersion: narwhal-inference.com/v1alpha1\n"
        "kind: NarwhalFleet\n"
        "spec:\n"
        '  routerToken: "yaml-inline-secret-token-777"\n'
        "  slo: [unclosed\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("NO_COLOR", "1")
    assert main(["validate", "--fleet", str(syntax_yaml)]) == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert "is not valid YAML" in err
    assert f"{syntax_yaml}:5:" in err
    assert " 4 │ " in err
    assert " 5 │ " in err
    assert "^" in err
    assert "Fix:" in err
    assert "Docs: https://docs.narwhal-inference.com/reference/configuration/narwhalfleet/" in err
    assert "yaml-inline-secret-token-777" not in err
    assert "[REDACTED]" in err
    assert not any(ch in err for ch in ("┐", "┘", "┤"))

    field_yaml = tmp_path / "invalid-field.yaml"
    field_yaml.write_text(
        "apiVersion: narwhal-inference.com/v1alpha1\n"
        "kind: NarwhalFleet\n"
        "metadata:\n"
        "  name: fleet\n"
        "  namespace: prod\n"
        "spec:\n"
        "  controlTokenSecret:\n"
        "    name: prod-control-secret-ref\n"
        "    key: token\n"
        "  unexpectedField: true\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    assert (
        command.main(["--color", "always", "config", "validate", "--fleet", str(field_yaml)]) == 2
    )
    colored_err = capsys.readouterr().err
    assert "spec.unexpectedField" in colored_err
    assert f"{field_yaml}:10:3" in colored_err
    assert "^^^^^^^^^^^^^^^" in colored_err
    assert "prod-control-secret-ref" not in colored_err
    assert "\x1b]8;" in colored_err

    assert main(["validate", "--fleet", str(field_yaml), "--format", "json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "invalid_input"
    assert payload["exit_code"] == 2
    assert "spec.unexpectedField" in payload["errors"][0]["message"]


def test_json_syntax_and_field_errors_render_left_gutter_snippets_and_redact_credentials(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("NO_COLOR", "1")
    syntax_json = tmp_path / "broken.json"
    syntax_json.write_text(
        '{\n  "schema": "narwhal.fleet",\n  "api_key": "json-inline-secret-555",\n  "slo": {\n',
        encoding="utf-8",
    )
    assert main(["validate", "--fleet", str(syntax_json)]) == 2
    err = capsys.readouterr().err
    assert f"{syntax_json}:" in err
    assert "│" in err
    assert "^" in err
    assert "Fix:" in err
    assert "narwhal config validate" in err
    assert "json-inline-secret-555" not in err

    field_json = tmp_path / "bad-fleet.json"
    field_json.write_text(
        "{\n"
        '  "schema": "narwhal.fleet",\n'
        '  "schema_version": 2,\n'
        '  "model": "served",\n'
        '  "engines": [\n'
        '    {"iid": "p0", "url": "http://admin:top-secret-pw@127.0.0.1:0", "role": "prefill"}\n'
        "  ],\n"
        '  "slo": {"ttft_s": 2.0, "tpot_s": 0.1}\n'
        "}\n",
        encoding="utf-8",
    )
    assert main(["inspect", "--fleet", str(field_json)]) == 2
    inspect_err = capsys.readouterr().err
    assert f"{field_json}:6:26" in inspect_err
    assert "http://[REDACTED]@127.0.0.1:0" in inspect_err
    assert "top-secret-pw" not in inspect_err
    assert "^" * len('"http://[REDACTED]@127.0.0.1:0"') in inspect_err
    assert (
        "Docs: https://docs.narwhal-inference.com/reference/configuration/router-fleet-file/"
        in inspect_err
    )

    valid_json = tmp_path / "valid-fleet.json"
    valid_json.write_text(
        field_json.read_text(encoding="utf-8").replace(
            "http://admin:top-secret-pw@127.0.0.1:0", "http://127.0.0.1:8000"
        ),
        encoding="utf-8",
    )
    assert main(["diff", "--left", str(valid_json), "--right", str(field_json)]) == 2
    diff_err = capsys.readouterr().err
    assert f"{field_json}:6:26" in diff_err
    assert "top-secret-pw" not in diff_err


def test_diagnostics_redact_nested_passwords_guard_secret_symlinks_and_align_tabs_and_ranges(
    tmp_path, monkeypatch
):
    import io

    from narwhal.terminal.diagnostics import locate_spans, render_diagnostic

    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("HF_HUB_DISABLE_IMPLICIT_TOKEN", "1")

    nested_yaml = tmp_path / "fleet.yaml"
    nested_yaml.write_text(
        "apiVersion: narwhal-inference.com/v1alpha1\n"
        "kind: NarwhalFleet\n"
        "metadata:\n"
        "  name: demo\n"
        "spec:\n"
        "  ssh:\n"
        "    passwords:\n"
        "      host-127.0.0.1: SuperSecretSshPassword123\n"
        "    hosts:\n"
        "    - name: node-1\n"
        "      destination: root@127.0.0.1\n"
        "  engines:\n"
        "    nodes:\n"
        "    - node: ghost-a\n"
        "    - node: ghost-b\n",
        encoding="utf-8",
    )
    buf = io.StringIO()
    render_diagnostic(
        command="narwhal config",
        operation="validate",
        detail="spec.ssh.passwords is no field of spec.ssh",
        source_path=nested_yaml,
        file=buf,
    )
    rendered = buf.getvalue()
    assert "SuperSecretSshPassword123" not in rendered
    assert "[REDACTED]" in rendered
    assert "127.0.0.1" in rendered

    range_spans = locate_spans(
        nested_yaml,
        ["spec.engines.nodes[0..1].node: ghost-a is no host of spec.ssh.hosts"],
    )
    assert len(range_spans) == 1
    assert range_spans[0].line == 14

    secret_target = tmp_path / "narwhal-fleet-secrets.yaml"
    secret_target.write_text("passwords:\n  host-1: RealSecret999\n", encoding="utf-8")
    symlink_path = tmp_path / "innocent-link.yaml"
    symlink_path.symlink_to(secret_target)
    sym_buf = io.StringIO()
    render_diagnostic(
        command="narwhal config",
        operation="validate",
        detail="invalid manifest",
        source_path=symlink_path,
        file=sym_buf,
    )
    assert "RealSecret999" not in sym_buf.getvalue()

    tab_json = tmp_path / "tabbed.json"
    tab_text = '{\n\t\t"bad": tru\n}\n'
    tab_json.write_text(tab_text, encoding="utf-8")
    try:
        json.loads(tab_text)
    except json.JSONDecodeError as exc:
        tab_buf = io.StringIO()
        render_diagnostic(
            command="narwhal config",
            operation="validate",
            detail=str(exc),
            error=exc,
            source_path=tab_json,
            file=tab_buf,
        )
        tab_out = tab_buf.getvalue()
        code_row = next(line for line in tab_out.splitlines() if '"bad": tru' in line)
        caret_row = next(line for line in tab_out.splitlines() if "^" in line)
        assert caret_row.index("^") == code_row.index("tru")


def test_secret_named_files_never_emit_source_snippets(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("NO_COLOR", "1")
    secret_path = tmp_path / "fleet-secrets.yaml"
    secret_path.write_text("rawSecretLineShouldNeverAppear: PlainValue999\n", encoding="utf-8")

    assert main(["validate", "--fleet", str(secret_path)]) == 2
    err = capsys.readouterr().err
    assert "PlainValue999" not in err
    assert "rawSecretLineShouldNeverAppear" not in err
