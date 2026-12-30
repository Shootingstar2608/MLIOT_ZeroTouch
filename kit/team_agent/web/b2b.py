"""Checked native-mail order plans; spreadsheet prices are computed outside the model."""
import json,re
from pathlib import Path
from .coupons import _plain,_link,_records,_amount
from .receiving import _confirm

def price_data(workbook):
    sheets={s['name']:s for s in workbook['sheets']}
    if 'Bảng giá hiện hành' not in sheets or any(sheets[n].get('truncated') for n in ('Bảng giá hiện hành','Khách hàng')):raise ValueError('Current price workbook incomplete')
    rows=sheets['Bảng giá hiện hành']['preview'];header=next(i for i,r in enumerate(rows) if r[0]=='Mã hàng')
    products={r[0]:dict(zip(rows[header],r)) for r in rows[header+1:] if r[0]}
    rows=sheets['Khách hàng']['preview'];customers={r[0]:dict(zip(rows[0],r)) for r in rows[1:] if r[0]}
    return products,customers

def checked_plan(extraction,workbook,messages):
    products,customers=price_data(workbook);byid={m['id']:m for m in messages};plans=[]
    if extraction.get('uncertain_fields'):raise ValueError('Uncertain order extraction')
    if [m['id'] for m in extraction['messages']]!=list(byid):raise ValueError('Incomplete mailbox classification')
    seen=set()
    for m in extraction['messages']:
        if m['kind'] not in ('order','quote','other'):raise ValueError('Unsupported email action')
        if m['kind']!='order':continue
        customer=customers[m['customer_id']];source=byid[m['id']]['text']
        if customer['Email'] not in source:raise ValueError('Order sender/customer mismatch')
        if m['customer_id'] in seen:raise ValueError('Repeated customer needs amendment workflow')
        seen.add(m['customer_id']);lines=[]
        for row in m['lines']:
            if type(row['quantity']) is not int or row['quantity']<=0 or not row['quote'] or row['quote'] not in source:raise ValueError('Ungrounded email quantity')
            if str(row['quantity']) not in row['quote']:raise ValueError('Quantity evidence missing')
            p=products[row['sku']]
            if _plain(p['Tên hàng']) not in _plain(row['quote']):raise ValueError('Product evidence mismatch')
            if p['Trạng thái']!='Đang bán':raise ValueError('Stopped product requires refusal reporting')
            column={'Dự án':'Giá dự án','Đại lý':'Giá đại lý','Lẻ':'Giá niêm yết'}[customer['Nhóm giá']]
            lines.append({'sku':row['sku'],'quantity':row['quantity'],'price':p[column]})
        if not lines or len({r['sku'] for r in lines})!=len(lines):raise ValueError('Order lines empty/duplicate')
        plans.append({'customer_id':m['customer_id'],'mail_id':m['id'],'lines':lines})
    if not plans:raise ValueError('No grounded orders')
    return plans

def apply(entry,plans):
    from task_web import get,submit
    root=get(entry);url=_link(root,labels=('don hang',));page=get(url)
    before={l['text'] for l in page['links'] if re.fullmatch(r'DH-\d+',l['text'])}
    state={'plans':plans,'applied':[]};path=Path('/tmp/b2b_state.json');path.write_text(json.dumps(state,ensure_ascii=False))
    for plan in plans:
        page=get(url,refresh=True);forms=[f for f in page['_parsed_forms'] if f['method']=='POST' and 'customer_id' in {x['name'] for x in f['fields']}]
        if len(forms)!=1:raise ValueError('Create order form ambiguous')
        response=submit(url,{'customer_id':plan['customer_id']},form_index=forms[0]['index']);_confirm(response,{'customer_id':plan['customer_id']})
        listing=get(url,refresh=True);new=[l for l in listing['links'] if re.fullmatch(r'DH-\d+',l['text']) and l['text'] not in before]
        if len(new)!=1:raise ValueError('Created order identity ambiguous')
        identity=new[0]['text'];detailurl=new[0]['href'];state['created_order']=identity;path.write_text(json.dumps(state,ensure_ascii=False))
        for row in plan['lines']:
            detail=get(detailurl,refresh=True);forms=[]
            for form in detail['_parsed_forms']:
                names={f['name'] for f in form['fields']}
                groups=[('sku','product_sku'),('qty','quantity'),('price','unit_price')]
                keys=[next((n for n in g if n in names),None) for g in groups]
                if form['method']=='POST' and all(keys):forms.append((form,keys))
            if len(forms)!=1:raise ValueError('Order line form schema: '+json.dumps(detail['_parsed_forms'],ensure_ascii=False))
            form,keys=forms[0];data=dict(zip(keys,(row['sku'],row['quantity'],row['price'])))
            _confirm(submit(detailurl,data,form_index=form['index']),data)
        detail=get(detailurl,refresh=True)
        lines=_records(detail,{'sku':('ma hang','sku','ma vt'),'quantity':('sl','so luong'),'price':('don gia',)},('sku','quantity','price'))
        if {r['sku']:(_amount(r['quantity']),_amount(r['price'])) for r in lines}!={r['sku']:(r['quantity'],r['price']) for r in plan['lines']}:raise ValueError('Created order line readback mismatch')
        state['applied'].append(identity);before.add(identity);path.write_text(json.dumps(state,ensure_ascii=False))
    answer=Path('/app/output/answer.json');answer.parent.mkdir(exist_ok=True);answer.write_text(json.dumps({'gia_lech':[],'khong_nhan':[]}))
    return {'complete':True,'verified_readback':True,'orders':len(plans)}


def remaining_delivery(original,amendments,ledger,reference,cutoff):
    """Apply effective amendment stacks per SKU/warehouse, then subtract received stock."""
    from collections import defaultdict
    stacks=defaultdict(list);base={(sku,'TRU_SO'):qty for sku,qty in original.items()}
    if any(type(q) is not int or q<0 for q in original.values()):raise ValueError('Invalid original order quantity')
    identities=set()
    for r in sorted(amendments,key=lambda r:int(r['lan'])):
        if r['hieu_luc']>cutoff or r['duyet']=='DU_THAO':continue
        key=(r['sku'],r['kho']);identity=(*key,int(r['lan']))
        if identity in identities:raise ValueError('Duplicate amendment identity')
        identities.add(identity)
        if r['duyet']=='DA_CHOT':
            q=int(r['so_luong_chot'])
            if q<0:raise ValueError('Negative final quantity')
            stacks[key].append(q)
        elif r['duyet']=='HUY_DIEU_CHINH':
            if stacks[key]:stacks[key].pop()
        else:raise ValueError('Unknown amendment status')
    quantities={k:(v[-1] if v else base.get(k,0)) for k,v in stacks.items()}
    for k,v in base.items():quantities.setdefault(k,v)
    received=defaultdict(int)
    for r in ledger:
        if r['Đơn gốc']==reference and r['Trạng thái']=='DA_NHAN' and r['Ngày']<=cutoff:
            quantity=int(r['Số lượng'])
            if quantity<0:raise ValueError('Negative received quantity')
            received[(r['Mã hàng'],r['Kho'])]+=quantity
    remaining=defaultdict(int)
    for key,quantity in quantities.items():remaining[key[0]]+=max(0,quantity-received[key])
    return dict(remaining)
