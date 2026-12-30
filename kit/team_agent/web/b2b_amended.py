"""Amended mail orders: chronological notices, warehouse amendment stacks, exact totals."""
import csv,json,re,subprocess
from copy import deepcopy
from pathlib import Path
from urllib.parse import quote
from .b2b import price_data,remaining_delivery
from .coupons import _plain,_link,_records,_amount
from .receiving import _confirm

def prepare(entry):
    from task_web import get,api,attachment
    from .mail_context import collect
    context=collect(entry);messages=context.get('messages',[])
    if not messages:raise ValueError('Mailbox snapshot incomplete')
    root=get(entry);js='\n'.join(Path(x['saved_path']).read_text() for x in root.get('client_scripts',[]));files=[]
    for m in messages:
        if 'url' in m:
            text=m['text'];sender=re.search(r'Từ:\s*([^\s·]+)',text);time=re.search(r'Nhận lúc:\s*([^\n·]+)',text)
            if not sender or not time:raise ValueError('Mail sender/time fields missing')
            m['from']=sender[1];m['receivedAt']=time[1].strip()
        links=list(m.get('attachments',[]))
        if m.get('attachment'):
            if '/api/v1/attachments/' not in js:raise ValueError('Attachment API not observed')
            links.append({'href':'/api/v1/attachments/'+quote(m['attachment'],safe=''),'text':m['attachment']})
        for link in links:
            f={'path':attachment(link['href'])['saved_path'],'mail_id':m['id'],'name':link['text'],'text':''}
            if f['path'].endswith('.pdf'):
                done=subprocess.run(['pdftotext','-layout',f['path'],'-'],text=True,capture_output=True,timeout=20)
                if done.returncode:raise ValueError('Attachment PDF decoding failed')
                f['text']=done.stdout.strip()
            elif f['path'].endswith('.csv'):
                with open(f['path'],encoding='utf-8-sig',newline='') as handle:f['csv']=list(csv.DictReader(handle))
            files.append(f)
    state={'entry':entry,'messages':messages,'files':files,'spa':bool(root.get('client_scripts'))}
    Path('/tmp/b2b_amended_state.json').write_text(json.dumps(state,ensure_ascii=False));return state

