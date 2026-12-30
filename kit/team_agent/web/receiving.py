"""Receiving plans from delivery-note transcriptions and observed purchase orders."""
from collections import defaultdict
from copy import deepcopy
import json
from pathlib import Path
import re

from .coupons import _Details,_amount,_link,_plain,_records,_selected_status,_value


def parse_policy(text):
    text=' '.join(text.split())
    required=('DON_MUA_KHONG_HOP_LE','GIAO_THUA','GIAO_THIEU','Số đặt','Đã nhận')
    if not all(x in text for x in required):raise ValueError('Unsupported receiving policy')
    handwritten='Thực nhận − Hỏng' in text
    close='6. Đóng đơn mua.' in text
    if not handwritten and 'đã được kiểm đếm, đạt chất lượng' not in text:
        raise ValueError('Receiving quantity evidence unspecified')
    if not close and 'thủ kho không đóng hay sửa đơn mua' not in text:
        raise ValueError('PO closure policy unspecified')
    return {'supplier_check':'SAI_NCC' in text,'handwritten':handwritten,
            'allow_close':close,'include_total':'Tổng giá trị nhập.' in text}


def parse_native_note(text):
    reference=re.search(r'Số:\s*(\S+)',text)
    supplier=re.search(r'Bên giao:\s*(.*?)\s*·\s*Mã số thuế:\s*(\d+)',text)
    orders=set(re.findall(r'Theo đơn đặt hàng số:\s*(DMH-\d+)',text))
    rows=re.findall(r'^\s*(\d+)\s+(\S+)\s+.+?\s+(\d+)\s*$',text,re.M)
    if not reference or not supplier or len(orders)!=1 or not rows:raise ValueError('Native delivery note incomplete')
    return {'reference':reference[1],'supplier_name':supplier[1],'supplier_tax':supplier[2],
            'final_delivery':False,'uncertain_fields':[],
            'lines':[{'index':int(i),'order_id':next(iter(orders)),'sku':sku,
                      'received':int(q),'damaged':0} for i,sku,q in rows]}


def supplier_name(value):
    value=re.sub(r'^NCC-\d+\s*[-·]?\s*','',value)
    text=' '.join(_plain(value).split()).replace('cong ty cp ','cong ty co phan ')
    return text.rstrip(' .')


def plan_receipts(notes,orders,rules):
    orders=deepcopy(orders);plans=[];refused=[];differences=[];total=0
    for note in notes:
        if note.get('uncertain_fields') or type(note.get('final_delivery')) is not bool:
            raise ValueError('Delivery note remains uncertain')
        rows=note.get('lines',[])
        if not rows or [r.get('index') for r in rows]!=list(range(1,len(rows)+1)):
            raise ValueError('Delivery rows incomplete')
        pids=list(dict.fromkeys(r['order_id'] for r in rows))
        invalid=any(pid not in orders or orders[pid]['status'] in ('Đã hủy','Đã đóng','HU','DO','DONG') for pid in pids)
        mismatch=rules['supplier_check'] and any(pid in orders and (orders[pid]['supplier_tax']!=note['supplier_tax'] or
                     supplier_name(orders[pid]['supplier_name'])!=supplier_name(note['supplier_name'])) for pid in pids)
        if invalid or mismatch:
            refused.append({'phieu_giao':note['reference'],'ma_ly_do':'DON_MUA_KHONG_HOP_LE' if invalid else 'SAI_NCC'})
            continue
        for pid in pids:
            order=orders[pid];items={r['sku']:r for r in order['lines']}
            if any(r['reference']==note['reference'] for r in order.get('receipts',[])):
                raise ValueError('Delivery note already has receipt; inspect before retry')
            quantities=defaultdict(int)
            for row in [r for r in rows if r['order_id']==pid]:
                if row['sku'] not in items:raise ValueError('Delivery SKU absent from selected PO')
                if any(type(row[k]) is not int or row[k]<0 for k in ('received','damaged')) or row['damaged']>row['received']:
                    raise ValueError('Invalid handwritten receiving quantities')
                item=items[row['sku']];left=item['ordered']-item['received'];good=row['received']-row['damaged']
                if left<0:raise ValueError('Purchase order has negative outstanding quantity')
                quantity=min(good,left)
                for kind,amount in (('HONG',row['damaged']),('GIAO_THUA',max(0,good-left)),('GIAO_THIEU',max(0,left-quantity))):
                    if amount:differences.append({'phieu_giao':note['reference'],'ma_hang':row['sku'],'loai':kind,'so_luong':amount})
                if quantity:
                    quantities[row['sku']]+=quantity;item['received']+=quantity;total+=quantity*item['unit_price']
            close=rules['allow_close'] and note['final_delivery'] and any(r['received']<r['ordered'] for r in order['lines'])
            plans.append({'order_id':pid,'reference':note['reference'],'warehouse':order['warehouse'],
                          'lines':[{'sku':sku,'quantity':qty} for sku,qty in quantities.items()],
                          'expected_received':{r['sku']:r['received'] for r in order['lines']},
                          'close':close,'close_reason':note.get('note','')})
            if close:order['status']='Đã đóng'
    answer={'chenh_lech':differences,'tu_choi':refused}
    if rules['include_total']:answer['tong_gia_tri_nhap']=total
    return {'plans':plans,'answer':answer}


