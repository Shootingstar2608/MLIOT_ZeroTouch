import pytest

from team_agent.web.expenses import decide, filing_delay, parse_bill, parse_policy


@pytest.fixture
def policy():
    return {'region_a': ['Đà Nẵng'], 'allowance': {'A': 300000, 'B': 180000},
            'senior': {'A': 1400000, 'B': 1000000}, 'junior': {'A': 700000, 'B': 500000},
            'deadline': 5, 'working_days': False, 'holidays': [], 'decisions_required': False}


def test_expense_uses_company_title_caps_and_receipt_evidence(policy):
    claim = {'title': 'Nhân viên', 'destination': 'Đà Nẵng', 'trip_from': '2026-05-01',
             'trip_to': '2026-05-03', 'submitted': '2026-05-08'}
    bill = {'nights': 2, 'decision': '100/QĐ-HB', 'rows': [
        {'kind': 'allowance', 'amount': 9999999, 'receipt_valid': False},
        {'kind': 'hotel', 'amount': 2000000, 'receipt_valid': True},
        {'kind': 'travel', 'amount': 1200000, 'receipt_valid': True},
        {'kind': 'travel', 'amount': 300000, 'receipt_valid': False}]}
    assert decide(claim, bill, policy, []) == {'status': 'Đã duyệt', 'reason': None, 'amount': 3500000}
    claim['title'] = 'Trưởng phòng'
    assert decide(claim, bill, policy, [])['amount'] == 4100000
    claim['submitted'] = '2026-05-09'
    assert decide(claim, bill, policy, [])['reason'] == 'QUA_HAN_NOP'


def test_expense_working_deadline_and_decision_priority(policy):
    policy.update(working_days=True, holidays=['2026-09-01', '2026-09-02'], decisions_required=True, deadline=2)
    assert filing_delay('2026-08-28', '2026-09-03', policy) == 2
    claim = {'trip_to': '2026-08-28', 'submitted': '2026-09-04'}
    assert decide(claim, {'decision': 'MISSING'}, policy, [])['reason'] == 'QUA_HAN_NOP'
    claim['submitted'] = '2026-09-03'
    assert decide(claim, {'decision': 'MISSING'}, policy, [])['reason'] == 'THIEU_QUYET_DINH'


def test_expense_bill_reads_amount_column_not_rate_in_description():
    header = f"{'TT':<5}{'Khoản':<18}{'Diễn giải':<28}{'Số tiền':<15}Chứng từ kèm theo"
    def row(n, kind, description, amount, receipt):
        return f'{n:<5}{kind:<18}{description:<28}{amount:<15}{receipt}'
    text = ('Số quyết định 100/QĐ-HB\nThời gian 3 ngày, 2 đêm lưu trú\n' + header + '\n' +
            row(1, 'Phụ cấp', '3 ngày', '900.000', 'Không cần chứng từ') + '\n' +
            row(2, 'Tiền thuê', '2 đêm × 1.000.000 đ', '2.000.000', 'Hóa đơn GTGT 100') + '\n' +
            row(3, 'Taxi', 'Đi lại', '300.000', 'Không có hóa đơn') + '\nTổng đề nghị')
    parsed = parse_bill(text)
    assert parsed['rows'][1]['amount'] == 2000000 and parsed['nights'] == 2
    assert parsed['rows'][1]['receipt_valid'] and not parsed['rows'][2]['receipt_valid']
