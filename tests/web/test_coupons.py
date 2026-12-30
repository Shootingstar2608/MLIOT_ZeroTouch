import pytest

from team_agent.web.coupons import _Details, _amount, _date, _text_details, decide


@pytest.fixture
def business_data():
    order = {'id': 'ORDER-A', 'status': 'Mới', 'date': '2026-11-15',
             'shipping_fee': 25000, 'lines': [
                 {'category': 'Allowed', 'price': 100003, 'qty': 3},
                 {'category': 'Excluded', 'price': 990000, 'qty': 2}],
             'applied': [], 'history': []}
    promo = {'status': 'Kích hoạt', 'start': '2026-11-01', 'end': '2026-11-30',
             'limit': 1, 'excluded': ['Excluded'], 'minimum': 300000,
             'stackable': False, 'kind': 'Giảm theo %', 'value': 15, 'cap': 50000}
    return order, promo


def test_coupon_uses_eligible_base_and_integer_floor_with_cap(business_data):
    order, promo = business_data
    assert decide(order, promo, 'CODE')['discount_vnd'] == 45001
    promo['cap'] = 42000
    assert decide(order, promo, 'CODE')['discount_vnd'] == 42000
    promo.update(kind='Giảm số tiền', value=999999, cap=None)
    assert decide(order, promo, 'CODE')['discount_vnd'] == 300009


def test_coupon_limits_count_distinct_non_cancelled_orders_and_private_override(business_data):
    order, promo = business_data
    order['history'] = [
        {'order_id': 'OLD-1', 'code': 'CODE', 'status': 'HU'},
        {'order_id': 'OLD-2', 'code': 'OTHER', 'status': 'Đã giao'}]
    assert decide(order, promo, 'CODE')['status'] == 'DONE'
    order['history'] += [
        {'order_id': 'OLD-3', 'code': 'CODE', 'status': 'DG'},
        {'order_id': 'OLD-3', 'code': 'CODE', 'status': 'DG'}]
    assert decide(order, promo, 'CODE')['reason_code'] == 'HET_LUOT'
    assert decide(order, promo, 'CODE', private={'limit': 2})['status'] == 'DONE'


def test_coupon_date_is_order_date_inclusive_and_failure_priority_is_stable(business_data):
    order, promo = business_data
    for date in (promo['start'], promo['end']):
        order['date'] = date
        assert decide(order, promo, 'CODE')['status'] == 'DONE'
    order.update(date='2026-10-31', lines=[{'category': 'Excluded', 'price': 1, 'qty': 1}])
    assert decide(order, promo, 'CODE')['reason_code'] == 'CHUA_HIEU_LUC'
    order['date'] = '2026-12-01'
    assert decide(order, promo, 'CODE')['reason_code'] == 'HET_HAN'
    order['date'] = '2026-11-15'
    assert decide(order, promo, 'CODE')['reason_code'] == 'NHOM_LOAI_TRU'


def test_coupon_shipping_does_not_use_item_discount_budget_or_block_stacking(business_data):
    order, promo = business_data
    order['applied'] = [{'shipping': False}]
    assert decide(order, promo, 'CODE')['reason_code'] == 'KHONG_CONG_DON'
    promo.update(kind='Miễn phí vận chuyển tối đa', stackable=True, value=30000, cap=None)
    assert decide(order, promo, 'CODE')['discount_vnd'] == 25000
    order['status'] = 'Đã giao'
    with pytest.raises(ValueError):
        decide(order, promo, 'CODE')


def test_coupon_parser_preserves_exact_code_and_rejects_ambiguous_amounts():
    p = _Details()
    p.feed('<dl><dt>Mã</dt><dd>ABC-001</dd><dt>TT</dt><dd><span>KH</span></dd></dl>')
    assert p.values == {'Mã': 'ABC-001', 'TT': 'KH'}
    assert _amount('1,250,000 ₫') == 1250000
    assert _date('09.11.2026') == '2026-11-09'
    with pytest.raises(ValueError):
        _amount('1,25')


def test_coupon_paragraph_layout_splits_bullet_separated_labels():
    fields = _text_details('Khách hàng: Mai An · Điện thoại: 0901234567\n'
                           'Tình trạng: Mới · Ngày đặt: 09/11/2026 · Ngày giao: chưa giao\n'
                           'Hình thức: Giảm theo % · Mức giảm: 25% · Giảm tối đa: 230.000 đ\n'
                           'Lượt mỗi khách: 1 · Dùng chung với mã khác: Không')
    assert fields['Khách hàng'] == 'Mai An' and fields['Tình trạng'] == 'Mới'
    assert fields['Ngày đặt'] == '09/11/2026'
    assert fields['Mức giảm'] == '25%' and fields['Lượt mỗi khách'] == '1'
    assert _text_details('Đơn tối thiểu: 1.000 đ · Hiệu lực từ 2026-09-24 đến 2026-12-01')['Hiệu lực'] == '2026-09-24 đến 2026-12-01'


