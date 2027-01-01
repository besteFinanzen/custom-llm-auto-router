"""Regression tests: onboarding must keep /v1/models discovery authenticated."""
from __future__ import annotations

import importlib.util
import json
import pathlib
import sys
from types import ModuleType

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = REPO / ".opencode" / "skills" / "worktracker-setup" / "scripts" / "onboard.py"


def _load_onboard() -> ModuleType:
    spec = importlib.util.spec_from_file_location("worktracker_onboard", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def onboard(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.delenv("OPENCODE_ROUTER_TOKEN", raising=False)
    monkeypatch.delenv("ROUTER_API_KEY", raising=False)
    module = _load_onboard()

    def _offline(*args: object, **kwargs: object) -> object:
        raise module.SetupError("offline in unit test")

    monkeypatch.setattr(module, "check_health", _offline)
    return module


def _run_onboard(onboard: ModuleType, tmp_path: pathlib.Path, extra: list[str] | None = None) -> dict:
    config = tmp_path / "opencode.jsonc"
    token_file = tmp_path / "router-token"
    if not token_file.exists():
        onboard.write_private(token_file, "wt_test_router_secret")
    argv = [
        "--url", "https://router.example.invalid",
        "--project", str(tmp_path),
        "--repo", str(REPO),
        "--config", str(config),
        "--token-file", str(token_file),
        "--plugin-source", str(REPO / "integrations" / "opencode" / "plugins" / "router-tags"),
        "--plugin-dir", str(tmp_path / "plugins" / "router-tags"),
        "--no-hook",
        "--no-wakatime",
        "--no-presence",
        "--allow-unreachable",
        "--yes",
        "--no-prompt",
        "--json",
    ]
    if extra:
        argv.extend(extra)
    assert onboard.main(argv) == 0
    return json.loads(config.read_text(encoding="utf-8"))


def _plugin_options(parsed: dict) -> dict:
    for entry in parsed["plugins"]:
        if isinstance(entry, dict) and "router-tags" in entry["package"]:
            return entry["options"]
    raise AssertionError("router-tags plugin entry missing")


def test_onboarding_writes_and_keeps_file_key_for_discovery(
    onboard: ModuleType, tmp_path: pathlib.Path
) -> None:
    config = tmp_path / "opencode.jsonc"
    token_file = tmp_path / "router-token"
    # Pre-existing literal plugin apiKey from an older setup: replaced by a file ref.
    config.write_text(
        json.dumps({
            "plugins": [{
                "package": str(tmp_path / "plugins" / "router-tags"),
                "options": {"baseURL": "https://old.example", "apiKey": "wt_literal_secret"},
            }]
        }),
        encoding="utf-8",
    )

    parsed = _run_onboard(onboard, tmp_path)
    options = _plugin_options(parsed)
    expected_ref = "{file:" + str(token_file.resolve()) + "}"
    assert options["apiKey"] == expected_ref
    assert options["baseURL"] == "https://router.example.invalid"
    assert "wt_literal_secret" not in config.read_text(encoding="utf-8")
    assert parsed["providers"]["router"]["settings"]["apiKey"] == expected_ref

    # A later onboarding run (e.g. for a brand-new project) must not strip apiKey.
    parsed_again = _run_onboard(onboard, tmp_path)
    assert _plugin_options(parsed_again)["apiKey"] == expected_ref


def test_onboarding_api_key_env_overrides_file_reference(
    onboard: ModuleType, tmp_path: pathlib.Path
) -> None:
    _run_onboard(onboard, tmp_path)
    parsed = _run_onboard(onboard, tmp_path, ["--api-key-env", "CUSTOM_ROUTER_KEY"])
    options = _plugin_options(parsed)
    assert options["apiKeyEnv"] == "CUSTOM_ROUTER_KEY"
    assert options["apiKey"] == "{env:CUSTOM_ROUTER_KEY}"


def test_merge_preserves_reference_keys_but_strips_literals(
    onboard: ModuleType, tmp_path: pathlib.Path
) -> None:
    text = json.dumps({
        "plugins": [{
            "package": "./plugins/router-tags",
            "options": {"apiKey": "{file:/home/u/.config/opencode/router-token}", "refreshSeconds": 60},
        }]
    })
    merged, _ = onboard.merge_opencode_config(
        text,
        {},
        "https://router.example.com",
        None,
        "./plugins/router-tags",
        tmp_path,
        include_provider=False,
        include_fallback_models=False,
        plugin_options={"baseURL": "https://router.example.com"},
    )
    options = json.loads(merged)["plugins"][0]["options"]
    assert options["apiKey"] == "{file:/home/u/.config/opencode/router-token}"
    assert options["refreshSeconds"] == 60
