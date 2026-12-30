from team_agent.contracts import ToolResult
from team_agent.evidence import TaskEvidence


async def test_masks_older_observations_and_allows_paged_recall():
    evidence = TaskEvidence()
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
    raw = "a" * 2100 + "preserved conclusion"
    for index in range(3):
        call_id = f"id{index}"
        assert evidence.capture(call_id, {"name": "doc_read_pdf", "arguments": '{"path":"/app/files/p.pdf"}'},
                                ToolResult(True), raw) == f"e{index + 1}"
        messages.extend([{"role": "assistant", "tool_calls": [{"id": call_id}]},
                         {"role": "tool", "tool_call_id": call_id, "content": raw}])
    masked = evidence.mask(messages)
    assert "preserved conclusion" not in masked[3]["content"]
    assert masked[5]["content"] == masked[7]["content"] == raw
    assert await evidence.recall({"evidence_id": "e1", "note": "page 1 is confirmed"})
    assert "page 1 is confirmed" in evidence.index()
    recalled = await evidence.recall({"evidence_id": "e1", "offset": 2000})
    assert recalled.data["text"] == raw[2000:]
    assert recalled.data["next_offset"] is None
    assert not (await TaskEvidence().recall({"evidence_id": "e1"})).ok


def test_evidence_only_reuses_complete_reads_of_immutable_sources():
    evidence = TaskEvidence()
    key = evidence.read_key({"name": "doc_read_pdf", "arguments": '{"path":"/app/files/p.pdf"}'})
    assert key == evidence.read_key({"name": "doc_read_pdf", "arguments": '{ "path": "/app/files/p.pdf" }'})
    assert evidence.read_key({"name": "doc_read_pdf", "arguments": '{"path":"/app/output/result.pdf"}'}) is None
    assert evidence.read_key({"name": "doc_read_pdf", "arguments": '{"path":"/app/files/../output/p.pdf"}'}) is None
    evidence.save_read(key, ToolResult(True, {"text": "partial", "unread_count": 1}))
    assert key not in evidence.reads
    evidence.save_read(key, ToolResult(True, {"text": "confirmed", "unread_count": 0}))
    assert evidence.reads[key].data["text"] == "confirmed"