def fields(url,page):
    from task_web import source
    p=_Details();p.feed(source(url))
    labels=('Nhà cung cấp','Mã số thuế','Kho nhận','Trạng thái','Tình trạng','TT','NCC','MST')
    pattern=r'(?:^|[·\n])\s*('+'|'.join(map(re.escape,labels))+r'):\s*([^·\n]+)'
    for key,value in re.findall(pattern,page['text_preview']):p.values.setdefault(key,value.strip())
    lines=page['text_preview'].splitlines()
    for i,line in enumerate(lines[:-1]):
        if line.strip() in labels:p.values.setdefault(line.strip(),lines[i+1].strip())
    return p.values


def discover(entry):
    from task_web import get
    root=get(entry,all_pages=False)
    if root.get('client_scripts'):
        js='\n'.join(Path(a['saved_path']).read_text() for a in root['client_scripts'])
        paths=set(re.findall(r'(/api/v\d+/purchase-orders)(?=["`/])',js))
        if len(paths)!=1 or '/receipts`' not in js or 'deliveryNote: v.deliveryNote' not in js:
            raise ValueError('Receiving API/body absent from observed JS')
        path=paths.pop()
        if path+'/${enc}/close' not in js:raise ValueError('PO closure API absent from observed JS')
        return {'kind':'spa','orders':path}
    links=[x for x in root.get('links',[]) if _plain(x.get('text','')) in ('don mua','don mua hang','don dat mua','don dat hang mua')]
    if len({x['href'] for x in links})!=1:
        raise ValueError('Purchase-order navigation: '+json.dumps(root.get('links',[])[:8],ensure_ascii=False))
    return {'kind':'html','orders':links[0]['href']}


def read_order(routes,pid,refresh=False):
    from urllib.parse import quote
    from task_web import api,get
    if routes['kind']=='spa':
        raw=api(routes['orders']+'/'+quote(pid,safe=''),refresh=refresh)
        if raw['id']!=pid:raise ValueError('PO identity mismatch')
        return {'id':pid,'url':routes['orders']+'/'+quote(pid,safe=''),'supplier_name':raw['supplierName'],
                'supplier_tax':raw['supplierTaxCode'],'warehouse':raw['warehouseId'],'status':raw['status'],
                'lines':[{'sku':r['sku'],'ordered':r['ordered'],'received':r['received'],'unit_price':r['unitPrice']} for r in raw['lines']],
                'receipts':[{'id':r['id'],'reference':r['deliveryNote'],'warehouse':r['warehouseId']} for r in raw['receipts']]}
    listing=get(routes['orders'],refresh=refresh)
    url=_link(listing,identity=pid);page=get(url,refresh=refresh);f=fields(url,page)
    warehouse=re.findall(r'KHO-[A-Z]+',_value(f,'kho nhan'))
    if len(warehouse)!=1:raise ValueError('Receiving warehouse ambiguous')
    lines=_records(page,{'sku':('ma hang','ma vt','sku'),'ordered':('so dat','sl dat'),
        'received':('da nhan','sl nhan'),'unit_price':('don gia',)},('sku','ordered','received','unit_price'))
    if not lines:raise ValueError('Purchase-order lines not observed')
    for row in lines:
        for key in ('ordered','received','unit_price'):row[key]=_amount(row[key])
    receipts=_records(page,{'id':('so phieu','so ct','so chung tu'),'reference':('so phieu giao','phieu giao'),
                           'warehouse':('kho','kho nhap')},('id','reference','warehouse'))
    try:status=_selected_status(page,pid,f)
    except ValueError:
        statuses=_records(page,{'status':('tt','trang thai'),'warehouse':('kho nhan','kho')},('status',))
        if len(statuses)==1:status=statuses[0]['status']
        else:raise ValueError('PO status schema: '+json.dumps({'fields':f,'text':page['text_preview'][:3500],'tables':page['tables'],'forms':page.get('_parsed_forms',[])},ensure_ascii=False))
    for receipt in receipts:
        codes=re.findall(r'KHO-[A-Z]+',receipt['warehouse'])
        if len(codes)!=1:raise ValueError('Receipt warehouse ambiguous')
        receipt['warehouse']=codes[0]
    return {'id':pid,'url':url,'supplier_name':_value(f,'nha cung cap','ncc'),'supplier_tax':_value(f,'ma so thue','mst'),
            'warehouse':warehouse[0],'status':status,'lines':lines,'receipts':receipts}


