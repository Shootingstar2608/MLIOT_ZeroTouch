"""Refund workflow: observed Web data, extracted claims, deterministic policy math."""
from __future__ import annotations

from collections import Counter
from datetime import date, timedelta
import json
from pathlib import Path
import re

from .coupons import _Details, _amount, _date, _link, _plain, _records, _selected_status, _value


def parse_policy(text):
    text = ' '.join(text.split())
    limits = re.search(r'trong vòng (\d+) ngày; riêng nhóm đồ điện cầm tay \((.*?)\) trong vòng (\d+) ngày', text)
    required = ('100% giá trị', 'phí vận chuyển của đơn', 'sản phẩm có giá cao nhất',
                'phiếu 0 đồng', 'Mỗi sản phẩm chỉ lập một phiếu', 'QUA_HAN', 'DA_HOAN')
    if not limits or not all(x in text for x in required):
        raise ValueError('Unsupported refund policy edition')
    if 'ngày làm việc kể từ ngày sau ngày giao hàng' in text and 'không tính Chủ nhật' in text:
        mode = 'business_after_delivery'
        holiday_section = text.split('ngày nghỉ lễ ', 1)[1].split('Lý do', 1)[0]
        holidays = [_date(x) for x in re.findall(r'\d{2}/\d{2}/\d{4}', holiday_section)]
        if not holidays:
            raise ValueError('Holiday dates not observed')
    elif 'kể từ ngày giao hàng, tính cả ngày giao' in text:
        mode = 'calendar_including_delivery'
        holidays = []
    else:
        raise ValueError('Unsupported refund day counting')
    return {'days': int(limits[1]), 'handheld_days': int(limits[3]),
            'handheld_names': [s.strip() for s in limits[2].split(',')],
            'mode': mode, 'holidays': holidays}


def elapsed_days(delivered, requested, policy):
    start = date.fromisoformat(delivered)
    end = date.fromisoformat(requested)
    if end < start:
        raise ValueError('Request predates delivery; inspect actual dates')
    if policy['mode'] == 'calendar_including_delivery':
        return (end - start).days + 1
    if policy['mode'] != 'business_after_delivery':
        raise ValueError('Unknown day counting mode')
    total = 0
    current = start + timedelta(days=1)
    while current <= end:
        if current.weekday() != 6 and current.isoformat() not in policy['holidays']:
            total += 1
        current += timedelta(days=1)
    return total


def claim_sentences(text):
    parts = [part.strip() for part in re.split(r'(?<=[.!?])\s+|\n+', text) if part.strip()]
    return [{'id': index, 'text': part} for index, part in enumerate(parts, 1)]


def ground_claims(text, claims):
    source = {row['id']: row['text'] for row in claim_sentences(text)}
    grounded = []
    for claim in claims:
        ids = claim.get('evidence_ids')
        if (not isinstance(ids, list) or not ids or len(ids) > 8
                or any(type(i) is not int or i not in source for i in ids)):
            raise ValueError('Claim references unobserved evidence IDs')
        grounded.append({'sku': claim['sku'], 'issue': claim['issue'],
                         'evidence': [source[i] for i in ids]})
    return grounded


