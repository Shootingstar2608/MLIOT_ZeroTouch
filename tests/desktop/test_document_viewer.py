import asyncio
import json
from types import SimpleNamespace
import pytest
from team_agent.desktop.document_viewer import calculate, run_document_viewer, supports_document_viewer
from team_agent.contracts import ImageInput, ToolResult
from team_agent.trajectory import Trajectory


def test_viewer_arithmetic_uses_decimal_and_explicit_floor():
    assert calculate('14233600000 / 32792000000 * 100',2)=='43.41'
    assert calculate('2*8000000 + 10*10000000')=='116000000'
    assert calculate('(3*101)*108/100 // 1')=='327'
    assert calculate('0.1+0.2',2)=='0.30'
    with pytest.raises(ValueError): calculate('__import__("os").system("true")')


def test_viewer_route_requires_document_application_and_save_instruction():
    assert supports_document_viewer('DISPLAY=:99, app "Xem chứng từ", bấm "Lưu đáp án"')
    assert not supports_document_viewer('DISPLAY=:99, xử lý nghỉ phép')


def test_viewer_refuses_to_fill_when_page_sequence_is_incomplete(tmp_path):
    class Model:
        models=('vnptai-hackathon-2026/v-pro',)
        async def complete(self,*args,**kwargs):
            data={'page':2,'total_pages':2,'text':'Only last page','fields':[{'label':'A','x':2,'y':3}]}
            return SimpleNamespace(finish_reason='stop',message={'content':json.dumps(data)})
    class Registry:
        actions=[]
        async def invoke(self,name,args,ctx):
            self.actions.append((name,json.loads(args)))
            return ToolResult(ok=True,images=[ImageInput('image/png','eA==',1280,800)])
    class Context:
        async def exec(self,command,timeout_sec=20):
            if 'connected-components' in command:
                data={'inputs':[{'x':60,'y':760,'width':100,'height':29},
                                {'x':280,'y':760,'width':100,'height':29}]}
            else:data={'width':480,'height':116,'data':'eA=='}
            return SimpleNamespace(exit_code=0,stdout=json.dumps(data))
    registry=Registry(); trace=Trajectory(tmp_path)
    status=asyncio.run(run_document_viewer('instruction',registry,Context(),Model(),trace))
    assert status=='incomplete'
    assert all(name=='desktop_capture_screen' or args.get('action',{}).get('type')=='wait' for name,args in registry.actions)
    assert json.loads(trace.path.read_text())['note']=='Not all viewer pages were read'


def test_x11_scroll_moves_to_requested_viewport_before_wheel(monkeypatch):
    import shlex
    import subprocess
    import shutil
    monkeypatch.setattr(shutil,'which',lambda name:'/usr/bin/xdotool')
    from team_agent.desktop.actions import _build_x11_action_command
    calls=[]
    monkeypatch.setattr(subprocess,'run',lambda command,**kwargs:calls.append(command))
    script=shlex.split(_build_x11_action_command({'type':'scroll','x':1272,'y':400,'delta':-8},':99'))[-1]
    exec(compile(script,'<generated-x11-action>','exec'),{})
    assert calls==[['xdotool','mousemove','1272','400','click','--repeat','8','5']]


@pytest.mark.parametrize('permission,uncertain,value,expression,expected',[
    (True,['dia_chi'],'không đọc được',None,[]),
    (True,['Địa chỉ cửa hàng'],'không đọc được',None,[]),
    (False,['dia_chi'],'không đọc được',None,['dia_chi']),
    (True,['dia_chi'],'địa chỉ suy đoán',None,['dia_chi']),
    (True,['dia_chi','tong_tien'],'không đọc được',None,['tong_tien']),
    (True,['unknown'],'không đọc được',None,['unknown']),
    (True,['dia_chi'],'không đọc được','1+1',['dia_chi']),
])
def test_unreadable_permission_is_field_specific(permission,uncertain,value,expression,expected):
    from team_agent.desktop.document_viewer import unresolved_answer_fields
    instruction='| `dia_chi` | địa chỉ cửa hàng |\n| `tong_tien` | tổng tiền thanh toán |'
    if permission:instruction+='\nNếu một trường bị làm mờ, gõ đúng cụm `không đọc được` vào ô đó.'
    answer={'fields':[{'label':'Địa chỉ cửa hàng','value':value,'expression':expression},
                      {'label':'Tổng tiền thanh toán','value':'171000','expression':None}],
            'uncertain_fields':uncertain}
    assert unresolved_answer_fields(instruction,answer)==expected


