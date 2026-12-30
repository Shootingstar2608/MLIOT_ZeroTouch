import pytest

from team_agent.web.refunds import build_plan, claim_sentences, elapsed_days, ground_claims, parse_policy, refund_rows


@pytest.fixture
def policy():
    return {'days': 10, 'handheld_days': 2,
            'handheld_names': ['máy xay', 'máy ép', 'máy hút bụi cầm tay', 'máy sấy tóc'],
            'mode': 'business_after_delivery', 'holidays': ['2026-09-01', '2026-09-02']}


def test_refund_business_calendar_includes_saturdays_excludes_sunday_holidays(policy):
    assert elapsed_days('2026-08-29', '2026-09-03', policy) == 2
    assert elapsed_days('2026-08-28', '2026-08-29', policy) == 1
    assert elapsed_days('2026-08-29', '2026-08-29', policy) == 0
    policy['mode'] = 'calendar_including_delivery'
    assert elapsed_days('2026-08-29', '2026-08-29', policy) == 1
    assert elapsed_days('2026-08-29', '2026-09-03', policy) == 6


@pytest.fixture
def data():
    return {'ticket': 'YC-TEST', 'ticket_text': 'Máy hút bụi kêu rè. Nồi chiên không lên nguồn.',
            'order': 'ORDER-TEST', 'status': 'Đã giao', 'requested': '2026-09-03',
            'delivered': '2026-08-29', 'shipping': 25000, 'prior': [],
            'items': [{'sku': 'VAC', 'name': 'Máy hút bụi cầm tay', 'price': 2000000, 'qty': 1},
                      {'sku': 'FRY', 'name': 'Nồi chiên', 'price': 1500000, 'qty': 1},
                      {'sku': 'GIFT', 'name': 'Muỗng', 'price': 0, 'qty': 1}]}


@pytest.fixture
def claims():
    return [{'sku': 'VAC', 'issue': 'defect', 'evidence': 'Máy hút bụi kêu rè.'},
            {'sku': 'FRY', 'issue': 'defect', 'evidence': 'Nồi chiên không lên nguồn.'}]


def test_full_refund_ignores_gift_and_assigns_shipping_to_highest_price(data, policy, claims):
    plan = build_plan(data, policy, claims)
    assert plan['answer'] == {'status': 'DONE', 'refund_vnd': 3525000, 'reason_code': None}
    assert {r['sku']: r['amount'] for r in plan['approved']} == {'VAC': 2025000, 'FRY': 1500000}
    assert all(r['note'] == 'YC-TEST' for r in plan['approved'])


def test_partial_refund_counts_request_date_and_does_not_return_shipping(data, policy, claims):
    data['requested'] = '2026-09-04'
    plan = build_plan(data, policy, claims)
    assert plan['answer'] == {'status': 'PARTIAL', 'refund_vnd': 1500000, 'reason_code': 'QUA_HAN'}
    assert [r['sku'] for r in plan['approved']] == ['FRY']


def test_zero_refund_record_does_not_block_but_positive_record_does(data, policy, claims):
    data['prior'] = [{'sku': 'VAC', 'amount': 0}]
    assert build_plan(data, policy, claims)['answer']['status'] == 'DONE'
    data['prior'][0]['amount'] = 1
    assert build_plan(data, policy, claims)['answer'] == {
        'status': 'PARTIAL', 'refund_vnd': 1500000, 'reason_code': 'DA_HOAN'}


def test_wrong_item_returns_shipping_and_uses_ordered_sku(data, policy, claims):
    data['ticket_text'] = 'Tôi đặt máy hút bụi nhưng shop giao máy sấy.'
    claims = [{'sku': 'VAC', 'issue': 'wrong_item', 'evidence': data['ticket_text']}]
    data['requested'] = '2026-10-20'
    plan = build_plan(data, policy, claims)
    assert plan['answer']['refund_vnd'] == 2025000
    assert plan['approved'][0]['reason'] == 'Giao sai hàng'


def test_refund_refuses_unknown_claim_and_unsupported_evidence_before_writes(data, policy, claims):
    claims[0]['evidence'] = 'Unobserved statement'
    with pytest.raises(ValueError, match='supporting quote'):
        build_plan(data, policy, claims)
    claims[0]['evidence'] = data['ticket_text']
    claims[0]['sku'] = 'UNKNOWN'
    with pytest.raises(ValueError, match='observed order line'):
        build_plan(data, policy, claims)


def test_refund_policy_limits_are_read_not_fixed():
    base = ('100% giá trị. trong vòng 14 ngày; riêng nhóm đồ điện cầm tay '
            '(máy xay, máy sấy tóc) trong vòng 3 ngày, ngày làm việc kể từ ngày sau ngày giao hàng; '
            'không tính Chủ nhật và ngày nghỉ lễ 01/09/2026, 02/09/2026. Lý do. '
            'phí vận chuyển của đơn. sản phẩm có giá cao nhất. phiếu 0 đồng. '
            'Mỗi sản phẩm chỉ lập một phiếu. QUA_HAN DA_HOAN')
    p = parse_policy(base)
    assert p['days'] == 14 and p['handheld_days'] == 3
    assert p['holidays'] == ['2026-09-01', '2026-09-02']
    calendar = base.replace('ngày làm việc kể từ ngày sau ngày giao hàng', 'kể từ ngày giao hàng, tính cả ngày giao')
    assert parse_policy(calendar)['mode'] == 'calendar_including_delivery'


def test_undelivered_refusal_needs_no_invented_claim_or_model_call(data, policy):
    data.update(status='Đang giao', delivered=None)
    assert build_plan(data, policy, [])['answer'] == {
        'status': 'REFUSED', 'refund_vnd': 0, 'reason_code': 'CHUA_GIAO'}


def test_refund_history_unknown_schema_is_not_treated_as_empty():
    with pytest.raises(ValueError, match='history schema'):
        refund_rows({'tables': [{'headers': ['Other'], 'rows': [['value']]}]})
    rows = refund_rows({'tables': [{'headers': ['Chứng từ bán', 'Mã VT', 'Số tiền', 'Lý do', 'Ghi chú'],
                                   'rows': [['ORDER', 'SKU', '0', 'Reason', 'Note']]}]})
    assert rows[0]['order'] == 'ORDER' and rows[0]['amount'] == 0


def test_claim_evidence_uses_source_ids_without_concatenating_disjoint_quotes(data, policy):
    text = 'Máy hút bụi kêu rè. Bộ dao vẫn dùng bình thường. Nhờ hoàn máy hút bụi.'
    assert [s['id'] for s in claim_sentences(text)] == [1, 2, 3]
    claims = ground_claims(text, [{'sku': 'VAC', 'issue': 'defect', 'evidence_ids': [1, 3]}])
    data['ticket_text'] = text
    assert build_plan(data, policy, claims)['answer']['status'] == 'DONE'
    assert claims[0]['evidence'] == ['Máy hút bụi kêu rè.', 'Nhờ hoàn máy hút bụi.']
    for invalid in ([999], [True], [], ['1']):
        with pytest.raises(ValueError, match='unobserved evidence'):
            ground_claims(text, [{'sku': 'VAC', 'issue': 'defect', 'evidence_ids': invalid}])
