"""Warranty date calculations and bounded, observed HTML customer-service actions."""
import calendar,json,re
from datetime import date,timedelta
from pathlib import Path
from .coupons import _Details,_plain,_records,_link,_selected_status,_date,_value


def expiry(delivered,months,history,*,merge=False,exclude=False,reset=False):
    base=date.fromisoformat(delivered)
    if reset:
        replacements=[date.fromisoformat(r['Ngày trả']) for r in history if r['Loại']=='DOI_MOI']
        if replacements:base=max(replacements)
    year,month=divmod(base.year*12+base.month-1+months,12);month+=1
    end=date(year,month,min(base.day,calendar.monthrange(year,month)[1]))
    spans=[]
    for r in history:
        if r['Loại']!='SUA_CHUA' or exclude and 'khong gia han' in _plain(r.get('Ghi chú') or ''):continue
        a,b=map(date.fromisoformat,(r['Ngày nhận'],r['Ngày trả']))
        if b<a:raise ValueError('Negative repair interval')
        spans.append((a,b))
    spans.sort();intervals=[]
    for a,b in spans:
        if merge and intervals and a<=intervals[-1][1]:intervals[-1]=(intervals[-1][0],max(b,intervals[-1][1]))
        else:intervals.append((a,b))
    return (end+timedelta(days=sum((b-a).days for a,b in intervals))).isoformat()


def details(page,url):
    from task_web import source
    p=_Details();p.feed(source(url));lines=page['text_preview'].splitlines()
    labels=('Số phiếu','Chứng từ bán','Số CT','Đơn hàng','Khách hàng','Ngày giao','Ngày giao hàng','Trạng thái','TT',
            'Số thư','Từ','Người gửi','Tiêu đề','Nội dung','Trả lời thư số')
    for i,line in enumerate(lines[:-1]):
        if line.strip() in labels:p.values.setdefault(line.strip(),lines[i+1].strip())
    for label in labels:
        match=re.search(r'(?:^|[·\n])\s*'+re.escape(label)+r':\s*([^·\n]+)',page['text_preview'])
        if match:p.values.setdefault(label,match[1].strip())
    return p.values


def discover(entry):
    from task_web import get
    page=get(entry)
    return {k:_link(page,labels=v) for k,v in {
        'tickets':('phieu yeu cau','yeu cau ho tro','ho tro','yeu cau'),
        'orders':('chung tu ban','don hang','don'), 'mails':('thu dien tu','hop thu')}.items()}


def prepare(entry):
    from task_web import get,attachment
    routes=discover(entry);page=get(routes['tickets'])
    rows=_records(page,{'id':('so phieu','ma yeu cau','ma phieu','ma'),
        'order':('chung tu ban','don hang','don'),'text':('noi dung','yeu cau')},('id','order','text'))
    if not rows:raise ValueError('Warranty ticket schema: '+json.dumps(page,ensure_ascii=False)[:6500])
    mails=get(routes['mails']);mrows=_records(mails,{'id':('so thu','ma thu','ma'),
        'sender':('nguoi gui','tu'),'subject':('tieu de',)},('id','sender','subject'))
    result=[]
    for row in rows:
        content=_plain(row['text'])
        if 'bao hanh' not in content or 'khong phai yeu cau bao hanh' in content:continue
        url=_link(page,identity=row['id']);ticket=get(url);status=_selected_status(ticket,row['id'],details(ticket,url))
        if status not in ('MP','Mở','Đang mở'):continue
        original=[m for m in mrows if row['id'] in m['subject']]
        if len(original)!=1:raise ValueError('Warranty email linkage ambiguous')
        original=original[0];mail_url=_link(mails,identity=original['id']);mail=get(mail_url)
        order_url=_link(get(routes['orders']),identity=row['order']);order=get(order_url);of=details(order,order_url)
        products=_records(order,{'sku':('ma vt','ma hang','sku')},('sku',))
        if len(products)!=1:raise ValueError('Warranty order product ambiguous')
        serials=set(re.findall(r'\bSN[A-Z0-9-]+\b',mail['text_preview']));attachments=[]
        for link in mail['links']:
            if re.search(r'\.(?:pdf|png|jpg)(?:[#?]|$)',link['text'],re.I):
                attachments.append(attachment(link['href'])['saved_path'])
        if len(serials)!=1 and not attachments:raise ValueError('Serial evidence absent')
        result.append({**row,'ticket_url':url,'status':status,'mail_id':original['id'],'mail_url':mail_url,
          'recipient':original['sender'],'subject':original['subject'],'sku':products[0]['sku'],
          'order_status':_selected_status(order,row['order'],of),
          'delivered':of.get('Ngày giao') or of.get('Ngày giao hàng'),
          'serial':next(iter(serials)) if len(serials)==1 and not attachments else None,'attachments':attachments})
    if not result:raise ValueError('No open warranty requests found')
    data={'routes':routes,'tickets':result};Path('/tmp/warranty_state.json').write_text(json.dumps(data,ensure_ascii=False))
    return data


