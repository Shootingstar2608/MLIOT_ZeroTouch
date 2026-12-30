"""Supplier-scoped pricing plans using only observed catalog data and notices."""
from fractions import Fraction
import json
from pathlib import Path
import re

from .coupons import _Details, _amount, _date, _link, _plain, _records


def parse_policy(text):
    margins={name.strip():int(rate) for name,rate in re.findall(r'^\s*(.*?)\s+(\d+)%\s*$',text,re.M)}
    compact=' '.join(text.split())
    if not margins or 'làm tròn lên tới bội số gần nhất của 1.000 đồng' not in compact:
        raise ValueError('Unsupported pricing formula')
    exceptions=list(dict.fromkeys(re.findall('NGUNG_KINH_DOANH|DANG_KHUYEN_MAI|KHONG_GIAM_GIA_BAN',compact)))
    if not exceptions:raise ValueError('Pricing exceptions not observed')
    return {'margins':margins,'exceptions':exceptions}


def parse_notice(text):
    issuer=text.split('Kính gửi:',1)[0]
    tax=re.findall(r'Mã số thuế:\s*(\d{10,13})',issuer)
    if len(tax)!=1:raise ValueError('Notice issuer tax ID ambiguous')
    rows=[]
    for line in text.splitlines():
        match=re.match(r'^\s*(\d+)\s+(\S+)\s+.+?\s+(Tăng|Giảm)\s+(\d+)%\s*$',line)
        if match:
            rows.append({'index':int(match[1]),'supplier_sku':match[2],
                         'new_cost':None,'delta_percent':int(match[4])*(-1 if match[3]=='Giảm' else 1)})
    if not rows or [r['index'] for r in rows]!=list(range(1,len(rows)+1)):
        raise ValueError('Notice rows incomplete or require image extraction')
    return {'tax_id':tax[0],'rows':rows,'uncertain_fields':[]}


