import asyncio
from team_agent.registry import build_registry
from team_agent.session import _gui_click_cluster_stuck, _screen_action_payload, compact_gui_history


def test_gui_history_keeps_original_task_and_only_latest_tool_turn():
    messages=[{'role':'system','content':'rules'},{'role':'user','content':'original task'}]
    for i in range(5):
        messages.extend([
            {'role':'assistant','tool_calls':[{'id':str(i),'function':{'name':'desktop_capture_screen','arguments':'{}'}}]},
            {'role':'tool','tool_call_id':str(i),'content':f'page {i}'},
            {'role':'user','content':[{'type':'image_url','image_url':{'url':f'data:image/png;base64,{i}'}}]}])
    result=compact_gui_history(messages,200000)
    images=[p for m in result if isinstance(m.get('content'),list) for p in m['content'] if p.get('type')=='image_url']
    assert len(images)==1
    assert images[-1]['image_url']['url'].endswith(',4')
    assert sum(m['role']=='tool' for m in result)==1
    assert result[:2]==messages[:2]
    assert len(messages[4]['content'])==1 and messages[4]['content'][0]['type']=='image_url'


def test_gui_registry_blocks_unlisted_local_pdf_before_handler_runs():
    class Context:
        def remaining_seconds(self): return 30
    ctx=Context()
    registry=build_registry(ctx,screen_only=True,screen_documents=('/app/files/policy.pdf',))
    names={s['function']['name'] for s in registry.schemas()}
    assert names=={'desktop_capture_screen','desktop_perform_action','file_write_output','doc_read_pdf'}
    result=asyncio.run(registry.invoke('doc_read_pdf','{"path":"/app/private.pdf"}',ctx))
    assert not result.ok and result.error.code=='GUI_SOURCE_NOT_ALLOWED'


def test_gui_click_guard_reads_nested_action_and_stops_nearby_no_progress_clicks():
    action = _screen_action_payload(
        '{"backend":"gui_http","action":{"type":"click","x":20,"y":140}}'
    )
    assert action == {"type": "click", "x": 20, "y": 140}
    assert _gui_click_cluster_stuck([(20, 140, True), (30, 145, False), (35, 142, True)])
    assert not _gui_click_cluster_stuck([(20, 140, True), (30, 145, True), (35, 142, True)])
    assert not _gui_click_cluster_stuck([(20, 140, True), (30, 145, False), (120, 142, True)])
