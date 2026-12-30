import pytest
from team_agent.web.pricing import parse_notice,plan_prices


def test_supplier_price_joins_tax_and_supplier_code_and_rounds_up_once():
    p={'sku':'OUR','supplier_tax':'0001112223','supplier_sku':'00123','category':'Food','cost':50100,'price':1000,'status':'Đang bán'}
    other={**p,'sku':'OTHER','supplier_tax':'9999999999','cost':100}
    n={'tax_id':'0001112223','rows':[{'supplier_sku':'00123','new_cost':None,'delta_percent':-2}]}
    plan=plan_prices([other,p],n,{'margins':{'Food':15},'exceptions':['KHONG_GIAM_GIA_BAN']},set())
    assert plan[0]['sku']=='OUR' and plan[0]['cost']==49098 and plan[0]['price']==57000
    n['rows'][0].update(new_cost=50000,delta_percent=None)
    assert plan_prices([p],n,{'margins':{'Food':20},'exceptions':['KHONG_GIAM_GIA_BAN']},set())[0]['price']==60000


def test_supplier_price_honors_only_policy_exceptions_in_order():
    p={'sku':'OUR','supplier_tax':'0001112223','supplier_sku':'CODE','category':'Food','cost':50000,'price':90000,'status':'Ngừng kinh doanh'}
    n={'tax_id':'0001112223','rows':[{'supplier_sku':'CODE','new_cost':60000,'delta_percent':None}]}
    policy={'margins':{'Food':20},'exceptions':['NGUNG_KINH_DOANH','DANG_KHUYEN_MAI','KHONG_GIAM_GIA_BAN']}
    a=plan_prices([p],n,policy,{'OUR'})[0]
    assert a['reason']=='NGUNG_KINH_DOANH' and not a['write'] and a['cost']==50000
    policy['exceptions']=['KHONG_GIAM_GIA_BAN']
    a=plan_prices([p],n,policy,{'OUR'})[0]
    assert a['reason']=='KHONG_GIAM_GIA_BAN' and a['write'] and a['cost']==60000 and a['price']==90000


def test_notice_preserves_issuer_tax_and_leading_supplier_code():
    text='Mã số thuế: 0001112223\nKính gửi: Buyer Mã số thuế: 9999999999\n 1 00123 Tên hàng gói Giảm 2%\n 2 A001 Sản phẩm hộp Tăng 5%'
    a=parse_notice(text)
    assert a['tax_id']=='0001112223' and a['rows'][0]['supplier_sku']=='00123'
    with pytest.raises(ValueError):parse_notice(text.replace(' 2 A001',' 3 A001'))