def build_plan(data, policy, claims):
    if data['status'] in ('MO', 'GH', 'HU', 'Mới', 'Đang giao', 'Đã hủy'):
        return {'approved': [], 'refused': [{'reason': 'CHUA_GIAO'}],
                'answer': {'status': 'REFUSED', 'refund_vnd': 0, 'reason_code': 'CHUA_GIAO'}}
    if data['status'] not in ('DG', 'Đã giao'):
        raise ValueError('Order status is not recognized')
    if not claims or len({c['sku'] for c in claims}) != len(claims):
        raise ValueError('Empty or duplicate refund claims')
    items = {x['sku']: x for x in data['items']}
    if len(items) != len(data['items']):
        raise ValueError('Multiple lines per SKU require separate review')
    approved = []
    refused = []
    for claim in claims:
        if claim['sku'] not in items or claim['issue'] not in ('defect', 'wrong_item', 'not_defective'):
            raise ValueError('Claim is not grounded in an observed order line')
        quote = claim.get('evidence', '')
        quotes = quote if isinstance(quote, list) else [quote]
        if not quotes or any(not isinstance(q, str) or not q or q not in data['ticket_text'] for q in quotes):
            raise ValueError('Claim has no exact supporting quote')
        item = items[claim['sku']]
        if item['price'] == 0:
            raise ValueError('Requested free gift requires separate policy review')
        reason = None
        if data['status'] not in ('DG', 'Đã giao'):
            reason = 'CHUA_GIAO'
        elif any(r['sku'] == item['sku'] and r['amount'] > 0 for r in data['prior']):
            reason = 'DA_HOAN'
        elif claim['issue'] == 'not_defective':
            reason = 'KHONG_LOI'
        elif claim['issue'] == 'defect':
            handheld = any(_plain(name) in _plain(item['name']) for name in policy['handheld_names'])
            limit = policy['handheld_days'] if handheld else policy['days']
            if elapsed_days(data['delivered'], data['requested'], policy) > limit:
                reason = 'QUA_HAN'
        if reason:
            refused.append({'sku': item['sku'], 'reason': reason})
        else:
            approved.append({'sku': item['sku'], 'amount': item['price'] * item['qty'],
                             'reason': 'Hàng lỗi' if claim['issue'] == 'defect' else 'Giao sai hàng',
                             'note': data['ticket']})
    if len({r['reason'] for r in refused}) > 1:
        raise ValueError('Several refusal reasons require policy priority review')
    wrong = [r for r in approved if r['reason'] == 'Giao sai hàng']
    if len(wrong) > 1:
        raise ValueError('Shipping allocation across several wrong items needs review')
    if wrong:
        wrong[0]['amount'] += data['shipping']
    elif (approved and all(r['reason'] == 'Hàng lỗi' for r in approved)
          and {r['sku'] for r in approved} == {r['sku'] for r in data['items'] if r['price'] > 0}):
        highest = max(approved, key=lambda r: items[r['sku']]['price'])
        highest['amount'] += data['shipping']
    return {'approved': approved, 'refused': refused, 'answer': {
        'status': 'PARTIAL' if approved and refused else 'DONE' if approved else 'REFUSED',
        'refund_vnd': sum(r['amount'] for r in approved),
        'reason_code': refused[0]['reason'] if refused else None}}


def fields(url, page):
    from task_web import source
    parser = _Details()
    parser.feed(source(url))
    labels = ('Ngày giao', 'Ngày gửi', 'Ngày', 'Ngày đặt', 'Phí vận chuyển', 'Tình trạng', 'Trạng thái')
    pattern = r'(?:^|[·\n])\s*(' + '|'.join(re.escape(x) for x in labels) + r'):\s*([^·\n]+)'
    for key, value in re.findall(pattern, page['text_preview']):
        parser.values.setdefault(key, value.strip())
    return parser.values


_REFUNDS = {'order': ('don', 'don ban', 'don hang', 'so ct', 'chung tu ban'), 'sku': ('sku', 'ma hang', 'ma vt'),
            'amount': ('so tien', 'so tien hoan'), 'reason': ('ly do',), 'note': ('ghi chu',), 'id': ('so', 'id')}


def refund_rows(page):
    required = ('order', 'sku', 'amount', 'reason', 'note')
    matched = any(all(any(_plain(h) in _REFUNDS[key] for h in t.get('headers', []))
                      for key in required) for t in page.get('tables', []))
    if not matched:
        text = _plain(page.get('text_preview', ''))
        if page.get('tables') or not any(x in text for x in ('khong co dong nao', 'chua co')):
            raise ValueError('Refund history schema not observed; cannot assume no prior refunds')
    rows = _records(page, _REFUNDS, ('order', 'sku', 'amount', 'reason', 'note'))
    for row in rows:
        row['amount'] = _amount(row['amount'])
    return rows


