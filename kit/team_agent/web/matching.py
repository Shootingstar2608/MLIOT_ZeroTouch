"""Three-way matching of observed purchase, stock and invoice evidence."""
import csv,json,re
from pathlib import Path
from .coupons import _plain,_link


def inspect(entry):
    from task_web import get,api
    page=get(entry);out={'page':page}
    if page.get('client_scripts'):
        js='\n'.join(Path(s['saved_path']).read_text() for s in page['client_scripts'])
        routes=sorted(set(re.findall(r'(/api/v\d+/[a-z-]+)(?=["`/])',js)))
        out['routes']=routes;out['js']=js
        for path in routes:
            if any(k in path for k in ('payment','stock','mail')):
                try:data=api(path)
                except ValueError as exc:out[path]={'error':str(exc)[:250]};continue
                out[path]={'listing':data}
                items=data.get('items',[]) if isinstance(data,dict) else []
                if items:
                    from urllib.parse import quote
                    out[path]['detail']=api(path+'/'+quote(str(items[0]['id']),safe=''))
    else:
        for title,labels in {'vouchers':('phieu chi','thanh toan','chung tu chi'),'stock':('phieu kho','chung tu kho'),
                             'mails':('hop thu','thu dien tu','thu')}.items():
            try:url=_link(page,labels=labels)
            except ValueError:continue
            listing=get(url);out[title]={'url':url,'listing':listing}
            links=[l for l in listing['links'] if re.fullmatch(r'(?:PC|PN|PX|NK|XT|M)-[^ ]+',l['text'])]
            if links:out[title]['detail']=get(links[0]['href'])
    path=Path('/app/output/matching_observation.json');path.parent.mkdir(exist_ok=True);path.write_text(json.dumps(out,ensure_ascii=False))
    return {'complete':False,'error':'Read-only matching adapter observation saved for review','path':str(path)}



def load_pos(documents):
    """Parse transcribed PO tables, accepting only explicitly active rows."""
    from .coupons import _amount
    result=[]
    for text in documents:
        identities=set(re.findall(r'\bPO-\d+\b',text))
        if len(identities)!=1:raise ValueError('PO identity ambiguous')
        taxes=[];lines=[];totals=[]
        for raw in text.splitlines():
            cells=[c.strip() for c in raw.strip().strip('|').split('|')]
            if len(cells)<3 or _plain(cells[-1]) not in ('ap dung','✓','☑'):continue
            if len(cells)==3 and re.fullmatch(r'\d{10}(?:-\d{3})?',cells[1]):
                taxes.append(cells[1]);continue
            if len(cells)==7 and re.fullmatch(r'[A-Z0-9]+-[A-Z0-9-]+',cells[0]):
                quantity,price,total=map(_amount,cells[3:6])
                if quantity<=0 or quantity*price!=total:raise ValueError('PO line arithmetic inconsistent')
                lines.append({'sku':cells[0],'quantity':quantity,'price':price});totals.append(total)
        if len(taxes)!=1 or not lines:raise ValueError('Active PO supplier/lines missing or ambiguous')
        if len({r['sku'] for r in lines})!=len(lines):raise ValueError('Duplicate active PO SKU')
        result.append({'id':identities.pop(),'tax':taxes[0],'total':sum(totals),'lines':lines})
    if len({r['id'] for r in result})!=len(result):raise ValueError('Duplicate PO document')
    return result

def invoice(path):
    from decimal import Decimal
    from xml.etree import ElementTree as ET
    tree=ET.parse(path)
    def text(key):
        values=tree.findall('.//'+key)
        if len(values)!=1 or values[0].text is None:raise ValueError('Invoice field ambiguous: '+key)
        return values[0].text.strip()
    def integer(value):
        d=Decimal(value)
        if d!=int(d):raise ValueError('Non-integer invoice amount/quantity')
        return int(d)
    lines=[]
    for row in tree.findall('.//HHDVu'):
        lines.append({'sku':row.findtext('MHHDVu'),'quantity':integer(row.findtext('SLuong')),
                      'price':integer(row.findtext('DGia'))})
    if not lines:raise ValueError('No invoice lines')
    return {'po':text('SoPO'),'tax':text('NBan/MST'),'symbol':text('KHHDon'),'number':text('SHDon'),
            'total':integer(text('TgTTTBSo')),'lines':lines}


