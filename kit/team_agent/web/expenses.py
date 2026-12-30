"""Task-local expense review from observed profiles, attachment text and policy."""
from datetime import date, timedelta
import json
from pathlib import Path
import re
import subprocess

from .coupons import _Details, _amount, _date, _link, _plain, _records, _selected_status, _value


def read_pdf(path):
    result = subprocess.run(['pdftotext', '-layout', str(path), '-'], capture_output=True, text=True, timeout=25)
    if result.returncode or len(result.stdout.strip()) < 100:
        raise ValueError('PDF needs document/vision review: ' + str(path))
    return result.stdout


def parse_policy(text):
    compact = ' '.join(text.split())
    regions = re.search(r'Vùng A gồm:\s*(.*?)\s*Các địa phương khác', compact)
    allowance = re.search(r'vùng A ([\d.]+) đồng/ngày, vùng B ([\d.]+) đồng/ngày', compact)
    senior = re.search(r'Trưởng phòng, Phó trưởng phòng\s+([\d.]+)\s+([\d.]+)', compact)
    junior = re.search(r'Chuyên viên, Nhân viên\s+([\d.]+)\s+([\d.]+)', compact)
    deadline = re.search(r'chậm nhất (\d+) ngày( làm việc)?', compact)
    if not all((regions, allowance, senior, junior, deadline)) or 'QUA_HAN_NOP' not in text:
        raise ValueError('Unsupported expense policy')
    holidays = []
    if deadline[2]:
        section = compact.split('năm 2026 sau:', 1)[1].split('Nộp quá hạn', 1)[0]
        holidays = [_date(x) for x in re.findall(r'\d{2}/\d{2}/\d{4}', section)]
        if 'thứ Hai đến thứ Sáu' not in compact or not holidays:
            raise ValueError('Working-day calendar not observed')
    return {'region_a': [x.strip().rstrip('.') for x in regions[1].split(',')],
            'allowance': {'A': _amount(allowance[1]), 'B': _amount(allowance[2])},
            'senior': {'A': _amount(senior[1]), 'B': _amount(senior[2])},
            'junior': {'A': _amount(junior[1]), 'B': _amount(junior[2])},
            'deadline': int(deadline[1]), 'working_days': bool(deadline[2]),
            'holidays': holidays, 'decisions_required': 'THIEU_QUYET_DINH' in compact}


def filing_delay(returned, submitted, policy):
    start = date.fromisoformat(returned)
    end = date.fromisoformat(submitted)
    if end < start:
        raise ValueError('Claim filed before trip ended')
    if not policy['working_days']:
        return (end - start).days
    current = start + timedelta(days=1)
    count = 0
    while current <= end:
        count += current.weekday() < 5 and current.isoformat() not in policy['holidays']
        current += timedelta(days=1)
    return count


def parse_bill(text):
    lines = text.splitlines()
    headers = [(i, line) for i, line in enumerate(lines)
               if 'Diễn giải' in line and 'Số tiền' in line and 'Chứng từ' in line]
    if len(headers) != 1:
        raise ValueError('Invoice attachment table needs further review')
    index, header = headers[0]
    amount_col, receipt_col = header.index('Số tiền'), header.index('Chứng từ')
    rows = []
    current = None
    for line in lines[index + 1:]:
        if 'Tổng đề nghị' in line:
            break
        match = re.match(r'^\s*(\d+)\s+', line)
        if match:
            if current:
                rows.append(current)
            current = {'index': int(match[1]), 'left': [], 'money': [], 'receipt': []}
        if current:
            current['left'].append(line[:amount_col].strip())
            if match:
                numbers = [m for m in re.finditer(r'(?<![\w.])(?:\d{1,3}(?:\.\d{3})+|0)(?![\w.])', line)
                           if m.start() < receipt_col and m.end() >= amount_col - 3]
                if len(numbers) < 1:
                    raise ValueError('Amount column has no complete integer')
                money = numbers[-1]
                current['money'].append(money[0])
                current['receipt'].append(line[money.end():].strip())
            else:
                current['receipt'].append(line[max(amount_col, receipt_col-8):].strip())
    if current:
        rows.append(current)
    if not rows or [r['index'] for r in rows] != list(range(1, len(rows) + 1)):
        raise ValueError('Attachment row sequence incomplete')
    parsed = []
    for row in rows:
        left = ' '.join(row['left'])
        money = ' '.join(row['money']).strip()
        receipt = ' '.join(row['receipt']).strip()
        kind = next((kind for phrase, kind in [('Phụ cấp', 'allowance'), ('Tiền thuê', 'hotel'),
                    ('Vé đi lại', 'travel'), ('Taxi', 'travel')] if phrase in left), None)
        if not kind:
            raise ValueError('Unsupported claim category: ' + left)
        valid = bool(re.search(r'hóa đơn|vé', receipt, re.I)) and 'không' not in receipt.casefold()
        parsed.append({'kind': kind, 'amount': _amount(money), 'receipt_valid': valid,
                       'evidence': left + ' | ' + receipt})
    nights = {int(x) for x in re.findall(r'(\d+)\s+đêm', text)}
    decisions = set(re.findall(r'\d+/QĐ-HB', text))
    if len(nights) != 1 or len(decisions) != 1:
        raise ValueError('Nights or trip decision number ambiguous')
    return {'rows': parsed, 'nights': nights.pop(), 'decision': decisions.pop()}


