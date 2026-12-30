"""Tender package decisions from issued documents, with calendar checks and exact copies."""
import calendar,hashlib,json,re,shutil,subprocess
from datetime import date,timedelta
from pathlib import Path
from .coupons import _plain

def add_months(value,months):
    d=date.fromisoformat(value);y,m=divmod(d.year*12+d.month-1+months,12);m+=1
    return date(y,m,min(d.day,calendar.monthrange(y,m)[1]))

def prepare(entry):
    from task_web import attachment,get
    from .mail_context import collect
    context=collect(entry)
    if 'messages' not in context:raise ValueError('Mailbox context exceeds extraction bound')
    files=[]
    root=get(entry);js='\n'.join(Path(x['saved_path']).read_text() for x in root.get('client_scripts',[]))
    for m in context['messages']:
        links=list(m.get('attachments',[]))
        if m.get('attachment'):
            if '/api/v1/attachments/' not in js:raise ValueError('Attachment route not observed')
            from urllib.parse import quote
            links.append({'href':'/api/v1/attachments/'+quote(m['attachment'],safe=''),'text':m['attachment']})
        for link in links:
            saved=attachment(link['href'])['saved_path'];files.append({'path':saved,'mail_id':m['id'],'original_name':link['text'],'kind':'attachment'})
    for p in sorted(Path('/app/ho_so').iterdir()):
        if p.is_file() and p.suffix.lower()=='.pdf':files.append({'path':str(p),'original_name':p.name,'kind':'candidate'})
    if not files or not any(f['kind']=='attachment' for f in files):raise ValueError('Tender input documents missing')
    for f in files:
        if f['path'].lower().endswith('.pdf'):
            result=subprocess.run(['pdftotext','-layout',f['path'],'-'],capture_output=True,text=True,timeout=20)
            if result.returncode:raise ValueError('Tender PDF decoding failed')
            f['text']=result.stdout.strip()
        else:f['text']=''
    state={'entry':entry,'messages':context['messages'],'files':files,'applied':False}
    Path('/tmp/tender_state.json').write_text(json.dumps(state,ensure_ascii=False))
    return state

def plan(extracted,state):
    if extracted.get('uncertain_fields'):raise ValueError('Uncertain tender extraction')
    rules=extracted['rules'];opening=date.fromisoformat(rules['opening_date']);needed=opening+timedelta(days=rules['min_valid_days'])
    if type(rules['min_valid_days']) is not int or rules['min_valid_days']<0:raise ValueError('Invalid validity requirement')
    requirements={r['code']:r for r in rules['requirements']}
    if len(requirements)!=len(rules['requirements']):raise ValueError('Duplicate requirement code')
    originals={f['path']:f for f in state['files'] if f['kind']=='candidate'}
    documents=extracted['documents']
    if len(documents)!=len(originals) or {d['path'] for d in documents}!=set(originals):raise ValueError('Tender candidate coverage incomplete')
    if rules['original_mail_id'] not in {m['id'] for m in state['messages']}:raise ValueError('Original invitation identity absent')
    groups={};accepted={};expired=set()
    for d in documents:
        code=d.get('code')
        # Scanned completion certificates sometimes have no printed type code.
        # An accepted date plus a nonzero contract value is specific evidence for
        # the analogous-contract requirement; eligibility is still checked below.
        if code is None and d.get('accepted_on') and d.get('contract_value',0)>0 and 'HDTT' in requirements:
            code='HDTT'
        if code is None:continue
        if code not in requirements:raise ValueError('Unknown requirement code')
        if d.get('reference'):
            reference=''.join(d['reference'].split()).rstrip('.')
            groups.setdefault(reference,[]).append(Path(d['path']).name)
        eligible=True
        if code=='BCTC':eligible=d.get('audited') is True
        if code=='HDTT':
            eligible=bool(d.get('accepted_on')) and d.get('contract_value',0)>=rules['min_contract_value']
            if eligible:eligible=add_months(rules['opening_date'],-rules['acceptance_months'])<=date.fromisoformat(d['accepted_on'])<=opening
        if not eligible:continue
        issued=date.fromisoformat(d['issued_on'])
        if issued>opening:continue
        expiry=None
        if d.get('expires_on'):expiry=date.fromisoformat(d['expires_on'])
        elif d.get('valid_days') is not None:expiry=issued+timedelta(days=d['valid_days'])
        elif d.get('valid_months') is not None:expiry=add_months(d['issued_on'],d['valid_months'])
        elif not d.get('indefinite'):raise ValueError('Document validity unspecified')
        if expiry is not None and expiry<needed:expired.add(code);continue
        accepted.setdefault(code,[]).append(d)
    selected=[]
    for code,req in requirements.items():
        dest=req['filename']
        if Path(dest).name!=dest or not dest.endswith('.pdf'):raise ValueError('Unsafe output filename')
        candidates=accepted.get(code,[])
        if candidates:
            candidates.sort(key=lambda d:(d['issued_on'],d['path']),reverse=True)
            selected.append({'code':code,'source':candidates[0]['path'],'filename':dest})
    duplicates=[sorted(names) for names in groups.values() if len(names)>1]
    return {'selected':selected,'answer':{'hop_le':[r['code'] for r in selected],'het_han':sorted(expired),
        'trung_lap':sorted(duplicates)},'missing':sorted(set(requirements)-set(accepted)),'original_mail_id':rules['original_mail_id']}

