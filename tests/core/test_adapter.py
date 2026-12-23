from pathlib import Path

import pytest

from team_agent.environment_adapter import HarborToolContext


async def test_adapter_maps_actual_harbor_return_code_and_transfer_keywords(model_factory, environment, tmp_path):
    model, budget, _, _, _ = model_factory([])
    ctx = HarborToolContext(environment=environment, budget=budget, model=model,
                           scratch_dir=tmp_path / "scratch")
    result = await ctx.exec("printf hello", timeout_sec=1.2)
    assert result.exit_code == 0 and result.stdout == "hello" and result.stderr == ""
    assert environment.commands == [("printf hello", 2)]
    await ctx.download_file("/app/output/result.json", str(tmp_path / "scratch/result.json"))
    kind, args = environment.transfers[0]
    assert kind == "download" and args["source_path"] == "/app/output/result.json"
    assert args["target_path"] == tmp_path / "scratch/result.json"
    for bad in [str(tmp_path / "outside.txt"), "/etc/passwd"]:
        with pytest.raises(ValueError):
            await ctx.upload_file(bad, "/app/output/result")
    with pytest.raises(ValueError):
        await ctx.download_file("/app/../etc/passwd", str(tmp_path / "scratch/out"))
    (tmp_path / "scratch/link").symlink_to(tmp_path)
    with pytest.raises(ValueError):
        await ctx.download_file("/app/output/x", str(tmp_path / "scratch/link/escape"))
    await model.close()