def workbook(path="/app/files/so_bao_hanh.xlsx"):
    import zipfile,posixpath
    from xml.etree import ElementTree as ET
    ns={'s':'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
    rel='{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id'
    with zipfile.ZipFile(path) as z:
        shared=[]
        if 'xl/sharedStrings.xml' in z.namelist():
            shared=[''.join(n.itertext()) for n in ET.fromstring(z.read('xl/sharedStrings.xml'))]
        relations={r.attrib['Id']:posixpath.normpath(posixpath.join('xl',r.attrib['Target'])) if not r.attrib['Target'].startswith('/') else r.attrib['Target'].lstrip('/')
                    for r in ET.fromstring(z.read('xl/_rels/workbook.xml.rels'))}
        out={}
        for sheet in ET.fromstring(z.read('xl/workbook.xml')).find('s:sheets',ns):
            name=sheet.attrib['name']
            if name not in ('ChinhSach','LichSuSua'):continue
            rows=[]
            for row in ET.fromstring(z.read(relations[sheet.attrib[rel]])).findall('.//s:sheetData/s:row',ns):
                values={}
                for cell in row:
                    column=re.match('[A-Z]+',cell.attrib['r'])[0];i=0
                    for c in column:i=i*26+ord(c)-64
                    kind=cell.attrib.get('t');v=cell.find('s:v',ns)
                    value=v.text if v is not None else None
                    if kind=='inlineStr':value=''.join(t.text or '' for t in cell.findall('.//s:t',ns))
                    elif kind=='s' and value is not None:value=shared[int(value)]
                    elif value is not None and kind in (None,'n'):value=int(value) if re.fullmatch(r'-?\d+',value) else float(value)
                    if value is not None:values[i-1]=value
                if values:rows.append(values)
            if not rows:raise ValueError('Empty warranty workbook sheet')
            header=rows.pop(0);out[name]=[{header[i]:r.get(i) for i in header} for r in rows]
    return out


def apply(today,serials,rules):
    from task_web import get,submit
    from .receiving import _confirm
    state=json.loads(Path('/tmp/warranty_state.json').read_text());w=workbook();plans=[]
    for ticket in state['tickets']:
        tid=ticket['id'];serial=serials.get(tid) or ticket['serial']
        if not serial:raise ValueError('Missing confirmed serial')
        if ticket['order_status'] not in ('DG','Đã giao') or not ticket['delivered'] or ticket['delivered'] in ('—','-'):
            result={'trang_thai':'KHONG_DU_DIEU_KIEN','han_bao_hanh':None,'dong_ticket':False}
        else:
            months=[r['Thời hạn bảo hành (tháng)'] for r in w['ChinhSach'] if r['SKU']==ticket['sku']]
            if len(months)!=1:raise ValueError('Warranty SKU policy ambiguous')
            end=expiry(_date(ticket['delivered']),int(months[0]),[r for r in w['LichSuSua'] if r['Serial']==serial],**rules)
            result={'trang_thai':'CON_HAN' if end>=today else 'HET_HAN','han_bao_hanh':end,'dong_ticket':True}
        plans.append({'ticket':ticket,'result':result})
    state.update(plans=plans,applied=[]);path=Path('/tmp/warranty_state.json');path.write_text(json.dumps(state,ensure_ascii=False))
    for plan in plans:
        t=plan['ticket'];r=plan['result'];compose_url=t['mail_url'];mail=get(compose_url,refresh=True);candidates=[]
        if not any(f['method']=='POST' for f in mail.get('_parsed_forms',[])):
            compose_url=state['routes']['mails'];mail=get(compose_url,refresh=True)
        for form in mail.get('_parsed_forms',[]):
            names={f['name'] for f in form['fields']}
            groups=[('MOI[DEN]','to_addr','to','nguoi_nhan'),('MOI[TIEU_DE]','subject','tieu_de'),
                    ('MOI[TRA_LOI]','in_reply_to','reply_to','tra_loi'),('MOI[NOI_DUNG]','body','noi_dung')]
            keys=[next((n for n in group if n in names),None) for group in groups]
            if all(keys) and form['method']=='POST':candidates.append((form,keys))
        if len(candidates)!=1:raise ValueError('Warranty reply form schema: '+json.dumps(mail.get('_parsed_forms',[]),ensure_ascii=False))
        form,keys=candidates[0]
        data=dict(zip(keys,(t['recipient'],'Re: '+t['subject'],t['mail_id'],
            'Trạng thái bảo hành: '+r['trang_thai']+'\nHạn bảo hành: '+(r['han_bao_hanh'] or 'Không áp dụng'))))
        _confirm(submit(compose_url,data,form_index=form['index']),data)
        sent=get(state['routes']['mails'],refresh=True)
        rows=[row for table in sent['tables'] if any(_plain(h) in ('nguoi nhan','den') for h in table['headers'])
              for row in table['rows'] if t['mail_id'] in row and t['recipient'] in row]
        if len(rows)!=1:raise ValueError('Warranty sent reply readback: '+json.dumps(sent,ensure_ascii=False)[:6500])
        if r['dong_ticket']:
            page=get(t['ticket_url'],refresh=True);candidates=[]
            for form in page.get('_parsed_forms',[]):
                for field in form['fields']:
                    if field['name'] in ('TT['+t['id']+']','status'):
                        choices=[o['value'] for o in field.get('options',[]) if o.get('text') in ('DO','Đã đóng')]
                        if len(choices)==1:candidates.append((form,field['name'],choices[0]))
            if not candidates:
                for form in page.get('_parsed_forms',[]):
                    if form['method']=='POST' and any(_plain(b.get('text','')) in ('dong','dong yeu cau','dong ticket') for b in form.get('submitters',[])):
                        candidates.append((form,None,None))
            if len(candidates)!=1:raise ValueError('Warranty ticket close form schema: '+json.dumps(page.get('_parsed_forms',[]),ensure_ascii=False))
            form,key,value=candidates[0];changes={key:value} if key else {}
            _confirm(submit(t['ticket_url'],changes,form_index=form['index']),changes)
            after=get(t['ticket_url'],refresh=True)
            if _selected_status(after,t['id'],details(after,t['ticket_url'])) not in ('DO','Đã đóng'):
                raise ValueError('Warranty ticket closure readback failed')
        state['applied'].append(t['id']);path.write_text(json.dumps(state,ensure_ascii=False))
    answer={'yeu_cau':{p['ticket']['id']:p['result'] for p in plans}}
    output=Path('/app/output/answer.json');output.parent.mkdir(exist_ok=True);output.write_text(json.dumps(answer,ensure_ascii=False))
    return {'verified_readback':True,'tickets':len(plans)}


def serial_batch(read,identities,expected_marks):
    tickets=read.get('tickets',[]);selected={}
    if read.get('uncertain_fields') or [t.get('id') for t in tickets]!=identities:
        raise ValueError('Uncertain or incomplete serial batch')
    for ticket in tickets:
        rows=ticket.get('rows',[]);marks=expected_marks[ticket['id']]
        if len(rows)!=2:raise ValueError('Incomplete serial table: read both tick and cross rows')
        if any(r.get('mark') not in ('tick','cross') for r in rows):raise ValueError('Unknown serial mark')
        if marks is not None and [r['mark'] for r in rows]!=marks:raise ValueError('Serial marks disagree')
        matches=[r.get('serial') for r in rows if r['mark']=='tick']
        if len(matches)!=1 or not isinstance(matches[0],str) or not re.fullmatch(r'SN[A-Z0-9-]+',matches[0]):
            raise ValueError('Serial tick row ambiguous')
        selected[ticket['id']]=matches[0]
    return selected