def decide(po,bill,net,allocations,amount,cutoff):
    key=(bill['tax'],bill['symbol'],bill['number']);used=[];paid=0
    for row in allocations:
        if (row['mst_ban'],row['ky_hieu'],row['so_hoa_don'])!=key or row['trang_thai']!='DA_GHI_SO' or row['ngay_hach_toan']>cutoff:continue
        if row['ma_dong'] in used:raise ValueError('Duplicate allocation identity')
        if row['loai'] not in ('CHI','DAO'):raise ValueError('Unknown allocation type')
        used.append(row['ma_dong']);paid+=int(row['so_tien'])*(1 if row['loai']=='CHI' else -1)
    remaining=bill['total']-paid;reason=None
    pl={r['sku']:r for r in po['lines']};bl={r['sku']:r for r in bill['lines']}
    if len(pl)!=len(po['lines']) or len(bl)!=len(bill['lines']):raise ValueError('Duplicate PO/invoice SKU')
    if bill['tax']!=po['tax']:reason='SAI_MST'
    elif remaining==0:reason='TRUNG_HOA_DON'
    elif {sku:r['quantity'] for sku,r in pl.items()}!={sku:q for sku,q in net.items() if q} or {sku:r['quantity'] for sku,r in pl.items()}!={sku:r['quantity'] for sku,r in bl.items()}:reason='NHAP_THIEU'
    elif any(pl[sku]['price']!=bl[sku]['price'] for sku in pl) or bill['total']!=po['total'] or amount!=remaining:reason='LECH_DON_GIA'
    elif remaining<0:raise ValueError('Negative unpaid balance requires review')
    return {'status':'Từ chối' if reason else 'Đã duyệt','reason_code':reason,'con_lai':remaining,'but_toan':used}


def prepare(entry,department):
    from task_web import get,api,attachment
    from .coupons import _records,_amount
    from urllib.parse import quote
    page=get(entry);spa=bool(page.get('client_scripts'));routes={};state={'kind':'spa' if spa else 'html','routes':routes}
    if spa:
        me=api('/api/v1/me')
        js='\n'.join(Path(s['saved_path']).read_text() for s in page['client_scripts'])
        for key,name in [('vouchers','payment-vouchers'),('stock','stock-documents'),('mails','mails'),('outbox','outbox')]:
            found=set(re.findall(r'(/api/v\d+/'+name+r')(?=["`/])',js))
            if len(found)!=1:raise ValueError('Matching route absent: '+key)
            routes[key]=found.pop()
        if not all(x in js for x in ('/approve`','/reject`','reasonCode','inReplyTo','/api/v1/attachments/')):
            raise ValueError('Matching mutation/attachment schema not observed')
        vouchers=api(routes['vouchers'])['items'];moves=api(routes['stock'])['items'];mails=api(routes['mails'])['items']
    else:
        for key,labels in {'vouchers':('phieu chi',),'stock':('chung tu kho','phieu kho'),'mails':('thu','hop thu','thu dien tu')}.items():routes[key]=_link(page,labels=labels)
        vp=get(routes['vouchers']);vouchers=_records(vp,{'id':('so phieu',),'department':('bo phan',),'amount':('so tien',),
            'purpose':('noi dung',),'status':('tinh trang','trang thai')},('id','department','amount','purpose','status'))
        for row in vouchers:row.update(amount=_amount(row['amount']),url=_link(vp,identity=row['id']))
        sp=get(routes['stock']);moves=_records(sp,{'id':('so chung tu','so phieu'),'type':('loai',),'orderId':('don ban','don mua')},('id','type','orderId'))
        for row in moves:row['url']=_link(sp,identity=row['id'])
        mp=get(routes['mails']);mails=_records(mp,{'id':('so thu','ma thu'),'from':('nguoi gui','tu'),'subject':('tieu de',)},('id','from','subject'))
        for row in mails:row['url']=_link(mp,identity=row['id'])
    targets=[v for v in vouchers if _plain(v['department'])==_plain(department) and _plain(v['status']) in ('cho duyet','pending')]
    if not targets:raise ValueError('No matching pending vouchers')
    net={};evidence=[]
    for voucher in targets:
        ids=set(re.findall(r'\bPO-\d+\b',voucher['purpose']))
        if len(ids)!=1:raise ValueError('Voucher PO identity ambiguous')
        pid=ids.pop();voucher['po']=pid
        candidates=[m for m in mails if re.search(r'\b'+re.escape(pid)+r'\b',m['subject'])]
        if len(candidates)!=1:raise ValueError('Supplier invoice email ambiguous')
        m=candidates[0]
        if spa:
            detail=api(routes['mails']+'/'+quote(m['id'],safe=''));source='/api/v1/attachments/'+quote(detail['attachment'],safe='')
        else:
            detail=get(m['url']);links=[l['href'] for l in detail['links'] if l['text'].endswith('.xml')]
            if len(links)!=1:raise ValueError('Invoice attachment link ambiguous')
            source=links[0]
        bill=invoice(attachment(source)['saved_path'])
        if bill['po']!=pid:raise ValueError('Invoice/PO linkage mismatch')
        totals={}
        for move in moves:
            if move['orderId']!=pid:continue
            if move['type'] not in ('Nhập kho','Xuất trả'):raise ValueError('Unknown matching stock type')
            if spa:lines=api(routes['stock']+'/'+quote(move['id'],safe=''))['lines']
            else:
                lines=_records(get(move['url']),{'sku':('ma hang','ma vt'),'quantity':('so luong',)},('sku','quantity'))
            for row in lines:totals[row['sku']]=totals.get(row['sku'],0)+int(row['quantity'])*(1 if move['type']=='Nhập kho' else -1)
        net[pid]=totals;evidence.append({'voucher':voucher,'mail':m,'bill':bill})
    state.update(evidence=evidence,net=net,me=me if spa else None);Path('/tmp/matching_state.json').write_text(json.dumps(state,ensure_ascii=False))
    return {'po_ids':[e['voucher']['po'] for e in evidence]}