def checked_plan(extracted,decisions,workbook,state,cutoff):
    if extracted.get('uncertain_fields') or decisions.get('uncertain_fields'):raise ValueError('Uncertain mail/document extraction')
    products,customers=map(deepcopy,price_data(workbook));messages={m['id']:m for m in state['messages']}
    docs=extracted['documents'];files={f['path']:f for f in state['files'] if not f.get('csv')}
    if len(docs)!=len(files) or {d['path'] for d in docs}!=set(files):raise ValueError('Attachment extraction incomplete')
    customer_by_email={row['Email']:cid for cid,row in customers.items()}
    orders_by_customer={cid:[] for cid in customers}
    orders={};order_owners={};available={sku:p['Trạng thái']=='Đang bán' for sku,p in products.items()}
    for doc in sorted(docs,key=lambda d:(messages[files[d['path']]['mail_id']]['receivedAt'],files[d['path']]['mail_id'])):
        file=files[doc['path']];mail=messages[file['mail_id']]
        for r in doc.get('groups',[]):
            # Customer order attachments may mention a group as context. Only an
            # internal, explicitly marked group notice can override the workbook.
            mail_text=' '.join((mail.get('text') or '',mail.get('body') or '',mail.get('subject') or ''))
            if mail.get('from') in customer_by_email or 'nhóm giá' not in mail_text.casefold():continue
            mark=str(r.get('mark','')).casefold()
            if mark in {'cross','x','✗'}:continue
            if mark not in {'tick','✓','✔'}:raise ValueError('Group update lacks a verified tick mark')
            if r.get('customer_id') not in customers or r.get('group') not in {'Lẻ','Đại lý','Dự án'}:
                raise ValueError('Invalid marked customer group update')
            customers[r['customer_id']]['Nhóm giá']=r['group']
        for r in doc.get('prices',[]):
            col={'Lẻ':'Giá niêm yết','Đại lý':'Giá đại lý','Dự án':'Giá dự án'}[r['group']]
            if type(r['price']) is not int or r['price']<0:raise ValueError('Invalid updated price')
            products[r['sku']][col]=r['price']
        for r in doc.get('availability',[]):
            if type(r['accept_order']) is not bool:raise ValueError('Invalid product status')
            available[r['sku']]=r['accept_order']
        for r in doc.get('orders',[]):
            if r['reference'] in orders:raise ValueError('Duplicate original order reference')
            orders[r['reference']]=r
            owner=customer_by_email.get(mail.get('from'))
            if owner:
                order_owners[r['reference']]=owner
                orders_by_customer[owner].append((mail.get('receivedAt',''),r['reference']))
    sheets={s['name']:s for s in workbook['sheets']};ledger=[]
    if 'Sổ giao hàng' in sheets:
        s=sheets['Sổ giao hàng']
        if s.get('truncated'):raise ValueError('Delivery ledger truncated')
        rows=s['preview'];ledger=[dict(zip(rows[0],r)) for r in rows[1:] if r[0]]
    plans=[];replies=[];different=set();refused=set();seen=set()
    for d in decisions['customers']:
        cid=d['customer_id'];m=messages[d['reply_mail_id']];customer=customers[cid]
        if cid in seen or m['from']!=customer['Email']:raise ValueError('Customer/reply identity mismatch')
        seen.add(cid)
        customer_mails=[x for x in messages.values() if x['from']==customer['Email']]
        if m['id']!=max(customer_mails,key=lambda x:(x['receivedAt'],x['id']))['id']:raise ValueError('Reply must link latest customer mail')
        if d['action'] not in ('order','quote_total','ignore'):raise ValueError('Invalid customer action')
        body=(m.get('body') or m.get('text') or '').casefold()
        provisional=any(term in body for term in ('dự kiến mua','dự kiến đặt','dự trù mua','chưa chốt','chưa xác nhận đặt'))
        explicit=any(term in body for term in ('chốt đơn','chốt phần còn giao','xin lập một đơn','lên đơn','tạo đơn','xác nhận đặt hàng','đặt hàng ngay'))
        if d['action']=='order' and provisional and not explicit:
            d={**d,'action':'quote_total'}
        if d['action']=='ignore':continue
        reference=d.get('reference');lines=d.get('lines') or []
        if reference and order_owners.get(reference)!=cid:
            # A quote from one customer must never price against another
            # customer's order, even if the model attaches a plausible ID.
            reference=None
        if d['action']=='quote_total' and not reference and not lines:
            prior=orders_by_customer.get(cid,[])
            if prior:reference=max(prior)[1]
        original=orders[reference]['lines'] if reference else lines
        if not original:raise ValueError('Order/quote has no lines')
        if any(type(r['quantity']) is not int or r['quantity']<=0 or r['sku'] not in products for r in original):raise ValueError('Invalid order quantities/SKUs')
        if len({r['sku'] for r in original})!=len(original):raise ValueError('Repeated order SKU')
        quantities={r['sku']:r['quantity'] for r in original}
        annexes=[f for f in state['files'] if f.get('csv') and f['mail_id'] in {x['id'] for x in customer_mails}]
        if reference and annexes:
            if len(annexes)!=1:raise ValueError('Order amendment CSV linkage ambiguous')
            quantities=remaining_delivery(quantities,annexes[0]['csv'],ledger,reference,cutoff)
        col={'Lẻ':'Giá niêm yết','Đại lý':'Giá đại lý','Dự án':'Giá dự án'}[customer['Nhóm giá']];lines=[]
        for r in original:
            sku=r['sku'];price=products[sku][col]
            if not available[sku]:refused.add(sku);continue
            if r.get('quoted_price') is not None and r['quoted_price']!=price:different.add(sku)
            q=quantities[sku]
            if q:lines.append({'sku':sku,'quantity':q,'price':price})
        total=sum(r['quantity']*r['price'] for r in lines)
        if d['action']=='order' and lines:plans.append({'customer_id':cid,'lines':lines})
        replies.append({'mail_id':m['id'],'to':m['from'],'subject':'Re: '+m.get('subject','Xác nhận đơn hàng'),'total':total})
    return {'orders':plans,'replies':replies,'answer':{'gia_lech':sorted(different),'khong_nhan':sorted(refused)}}