def plan_prices(products,notice,policy,active_promotions):
    rows=notice['rows']
    if notice.get('uncertain_fields') or len({r['supplier_sku'] for r in rows})!=len(rows):
        raise ValueError('Ambiguous or duplicate notice rows')
    plans=[]
    for row in rows:
        matches=[p for p in products if p['supplier_tax']==notice['tax_id'] and p['supplier_sku']==row['supplier_sku']]
        if len(matches)!=1:raise ValueError('Supplier/code does not identify exactly one product')
        p=matches[0]
        if row.get('new_cost') is not None:
            if type(row['new_cost']) is not int or row['new_cost']<0 or row.get('delta_percent') is not None:
                raise ValueError('Invalid explicit notice amount')
            cost=row['new_cost']
        else:
            cost=Fraction(p['cost'])*(100+Fraction(str(row['delta_percent'])))/100
            if cost.denominator!=1 or cost<0:raise ValueError('New cost is not an integer amount')
            cost=int(cost)
        margin=policy['margins'].get(p['category'])
        if margin is None:raise ValueError('Product category margin absent')
        price=((cost*(100+margin)+99999)//100000)*1000
        conditions={'NGUNG_KINH_DOANH':p['status'] in ('Ngừng kinh doanh','NK'),
                    'DANG_KHUYEN_MAI':p['sku'] in active_promotions,
                    'KHONG_GIAM_GIA_BAN':price<=p['price']}
        reason=next((code for code in policy['exceptions'] if conditions[code]),None)
        plans.append({'sku':p['sku'],'cost':p['cost'] if reason=='NGUNG_KINH_DOANH' else cost,
                      'price':p['price'] if reason else price,'reason':reason,'write':reason!='NGUNG_KINH_DOANH'})
    return plans


def _json_routes(root):
    js='\n'.join(Path(a['saved_path']).read_text() for a in root['client_scripts'])
    result={}
    for resource in ('products','suppliers','promotions'):
        paths=set(re.findall(r'(/api/v\d+/'+resource+r')(?=["`/])',js))
        if len(paths)!=1:raise ValueError('Observed pricing API ambiguous: '+resource)
        result[resource]=paths.pop()
    return result


def run(entry,notice,policy,effective):
    from task_web import get,api,set_price,_price_fields
    root=get(entry,all_pages=False)
    products=[];active=set()
    if root.get('client_scripts'):
        from urllib.parse import quote
        paths=_json_routes(root)
        suppliers={s['id']:s for s in api(paths['suppliers'])['items']}
        raw=api(paths['products'])['items']
        for p in raw:
            supplier=suppliers[p['supplierId']]
            tax_fields=[k for k in ('taxId','taxCode','tax_id','mst') if k in supplier]
            if len(tax_fields)!=1:raise ValueError('Supplier tax schema not observed: '+json.dumps(supplier,ensure_ascii=False))
            products.append({'sku':p['sku'],'supplier_sku':p['supplierSku'],'supplier_tax':supplier[tax_fields[0]],
                'category':p['category'],'cost':p['cost'],'price':p['price'],'status':p['status']})
        if 'DANG_KHUYEN_MAI' in policy['exceptions']:
            for promo in api(paths['promotions'])['items']:
                if promo['status']!='Kích hoạt' or not promo['validFrom']<=effective<=promo['validTo']:continue
                detail=api(paths['promotions']+'/'+quote(promo['code'],safe=''))
                scopes=detail.get('scope',detail.get('scopes'))
                if not isinstance(scopes,list):raise ValueError('Promotion scope schema not observed: '+json.dumps(detail,ensure_ascii=False)[:1700])
                included=set();excluded=set();has_include=False
                for scope in scopes:
                    kind=scope.get('scope',scope.get('type',scope.get('kind')));value=scope.get('value')
                    if kind in ('Mã hàng','SKU','Gồm mã hàng'):
                        included.add(value);has_include=True
                    elif kind in ('Nhóm','Nhóm hàng','Gồm nhóm','Gồm nhóm hàng'):
                        included.update(p['sku'] for p in products if p['category']==value);has_include=True
                    elif kind in ('Trừ nhóm','Trừ nhóm hàng'):
                        excluded.update(p['sku'] for p in products if p['category']==value)
                    elif kind=='Trừ mã hàng':excluded.add(value)
                    else:raise ValueError('Unsupported price promotion scope '+str(scope))
                active.update((included if has_include else {p['sku'] for p in products})-excluded)
    else:
        suppliers_page=get(_link(root,('nha cung cap',)))
        suppliers=_records(suppliers_page,{'id':('ma','ma ncc'),'tax':('ma so thue','mst')},('id','tax'))
        selected=[s['id'] for s in suppliers if s['tax']==notice['tax_id']]
        if len(selected)!=1:raise ValueError('Issuer supplier not unique in UI')
        catalog=get(_link(root,('hang hoa','vat tu','san pham','danh muc hang hoa')))
        records=_records(catalog,{'sku':('ma vt','sku','ma hang'),'supplier':('ncc','nha cung cap'),
            'supplier_sku':('ma hang ncc',),'category':('nhom','nhom hang'),'status':('tt','trang thai')},
            ('sku','supplier','supplier_sku','category'))
        codes={r['supplier_sku'] for r in notice['rows']}
        for p in records:
            if not p['supplier'].startswith(selected[0]) or p['supplier_sku'] not in codes:continue
            detail_url=_link(catalog,identity=p['sku']);detail=get(detail_url)
            form,cf,pf=_price_fields(detail,p['sku'])
            values={f['name']:f.get('value') for f in form['fields']}
            if not values.get(cf) or not values.get(pf):raise ValueError('Current prices must be observed')
            products.append({'sku':p['sku'],'supplier_sku':p['supplier_sku'],'supplier_tax':notice['tax_id'],
                             'category':p['category'],'status':p.get('status',''),
                             'cost':_amount(values[cf]),'price':_amount(values[pf])})
        if 'DANG_KHUYEN_MAI' in policy['exceptions']:
            raise ValueError('HTML promotion adapter not observed')
    plans=plan_prices(products,notice,policy,active)
    state={'plans':plans,'applied':[]};path=Path('/tmp/pricing_state.json');path.write_text(json.dumps(state,ensure_ascii=False))
    for item in plans:
        if not item['write']:continue
        result=set_price(item['sku'],item['cost'],item['price'])
        if not result.get('verified'):raise ValueError('Price update readback not verified')
        state['applied'].append(item['sku']);path.write_text(json.dumps(state,ensure_ascii=False))
    answer={'da_doi_gia_ban':[p['sku'] for p in plans if not p['reason']],
            'giu_gia_ban':[{'ma_hang':p['sku'],'ma_ly_do':p['reason']} for p in plans if p['reason']]}
    output=Path('/app/output/answer.json');output.parent.mkdir(exist_ok=True);output.write_text(json.dumps(answer,ensure_ascii=False))
    return {'verified_readback':True,'products':len(plans),'answer':answer}