def prepare(entry, ticket_id):
    from task_web import get
    root = get(entry, all_pages=False)
    if root.get('client_scripts'):
        return prepare_spa(root, ticket_id)
    ticket_list = get(_link(root, ('phieu ho tro', 'phieu yeu cau', 'ho tro', 'yeu cau ho tro')))
    ticket_url = _link(ticket_list, identity=ticket_id)
    ticket = get(ticket_url)
    orders = set(re.findall(r'\bDH-\d+\b', ticket['text_preview']))
    if len(orders) != 1:
        raise ValueError('Ticket does not identify one order')
    order_id = orders.pop()
    order_url = _link(ticket, identity=order_id)
    order = get(order_url)
    tfields = fields(ticket_url, ticket)
    ofields = fields(order_url, order)
    items = _records(order, {'sku': ('sku', 'ma hang', 'ma vt'),
        'name': ('ten hang', 'ten vat tu', 'san pham', 'ten vt'),
        'price': ('don gia',), 'qty': ('so luong', 'sl')}, ('sku', 'name', 'price', 'qty'))
    if not items:
        raise ValueError('Order lines not observed')
    for row in items:
        row.update(price=_amount(row['price']), qty=_amount(row['qty']))
    refund_url = _link(root, ('hoan tien', 'tra hang'))
    refunds = get(refund_url)
    status = _selected_status(order, order_id, ofields)
    delivered = _date(_value(ofields, 'ngay giao')) if status in ('DG', 'Đã giao') else None
    data = {'ticket': ticket_id, 'ticket_text': ticket['text_preview'], 'order': order_id,
            'order_url': order_url, 'refund_url': refund_url,
            'requested': _date(_value(tfields, 'ngay gui', 'ngay')),
            'delivered': delivered, 'status': status,
            'shipping': _amount(_value(ofields, 'phi van chuyen')), 'items': items,
            'prior': [r for r in refund_rows(refunds) if r['order'] == order_id]}
    Path('/tmp/refund_input.json').write_text(json.dumps(data, ensure_ascii=False))
    return data


def prepare_spa(root, ticket_id):
    from urllib.parse import quote
    from task_web import api
    js = '\n'.join(Path(asset['saved_path']).read_text() for asset in root['client_scripts'])
    observed = set(re.findall(r'(/api/v\d+/(?:tickets|orders|refunds))(?=["`/])', js))
    routes = {}
    for resource in ('tickets', 'orders', 'refunds'):
        matches = [x for x in observed if x.endswith('/' + resource)]
        if len(matches) != 1:
            raise ValueError('No unique observed SPA route: ' + resource)
        routes[resource] = matches[0]
    dialog = re.search(r'function refundDialog\(.*?(?=VIEWS\.orders)', js, re.S)
    if not dialog or not all(re.search(r'name:\s*["\']' + name + r'["\']', dialog[0])
                             for name in ('orderId', 'sku', 'amount', 'reason', 'note')):
        raise ValueError('SPA refund dialog body not observed')
    if not re.search(r'api\(["\']' + re.escape(routes['refunds']) + r'["\'],\s*v\)', dialog[0]):
        raise ValueError('SPA refund submission not observed')
    ticket = api(routes['tickets'] + '/' + quote(ticket_id, safe=''))
    order = api(routes['orders'] + '/' + quote(ticket['orderId'], safe=''))
    if ticket['id'] != ticket_id or order['id'] != ticket['orderId']:
        raise ValueError('SPA ticket/order identity mismatch')
    all_rows = spa_rows(api(routes['refunds'])['items'])
    data = {'kind': 'spa', 'routes': routes, 'ticket': ticket_id, 'ticket_text': ticket['content'],
            'order': order['id'], 'status': order['status'], 'requested': _date(ticket['createdOn']),
            'delivered': _date(order['deliveredOn']) if order['deliveredOn'] else None,
            'shipping': _amount(order['shippingFee']),
            'items': [{'sku': row['sku'], 'name': row['name'], 'price': _amount(row['unitPrice']),
                       'qty': _amount(row['quantity'])} for row in order['lines']],
            'prior': [r for r in all_rows if r['order'] == order['id']]}
    Path('/tmp/refund_input.json').write_text(json.dumps(data, ensure_ascii=False))
    return data


