import importlib.util
import subprocess
import sys

import pytest

from team_agent.contracts import ExecResult
from team_agent.web_workflow import explicit_price_targets, install_web_workflow, web_entry


async def test_web_batch_preserves_per_file_failures_and_complete_saved_evidence(monkeypatch):
    import json
    from team_agent import web_workflow
    from team_agent.contracts import ToolResult
    from team_agent.registry import ToolRegistry

    saved = {}
    requests = []

    class Context:
        def remaining_seconds(self):
            return 100

    class Documents:
        async def invoke(self, name, arguments, ctx):
            request = json.loads(arguments)
            requests.append(request)
            assert name == 'doc_read_pdf'
            if request['path'].endswith('bad.pdf'):
                return ToolResult.failure('READ_FAILED', 'Cannot read document')
            return ToolResult(True, {'text': 'long evidence ' * 200,
                                     'unread_count': 1, 'next_pages': [2],
                                     'uncertain_fields': ['selected row']})

    async def persist(ctx, key, result):
        if result.ok:
            saved[key] = dict(result.data)
            result.data['saved_text_path'] = '/tmp/evidence.json'

    monkeypatch.setattr(web_workflow, 'persist_web_document', persist)
    ctx = Context()
    registry = ToolRegistry(web_workflow.build_web_document_tools(ctx, Documents()))
    args = {'paths': ['/app/good.pdf', '/app/bad.pdf'], 'focus': 'Only selected PO rows', 'visual': True}
    result = await registry.invoke('web_read_documents', json.dumps(args), ctx)
    good, bad = result.data['documents']
    assert good['unread_count'] == 1 and good['next_pages'] == [2]
    assert good['uncertain_fields'] == ['selected row'] and good['preview_truncated']
    assert len(next(iter(saved.values()))['text']) > len(good['text_preview'])
    assert bad['ok'] is False and 'READ_FAILED' in str(bad['error'])
    assert all(r['focus'] == args['focus'] and r['visual'] for r in requests)
    invalid = await registry.invoke('web_read_documents', json.dumps({'paths': ['/etc/private.pdf']}), ctx)
    assert not invalid.ok and len(requests) == 2


def test_web_verification_metadata_preserves_real_uncertain_fields():
    from team_agent.contracts import ToolResult
    from team_agent.web_workflow import normalize_web_verification
    technical='Chưa kiểm tra lại được: ảnh đã ở cỡ tối đa, hãy dùng crop'
    result=ToolResult(True,{'text':'Số tiền chưa rõ','verified':False,
                            'uncertain_fields':['số tiền',technical]})
    normalize_web_verification(result)
    assert result.data['uncertain_fields']==['số tiền']
    assert result.data['verified'] is False and result.data['text']=='Số tiền chưa rõ'
    assert result.data['verification_note']==technical


def test_web_detection_excludes_gui_and_preserves_entry_path():
    assert web_entry('Mở http://shop.local:8080/erp theo đề.') == 'http://shop.local:8080/erp'
    assert web_entry('http://gui.local:8000 DISPLAY=:99') is None
    assert web_entry('http://example.com') is None


def test_explicit_price_table_rejects_ambiguous_duplicates_and_noninteger_amounts():
    header = 'Giá nhập mới | Giá bán mới\n'
    row = '| SP123 | Tên hàng | 12.300 | 16.000 |\n'
    assert explicit_price_targets(header+row) == [{'sku':'SP123','cost':12300,'price':16000}]
    assert explicit_price_targets(header+row+row) is None
    assert explicit_price_targets(header+row.replace('12.300','12,3')) is None
    assert explicit_price_targets('Mã NCC\n'+row) is None


