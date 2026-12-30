from team_agent.web.receiving import parse_policy,parse_native_note,plan_receipts


def fixtures():
    order={'status':'Nhận một phần','supplier_name':'Công ty CP ABC','supplier_tax':'00123','warehouse':'KHO-A',
           'lines':[{'sku':'A','ordered':10,'received':3,'unit_price':100}], 'receipts':[]}
    note={'reference':'GH01','supplier_name':'Công ty Cổ phần ABC','supplier_tax':'00123','final_delivery':True,
          'lines':[{'index':1,'order_id':'DMH-1','sku':'A','received':6,'damaged':2}],'uncertain_fields':[]}
    rules={'supplier_check':True,'allow_close':True,'include_total':True}
    return note,{'DMH-1':order},rules


def test_receiving_subtracts_damage_caps_remaining_and_closes_only_final():
    note,orders,rules=fixtures()
    result=plan_receipts([note],orders,rules)
    assert result['plans'][0]['lines']==[{'sku':'A','quantity':4}]
    assert result['plans'][0]['close'] is True
    assert result['answer']['tong_gia_tri_nhap']==400
    assert [(r['loai'],r['so_luong']) for r in result['answer']['chenh_lech']]==[('HONG',2),('GIAO_THIEU',3)]
    assert orders['DMH-1']['lines'][0]['received']==3
    note['lines'][0]['received']=20
    result=plan_receipts([note],orders,rules)
    assert result['plans'][0]['lines']==[{'sku':'A','quantity':7}]
    assert result['plans'][0]['close'] is False
    assert result['answer']['chenh_lech'][1]['so_luong']==11


def test_receiving_refusal_precedence_and_policy_variants():
    note,orders,rules=fixtures();note['supplier_tax']='DIFFERENT';orders['DMH-1']['status']='Đã đóng'
    result=plan_receipts([note],orders,rules)
    assert result['answer']['tu_choi'][0]['ma_ly_do']=='DON_MUA_KHONG_HOP_LE'
    assert not result['plans'] and not result['answer']['chenh_lech']
    orders['DMH-1']['status']='Đã mở';rules.update(supplier_check=False,allow_close=False,include_total=False)
    result=plan_receipts([note],orders,rules)
    assert result['plans'] and not result['plans'][0]['close']
    assert 'tong_gia_tri_nhap' not in result['answer']


def test_native_note_preserves_issuer_and_policy_does_not_invent_exceptions():
    note=parse_native_note('Số: GH1 · Ngày 01/01/2026\nBên giao: ABC · Mã số thuế: 00123\nTheo đơn đặt hàng số: DMH-1\n 1 A Hàng cái 15\n 2 B Mặt hàng bộ 20\n')
    assert note['supplier_tax']=='00123' and note['lines'][1]['received']==20
    rules=parse_policy('DON_MUA_KHONG_HOP_LE GIAO_THUA GIAO_THIEU Số đặt Đã nhận đã được kiểm đếm, đạt chất lượng thủ kho không đóng hay sửa đơn mua')
    assert rules=={'supplier_check':False,'handwritten':False,'allow_close':False,'include_total':False}