def decide(claim, bill, policy, decisions):
    if filing_delay(claim['trip_to'], claim['submitted'], policy) > policy['deadline']:
        return {'status': 'Từ chối', 'reason': 'QUA_HAN_NOP', 'amount': 0}
    if policy['decisions_required'] and bill['decision'] not in decisions:
        return {'status': 'Từ chối', 'reason': 'THIEU_QUYET_DINH', 'amount': 0}
    zone = 'A' if _plain(claim['destination']).rstrip('.') in [_plain(x) for x in policy['region_a']] else 'B'
    role = _plain(claim['title'])
    if role in ('truong phong', 'pho truong phong'):
        cap = policy['senior'][zone]
    elif role in ('chuyen vien', 'nhan vien'):
        cap = policy['junior'][zone]
    else:
        raise ValueError('Personnel title not supported: ' + claim['title'])
    days = (date.fromisoformat(claim['trip_to']) - date.fromisoformat(claim['trip_from'])).days + 1
    if days < 1 or not 0 <= bill['nights'] <= days:
        raise ValueError('Invalid trip duration')
    hotels = [r for r in bill['rows'] if r['kind'] == 'hotel']
    if len(hotels) > 1:
        raise ValueError('Multiple hotel rows require per-night allocation')
    amount = days * policy['allowance'][zone]
    amount += sum(min(r['amount'], bill['nights'] * cap) for r in hotels if r['receipt_valid'])
    amount += sum(r['amount'] for r in bill['rows'] if r['kind'] == 'travel' and r['receipt_valid'])
    return {'status': 'Đã duyệt', 'reason': None, 'amount': amount}


def detail(url, page):
    from task_web import source
    parser = _Details()
    parser.feed(source(url))
    labels = ('Chức danh', 'Bộ phận', 'Phòng ban', 'Nơi công tác', 'Nơi đến', 'Ngày nộp', 'Ngày đi', 'Ngày về', 'Từ ngày', 'Đến ngày',
              'Trạng thái', 'Tình trạng', 'TT', 'Số tiền duyệt', 'Số tiền được duyệt', 'Số duyệt', 'Mã lý do', 'Lý do từ chối')
    pattern = r'(?:^|[·\n])\s*(' + '|'.join(re.escape(x) for x in labels) + r'):\s*([^·\n]+)'
    for key, value in re.findall(pattern, page['text_preview']):
        parser.values.setdefault(key, value.strip())
    lines=page['text_preview'].splitlines()
    for i,line in enumerate(lines[:-1]):
        if line.strip() in labels and lines[i+1].strip() not in labels:
            parser.values.setdefault(line.strip(),lines[i+1].strip())
    return parser.values


def _normal_status(status):
    return {'CD': 'Chờ duyệt', 'DD': 'Đã duyệt', 'TC': 'Từ chối'}.get(status, status)


def _html_claim(url, claim_id):
    from task_web import get
    page = get(url)
    fields = detail(url, page)
    trip = re.search(r'(\d{4}-\d{2}-\d{2}|\d{2}[/.]\d{2}[/.]\d{4})\s*(?:đến|→| - )\s*(\d{4}-\d{2}-\d{2}|\d{2}[/.]\d{2}[/.]\d{4})', page['text_preview'])
    if trip:
        start, end = trip[1], trip[2]
    else:
        start, end = _value(fields, 'tu ngay', 'ngay di'), _value(fields, 'den ngay', 'ngay ve')
    return page, fields, {'id': claim_id, 'url': url,
        'department': _value(fields, 'bo phan', 'phong ban'), 'title': _value(fields, 'chuc danh'),
        'destination': _value(fields, 'noi cong tac', 'noi den'),
        'trip_from': _date(start), 'trip_to': _date(end), 'submitted': _date(_value(fields, 'ngay nop')),
        'status': _normal_status(_selected_status(page, claim_id, fields))}