def apply(pos,cutoff):
    from task_web import get,api,submit
    from .coupons import _records,_selected_status,_text_details
    from .receiving import _confirm
    from urllib.parse import quote
    state=json.loads(Path('/tmp/matching_state.json').read_text());routes=state['routes'];spa=state['kind']=='spa'
    with open('/app/files/hoa_don_da_tt.csv',encoding='utf-8-sig',newline='') as f:allocations=list(csv.DictReader(f))
    po_map={p['id']:p for p in pos};plans=[]
    if len(po_map)!=len(pos) or set(po_map)!={e['voucher']['po'] for e in state['evidence']}:raise ValueError('PO extraction coverage mismatch')
    for e in state['evidence']:
        e['result']=decide(po_map[e['voucher']['po']],e['bill'],state['net'][e['voucher']['po']],allocations,e['voucher']['amount'],cutoff);plans.append(e)
    state.update(plans=plans,applied=[]);path=Path('/tmp/matching_state.json');path.write_text(json.dumps(state,ensure_ascii=False))
    for e in plans:
        v=e['voucher'];r=e['result'];reason=r['reason_code'];m=e['mail']
        if spa:
            url=routes['vouchers']+'/'+quote(v['id'],safe='')
            api(url+('/reject' if reason else '/approve'),method='POST',data={'reasonCode':reason} if reason else {})
            after=api(url,refresh=True)
            if after['status']!=r['status'] or after['reasonCode']!=reason:raise ValueError('Voucher decision readback mismatch')
        else:
            page=get(v['url'],refresh=True);forms=[f for f in page.get('_parsed_forms',[]) if f['method']=='POST' and f['action'].endswith('/tu-choi' if reason else '/duyet')]
            if len(forms)!=1:raise ValueError('Matching decision form ambiguous')
            changes={'ma_ly_do':reason} if reason else {};_confirm(submit(v['url'],changes,form_index=forms[0]['index']),changes)
            after=get(v['url'],refresh=True);status=_selected_status(after,v['id'],_text_details(after['text_preview']))
            if status!=r['status'] or reason and reason not in after['text_preview']:raise ValueError('Voucher readback mismatch')
        if reason:
            body='Kết quả đối chiếu: TU_CHOI\nMã lý do: '+reason+'\nSố phiếu chi: '+v['id']
            if spa:
                existing=[s for s in api(routes['outbox'],refresh=True)['items'] if s['inReplyTo']==m['id']]
                if existing:raise ValueError('Invoice reply already exists; inspect before retry')
                api(routes['outbox'],method='POST',data={'to':m['from'],'subject':'Re: '+m['subject'],'inReplyTo':m['id'],'body':body})
                sent=[s for s in api(routes['outbox'],refresh=True)['items'] if s['inReplyTo']==m['id'] and s['to']==m['from']]
                if len(sent)!=1:raise ValueError('Matching reply readback mismatch')
            else:
                page=get(routes['mails'],refresh=True);forms=[f for f in page.get('_parsed_forms',[]) if {x['name'] for x in f['fields']}>={'nguoi_nhan','tieu_de','tra_loi','noi_dung'}]
                if len(forms)!=1:raise ValueError('Matching reply form ambiguous')
                changes={'nguoi_nhan':m['from'],'tieu_de':'Re: '+m['subject'],'tra_loi':m['id'],'noi_dung':body}
                _confirm(submit(routes['mails'],changes,form_index=forms[0]['index']),changes)
                page=get(routes['mails'],refresh=True)
                sent=[row for t in page['tables'] if 'nguoi nhan' in [_plain(h) for h in t['headers']] for row in t['rows'] if m['id'] in row and m['from'] in row]
                if len(sent)!=1:raise ValueError('Matching sent reply readback mismatch')
        state['applied'].append(v['id']);path.write_text(json.dumps(state,ensure_ascii=False))
    answer={'phieu_chi':{e['voucher']['id']:e['result'] for e in plans},'hoa_don_lech':[e['bill']['number'] for e in plans if e['result']['reason_code']]}
    output=Path('/app/output/answer.json');output.parent.mkdir(exist_ok=True);output.write_text(json.dumps(answer,ensure_ascii=False))
    return {'complete':True,'verified_readback':True,'vouchers':len(plans)}