def _confirm(response,posted):
    from task_web import submit_response
    if 'xac nhan' not in _plain(response.get('title','')):return
    forms=response.get('response_page',{}).get('_parsed_forms',[])
    if len(forms)!=1:raise ValueError('Receiving confirmation ambiguous')
    form=forms[0];values={f['name']:f.get('value') for f in form['fields']}
    if any(str(values.get(k))!=str(v) for k,v in posted.items()):raise ValueError('Receiving confirmation changed fields')
    buttons=[b for b in form.get('submitters',[]) if _plain(b.get('text',''))=='xac nhan' and not b.get('disabled')]
    if len(buttons)!=1:raise ValueError('Receiving confirmation button ambiguous')
    submit_response(response,{},form_index=form['index'],submitter=buttons[0]['text'])


def html_receive(order,plan):
    from task_web import get,submit
    page=get(order['url'],refresh=True)
    aliases={'reference':('delivery_ref','delivery_note','deliveryNote','phieu_giao','so_phieu_giao','MOI[SO_PG]'),
             'warehouse':('MOI[KHO]','kho_nhap','warehouse_id','warehouseId','ma_kho','kho','MOI[MA_KHO]')}
    candidates=[]
    for form in page.get('_parsed_forms',[]):
        if form['method']!='POST':continue
        names={f['name'] for f in form['fields']};reference=next((n for n in aliases['reference'] if n in names),None)
        quantities={}
        for row in plan['lines']:
            sku=row['sku'];keys=('nhap_'+sku,'q:'+sku,'qty_'+sku,'qty['+sku+']','SL['+sku+']','NHAP['+sku+']','Q['+sku+']')
            key=next((n for n in keys if n in names),None)
            if key:quantities[key]=row['quantity']
        if reference and len(quantities)==len(plan['lines']):
            data={reference:plan['reference'],**quantities}
            warehouse=next((n for n in aliases['warehouse'] if n in names),None)
            if warehouse:data[warehouse]=plan['warehouse']
            candidates.append((form,data))
    if len(candidates)!=1:
        raise ValueError('Receiving form schema: '+json.dumps([{'action':f['action'],'fields':[x['name'] for x in f['fields']]} for f in page.get('_parsed_forms',[])],ensure_ascii=False))
    form,data=candidates[0];_confirm(submit(order['url'],data,form_index=form['index']),data)


def apply(entry,notes,rules):
    from task_web import api,get,submit
    from urllib.parse import quote
    routes=discover(entry)
    ids=list(dict.fromkeys(r['order_id'] for n in notes for r in n['lines']))
    if routes['kind']=='spa':known={r['id'] for r in api(routes['orders'])['items']}
    else:known={x.get('text','').strip() for x in get(routes['orders'])['links']}
    orders={pid:read_order(routes,pid) for pid in ids if pid in known}
    result=plan_receipts(notes,orders,rules);state={'input':notes,**result,'applied':[]}
    path=Path('/tmp/receiving_state.json');path.write_text(json.dumps(state,ensure_ascii=False))
    for plan in result['plans']:
        order=read_order(routes,plan['order_id'],refresh=True)
        if order['warehouse']!=plan['warehouse']:raise ValueError('Receiving warehouse changed')
        if plan['lines']:
            if routes['kind']=='spa':
                api(order['url']+'/receipts',method='POST',data={'warehouseId':plan['warehouse'],
                    'deliveryNote':plan['reference'],'lines':plan['lines']})
            else:html_receive(order,plan)
            after=read_order(routes,plan['order_id'],refresh=True)
            if {r['sku']:r['received'] for r in after['lines']}!=plan['expected_received']:
                raise ValueError('Received-quantity readback mismatch; inspect before retry')
            found=[r for r in after['receipts'] if r['reference']==plan['reference']]
            if len(found)!=1 or found[0]['warehouse']!=plan['warehouse']:
                raise ValueError('Receipt reference/warehouse readback mismatch')
        if plan['close']:
            reason=plan['close_reason'] or 'Nhà cung cấp giao lần cuối, phần thiếu không giao nữa'
            if routes['kind']=='spa':api(order['url']+'/close',method='POST',data={'reason':reason})
            else:
                page=get(order['url'],refresh=True);candidates=[]
                for form in page.get('_parsed_forms',[]):
                    names={f['name'] for f in form['fields']}
                    key=next((n for n in ('reason','ly_do','ly_do_dong','close_reason') if n in names),None)
                    if form['method']=='POST' and key and any('dong' in _plain(b.get('text','')) for b in form.get('submitters',[])):
                        candidates.append((form,key))
                if len(candidates)!=1:raise ValueError('PO close form not unique')
                form,key=candidates[0];_confirm(submit(order['url'],{key:reason},form_index=form['index']),{key:reason})
            if read_order(routes,plan['order_id'],refresh=True)['status'] not in ('Đã đóng','DO','DONG'):
                raise ValueError('PO closed status readback mismatch')
        state['applied'].append({'order':plan['order_id'],'reference':plan['reference']});path.write_text(json.dumps(state,ensure_ascii=False))
    output=Path('/app/output/answer.json');output.parent.mkdir(exist_ok=True);output.write_text(json.dumps(result['answer'],ensure_ascii=False))
    return {'verified_readback':True,'receipts':sum(bool(p['lines']) for p in result['plans']),'answer':result['answer']}