def run(entry, department, policy, decisions):
    from task_web import get, attachment, submit, submit_response
    root = get(entry, all_pages=False)
    if root.get('client_scripts'):
        return run_spa(entry, root, department, policy, decisions)
    if root.get('tables'):
        listing = get(entry)
    else:
        links = list(dict.fromkeys(x['href'] for x in root.get('links', []) if _plain(x.get('text', '')) in ('chung tu', 'de nghi thanh toan', 'cong tac phi', 'thanh toan cong tac')))
        if len(links) != 1:
            raise ValueError('Expense navigation observed: '+json.dumps(root.get('links',[])[:8],ensure_ascii=False))
        listing = get(links[0])
    candidates = _records(listing, {'id': ('so', 'so ho so', 'so ct', 'so phieu'),
        'status': ('trang thai', 'tt', 'tinh trang')}, ('id',))
    if not candidates:
        raise ValueError('Expense list not observed')
    selected = []
    for row in candidates:
        status = _selected_status(listing, row['id'], {'Trạng thái': row.get('status','')})
        if _normal_status(status) in ('Đã duyệt', 'Từ chối'):
            continue
        url = _link(listing, identity=row['id'])
        page, fields, claim = _html_claim(url, row['id'])
        if claim['department'] != department or claim['status'] != 'Chờ duyệt':
            continue
        pdfs = list(dict.fromkeys(x['href'] for x in page['links'] if x.get('text', '').lower().endswith('.pdf')))
        if len(pdfs) != 1:
            raise ValueError('Expense attachment not unique')
        downloaded = attachment(pdfs[0], source_page_url=url)
        bill = parse_bill(read_pdf(downloaded['saved_path']))
        selected.append({'claim': claim, 'bill': bill, 'decision': decide(claim, bill, policy, decisions)})
    if not selected:
        raise ValueError('No target pending expenses observed; statuses: '+str(sorted({r['status'] for r in candidates})))
    state = {'department': department, 'plans': selected, 'applied': []}
    state_path = Path('/tmp/expense_state.json')
    state_path.write_text(json.dumps(state, ensure_ascii=False))
    for plan in selected:
        claim, decision = plan['claim'], plan['decision']
        url = claim['url']
        page = get(url, refresh=True)
        observed = detail(url, page)
        if _value(observed, 'bo phan', 'phong ban') != department:
            raise ValueError('Expense department changed')
        aliases = ('approved_amount', 'so_tien_duyet', 'approvedAmount', 'SODUYET['+claim['id']+']') if not decision['reason'] else ('reason_code', 'ma_ly_do', 'reasonCode', 'LD['+claim['id']+']')
        matching = [(form, name) for form in page.get('_parsed_forms', []) if form['method'] == 'POST'
                    for name in aliases if name in {f['name'] for f in form['fields']}]
        if len(matching) != 1:
            raise ValueError('Expense decision form not unique: '+json.dumps(
                [{'method':f['method'],'action':f['action'],'fields':[{'name':x['name'],'type':x.get('type'),'value':x.get('value'),'label':x.get('label')} for x in f['fields']], 'buttons':f.get('submitters',[])}
                 for f in page.get('_parsed_forms',[])],ensure_ascii=False))
        form, name = matching[0]
        posted = {name: decision['reason'] if decision['reason'] else decision['amount']}
        status_name='TT['+claim['id']+']'
        status_fields=[f for f in form['fields'] if f['name']==status_name]
        if status_fields:
            choices=[o['value'] for o in status_fields[0].get('options',[]) if _normal_status(o.get('value',''))==decision['status']]
            if len(choices)!=1:raise ValueError('Expense status option ambiguous')
            posted[status_name]=choices[0]
        response = submit(url, posted, form_index=form['index'])
        if 'xac nhan' in _plain(response.get('title', '')):
            confirms = response.get('response_page', {}).get('_parsed_forms', [])
            if len(confirms) != 1:
                raise ValueError('Ambiguous expense confirmation')
            confirm = confirms[0]
            values = {f['name']: f.get('value') for f in confirm['fields']}
            if any(str(values.get(k)) != str(v) for k, v in posted.items()):
                raise ValueError('Expense confirmation differs')
            buttons = [b for b in confirm.get('submitters', []) if _plain(b.get('text', '')) == 'xac nhan']
            if len(buttons) != 1:
                raise ValueError('Expense confirmation button ambiguous')
            submit_response(response, {}, form_index=confirm['index'], submitter=buttons[0]['text'])
        after = get(url, refresh=True)
        values = detail(url, after)
        input_values={f['name']:f.get('value') for form in after.get('_parsed_forms',[]) for f in form['fields']}
        decision_rows=_records(after,{'status':('tt','trang thai'),'amount':('so duyet','so tien duyet'),
                                     'reason':('ma ld','ma ly do')},('status',))
        if len(decision_rows)==1:observed_status=_normal_status(decision_rows[0]['status'])
        else:observed_status=_normal_status(_selected_status(after, claim['id'], values))
        if observed_status != decision['status']:
            raise ValueError('Expense status readback differs')
        if decision['reason']:
            if input_values.get('LD['+claim['id']+']')!=decision['reason'] and decision['reason'] not in after['text_preview']:
                raise ValueError('Expense refusal code readback missing')
        else:
            amount=input_values.get('SODUYET['+claim['id']+']')
            if amount is None and len(decision_rows)==1:amount=decision_rows[0].get('amount')
            if amount is None:amount=_value(values,'so tien duyet','so tien duoc duyet','so duyet')
            if _amount(amount)!=decision['amount']:raise ValueError('Expense approved amount readback differs')
        state['applied'].append(claim['id'])
        state_path.write_text(json.dumps(state, ensure_ascii=False))
    answer = {'tong_duyet': sum(p['decision']['amount'] for p in selected),
              'tu_choi': {p['claim']['id']: p['decision']['reason'] for p in selected if p['decision']['reason']}}
    output = Path('/app/output/answer.json')
    output.parent.mkdir(exist_ok=True)
    output.write_text(json.dumps(answer, ensure_ascii=False))
    return {'verified_readback': True, 'claims': len(selected), 'answer': answer}


