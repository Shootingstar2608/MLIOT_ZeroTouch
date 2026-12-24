import json

from team_agent.contracts import ImageResult
from team_agent.documents import build_tools
from team_agent.registry import ToolRegistry, build_registry

from .builders import png


def test_registration_has_no_side_effects_and_joins_the_team_registry(task):
    names = [spec.name for spec in build_tools(task)]
    assert names == ["doc_read_pdf", "doc_read_image"]
    assert set(names) <= {s["function"]["name"] for s in build_registry(task).schemas()}
    assert not task.commands and not task.vision_calls


async def test_schema_limits_block_execution(task):
    registry = ToolRegistry(build_tools(task))
    path = f"{task.root}/a.pdf"
    bad = [("doc_read_pdf", {}), ("doc_read_pdf", {"path": path, "pages": list(range(1, 12))}),
           ("doc_read_pdf", {"path": path, "pages": [0]}), ("doc_read_pdf", {"path": path, "x": 1}),
           ("doc_read_image", {"path": path}),
           ("doc_read_image", {"path": path, "prompt": "Đọc", "crop": [1, 2, 3]})]
    for name, args in bad:
        assert (await registry.invoke(name, json.dumps(args), task)).error.code == "INVALID_ARGUMENTS"
    assert not task.commands


async def test_results_and_errors_follow_the_contract(task):
    registry = ToolRegistry(build_tools(task))
    task.replies = [ImageResult("Mã 007 ✓", ["chữ ký"])]
    args = {"path": task.add("a.png", png()), "prompt": "Đọc mã"}
    result = await registry.invoke("doc_read_image", json.dumps(args), task)
    assert result.ok and result.data["text"] == "Mã 007 ✓"
    assert result.data["uncertain_fields"] == ["chữ ký"]
    assert "base64" not in json.dumps(result.data)
    missing = json.dumps({"path": f"{task.root}/none.pdf"})
    failed = await registry.invoke("doc_read_pdf", missing, task)
    assert not failed.ok and failed.error.code == "FILE_NOT_FOUND"
