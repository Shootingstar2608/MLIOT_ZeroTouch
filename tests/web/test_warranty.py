from team_agent.web.warranty import expiry


def repair(start,end,note='Chính hãng',kind='SUA_CHUA'):
    return {'Ngày nhận':start,'Ngày trả':end,'Ghi chú':note,'Loại':kind}


def test_calendar_warranty_keeps_day_or_clamps_at_month_end():
    assert expiry('2024-02-29',12,[])=='2025-02-28'
    assert expiry('2025-01-31',1,[])=='2025-02-28'
    assert expiry('2025-03-15',12,[])=='2026-03-15'


def test_warranty_repair_union_and_excluded_repairs_are_policy_driven():
    rows=[repair('2025-01-01','2025-01-06'),repair('2025-01-04','2025-01-09'),
          repair('2025-02-01','2025-02-11','Không gia hạn (lỗi người dùng)')]
    assert expiry('2024-06-01',12,rows,merge=True,exclude=True)=='2025-06-09'
    assert expiry('2024-06-01',12,rows)=='2025-06-21'


def test_latest_replacement_resets_start_only_when_policy_says_so():
    rows=[repair('2025-01-01','2025-01-02',kind='DOI_MOI'),repair('2025-03-01','2025-03-02',kind='DOI_MOI')]
    assert expiry('2024-06-01',12,rows,reset=True)=='2026-03-02'
    assert expiry('2024-06-01',12,rows)=='2025-06-01'


def test_stdlib_workbook_reader_matches_readonly_xlsx_data(tmp_path):
    from openpyxl import Workbook
    from team_agent.web.warranty import workbook
    w=Workbook();s=w.active;s.title='ChinhSach';s.append(['SKU','Tên thiết bị','Thời hạn bảo hành (tháng)']);s.append(['TB-1','Thiết bị',12])
    s=w.create_sheet('LichSuSua');s.append(['Serial','Loại','Ngày nhận','Ngày trả','Ghi chú']);s.append(['SN001','SUA_CHUA','2025-01-01','2025-01-05',None])
    path=tmp_path/'policy.xlsx';w.save(path)
    got=workbook(path)
    assert got['ChinhSach'][0]['Thời hạn bảo hành (tháng)']==12
    assert got['LichSuSua'][0]['Serial']=='SN001' and got['LichSuSua'][0]['Ghi chú'] is None


def test_serial_batch_rejects_omitted_cross_rows_and_mislinked_tickets():
    import pytest
    from team_agent.web.warranty import serial_batch
    reading={'tickets':[{'id':'YC-A','rows':[{'serial':'SN001','mark':'tick'},{'serial':'SN009','mark':'cross'}]}]}
    assert serial_batch(reading,['YC-A'],{'YC-A':['tick','cross']})=={'YC-A':'SN001'}
    with pytest.raises(ValueError):serial_batch(reading,['YC-B'],{'YC-A':None})
    with pytest.raises(ValueError):serial_batch(reading,['YC-A'],{'YC-A':['cross','tick']})
    reading['tickets'][0]['rows'].pop()
    with pytest.raises(ValueError):serial_batch(reading,['YC-A'],{'YC-A':None})
