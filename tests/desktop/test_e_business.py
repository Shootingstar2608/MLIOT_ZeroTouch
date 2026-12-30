from team_agent.desktop.e_business import (
    _integer_fact,
    credit_review_plan,
    customer_document_decision,
    supplier_decision,
    supplier_quote_total,
)


def test_credit_plan_applies_overdue_then_limit_in_order():
    customers = {
        "KH-1": {"limit": 100, "invoices": [
            {"id": "HD-1", "amount": 40, "due_date": "16-11-2026"}],
            "payments": [{"invoice_id": "HD-1", "amount": 10, "status": "received"}]},
        "KH-2": {"limit": 100, "invoices": [
            {"id": "HD-2", "amount": 40, "due_date": "01-12-2026"}], "payments": []},
    }
    orders = [
        {"id": "DH-2", "customer_id": "KH-2", "placed_at": "02-12-2026 08:02",
         "amount": 30, "status": "pending"},
        {"id": "DH-1", "customer_id": "KH-1", "placed_at": "02-12-2026 08:01",
         "amount": 1, "status": "pending"},
        {"id": "DH-3", "customer_id": "KH-2", "placed_at": "02-12-2026 08:03",
         "amount": 31, "status": "pending"},
    ]
    result = credit_review_plan(orders, customers, "02-12-2026")
    assert [(x["id"], x["decision"], x["reason_code"]) for x in result] == [
        ("DH-1", "reject", "NO_QUA_HAN"),
        ("DH-2", "approve", None),
        ("DH-3", "reject", "VUOT_HAN_MUC"),
    ]


def test_supplier_rounds_each_warehouse_and_picks_cheapest_valid_quote():
    base = {"package_qty": 8, "package_price": 12_160_000,
            "discount_from_packages": 3, "discount_percent": 10,
            "shipping_fee_per_warehouse": 900_000,
            "free_shipping_threshold": 24_000_000,
            "valid_until": "25-05-2026", "signed": True, "stamped": True,
            "delivery_days": 9}
    assert supplier_quote_total(base, {"Kho A": 21, "Kho B": 13}) == 57_152_000
    quotes = [
        {"supplier": "NCC-D", **base},
        {"supplier": "NCC-B", **base, "package_price": 11_900_000,
         "delivery_days": 12},
        {"supplier": "NCC-A", **base, "package_price": 12_200_000},
    ]
    result = supplier_decision(quotes, {"Kho A": 21, "Kho B": 13}, "19-05-2026", 10,
                               ["THIEU_DAU_CHU_KY", "HET_HIEU_LUC", "QUA_HAN_GIAO"])
    assert result["de_xuat"] == "NCC-D"
    assert result["bi_loai"] == {"NCC-B": "QUA_HAN_GIAO"}


def test_supplier_quote_accepts_visible_package_count_with_unit():
    quote = {"package_qty": "4 chiếc/kiện", "package_price": 5_160_000,
             "discount_from_packages": 5, "discount_percent": 7,
             "shipping_fee_per_warehouse": 600_000,
             "free_shipping_threshold": 27_000_000}
    assert supplier_quote_total(quote, {"Kho A": 9, "Kho B": 26}) == 49_671_600


def test_supplier_integer_fact_strips_visible_days_unit():
    assert _integer_fact("6 ngày", "delivery days") == 6
    assert _integer_fact("10", "delivery limit") == 10


def test_customer_document_decision_fails_closed_and_prefers_missing_seal_code():
    assert customer_document_decision("0307.223.303", "0307223303", True,
                                      "64 Điện Biên Phủ") == {
        "ket_qua": "CHAP_NHAN", "reason_code": None, "dia_chi_moi": "64 Điện Biên Phủ"}
    assert customer_document_decision("0307223303", "9999999999", False, None)["reason_code"] == "THIEU_DAU"
    assert customer_document_decision("0307223303", "9999999999", True, "ignored")["reason_code"] == "SAI_MST"
