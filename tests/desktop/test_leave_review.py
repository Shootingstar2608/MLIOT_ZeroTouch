from datetime import date

from team_agent.desktop.leave_review import _final_status_matches, _leave_reason, leave_department
from team_agent.desktop.web_leave_review import (
    _date, _normal_status, normalize_leave_policy_observation, web_leave_department,
)


def test_leave_department_matches_both_d2_variants():
    suffix = "trong tuần 53 trên tab Bảng công; quy_che_nghi_phep.pdf; /app/output/answer.json; DISPLAY=:99"
    assert leave_department("Đơn xin nghỉ phép của phòng Mua hàng " + suffix) == "Mua hàng"
    assert leave_department("Đơn xin nghỉ phép của phòng Marketing " + suffix) == "Marketing"


def test_leave_policy_priority_and_roster_conflict():
    row = {"employee": "A", "from": "30/12/2026", "to": "30/12/2026",
           "probation": True, "days": 9, "leave_balance": 0}
    roster = {"A": {date(2026, 12, 30)}}
    assert _leave_reason(row, roster, [date(2027, 1, 1)], []) == "THU_VIEC_CHUA_DUYET"
    row["probation"] = False
    assert _leave_reason(row, roster, [date(2027, 1, 1)], []) == "HET_NGAY_PHEP"
    row["days"] = 1
    row["leave_balance"] = 4
    assert _leave_reason(row, roster, [date(2027, 1, 1)], []) == "TRUNG_CA_TRUC"


def test_approved_overlap_only_blocks_later_request():
    row = {"employee": "A", "from": "31/12/2026", "to": "31/12/2026",
           "probation": False, "days": 1, "leave_balance": 4}
    approved = [("A", date(2026, 12, 31), date(2026, 12, 31))]
    assert _leave_reason(row, {}, [date(2027, 1, 1)], approved) == "TRUNG_CA_TRUC"


def test_web_leave_department_matches_d6_instructions():
    for department in ("Kinh doanh", "Kế toán"):
        text = (f"Hãy xử lý tất cả đơn nghỉ đang chờ duyệt của **Phòng {department}** "
                "trên phần mềm nhân sự http://gui.local:8000. "
                "quy_che_nghi_phep.pdf /app/output/answer.json")
        assert web_leave_department(text) == department


def test_web_leave_date_and_status_normalization():
    assert _date("25.08.2026").date() == date(2026, 8, 25)
    assert _date("2026-08-25").date() == date(2026, 8, 25)
    assert _normal_status("CD") == "pending"
    assert _normal_status("DD") == "approved"
    assert _normal_status("ĐD") == "approved"
    assert _normal_status("AD") == "approved"
    assert _normal_status("TC") == "refused"


def test_web_leave_policy_normalizes_single_rule_policy_without_priority_clause():
    short = {"annual_days": 12, "service_year_interval": None,
             "notice_days": None, "reason_priority": None}
    assert normalize_leave_policy_observation(short) == {
        "annual_days": 12, "service_year_interval": None,
        "service_days_per_interval": None, "notice_days": None,
        "reason_priority": ["HET_PHEP"],
    }
    full = {"annual_days": 14, "service_year_interval": 5,
            "service_days_per_interval": 1, "notice_days": 7,
            "reason_priority": ["BAO_TRUOC", "HET_PHEP"]}
    assert normalize_leave_policy_observation(full) == {
        "annual_days": 14, "service_year_interval": 5,
        "service_days_per_interval": 1, "notice_days": 7,
        "reason_priority": ["BAO_TRUOC", "HET_PHEP"],
    }


def test_web_leave_policy_rejects_incomplete_rules_when_notice_exists():
    try:
        normalize_leave_policy_observation({"annual_days": 14, "service_year_interval": None,
                                            "notice_days": 7, "reason_priority": None})
    except ValueError as exc:
        assert "not verified" in str(exc)
    else:
        raise AssertionError("A notice rule without a verified priority must fail closed")


def test_leave_final_verification_uses_row_and_dates_not_exact_ocr_name():
    source = {"row_index": 1, "employee": "Đặng Tuấn Nam", "department": "Mua hàng",
              "from": "31/12/2026", "submitted": "19/12/2026"}
    final = {"row_index": 1, "employee": "Đăng Tuấn Nam", "department": "Mua hàng",
             "from": "31/12/2026", "submitted": "19/12/2026", "status": "approved"}
    assert _final_status_matches(final, source, "Mua hàng", "approved")
    assert not _final_status_matches({**final, "row_index": 2}, source, "Mua hàng", "approved")