async def test_grouped_stock_uses_each_table_warehouse_heading(monkeypatch):
    class Context:
        async def exec(self, command, timeout_sec):
            result = subprocess.run(command, shell=True, capture_output=True, text=True, timeout=timeout_sec)
            return ExecResult(result.returncode, result.stdout, result.stderr)

    await install_web_workflow(Context(), 'http://shop.local:8080/admin')
    monkeypatch.syspath_prepend('/tmp')
    spec = importlib.util.spec_from_file_location('grouped_task_web', '/tmp/task_web.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    table = ('<table><tr><th>SKU</th><th>Hàng</th><th>ĐVT</th><th>Nhóm hàng</th>'
             '<th>Tồn</th><th>Giá vốn</th></tr><tr><td>SAME</td><td>Gạo</td>'
             '<td>kg</td><td>Gạo rời</td><td>{}</td><td>19.000 ₫</td></tr></table>')
    html = '<h2>KHO-AD · Kho A</h2>' + table.format(10) + '<h2>KHO-LB · Kho B</h2>' + table.format(25)
    monkeypatch.setattr(module, 'get', lambda *a, **k: {'tables': []})
    monkeypatch.setattr(module, 'source', lambda url: html)
    records = module.html_inventory('http://shop.local:8080/admin/kho')
    assert [(r['warehouseId'], r['sku'], r['quantity']) for r in records] == [
        ('KHO-AD', 'SAME', 10), ('KHO-LB', 'SAME', 25)]
    assert all(r['unitCost'] == 19000 for r in records)
    monkeypatch.setattr(module, 'source', lambda url: '<h2>Unknown warehouse</h2>' + table.format(10))
    with pytest.raises(ValueError):
        module.html_inventory('http://shop.local:8080/admin/kho')
    monkeypatch.setattr(module, 'get', lambda *a, **k: {
        'tables': [{'headers': ['Số chứng từ', 'Loại', 'Kho', 'Ngày'],
                    'rows': [['PN-42', 'Nhập kho', 'KHO-LB', '27/04/2026']]}],
        'links': [{'href': 'http://shop.local:8080/chung-tu/PN-42'}]})
    documents = module.html_stock_documents('http://shop.local:8080/chung-tu')
    assert documents[0]['id'] == 'PN-42' and documents[0]['date'] == '2026-04-27'
    assert documents[0]['url'] == 'http://shop.local:8080/chung-tu/PN-42'
    inventory_url = 'http://shop.local:8080/ton-kho'
    form_url = inventory_url + '/kiem-ke'
    def adjustment_page(url, **kwargs):
        if url == inventory_url:
            return {'_parsed_forms': [], 'links': [
                {'text': 'Lập chứng từ điều chỉnh kiểm kê', 'href': form_url}]}
        assert url == form_url
        return {'_parsed_forms': [{'index': 0, 'method': 'POST', 'fields': [
            {'name': n} for n in ('ma_kho', 'ma_hang', 'so_luong', 'so_bien_ban', 'ghi_chu')]}]}
    writes = []
    def submit_adjustment(url, data, **kwargs):
        writes.append((url, data))
        return {'status': 200}
    monkeypatch.setattr(module, 'get', adjustment_page)
    monkeypatch.setattr(module, 'submit', submit_adjustment)
    module.html_stock_adjust(inventory_url, {'warehouseId': 'KHO-LB', 'sku': 'SAME',
        'quantity': -3, 'countRef': 'BBKK-EXAMPLE', 'note': 'CHO_XU_LY'})
    assert writes == [(form_url, {'ma_kho': 'KHO-LB', 'ma_hang': 'SAME',
        'so_luong': -3, 'so_bien_ban': 'BBKK-EXAMPLE', 'ghi_chu': 'CHO_XU_LY'})]
    # Large ERP grids must stay task-local, not become the agent's bootstrap prompt.
    def huge_entry(url, **kwargs):
        assert kwargs.get('all_pages') is False
        return {'title': 'Orders', 'links': [{'text': str(i), 'href': '/order/' + str(i)} for i in range(2000)],
                'forms': [{'method': 'POST', 'fields': [{'name': 'status-' + str(i)} for i in range(2000)]}]}
    monkeypatch.setattr(module, 'get', huge_entry)
    observation = module.bootstrap([])
    assert len(observation['links']) == 16
    assert len(observation['forms'][0]['fields']) == 8
    assert observation['forms'][0]['total_fields'] == 2000


