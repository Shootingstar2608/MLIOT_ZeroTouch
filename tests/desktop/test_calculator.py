import pytest

from team_agent.desktop.calculator import evaluate_calculations


def test_decimal_precision_variables_and_rounding():
    res = evaluate_calculations([
        "0.1 + 0.2",
    ])
    assert res["result"] == "0.3"
    assert "result_int" not in res

    multi = evaluate_calculations([
        "items = [120000, 85500, 44500]",
        "subtotal = sum(items)",
        "vat = round(subtotal * 0.08, 0)",
        "total = subtotal + vat",
        "total",
    ])
    assert multi["variables"]["subtotal"] == "250000"
    assert multi["variables"]["vat"] == "20000"
    assert multi["result"] == "270000"
    assert multi["result_int"] == 270000

    # ROUND_HALF_UP vs banker's rounding
    assert evaluate_calculations(["round(2.5)"])["result"] == "3"
    assert evaluate_calculations(["round(51.515, 2)"])["result"] == "51.52"
    assert evaluate_calculations(["round(29603200000*100/57464000000, ndigits=2)"])["result"] == "51.52"
    assert evaluate_calculations(["floor(19.99)"])["result"] == "19"
    assert evaluate_calculations(["ceil(19.01)"])["result"] == "20"
    assert evaluate_calculations(["min(10, 4, 7) + max(2, 9)"])["result"] == "13"
    assert evaluate_calculations(["Decimal('100.50') * 2"])["result"] == "201"
    assert evaluate_calculations(["a = 15", "'high' if a > 10 else 'low'"])["result"] == "high"
    assert evaluate_calculations(["'ok' if (1 < 2 < 3 and not False) else 'no'"])["result"] == "ok"


@pytest.mark.parametrize("bad", [
    ["__import__('os').system('ls')"],
    ["x = (1).real"],
    ["eval('1+1')"],
    ["abs(x=1)"],
    ["round(1.2, 2, ndigits=2)"],
    ["1 / 0"],
    ["10 % 0"],
    ["10 ** 10000"],
    ["_secret = 1"],
    ["[x for x in [1, 2]]"],
    [],
    ["1"] * 31,
])
def test_calculator_rejects_unsafe_or_invalid_expressions(bad):
    with pytest.raises(ValueError):
        evaluate_calculations(bad)