def run_spa(entry, root, department, policy, decisions):
    from urllib.parse import quote
    from task_web import api, attachment
    js = '\n'.join(Path(a['saved_path']).read_text() for a in root['client_scripts'])
    paths = set(re.findall(r'(/api/v\d+/expense-claims)(?=["`/])', js))
    attachments = set(re.findall(r'(/api/v\d+/attachments/)\$\{encodeURIComponent\(', js))
    if len(paths) != 1 or len(attachments) != 1:
        raise ValueError('Expense/attachment SPA route not observed')
    path, files = paths.pop(), attachments.pop()
    if not all(path+'/${enc}/'+action in js for action in ('approve','reject')):
        raise ValueError('Expense decision API not observed')
    selected = []
    for row in api(path)['items']:
        if row['status'] != 'Chờ duyệt':
            continue
        target = path+'/'+quote(row['id'], safe='')
        c = api(target)
        if c['department'] != department or c['status'] != 'Chờ duyệt':
            continue
        claim = {'id': c['id'], 'url': target, 'department': c['department'], 'title': c['employeeTitle'],
                 'destination': c['destination'], 'trip_from': c['tripFrom'], 'trip_to': c['tripTo'],
                 'submitted': c['submittedOn'], 'status': c['status']}
        downloaded = attachment(files+quote(c['attachment'], safe=''), source_page_url=entry)
        bill = parse_bill(read_pdf(downloaded['saved_path']))
        selected.append({'claim': claim, 'bill': bill, 'decision': decide(claim,bill,policy,decisions)})
    if not selected:
        raise ValueError('No target SPA expenses observed')
    state={'department':department,'plans':selected,'applied':[]}
    state_path=Path('/tmp/expense_state.json');state_path.write_text(json.dumps(state,ensure_ascii=False))
    for plan in selected:
        c,d=plan['claim'],plan['decision'];before=api(c['url'],refresh=True)
        if before['department']!=department or before['status']!='Chờ duyệt':
            raise ValueError('SPA expense scope/state changed')
        if d['reason']:
            api(c['url']+'/reject',method='POST',data={'reasonCode':d['reason']})
        else:
            api(c['url']+'/approve',method='POST',data={'approvedAmount':d['amount']})
        after=api(c['url'],refresh=True)
        if after['status']!=d['status'] or after.get('reasonCode')!=d['reason']:
            raise ValueError('SPA expense decision readback differs')
        if not d['reason'] and after.get('approvedAmount')!=d['amount']:
            raise ValueError('SPA expense amount readback differs')
        state['applied'].append(c['id']);state_path.write_text(json.dumps(state,ensure_ascii=False))
    answer={'tong_duyet':sum(p['decision']['amount'] for p in selected),
            'tu_choi':{p['claim']['id']:p['decision']['reason'] for p in selected if p['decision']['reason']}}
    output=Path('/app/output/answer.json');output.parent.mkdir(exist_ok=True);output.write_text(json.dumps(answer,ensure_ascii=False))
    return {'verified_readback':True,'claims':len(selected),'answer':answer}