@pytest.mark.parametrize('confirmation', [False, True, 'wrong-order'])
def test_coupon_workflow_uses_observed_application_form_and_checks_readback(tmp_path, monkeypatch, confirmation):
    import json
    import sys
    from pathlib import Path
    from types import SimpleNamespace
    from team_agent.web import coupons

    (tmp_path / 'tmp').mkdir()
    (tmp_path / 'app/output').mkdir(parents=True)
    monkeypatch.setattr(coupons, 'Path', lambda p: tmp_path / str(p).lstrip('/'))
    root = 'http://shop.local:8080/root'
    ticket_list = root + '/tickets'
    promo_list = root + '/promos'
    promo_url = promo_list + '/SHIP'
    order_url = root + '/orders/DH-1'
    writes = []
    applied = []
    def get(url, **kwargs):
        if url == root:
            return {'links': [{'text': 'Phiếu hỗ trợ', 'href': ticket_list},
                              {'text': 'Khuyến mãi', 'href': promo_list}]}
        if url == ticket_list:
            return {'links': [{'text': 'YC-1', 'href': ticket_list + '/YC-1'}]}
        if url == promo_list:
            return {'tables': [], 'links': [{'text': 'SHIP', 'href': promo_url}]}
        if url == ticket_list + '/YC-1':
            return {'text_preview': 'Xin áp mã SHIP cho đơn DH-1.',
                    'links': [{'text': 'DH-1', 'href': order_url}]}
        if url == promo_url:
            return {'text_preview': ('Tình trạng: Kích hoạt\nHình thức: Miễn phí vận chuyển · Mức giảm: tối đa 30.000 đ\n'
                    'Đơn tối thiểu: 0 đ · Hiệu lực: 01/11/2026 đến 30/11/2026\n'
                    'Lượt mỗi khách: không giới hạn · Dùng chung với mã khác: Có'), 'tables': []}
        assert url == order_url
        return {'text_preview': 'Khách hàng: Mai An\nTình trạng: Mới · Ngày đặt: 15/11/2026\nPhí vận chuyển: 20.000 đ',
                'tables': [{'headers': ['Mã hàng', 'Nhóm hàng', 'Đơn giá', 'Số lượng'],
                            'rows': [['ITEM', 'Household', '100.000 đ', '1']]},
                           {'headers': ['Mã', 'Số tiền giảm'], 'rows': list(applied)}],
                '_parsed_forms': [
                    {'index': 0, 'method': 'POST', 'fields': [{'name': 'ma_hang'}, {'name': 'so_luong'}]},
                    {'index': 1, 'method': 'POST', 'fields': [{'name': 'ma_giam_gia'}, {'name': 'so_tien_giam'}]}]}
    def submit(url, fields, **kwargs):
        assert url == order_url and kwargs['form_index'] == 1
        if confirmation:
            return {'title': 'Xác nhận thao tác', 'response_page': {'_parsed_forms': [
                {'index': 0, 'method': 'POST', 'fields': [
                    {'name': 'ma', 'value': 'WRONG' if confirmation == 'wrong-order' else 'DH-1'},
                    {'name': 'ma_giam_gia', 'value': fields['ma_giam_gia']},
                    {'name': 'so_tien_giam', 'value': str(fields['so_tien_giam'])}],
                 'submitters': [{'text': 'Xác nhận'}]}]}}
        writes.append(fields)
        applied.append([fields['ma_giam_gia'], str(fields['so_tien_giam'])])
        return {'status': 200}
    def commit(response, fields, **kwargs):
        assert not fields and kwargs == {'form_index': 0, 'submitter': 'Xác nhận'}
        writes.append({'ma_giam_gia': 'SHIP', 'so_tien_giam': 20000})
        applied.append(['SHIP', '20000'])
    monkeypatch.setitem(sys.modules, 'task_web', SimpleNamespace(
        get=get, submit=submit, submit_response=commit, source=lambda url: '<html></html>'))
    if confirmation == 'wrong-order':
        with pytest.raises(ValueError, match='confirmation differs'):
            coupons.run_coupons(root, ['YC-1'])
        assert not writes and not applied
        return
    result = coupons.run_coupons(root, ['YC-1'])
    assert result == {'verified_readback': True, 'requests': 1, 'applied': 1}
    assert writes == [{'ma_giam_gia': 'SHIP', 'so_tien_giam': 20000}]
    answer = json.loads((tmp_path / 'app/output/answer.json').read_text())
    assert answer['YC-1'] == {'status': 'DONE', 'discount_vnd': 20000, 'reason_code': None}