def apply(plan):
    from task_web import get,api,submit
    state=json.loads(Path('/tmp/b2b_amended_state.json').read_text());state['plan']=plan;state['applied']=[]
    path=Path('/tmp/b2b_amended_state.json');path.write_text(json.dumps(state,ensure_ascii=False))
    root=get(state['entry']);spa=state['spa'];routes={}
    if spa:
        js='\n'.join(Path(x['saved_path']).read_text() for x in root['client_scripts'])
        for k in ('orders','outbox'):
            found=set(re.findall(r'(/api/v\d+/'+k+r')(?=["`/])',js))
            if len(found)!=1:raise ValueError('B2B API route ambiguous')
            routes[k]=found.pop()
        if '/lines`' not in js or 'unitPrice' not in js or 'customerId' not in js:raise ValueError('Order mutation schema not observed')
    else:routes['orders']=_link(root,labels=('don hang',));routes['mails']=_link(root,labels=('hop thu','thu dien tu','thu'))
    for order in plan['orders']:
        if spa:
            made=api(routes['orders'],method='POST',data={'customerId':order['customer_id'],'note':''});oid=made['id'];url=routes['orders']+'/'+quote(oid,safe='')
            state['created_order']=oid;path.write_text(json.dumps(state,ensure_ascii=False))
            for r in order['lines']:api(url+'/lines',method='POST',data={'sku':r['sku'],'quantity':r['quantity'],'unitPrice':r['price']})
            after=api(url,refresh=True)
            if after['customerId']!=order['customer_id'] or {r['sku']:(r['quantity'],r['unitPrice']) for r in after['lines']}!={r['sku']:(r['quantity'],r['price']) for r in order['lines']}:raise ValueError('B2B API order readback mismatch')
        else:
            from .b2b import apply as create_native
            create_native(state['entry'],[order])
        state['applied'].append(order['customer_id']);path.write_text(json.dumps(state,ensure_ascii=False))
    for reply in plan['replies']:
        body='Tổng cộng: '+str(reply['total'])+' đ'
        if spa:
            if any(r['inReplyTo']==reply['mail_id'] for r in api(routes['outbox'],refresh=True)['items']):raise ValueError('Customer reply already exists')
            api(routes['outbox'],method='POST',data={'to':reply['to'],'subject':reply['subject'],'inReplyTo':reply['mail_id'],'body':body})
            sent=[r for r in api(routes['outbox'],refresh=True)['items'] if r['inReplyTo']==reply['mail_id'] and r['to']==reply['to']]
        else:
            page=get(routes['mails'],refresh=True);forms=[]
            for f in page['_parsed_forms']:
                names={v['name'] for v in f['fields']}
                groups=[('nguoi_nhan','to_addr','to'),('tieu_de','subject'),('tra_loi','in_reply_to','reply_to'),('noi_dung','body')]
                keys=[next((n for n in group if n in names),None) for group in groups]
                if all(keys) and f['method']=='POST':forms.append((f,keys))
            if len(forms)!=1:raise ValueError('B2B reply form schema: '+json.dumps(page['_parsed_forms'],ensure_ascii=False))
            f,keys=forms[0];data=dict(zip(keys,(reply['to'],reply['subject'],reply['mail_id'],body)));_confirm(submit(routes['mails'],data,form_index=f['index']),data)
            page=get(routes['mails'],refresh=True);sent=[r for t in page['tables'] if any(_plain(h) in ('nguoi nhan','den') for h in t['headers']) for r in t['rows'] if reply['mail_id'] in r and reply['to'] in r]
        if len(sent)!=1:raise ValueError('B2B reply readback mismatch')
    Path('/app/output/answer.json').write_text(json.dumps(plan['answer'],ensure_ascii=False))
    return {'complete':True,'verified_readback':True,'orders':len(plan['orders']),'replies':len(plan['replies'])}
