"""Prompt-free request features for the cost-per-successful-turn policy."""
from __future__ import annotations

import pytest

from features import RequestFeatures, as_vector, build, hard_rule, is_correction

PRESET = {"name": "high", "max_cost": 5.0, "min_context": 0}


def _build(body, meta=None, policy=None, preset=PRESET, job=None):
    return build(body, meta or {}, policy=policy or {}, preset=preset, job=job)


def test_counts_turns_tools_and_reserve():
    body = {
        "max_tokens": 1234,
        "tools": [{"type": "function"}],
        "messages": [
            {"role": "system", "content": "be brief"},
            {"role": "user", "content": "do the thing"},
            {"role": "assistant", "content": None,
             "tool_calls": [{"id": "1"}, {"id": "2"}]},
            {"role": "tool", "content": "ok"},
            {"role": "assistant", "content": None, "function_call": {"name": "f"}},
            {"role": "user", "content": "thanks"},
        ],
    }
    features = _build(body, {"session": "s1", "project": "proj"})

    assert features.prompt_tokens > 0
    assert features.output_reserve == 1234
    assert features.message_count == 6
    assert features.user_turns == 2
    assert features.assistant_turns == 2
    assert features.tool_calls == 3  # two tool_calls + one legacy function_call
    assert features.tool_results == 1
    assert features.has_tools is True
    assert features.has_image is False
    assert features.json_mode is False
    assert features.session == "s1"
    assert features.project_id == "proj"
    assert features.preset == "high"
    # three tool calls cross the default hard threshold
    assert features.task_class == "hard"


def test_image_and_json_mode_detection():
    body = {
        "response_format": {"type": "json_object"},
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": "what is this"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,xx"}},
        ]}],
    }
    features = _build(body, policy={"routing": {"hard": {"min_prompt_tokens": 10**9}}})

    assert features.has_image is True
    assert features.json_mode is True
    assert "image input" in features.hard_reasons


@pytest.mark.parametrize(("text", "expected"), [
    ("that's wrong", True),
    ("No, use the other file", True),
    ("It still fails", True),
    ("that doesn't work", True),
    ("try again", True),
    ("this is not what I asked", True),
    ("add error handling", False),
    ("no problem", False),
    ("still working on it", False),
    ("please refactor this module", False),
    ("", False),
])
def test_correction_detection(text, expected):
    assert is_correction(text) is expected


def test_correction_counts_only_after_an_assistant_turn():
    body = {"messages": [
        {"role": "user", "content": "do it"},
        {"role": "assistant", "content": "done"},
        {"role": "assistant", "content": "done again"},
        {"role": "user", "content": "that's wrong"},
    ]}
    features = _build(body)

    assert features.is_correction is True
    assert any("correction" in reason for reason in features.hard_reasons)


def test_hard_thresholds_are_policy_configurable():
    body = {"messages": [{"role": "user", "content": "x" * 400}]}
    policy = {"routing": {"hard": {"min_prompt_tokens": 10}}}
    features = _build(body, policy=policy)

    assert features.task_class == "hard"
    assert hard_rule(features, policy) is True
    relaxed = _build(body, policy={"routing": {"hard": {"min_prompt_tokens": 10**9}}})
    assert relaxed.task_class == "standard"


def test_tool_call_and_message_thresholds_mark_hard():
    tools = {"messages": [
        {"role": "assistant", "content": None,
         "tool_calls": [{"id": "1"}, {"id": "2"}, {"id": "3"}]},
        {"role": "user", "content": "continue"},
    ]}
    assert _build(tools).task_class == "hard"

    chatty = {"messages": (
        [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}] * 6
        + [{"role": "user", "content": "c"}])}
    features = _build(chatty)
    assert features.message_count >= 12
    assert features.user_turns >= 3
    assert features.task_class == "hard"


def test_explicit_task_class_is_authoritative():
    body = {"messages": [{"role": "user", "content": "x" * 200000}]}
    policy = {"routing": {"hard": {"min_prompt_tokens": 10}}}

    assert _build(body, {"task_class": "hard"}, policy=policy).task_class == "hard"

    opted_out = _build(body, {"task_class": "standard"}, policy=policy)
    assert opted_out.task_class == "standard"
    assert opted_out.explicit_task_class is True
    assert hard_rule(opted_out, policy) is False

    mechanical = _build(body, {"task_class": "mechanical"}, policy=policy)
    assert mechanical.task_class == "mechanical"


def test_aux_kinds_default_to_mechanical():
    body = {"messages": [{"role": "user", "content": "x" * 200000}]}
    policy = {"aux_kinds": ["title", "compaction"],
              "routing": {"hard": {"min_prompt_tokens": 1}}}
    features = _build(body, {"kind": "title"}, policy=policy)

    assert features.task_class == "mechanical"
    assert features.kind == "title"


def test_job_name_comes_from_profile_or_metadata():
    assert _build({}, {"job": "review"}).job == "review"
    assert _build({}, {}, job={"name": "profiled"}).job == "profiled"


def test_vector_matches_documented_order():
    body = {
        "tools": [{"type": "function"}],
        "messages": [{"role": "user", "content": "hi"},
                     {"role": "assistant", "content": "hi"},
                     {"role": "user", "content": "that's wrong"}],
    }
    features = _build(body)

    vector = as_vector(features)
    assert len(vector) == 12
    assert vector[0] == 1.0
    assert vector[3] == 1.0
    assert vector[5] == 0.0
    assert vector[6] == 0.0
    assert vector[9] == 1.0
    assert vector[10] == 1.0
    assert vector[11] == 0.0

    assert as_vector(features, dim=4) == vector[:4]
    padded = as_vector(features, dim=14)
    assert padded[:12] == vector
    assert padded[12:] == [0.0, 0.0]


def test_build_tolerates_missing_body_and_bad_meta():
    features = build(None, {}, policy={}, preset=None, job=None)

    assert isinstance(features, RequestFeatures)
    assert features.message_count == 0
    assert features.task_class == "standard"
    assert features.preset == ""
