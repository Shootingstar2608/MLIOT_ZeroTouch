import json

import pytest

from team_agent.contracts import ImageInput
from team_agent.trajectory import Trajectory

from conftest import reply


def test_trajectory_redacts_nested_keys_values_and_final_errors(tmp_path):
    trace = Trajectory(tmp_path, secrets=("do-not-log",))
    trace.record("tool", nested={"do-not-log": ["text do-not-log"]})
    trace.finish("error", message="do-not-log")
    text = trace.path.read_text()
    assert "do-not-log" not in text and "[REDACTED]" in text
    assert json.loads(text)["status"] == "error"
    assert not trace.path.with_suffix(".json.tmp").exists()


async def test_vision_uses_same_gateway_client_and_records_response(model_factory):
    parts = model_factory([reply('{"text":"Dấu ✓", "uncertain_fields":["số tiền"]}')])
    model, _, trace, requests, _ = parts
    result = await model.vision([ImageInput("image/png", "fake", 20, 30)], "read")
    assert result.text == "Dấu ✓" and result.uncertain_fields == ["số tiền"]
    assert requests[0]["response_format"] == {"type": "json_object"}
    assert json.loads(trace.path.read_text())["events"][0]["purpose"] == "vision"
    await model.close()


async def test_malformed_vision_output_does_not_silently_become_valid_data(model_factory):
    from team_agent.contracts import ModelProtocolError
    model, *_ = model_factory([reply('{"text":2,"uncertain_fields":[]}')])
    with pytest.raises(ModelProtocolError):
        await model.vision([ImageInput("image/png", "fake", 1, 1)], "read")
    await model.close()
