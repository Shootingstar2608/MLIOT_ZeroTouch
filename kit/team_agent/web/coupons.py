"""Task-local coupon decisions from observed HTML and the supported shop policy.

This module is installed in the task; it never reads evaluation fixtures or SQL.
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path


class _Details(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.active = None
        self.parts = []
        self.key = None
        self.values = {}

    def handle_starttag(self, tag, attrs):
        if tag in ('dt', 'dd'):
            self.active = tag
            self.parts = []

    def handle_data(self, data):
        if self.active:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == self.active:
            text = ' '.join(''.join(self.parts).split())
            if tag == 'dt':
                self.key = text
            elif self.key:
                if self.key in self.values:
                    raise ValueError('Duplicate detail label: ' + self.key)
                self.values[self.key] = text
            self.active = None


def _plain(value):
    import unicodedata
    return ''.join(c for c in unicodedata.normalize('NFD', value.casefold().replace('đ', 'd'))
                   if unicodedata.category(c) != 'Mn').strip()


def _amount(value):
    text = re.sub(r'(?:₫|đ|Đ|VND|%)$', '', ''.join(str(value).split()))
    if not re.fullmatch(r'\d+|\d{1,3}(?:[.,]\d{3})+', text):
        raise ValueError('Unclear integer amount: ' + str(value))
    return int(text.replace('.', '').replace(',', ''))


def _date(value):
    for fmt in ('%Y-%m-%d', '%d.%m.%Y', '%d/%m/%Y'):
        try:
            return datetime.strptime(value.strip(), fmt).date().isoformat()
        except ValueError:
            pass
    raise ValueError('Unclear date: ' + value)


def _value(details, *labels):
    matches = [v for k, v in details.items() if _plain(k) in labels]
    if len(matches) != 1:
        raise ValueError('Missing/ambiguous detail: ' + ', '.join(labels))
    return matches[0]


def _records(page, aliases, required):
    rows = []
    for table in page.get('tables', []):
        mapped = {name: i for i, header in enumerate(table['headers'])
                  for name, labels in aliases.items() if _plain(header) in labels}
        if not set(required) <= mapped.keys():
            continue
        for row in table['rows']:
            item = {key: row[i] for key, i in mapped.items() if i < len(row)}
            if all(item.get(key, '').strip() for key in required):
                rows.append(item)
    return rows


def _link(page, labels=None, identity=None):
    links = list(dict.fromkeys(x['href'] for x in page.get('links', [])
                 if (_plain(x.get('text', '')) in labels if labels else x.get('text', '').strip() == identity)))
    if len(links) != 1:
        raise ValueError('No unique observed link: ' + str(identity or labels))
    return links[0]


def _details(url):
    from task_web import get, source
    parser = _Details()
    parser.feed(source(url))
    for key, value in _text_details(get(url)['text_preview']).items():
        parser.values.setdefault(key, value)
    return parser.values


def _text_details(text):
    labels = ('Khách hàng', 'Ngày đặt', 'Ngày đặt hàng', 'Phí vận chuyển', 'Tình trạng',
              'Trạng thái', 'Hình thức', 'Mức giảm', 'Giảm tối đa', 'Đơn tối thiểu',
              'Hiệu lực', 'Lượt mỗi khách', 'Dùng chung với mã khác')
    pattern = r'(?:^|[·\n])\s*(' + '|'.join(re.escape(x) for x in labels) + r'):\s*([^·\n]+)'
    values = {key: value.strip() for key, value in re.findall(pattern, text)}
    validity = re.search(r'(?:^|[·\n])\s*Hiệu lực từ\s+([^·\n]+)', text)
    if validity:
        values.setdefault('Hiệu lực', validity[1].strip())
    return values


def _selected_status(page, order_id, details):
    for form in page.get('_parsed_forms', []):
        for field in form.get('fields', []):
            if field.get('name') in ('status', 'trang_thai', 'tinh_trang', 'TT[' + order_id + ']'):
                if field.get('type') == 'select':
                    choices = [x for x in field.get('options', []) if x.get('selected')]
                    if len(choices) == 1:
                        return choices[0].get('text', '')
                return field.get('value', '')
    return _value(details, 'trang thai', 'tinh trang', 'tt')


def decide(order, promotion, code, *, private=None):
    """Supported policy arithmetic; callers supply only observed business data."""
    priority = ['MA_KHONG_TON_TAI', 'CHUA_HIEU_LUC', 'HET_HAN', 'HET_LUOT',
                'NHOM_LOAI_TRU', 'DUOI_TOI_THIEU', 'KHONG_CONG_DON']
    if order['status'] not in ('MO', 'Mới'):
        raise ValueError('Order is outside the unconfirmed-order workflow')
    if promotion is None:
        return {'status': 'REFUSED', 'discount_vnd': 0, 'reason_code': priority[0]}
    if promotion['status'] not in ('KH', 'Kích hoạt'):
        raise ValueError('Inactive code requires unsupported policy review')
    errors = []
    if order['date'] < promotion['start']:
        errors.append('CHUA_HIEU_LUC')
    if order['date'] > promotion['end']:
        errors.append('HET_HAN')
    limit = private['limit'] if private else promotion['limit']
    used = {r['order_id'] for r in order['history'] if r['code'] == code
            and r['status'] not in ('HU', 'Đã hủy') and r['order_id'] != order['id']}
    if limit is not None and len(used) >= limit:
        errors.append('HET_LUOT')
    eligible = [r for r in order['lines'] if r['category'] not in promotion['excluded']]
    base = sum(r['price'] * r['qty'] for r in eligible)
    if not eligible:
        errors.append('NHOM_LOAI_TRU')
    if base < promotion['minimum']:
        errors.append('DUOI_TOI_THIEU')
    if not promotion['stackable'] and any(not r['shipping'] for r in order['applied']):
        errors.append('KHONG_CONG_DON')
    if errors:
        return {'status': 'REFUSED', 'discount_vnd': 0,
                'reason_code': next(x for x in priority if x in errors)}
    kind = promotion['kind']
    if kind == 'Giảm theo %':
        amount = base * promotion['value'] // 100
    elif kind == 'Giảm số tiền':
        amount = min(base, promotion['value'])
    elif kind in ('Miễn phí vận chuyển', 'Miễn phí vận chuyển tối đa'):
        amount = min(order['shipping_fee'], promotion['value'])
    else:
        raise ValueError('Unsupported promotion type: ' + kind)
    if promotion['cap'] is not None:
        amount = min(amount, promotion['cap'])
    return {'status': 'DONE', 'discount_vnd': amount, 'reason_code': None}


_ITEMS = {'sku': ('sku', 'ma hang', 'ma vt'), 'category': ('nhom', 'nhom hang', 'nhom vt'),
          'price': ('don gia',), 'qty': ('sl', 'so luong')}
_APPLIED = {'code': ('ma', 'ma giam gia'), 'amount': ('so tien giam', 'tien giam'),
            'order_id': ('so ct', 'don hang', 'ma don', 'don ban', 'don', 'ma don hang'),
            'status': ('tt', 'trang thai', 'tinh trang', 'tinh trang don')}


def run_coupons(entry, ticket_ids):
    from task_web import get, submit, submit_response
    root = get(entry, all_pages=False)
    tickets_url = _link(root, ('phieu yeu cau', 'phieu ho tro', 'yeu cau ho tro', 'ho tro'))
    promos_url = _link(root, ('khuyen mai',))
    tickets = get(tickets_url)
    promotions = get(promos_url)
    private_rows = _records(promotions, {
        'code': ('ma', 'ma cap rieng'), 'promotion': ('chuong trinh', 'ma chuong trinh'),
        'customer': ('ma kh', 'ma khach', 'khach hang'), 'limit': ('so luot', 'luot toi da')},
        ('code', 'promotion', 'customer', 'limit'))
    promo_cache = {}

    def promotion(code):
        if code in promo_cache:
            return promo_cache[code]
        url = _link(promotions, identity=code)
        page = get(url)
        fields = _details(url)
        validity = re.findall(r'\d{4}-\d{2}-\d{2}|\d{2}[./]\d{2}[./]\d{4}', _value(fields, 'hieu luc'))
        if len(validity) != 2:
            raise ValueError('Promotion validity must have two observed dates')
        scope = _records(page, {'scope': ('pham vi',), 'value': ('gia tri',)}, ('scope', 'value'))
        if any(r['scope'] != 'Trừ nhóm' for r in scope):
            raise ValueError('Unsupported promotion scope')
        kind = _value(fields, 'hinh thuc')
        try:
            cap = _value(fields, 'giam toi da', 'muc giam toi da')
        except ValueError:
            if kind not in ('Giảm số tiền', 'Miễn phí vận chuyển', 'Miễn phí vận chuyển tối đa'):
                raise
            cap = '-'
        limit = _value(fields, 'luot/khach', 'luot/kh', 'so luot moi khach', 'luot moi khach')
        stack = _value(fields, 'dung chung', 'dung chung voi ma khac')
        if stack not in ('Có', 'Không'):
            raise ValueError('Unknown stacking flag')
        value = _value(fields, 'muc giam')
        if kind.startswith('Miễn phí vận chuyển') and value.startswith('tối đa '):
            value = value[len('tối đa '):]
        result = {'kind': kind, 'value': _amount(value),
                  'cap': None if cap == '-' else _amount(cap),
                  'minimum': _amount(_value(fields, 'don toi thieu', 'gia tri don toi thieu')),
                  'start': _date(validity[0]), 'end': _date(validity[1]),
                  'limit': None if _plain(limit) in ('-', 'khong gioi han') else _amount(limit),
                  'stackable': stack == 'Có', 'status': _value(fields, 'tt', 'trang thai', 'tinh trang'),
                  'excluded': [r['value'] for r in scope]}
        promo_cache[code] = result
        return result

    plans = []
    for ticket_id in ticket_ids:
        ticket_url = _link(tickets, identity=ticket_id)
        ticket = get(ticket_url)
        codes = set(re.findall(r'\bmã\s+([A-Z0-9][A-Z0-9-]+)\b', ticket['text_preview']))
        order_ids = set(re.findall(r'\bDH-\d+\b', ticket['text_preview']))
        if len(codes) != 1 or len(order_ids) != 1:
            raise ValueError('Ticket requires additional interpretation')
        code = codes.pop()
        order_id = order_ids.pop()
        order_url = _link(ticket, identity=order_id)
        page = get(order_url)
        fields = _details(order_url)
        customer_text = _value(fields, 'khach hang')
        customer = re.findall(r'\bKH-\d+\b', customer_text)
        if len(customer) > 1:
            raise ValueError('Order customer not unambiguous')
        lines = _records(page, _ITEMS, ('sku', 'category', 'price', 'qty'))
        if not lines:
            raise ValueError('Order items not observed')
        for row in lines:
            row.update(price=_amount(row['price']), qty=_amount(row['qty']))
        applied = _records(page, _APPLIED, ('code', 'amount'))
        # History has order_id; exclude it from the current-order applied table.
        history = [r for r in applied if 'order_id' in r]
        applied = [r for r in applied if 'order_id' not in r]
        for row in applied:
            row['amount'] = _amount(row['amount'])
            pcode = next((r['promotion'] for r in private_rows if r['code'] == row['code']), row['code'])
            row['shipping'] = promotion(pcode)['kind'].startswith('Miễn phí vận chuyển')
        if any(r['code'] == code for r in applied):
            raise ValueError('Requested code already exists; inspect before duplicate application')
        def same_customer(row):
            codes = re.findall(r'\bKH-\d+\b', row['customer'])
            if customer:
                return codes == customer
            name = re.sub(r'\s*\(KH-\d+\)\s*$', '', row['customer']).strip()
            return name == customer_text.strip()
        private = [r for r in private_rows if r['code'] == code and same_customer(r)]
        if len(private) > 1:
            raise ValueError('Duplicate private coupon')
        public = any(x.get('text', '').strip() == code for x in promotions.get('links', []))
        promo = promotion(code) if public else promotion(private[0]['promotion']) if private else None
        order = {'id': order_id, 'status': _selected_status(page, order_id, fields),
                 'date': _date(_value(fields, 'ngay dat', 'ngay dat hang')),
                 'shipping_fee': _amount(_value(fields, 'phi van chuyen')),
                 'lines': lines, 'history': history, 'applied': applied}
        decision = decide(order, promo, code, private={'limit': _amount(private[0]['limit'])} if private else None)
        plans.append({'ticket': ticket_id, 'order': order_id, 'url': order_url, 'code': code,
                      'before': [(r['code'], r['amount']) for r in applied], 'decision': decision})

    state = Path('/tmp/coupon_state.json')
    state.write_text(json.dumps({'plans': plans, 'applied': []}, ensure_ascii=False))
    saved = []
    for plan in plans:
        if plan['decision']['status'] != 'DONE':
            continue
        page = get(plan['url'], refresh=True, all_pages=False)
        matches = []
        for form in page.get('_parsed_forms', []):
            names = {f.get('name') for f in form['fields']}
            code_field = next((n for n in ('MOI[MA_GG]', 'code', 'promo_code', 'ma_giam_gia') if n in names), None)
            amount_field = next((n for n in ('MOI[TIEN_GG]', 'amount', 'discount', 'so_tien_giam') if n in names), None)
            if form['method'] == 'POST' and code_field and amount_field:
                matches.append((form, code_field, amount_field))
        if len(matches) != 1:
            raise ValueError('No unique observed coupon application form')
        form, code_field, amount_field = matches[0]
        response = submit(plan['url'], {code_field: plan['code'], amount_field: plan['decision']['discount_vnd']}, form_index=form['index'])
        if 'xac nhan' in _plain(response.get('title', '')):
            confirms = [f for f in response.get('response_page', {}).get('_parsed_forms', [])
                        if f.get('method') == 'POST' and {code_field, amount_field} <=
                        {x.get('name') for x in f.get('fields', [])}]
            if len(confirms) != 1:
                raise ValueError('Ambiguous coupon confirmation')
            confirm = confirms[0]
            values = {f.get('name'): f.get('value') for f in confirm['fields']}
            order_fields = [n for n in ('ma', 'id', 'order_id') if n in values]
            if (not order_fields or any(values[n] != plan['order'] for n in order_fields)
                    or values.get(code_field) != plan['code']
                    or str(values.get(amount_field)) != str(plan['decision']['discount_vnd'])):
                raise ValueError('Coupon confirmation differs from approved order/code/amount')
            buttons = [b for b in confirm.get('submitters', []) if not b.get('disabled')
                       and _plain(b.get('text', '')) == 'xac nhan']
            if len(buttons) != 1:
                raise ValueError('Ambiguous coupon confirmation button')
            submit_response(response, {}, form_index=confirm['index'], submitter=buttons[0]['text'])
        after = get(plan['url'], refresh=True)
        rows = [r for r in _records(after, _APPLIED, ('code', 'amount')) if 'order_id' not in r]
        actual = sorted((r['code'], _amount(r['amount'])) for r in rows)
        expected = sorted([*plan['before'], (plan['code'], plan['decision']['discount_vnd'])])
        if actual != expected:
            raise ValueError('Coupon readback differs; inspect state before retry')
        saved.append(plan['ticket'])
        state.write_text(json.dumps({'plans': plans, 'applied': saved}, ensure_ascii=False))
    answer = {p['ticket']: p['decision'] for p in plans}
    output = Path('/app/output/answer.json')
    output.parent.mkdir(exist_ok=True)
    output.write_text(json.dumps(answer, ensure_ascii=False))
    return {'verified_readback': True, 'requests': len(plans), 'applied': len(saved)}