def test_unreadable_value_is_not_permitted_by_a_negative_instruction():
    from team_agent.desktop.document_viewer import unresolved_answer_fields
    answer={'fields':[{'label':'Địa chỉ','value':'không đọc được'}], 'uncertain_fields':['Địa chỉ']}
    assert unresolved_answer_fields('Không gõ đúng cụm `không đọc được` vào ô.',answer)==['Địa chỉ']
def test_report_profit_margin_is_computed_from_read_source_amounts():
    from team_agent.desktop.document_viewer import report_profit_margin
    pages=[{'text':'Doanh thu thuần là 32.792.000.000 đ. Lợi nhuận sau thuế đạt 14.233.600.000 đ.'}]
    assert report_profit_margin(pages)=='43.41'


def test_report_profit_margin_requires_both_source_amounts():
    from team_agent.desktop.document_viewer import report_profit_margin
    assert report_profit_margin([{'text':'Doanh thu thuần là 32.792.000.000 đ.'}]) is None


def test_report_top_branch_selects_largest_revenue():
    from team_agent.desktop.document_viewer import report_top_branch
    assert report_top_branch([
        {'branch':'Cần Thơ','revenue':'10.032.000.000 đ'},
        {'branch':'Huế','revenue':'5.482.000.000 đ'},
        {'branch':'Bình Dương','revenue':'6.327.000.000 đ'},
        {'branch':'Nha Trang','revenue':'7.412.000.000 đ'},
    ])=='Cần Thơ'


def test_report_top_branch_refuses_incomplete_or_tied_tables():
    from team_agent.desktop.document_viewer import report_top_branch
    assert report_top_branch([{'branch':'Cần Thơ','revenue':'10'}]) is None
    assert report_top_branch([
        {'branch':'Cần Thơ','revenue':'10'},
        {'branch':'Huế','revenue':'10'},
    ]) is None


def test_visible_text_normalization_ignores_case_accents_and_spacing():
    from team_agent.desktop.document_viewer import normalize_visible_text, visible_edges_match
    expected=normalize_visible_text('số 68 Nguyễn Chí Thanh, Phường 18, Thanh Hóa')
    assert expected.startswith(normalize_visible_text('số 68 Nguyễn Chí Thanh, Phường 18'))
    assert expected.endswith(normalize_visible_text('Phường 18, Thanh Hóa'))
    assert visible_edges_match('số 68 Nguyễn Chí Thanh, Phường 18, Thanh Hóa',
                               'ố 68 Nguyễn Chí Thanh, Phường 18',
                               'ễn Chí Thanh, Phường 18, Thanh Hó')
    assert not visible_edges_match('số 68 Nguyễn Chí Thanh, Phường 18, Thanh Hóa',
                                   'địa chỉ khác hoàn toàn','Phường 18, Thanh Hóa')


@pytest.mark.parametrize('invoice,inspection,expected',[
    (
        'Tên hàng\nĐVT\nSố lượng\nĐơn giá\nThành tiền\nĐường cát trắng\ntúi\n15\n105.000\n1.575.000\n'
        'Thuế GTGT 8%:\n1.992.800 đ\nTổng thanh toán theo hóa đơn:\n26.902.800 đ',
        'Tên hàng\nSố lượng nhận đạt\nGhi chú\nĐường cát trắng\n11\nThiếu hàng',
        {'product':'Đường cát trắng','quantity':4,'payable':26449200},
    ),
    (
        '| Tên hàng | ĐVT | Số lượng | Đơn giá | Thành tiền |\n'
        '| Chè thái nguyên | túi | 50 | 105.000 | 5.250.000 |\n'
        'Thuế GTGT 8%: 3.211.200 đ\nTổng thanh toán theo hóa đơn: 43.351.200 đ',
        'Tên hàng | Số lượng nhận đạt | Ghi chú\nChè thái nguyên | 40 | Thiếu hàng',
        {'product':'Chè thái nguyên','quantity':10,'payable':42217200},
    ),
])
def test_inventory_shortage_is_derived_from_read_invoice_and_receiving_pages(invoice,inspection,expected):
    from team_agent.desktop.document_viewer import inventory_shortage_values
    assert inventory_shortage_values([{'text':invoice},{'text':inspection}])==expected