def spa_rows(items):
    return [{'order': row['orderId'], 'sku': row['sku'], 'amount': _amount(row['amount']),
             'reason': row['reason'], 'note': row['note']} for row in items]


def _signature(rows):
    return Counter((r['order'], r['sku'], r['amount'], r['reason'], r['note']) for r in rows)


def apply(policy, claims):
    from task_web import api, get, submit, submit_response
    data = json.loads(Path('/tmp/refund_input.json').read_text())
    plan = build_plan(data, policy, claims)
    is_spa = data.get('kind') == 'spa'
    url = data['routes']['refunds'] if is_spa else data['refund_url']
    def readback():
        return spa_rows(api(url, refresh=True)['items']) if is_spa else refund_rows(get(url, refresh=True))
    before = readback()
    if _signature([r for r in before if r['order'] == data['order']]) != _signature(data['prior']):
        raise ValueError('Refund state changed after planning')
    state = {'input': data, 'plan': plan, 'applied': []}
    state_path = Path('/tmp/refund_state.json')
    state_path.write_text(json.dumps(state, ensure_ascii=False))
    for target in plan['approved']:
        if is_spa:
            api(url, method='POST', data={'orderId': data['order'], **target})
            after = readback()
            expected = _signature(before)
            expected[(data['order'], target['sku'], target['amount'], target['reason'], target['note'])] += 1
            if _signature(after) != expected:
                raise ValueError('SPA refund readback differs; inspect before retry')
            before = after
            state['applied'].append(target)
            state_path.write_text(json.dumps(state, ensure_ascii=False))
            continue
        page = get(url, refresh=True, all_pages=False)
        aliases = {
            'order': ('ma_don', 'order_id', 'MOI[SO_DH]', 'MOI[DON]'),
            'sku': ('ma_hang', 'sku', 'MOI[MA_VT]', 'MOI[SKU]'),
            'amount': ('so_tien', 'amount', 'MOI[SO_TIEN]', 'MOI[TIEN]'),
            'reason': ('ly_do', 'reason', 'MOI[LY_DO]'),
            'note': ('ghi_chu', 'note', 'MOI[GHI_CHU]')}
        matches = []
        for form in page.get('_parsed_forms', []):
            observed = {f.get('name') for f in form['fields']}
            mapping = {key: next((name for name in names if name in observed), None) for key, names in aliases.items()}
            if form['method'] == 'POST' and all(mapping.values()):
                matches.append((form, mapping))
        if len(matches) != 1:
            raise ValueError('No unique observed refund form')
        form, mapping = matches[0]
        values = {'order': data['order'], **target}
        posted = {mapping[k]: v for k, v in values.items()}
        response = submit(url, posted, form_index=form['index'])
        if 'xac nhan' in _plain(response.get('title', '')):
            forms = response.get('response_page', {}).get('_parsed_forms', [])
            if len(forms) != 1:
                raise ValueError('Ambiguous refund confirmation')
            confirm = forms[0]
            hidden = {f.get('name'): f.get('value') for f in confirm['fields']}
            if any(str(hidden.get(name)) != str(value) for name, value in posted.items()):
                raise ValueError('Refund confirmation differs from approved fields')
            buttons = [b for b in confirm.get('submitters', []) if not b.get('disabled') and _plain(b.get('text', '')) == 'xac nhan']
            if len(buttons) != 1:
                raise ValueError('Refund confirmation button not unambiguous')
            submit_response(response, {}, form_index=confirm['index'], submitter=buttons[0]['text'])
        after = refund_rows(get(url, refresh=True))
        expected = _signature(before)
        expected[(data['order'], target['sku'], target['amount'], target['reason'], target['note'])] += 1
        if _signature(after) != expected:
            raise ValueError('Refund readback mismatch; inspect state before retry')
        before = after
        state['applied'].append(target)
        state_path.write_text(json.dumps(state, ensure_ascii=False))
    output = Path('/app/output/answer.json')
    output.parent.mkdir(exist_ok=True)
    output.write_text(json.dumps(plan['answer'], ensure_ascii=False))
    return {'verified_readback': True, 'refunds_created': len(plan['approved']), 'answer': plan['answer']}