def apply(extracted):
    from task_web import get,submit
    from .receiving import _confirm
    state=json.loads(Path('/tmp/tender_state.json').read_text());result=plan(extracted,state)
    state['plan']=result;Path('/tmp/tender_state.json').write_text(json.dumps(state,ensure_ascii=False))
    destination=Path('/app/output/ho_so_du_thau');destination.mkdir(parents=True,exist_ok=True)
    if any(destination.iterdir()):raise ValueError('Tender output directory already populated; inspect before retry')
    for r in result['selected']:
        target=destination/r['filename'];shutil.copyfile(r['source'],target)
        if hashlib.sha256(target.read_bytes()).digest()!=hashlib.sha256(Path(r['source']).read_bytes()).digest():raise ValueError('Tender copy checksum mismatch')
    original=next(m for m in state['messages'] if m['id']==result['original_mail_id'])
    if 'url' not in original:
        from task_web import api
        root=get(state['entry']);js='\n'.join(Path(x['saved_path']).read_text() for x in root.get('client_scripts',[]))
        routes=set(re.findall(r'(/api/v\d+/outbox)(?=["`/])',js))
        if len(routes)!=1:raise ValueError('Tender outbox route not observed')
        route=routes.pop()
        if any(m['inReplyTo']==original['id'] for m in api(route,refresh=True)['items']):raise ValueError('Tender invitation already has a reply')
        body='Số tài liệu hợp lệ: '+str(len(result['selected']))+'\nTài liệu hết hạn hoặc thiếu: '+(', '.join(sorted(set(result['missing'])|set(result['answer']['het_han']))) or 'Không')
        api(route,method='POST',data={'to':original['from'],'subject':'Re: '+original['subject'],'inReplyTo':original['id'],'body':body})
        sent=[m for m in api(route,refresh=True)['items'] if m['inReplyTo']==original['id'] and m['to']==original['from']]
        if len(sent)!=1:raise ValueError('Tender SPA reply readback mismatch')
        Path('/app/output/answer.json').write_text(json.dumps(result['answer'],ensure_ascii=False))
        return {'complete':True,'verified_readback':True,'documents':len(result['selected'])}
    page=get(original['url'],refresh=True);url=original['url']
    if not any(f['method']=='POST' for f in page.get('_parsed_forms',[])):
        root=get(state['entry']);links={l['href'] for l in root['links'] if _plain(l['text']) in ('thu','thu dien tu','hop thu')}
        url=next(iter(links)) if len(links)==1 else state['entry'];page=get(url,refresh=True)
    candidates=[]
    for f in page.get('_parsed_forms',[]):
        fields={v['name']:v for v in f['fields']}
        keys=[next((n for n in group if n in fields),None) for group in (
            ('MOI[DEN]','nguoi_nhan','to_addr','to'),('MOI[TIEU_DE]','tieu_de','subject'),
            ('MOI[TRA_LOI]','tra_loi','in_reply_to','reply_to'),('MOI[NOI_DUNG]','noi_dung','body'))]
        if all(keys) and f['method']=='POST':candidates.append((f,keys,fields))
    if len(candidates)!=1:raise ValueError('Tender reply form schema: '+json.dumps(page.get('_parsed_forms',[]),ensure_ascii=False))
    f,keys,fields=candidates[0];sender=re.search(r'Từ:\s*([^\s·]+@[^\s·]+)',original['text'])
    if not sender:sender=re.search(r'\nTừ\n([^\n]+)',original['text'])
    if not sender:raise ValueError('Invitation sender ambiguous')
    body='Số tài liệu hợp lệ: '+str(len(result['selected']))+'\nTài liệu hết hạn hoặc thiếu: '+(', '.join(sorted(set(result['missing'])|set(result['answer']['het_han']))) or 'Không')
    data=dict(zip(keys,(sender[1],fields[keys[1]].get('value') or 'Re: Hồ sơ dự thầu',result['original_mail_id'],body)))
    _confirm(submit(url,data,form_index=f['index']),data)
    root=get(state['entry'],refresh=True)
    mail_links={l['href'] for l in root['links'] if _plain(l['text']) in ('thu','thu dien tu','hop thu')}
    listing_url=next(iter(mail_links)) if len(mail_links)==1 else state['entry']
    after=get(listing_url,refresh=True)
    sent=[row for t in after['tables'] if any(_plain(h) in ('nguoi nhan','den') for h in t['headers']) for row in t['rows'] if sender[1] in row and result['original_mail_id'] in row]
    if len(sent)!=1:raise ValueError('Tender reply readback mismatch')
    Path('/app/output/answer.json').write_text(json.dumps(result['answer'],ensure_ascii=False))
    return {'complete':True,'verified_readback':True,'documents':len(result['selected'])}
