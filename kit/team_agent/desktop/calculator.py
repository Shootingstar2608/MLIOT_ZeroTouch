"""General-purpose safe AST Decimal calculator for desktop workflows."""
from __future__ import annotations

import ast
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, ROUND_HALF_UP, localcontext
from typing import Any

_MAX_EXPRESSIONS = 30
_MAX_EXPR_LENGTH = 500
_MAX_EXPONENT = 1000
_ALLOWED_BINOPS = (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow)


def _check_decimal(val: Decimal) -> Decimal:
    if not val.is_finite():
        raise ValueError("Calculation produced a non-finite value.")
    if val != 0 and abs(val.adjusted()) > _MAX_EXPONENT:
        raise ValueError("Calculation magnitude exceeds supported bounds.")
    return val


def _to_decimal(val: Any) -> Decimal:
    if isinstance(val, Decimal):
        return _check_decimal(val)
    if isinstance(val, bool):
        raise ValueError("Boolean cannot be used as a numeric value.")
    if isinstance(val, int):
        return _check_decimal(Decimal(val))
    raise ValueError(f"Expected numeric value, got {type(val).__name__}.")


def _format_decimal(val: Decimal) -> str:
    val = _check_decimal(val)
    if val == 0:
        return "0"
    text = format(val, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _format_val(val: Any) -> Any:
    if isinstance(val, Decimal):
        return _format_decimal(val)
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val
    if isinstance(val, (list, tuple)):
        return [_format_val(item) for item in val]
    return str(val)


def _call_builtin(name: str, args: list[Any]) -> Any:
    if name == "Decimal":
        if len(args) != 1 or not isinstance(args[0], (str, int, Decimal)) or isinstance(args[0], bool):
            raise ValueError("Decimal() requires one string, int, or Decimal argument.")
        try:
            return _check_decimal(Decimal(args[0]))
        except InvalidOperation as exc:
            raise ValueError(f"Invalid Decimal literal: {args[0]!r}") from exc
    if name == "abs":
        if len(args) != 1:
            raise ValueError("abs() takes exactly 1 argument.")
        return _check_decimal(abs(_to_decimal(args[0])))
    if name == "floor":
        if len(args) != 1:
            raise ValueError("floor() takes exactly 1 argument.")
        return _check_decimal(_to_decimal(args[0]).to_integral_value(rounding=ROUND_FLOOR))
    if name == "ceil":
        if len(args) != 1:
            raise ValueError("ceil() takes exactly 1 argument.")
        return _check_decimal(_to_decimal(args[0]).to_integral_value(rounding=ROUND_CEILING))
    if name == "int":
        if len(args) != 1:
            raise ValueError("int() takes exactly 1 argument.")
        return _check_decimal(_to_decimal(args[0]).to_integral_value(rounding=ROUND_DOWN))
    if name == "round":
        if len(args) not in (1, 2):
            raise ValueError("round() takes 1 or 2 arguments.")
        val = _to_decimal(args[0])
        if len(args) == 1:
            return _check_decimal(val.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        nd = _to_decimal(args[1])
        if nd != nd.to_integral_value():
            raise ValueError("round() ndigits must be an integer.")
        nd_int = int(nd)
        if abs(nd_int) > 12:
            raise ValueError("round() ndigits must be between -12 and 12.")
        quant = Decimal(10) ** (-nd_int)
        return _check_decimal(val.quantize(quant, rounding=ROUND_HALF_UP))
    if name in ("min", "max"):
        if not args:
            raise ValueError(f"{name}() requires at least one argument.")
        values = args[0] if len(args) == 1 and isinstance(args[0], (list, tuple)) else args
        if not values:
            raise ValueError(f"{name}() cannot operate on an empty sequence.")
        nums = [_to_decimal(v) for v in values]
        return min(nums) if name == "min" else max(nums)
    if name == "sum":
        if len(args) not in (1, 2) or not isinstance(args[0], (list, tuple)):
            raise ValueError("sum() requires a list or tuple of numbers.")
        start = _to_decimal(args[1]) if len(args) == 2 else Decimal(0)
        total = start
        for item in args[0]:
            total = _check_decimal(total + _to_decimal(item))
        return total
    if name == "len":
        if len(args) != 1 or not isinstance(args[0], (list, tuple, str)):
            raise ValueError("len() requires a list, tuple, or string.")
        return Decimal(len(args[0]))
    raise ValueError(f"Unsupported function call: {name}")


def _eval_node(node: ast.AST, env: dict[str, Any]) -> Any:
    if isinstance(node, ast.Constant):
        val = node.value
        if isinstance(val, bool):
            return val
        if isinstance(val, (int, float)):
            try:
                return _check_decimal(Decimal(str(val)))
            except InvalidOperation as exc:
                raise ValueError(f"Invalid numeric constant: {val!r}") from exc
        if isinstance(val, str):
            return val
        raise ValueError(f"Unsupported constant type: {type(val).__name__}")

    if isinstance(node, ast.Name):
        if node.id.startswith("_"):
            raise ValueError(f"Forbidden identifier: {node.id}")
        if node.id not in env:
            raise ValueError(f"Undefined variable: {node.id}")
        return env[node.id]

    if isinstance(node, ast.List):
        return [_eval_node(elt, env) for elt in node.elts]
    if isinstance(node, ast.Tuple):
        return tuple(_eval_node(elt, env) for elt in node.elts)

    if isinstance(node, ast.Subscript):
        seq = _eval_node(node.value, env)
        idx = _eval_node(node.slice, env)
        if not isinstance(seq, (list, tuple)):
            raise ValueError("Subscript is only supported on lists and tuples.")
        idx_d = _to_decimal(idx)
        if idx_d != idx_d.to_integral_value():
            raise ValueError("Subscript index must be an integer.")
        return seq[int(idx_d)]

    if isinstance(node, ast.UnaryOp):
        operand = _eval_node(node.operand, env)
        if isinstance(node.op, ast.UAdd):
            return _check_decimal(+_to_decimal(operand))
        if isinstance(node.op, ast.USub):
            return _check_decimal(-_to_decimal(operand))
        if isinstance(node.op, ast.Not):
            return not bool(operand)
        raise ValueError(f"Unsupported unary operator: {type(node.op).__name__}")

    if isinstance(node, ast.BinOp):
        if not isinstance(node.op, _ALLOWED_BINOPS):
            raise ValueError(f"Unsupported binary operator: {type(node.op).__name__}")
        left = _to_decimal(_eval_node(node.left, env))
        right = _to_decimal(_eval_node(node.right, env))
        if isinstance(node.op, ast.Add):
            return _check_decimal(left + right)
        if isinstance(node.op, ast.Sub):
            return _check_decimal(left - right)
        if isinstance(node.op, ast.Mult):
            return _check_decimal(left * right)
        if isinstance(node.op, ast.Div):
            if right == 0:
                raise ValueError("Division by zero.")
            return _check_decimal(left / right)
        if isinstance(node.op, ast.FloorDiv):
            if right == 0:
                raise ValueError("Division by zero.")
            return _check_decimal(left // right)
        if isinstance(node.op, ast.Mod):
            if right == 0:
                raise ValueError("Modulo by zero.")
            return _check_decimal(left % right)
        if isinstance(node.op, ast.Pow):
            if right != right.to_integral_value() or abs(right) > _MAX_EXPONENT:
                raise ValueError(f"Exponent must be an integer within [-{_MAX_EXPONENT}, {_MAX_EXPONENT}].")
            if left == 0 and right < 0:
                raise ValueError("Zero cannot be raised to a negative power.")
            return _check_decimal(left ** int(right))

    if isinstance(node, ast.Compare):
        left = _eval_node(node.left, env)
        for op, comparator in zip(node.ops, node.comparators):
            right = _eval_node(comparator, env)
            if isinstance(op, ast.Eq):
                ok = left == right
            elif isinstance(op, ast.NotEq):
                ok = left != right
            elif isinstance(op, ast.Lt):
                ok = left < right
            elif isinstance(op, ast.LtE):
                ok = left <= right
            elif isinstance(op, ast.Gt):
                ok = left > right
            elif isinstance(op, ast.GtE):
                ok = left >= right
            else:
                raise ValueError(f"Unsupported comparison operator: {type(op).__name__}")
            if not ok:
                return False
            left = right
        return True

    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            result: Any = True
            for value in node.values:
                result = _eval_node(value, env)
                if not bool(result):
                    return result
            return result
        if isinstance(node.op, ast.Or):
            result = False
            for value in node.values:
                result = _eval_node(value, env)
                if bool(result):
                    return result
            return result
        raise ValueError(f"Unsupported boolean operator: {type(node.op).__name__}")

    if isinstance(node, ast.IfExp):
        return _eval_node(node.body, env) if bool(_eval_node(node.test, env)) else _eval_node(node.orelse, env)

    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name):
            raise ValueError("Only direct calls to safe math functions are allowed.")
        eval_args = [_eval_node(arg, env) for arg in node.args]
        if node.keywords:
            if (node.func.id != "round" or len(node.keywords) != 1
                    or node.keywords[0].arg != "ndigits" or len(eval_args) != 1):
                raise ValueError("Only direct calls to safe math functions without keyword args are allowed.")
            eval_args.append(_eval_node(node.keywords[0].value, env))
        return _call_builtin(node.func.id, eval_args)

    raise ValueError(f"Unsupported syntax node: {type(node).__name__}")


def evaluate_calculations(expressions: list[str]) -> dict[str, Any]:
    """Safely evaluate 1..30 Decimal expressions with variable assignments."""
    if not isinstance(expressions, list) or not (1 <= len(expressions) <= _MAX_EXPRESSIONS):
        raise ValueError(f"Provide between 1 and {_MAX_EXPRESSIONS} expressions.")
    env: dict[str, Any] = {}
    step_results: list[Any] = []
    last_val: Any = None

    with localcontext() as ctx:
        ctx.prec = 34
        for raw_expr in expressions:
            if not isinstance(raw_expr, str) or not raw_expr.strip() or len(raw_expr) > _MAX_EXPR_LENGTH:
                raise ValueError(f"Each expression must be a non-empty string up to {_MAX_EXPR_LENGTH} chars.")
            try:
                tree = ast.parse(raw_expr.strip(), mode="exec")
            except SyntaxError as exc:
                raise ValueError(f"Syntax error in expression: {raw_expr!r}") from exc
            if len(tree.body) != 1:
                raise ValueError("Each item must contain exactly one statement.")
            stmt = tree.body[0]
            if isinstance(stmt, ast.Assign):
                if len(stmt.targets) != 1 or not isinstance(stmt.targets[0], ast.Name):
                    raise ValueError("Assignment must target a single variable name.")
                target = stmt.targets[0].id
                if target.startswith("_"):
                    raise ValueError(f"Forbidden variable name: {target}")
                value = _eval_node(stmt.value, env)
                env[target] = value
                last_val = value
                step_results.append(value)
            elif isinstance(stmt, ast.Expr):
                value = _eval_node(stmt.value, env)
                last_val = value
                step_results.append(value)
            else:
                raise ValueError(f"Unsupported statement type: {type(stmt).__name__}")

    output: dict[str, Any] = {
        "variables": {key: _format_val(val) for key, val in env.items()},
        "result": _format_val(last_val),
        "results": [_format_val(val) for val in step_results],
    }
    if isinstance(last_val, Decimal) and last_val == last_val.to_integral_value():
        output["result_int"] = int(last_val)
    return output