async def test_installed_provider_imports_and_invalidates_snapshot_after_uncertain_write(tmp_path, monkeypatch):
    class Context:
        async def exec(self, command, timeout_sec):
            assert len(command.encode()) < 100000  # Linux exec argument/Docker boundary.
            result = subprocess.run(command, shell=True, capture_output=True, text=True, timeout=timeout_sec)
            return ExecResult(result.returncode, result.stdout, result.stderr)

    await install_web_workflow(Context(), 'http://shop.local:8080/erp')
    monkeypatch.syspath_prepend('/tmp')
    spec = importlib.util.spec_from_file_location('test_task_web', '/tmp/task_web.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, 'ROOT', tmp_path)
    monkeypatch.setattr(module, '_headers', lambda: {})
    calls = []

    async def request(*args, **kwargs):
        calls.append(args[1])
        return {'ok': True, 'status': 200, 'tables': [{'rows': [[len(calls)]]}]}

    async def uncertain_write(*args, **kwargs):
        raise TimeoutError('Outcome unknown')

    monkeypatch.setattr(module, 'request_page', request)
    monkeypatch.setattr(module, 'submit_form', uncertain_write)
    # Synchronous code action API must run outside this test's event loop.
    import asyncio
    first = await asyncio.to_thread(module.get, '/orders')
    assert await asyncio.to_thread(module.get, '/orders') == first
    assert len(calls) == 1
    with pytest.raises(ValueError, match='origin'):
        await asyncio.to_thread(module.get, 'http://other.local/orders')
    with pytest.raises(TimeoutError, match='unknown'):
        await asyncio.to_thread(module.submit, '/orders', {'amount': 4})
    assert not list(tmp_path.glob('*.json'))
    assert await asyncio.to_thread(module.get, '/orders') != first

    # SPA JSON listing must include every page and retain filters in its next URL.
    seen = []
    import json
    def raw(url, method='GET', data=None):
        seen.append(url)
        if 'offset=2' in url:
            return {'body_text': json.dumps({'items': [3], 'nextOffset': None, 'total': 3})}
        return {'body_text': json.dumps({'items': [1, 2], 'nextOffset': 2, 'total': 3})}
    monkeypatch.setattr(module, '_raw', raw)
    assert module.api('/api/list?warehouse=KHO-A')['items'] == [1, 2, 3]
    assert 'warehouse=KHO-A' in seen[-1] and 'offset=2' in seen[-1]
    monkeypatch.setattr(module, '_raw', lambda *a, **k: {
        'body_text': json.dumps({'items': [1], 'nextOffset': 2, 'total': 9})})
    with pytest.raises(ValueError, match='cycle'):
        module.api('/api/list')

    def page_with_search_and_update(*args, **kwargs):
        return {'_parsed_forms': [
            {'index': 0, 'method': 'GET', 'fields': [{'name': 'q'}]},
            {'index': 1, 'method': 'POST', 'fields': [{'name': 'price'}]},
        ]}
    monkeypatch.setattr(module, 'get', page_with_search_and_update)
    # A mistaken explicit selector must fail before any HTTP mutation.
    with pytest.raises(ValueError, match='candidate_form_indexes') as error:
        module.submit('/orders', {'price': 123}, form_index=0)
    assert '[1]' in str(error.value)

    # Reusable price action must select the update form and finish a transient confirmation.
    state = {'cost': 10, 'price': 20}
    def price_page(url, **kwargs):
        if url == module.ENTRY:
            return {'links': [{'text': 'Hàng hóa', 'href': '/catalog'}]}
        if url == '/catalog':
            return {'_parsed_forms': [{'index': 0, 'method':'GET', 'action':'/catalog?m=products',
                'fields':[{'name':'tim','type':'text'}, {'name':'ncc','type':'text'},
                          {'name':'nhom','type':'text'}]}], 'links':[]}
        if url.startswith('/catalog?'):
            from urllib.parse import parse_qs, urlsplit
            query=parse_qs(urlsplit(url).query)
            assert query=={'m':['products'], 'tim':['SP-TEST']}
            return {'links': [{'text': 'SP-TEST', 'href': '/product?sku=SP-TEST'}]}
        return {'_parsed_forms': [{'index': 1, 'method': 'POST', 'fields': [
            {'name': 'sku', 'value': 'SP-TEST'},
            {'name': 'cost', 'value': str(state['cost'])},
            {'name': 'price', 'value': str(state['price'])},
        ]}]}
    writes = []
    def stage(url, fields, **kwargs):
        writes.append(('stage', fields))
        assert kwargs['form_index'] == 1 and fields == {'cost': 15, 'price': 25}
        return {'title': 'Xác nhận giá', 'response_page': {'_parsed_forms': [{
            'index': 0, 'fields': [{'name': 'cost', 'value': '15'}, {'name': 'price', 'value': '25'}],
            'submitters': [{'text': 'Xác nhận'}],
        }]}}
    def commit(response, fields, **kwargs):
        writes.append(('confirm', fields))
        assert kwargs['submitter'] == 'Xác nhận'
        state.update(cost=15, price=25)
        return {'ok': True}
    monkeypatch.setattr(module, 'get', price_page)
    monkeypatch.setattr(module, 'submit', stage)
    monkeypatch.setattr(module, 'submit_response', commit)
    assert module.set_price('SP-TEST', 15, 25)['verified']
    assert writes == [('stage', {'cost': 15, 'price': 25}), ('confirm', {})]

    # Stocktake rewinds only later movements in the selected warehouse, then checks all stock.
    from pathlib import Path
    inventory=[{'warehouseId':'K-A','sku':'S-A','quantity':10,'unit':'kg','category':'grain','unitCost':100},
               {'warehouseId':'K-A','sku':'S-B','quantity':20,'unit':'box','category':'other','unitCost':20},
               {'warehouseId':'K-B','sku':'S-A','quantity':700,'unit':'kg','category':'grain','unitCost':100}]
    documents=[{'id':'later','warehouseId':'K-A','date':'2026-02-01','type':'Nhập kho'},
               {'id':'same-day','warehouseId':'K-A','date':'2026-01-31','type':'Nhập kho'},
               {'id':'other','warehouseId':'K-B','date':'2026-02-01','type':'Nhập kho'}]
    posted=[]
    def stock_api(url, method='GET', data=None, **kwargs):
        if url=='/inventory':return {'items':json.loads(json.dumps(inventory))}
        if url=='/documents':return {'items':documents}
        if url=='/documents/later':return {'lines':[{'sku':'S-A','quantity':3}]}
        assert url=='/adjust' and method=='POST'
        posted.append(data)
        assert data['warehouseId']=='K-A' and data['sku']=='S-A' and data['quantity']==1
        inventory[0]['quantity']+=data['quantity']
        return {'id':'NEW-1'}
    monkeypatch.setattr(module,'api',stock_api)
    monkeypatch.setattr(module,'stocktake_capability',lambda:{'inventory':'/inventory','documents':'/documents','adjustments':'/adjust'})
    monkeypatch.setattr(module,'Path',lambda p:tmp_path/str(p).lstrip('/'))
    (tmp_path/'tmp').mkdir(exist_ok=True)
    outcome=module.apply_stocktake({'warehouse':'K-A','reference':'REF-1','cutoff':'2026-01-31',
        'rates':{'grain':'1/100'},'advanced':True,'rows':[
            {'index':1,'sku':'S-A','count':8,'held_for_customer':False},
            {'index':2,'sku':'S-A','count':999,'held_for_customer':True},
            {'index':3,'sku':'MISSING','count':50,'held_for_customer':False},
            {'index':4,'sku':'S-B','count':20,'held_for_customer':False},
        ]})
    assert outcome['verified'] and len(posted)==1
    assert outcome['answer']['tong_gia_tri_chenh_lech']==100
    assert outcome['answer']['loai_khoi_bien_ban']==[
        {'dong':2,'ma_ly_do':'HANG_GIU_HO'},{'dong':3,'ma_ly_do':'KHONG_THUOC_KHO'}]
    assert inventory[1]['quantity']==20 and inventory[2]['quantity']==700
