"""Bounded decimal expression evaluator. No Python eval or executable formulas."""
import ast
from decimal import Decimal, ROUND_HALF_UP, ROUND_CEILING, ROUND_FLOOR, localcontext


class CalculationError(ValueError):
    pass


def formula(expression: str, values: dict[str, Decimal]) -> Decimal:
    try:
        tree = ast.parse(expression, mode="eval")
    except (SyntaxError, RecursionError) as exc:
        raise CalculationError("Invalid formula syntax") from exc
    if len(list(ast.walk(tree))) > 100:
        raise CalculationError("Formula is too complex")

    def visit(node):
        if isinstance(node, ast.Expression):
            return visit(node.body)
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            return Decimal(ast.get_source_segment(expression, node))
        if isinstance(node, ast.Name):
            if node.id not in values:
                raise CalculationError(f"Unknown or forward reference: {node.id}")
            return values[node.id]
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            value = visit(node.operand)
            return -value if isinstance(node.op, ast.USub) else value
        if isinstance(node, ast.BinOp):
            a, b = visit(node.left), visit(node.right)
            if isinstance(node.op, ast.Add):
                return a + b
            if isinstance(node.op, ast.Sub):
                return a - b
            if isinstance(node.op, ast.Mult):
                return a * b
            if isinstance(node.op, ast.Div):
                if not b:
                    raise CalculationError("Division by zero")
                return a / b
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
            args = [visit(arg) for arg in node.args]
            if node.func.id in {"MIN", "MAX"} and 1 <= len(args) <= 10:
                return (min if node.func.id == "MIN" else max)(args)
            if node.func.id in {"ROUND", "CEILING", "FLOOR"} and len(args) == 1:
                mode = {"ROUND": ROUND_HALF_UP, "CEILING": ROUND_CEILING, "FLOOR": ROUND_FLOOR}[node.func.id]
                return args[0].quantize(Decimal("1"), rounding=mode)
        raise CalculationError("Use numbers, references, + - * /, MIN, MAX, ROUND, CEILING or FLOOR")

    try:
        with localcontext() as context:
            context.prec = 28
            result = visit(tree)
            if not result.is_finite() or abs(result) > Decimal("999999999999.99"):
                raise CalculationError("Calculated amount is outside the supported range")
            return result
    except ArithmeticError as exc:
        raise CalculationError("Invalid arithmetic in formula") from exc


# Where each component kind lands. Reimbursements are paid with net pay; benefits only count towards CTC.
# Variable pay (incentive, bonus) is part of total CTC but not of gross or fixed CTC; it is paid only when earned.
BUCKETS = {"earning": "earning", "deduction": "deduction", "employer": "employer", "reimbursement": "reimbursement", "benefit": "benefit",
           "variable": "variable"}
CENT = Decimal("0.01")


def bounded(component, amount):
    if component.get("min_amount") is not None:
        amount = max(amount, Decimal(str(component["min_amount"])))
    if component.get("max_amount") is not None:
        amount = min(amount, Decimal(str(component["max_amount"])))
    rounding = component.get("rounding") or "none"
    if rounding == "rupee":
        amount = amount.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    elif rounding == "half":
        amount = (amount * 2).quantize(Decimal("1"), rounding=ROUND_HALF_UP) / 2
    return amount.quantize(CENT, rounding=ROUND_HALF_UP)


def evaluate(components, values):
    totals = dict.fromkeys(BUCKETS.values(), Decimal(0))
    ctc_extra, lines = Decimal(0), []
    for component in components:
        if component.get("enabled") is False:
            # A switched-off component pays nothing; formulas that refer to it see zero.
            values[component["code"]] = Decimal(0)
            continue
        try:
            amount = bounded(component, formula(component["formula"], values))
        except CalculationError as exc:
            raise CalculationError(f"{component['code']}: {exc}") from exc
        if amount < 0 and not component.get("allow_negative"):
            raise CalculationError(f"{component['code']}: negative amounts are not allowed")
        values[component["code"]] = amount
        bucket = BUCKETS[component["kind"]]
        if bucket != "earning" or component.get("in_gross", True):
            totals[bucket] += amount
        if bucket in ("employer", "benefit") and component.get("in_ctc", True):
            ctc_extra += amount
        lines.append({**component, "amount": format(amount, ".2f")})
    earnings = sum((Decimal(line["amount"]) for line in lines if line["kind"] == "earning" and line.get("in_gross", True)), Decimal(0))
    return lines, totals, earnings, ctc_extra


def solve_ctc(components, annual_ctc):
    """Gross salary whose monthly cost (gross + employer contributions + benefits in CTC + variable pay) matches CTC / 12."""
    target = (annual_ctc / 12).quantize(CENT, rounding=ROUND_HALF_UP)
    low, high = Decimal(0), target
    for _ in range(60):
        middle = ((low + high) / 2).quantize(CENT, rounding=ROUND_HALF_UP)
        _, totals, _, extra = evaluate(components, {"GROSS": middle, "CTC": annual_ctc, "VARIABLE": Decimal(0), "FIXED": annual_ctc})
        if middle + extra + totals["variable"] > target:
            high = middle
        else:
            low = middle
        if high - low <= CENT:
            break
    return low


def variable_pay(lines):
    """Monthly variable pay: components marked variable that count towards CTC (earnings in gross, employer costs or benefits in CTC)."""
    total = Decimal(0)
    for line in lines:
        if line["kind"] == "variable":
            total += Decimal(line["amount"])
            continue
        if not line.get("variable"):
            continue
        counts = line.get("in_gross", True) if line["kind"] == "earning" else line["kind"] in ("employer", "benefit") and line.get("in_ctc", True)
        if counts:
            total += Decimal(line["amount"])
    return total


def solve_fixed(components, annual_fixed):
    """Gross salary whose fixed CTC (CTC without variable pay) matches the annual fixed amount. Formulas that use CTC
    are settled by repeating the search with the CTC it produces."""
    target = (annual_fixed / 12).quantize(CENT, rounding=ROUND_HALF_UP)
    annual_ctc = annual_fixed
    for _ in range(8):
        low, high = Decimal(0), target * 4
        for _ in range(80):
            middle = ((low + high) / 2).quantize(CENT, rounding=ROUND_HALF_UP)
            lines, totals, _, extra = evaluate(components, {"GROSS": middle, "CTC": annual_ctc, "VARIABLE": Decimal(0), "FIXED": annual_ctc})
            if middle + extra + totals["variable"] - variable_pay(lines) > target:
                high = middle
            else:
                low = middle
            if high - low <= CENT:
                break
        lines, totals, _, extra = evaluate(components, {"GROSS": low, "CTC": annual_ctc, "VARIABLE": Decimal(0), "FIXED": annual_ctc})
        settled = ((low + extra + totals["variable"]) * 12).quantize(CENT, rounding=ROUND_HALF_UP)
        if abs(settled - annual_ctc) <= Decimal("1"):
            break
        annual_ctc = settled
    return low, annual_ctc


def calculate(components, monthly_gross=None, *, basis="gross", amount=None):
    """Monthly breakdown for a structure. Inputs by method: gross (monthly gross), ctc (annual CTC), fixed (annual
    fixed pay: CTC without components marked variable) or basic (monthly basic as BASIC_INPUT; gross is the sum of earnings)."""
    amount = Decimal(str(monthly_gross if amount is None else amount))
    if basis == "ctc":
        gross = solve_ctc(components, amount)
        values = {"GROSS": gross, "CTC": amount}
    elif basis == "fixed":
        gross, annual_ctc = solve_fixed(components, amount)
        values = {"GROSS": gross, "CTC": annual_ctc}
    elif basis == "basic":
        gross, values = None, {"BASIC_INPUT": amount}
    else:
        gross, values = amount, {"GROSS": amount}
    # One amount gives no separate variable CTC: variable components that share VARIABLE come to zero, and FIXED is the
    # annual CTC or fixed amount when that is what was entered.
    values.setdefault("VARIABLE", Decimal(0))
    values.setdefault("FIXED", amount if basis in ("ctc", "fixed") else Decimal(0))
    lines, totals, earnings, ctc_extra = evaluate(components, values)
    if gross is None:
        gross = earnings
    if earnings != gross:
        raise CalculationError("Earnings must equal monthly gross; use a balancing earnings component")
    if gross <= 0:
        raise CalculationError("Gross salary must be more than zero")
    if totals["deduction"] > gross:
        raise CalculationError("Deductions cannot exceed gross earnings")
    monthly_ctc = gross + ctc_extra + totals["variable"]
    variable = variable_pay(lines)
    result = {"lines": lines, "basis": basis, "gross": format(gross, ".2f"),
              "deductions": format(totals["deduction"], ".2f"),
              "net_before_unconfigured_deductions": format(gross - totals["deduction"], ".2f"),
              "reimbursements": format(totals["reimbursement"], ".2f"),
              "employer_contributions": format(totals["employer"], ".2f"),
              "benefits": format(totals["benefit"], ".2f"),
              "monthly_employer_cost": format(gross + totals["employer"], ".2f"),
              "net_take_home": format(gross - totals["deduction"], ".2f"),
              "monthly_ctc": format(monthly_ctc, ".2f"), "annual_ctc": format(monthly_ctc * 12, ".2f"),
              "monthly_variable": format(variable, ".2f"), "monthly_fixed": format(monthly_ctc - variable, ".2f"),
              "annual_fixed": format((monthly_ctc - variable) * 12, ".2f"), "annual_gross": format(gross * 12, ".2f"),
              "currency": "INR", "status": "structure_preview",
              "notice": "Structure preview only. Statutory eligibility, taxes, attendance and payment approval are not calculated."}
    if basis == "ctc":
        result["ctc_difference"] = format(amount - monthly_ctc * 12, ".2f")
    elif basis == "fixed":
        result["fixed_difference"] = format(amount - (monthly_ctc - variable) * 12, ".2f")
    return result


def resolve_split(annual_ctc=None, fixed_ctc=None, variable_ctc=None, variable_percent=None):
    """Annual CTC = Fixed CTC + Variable CTC. Any two (or annual CTC with a variable percentage) give the third."""
    def value(item):
        return None if item is None else Decimal(str(item))
    annual, fixed, variable, percent = value(annual_ctc), value(fixed_ctc), value(variable_ctc), value(variable_percent)
    if variable is None and percent is not None and annual is not None:
        variable = (annual * percent / 100).quantize(CENT, rounding=ROUND_HALF_UP)
    if annual is None:
        if fixed is None:
            raise CalculationError("Enter the Annual CTC, or the Fixed CTC and Variable CTC")
        annual = fixed + (variable or Decimal(0))
    if fixed is None:
        fixed = annual - (variable or Decimal(0))
    if variable is None:
        variable = annual - fixed
    if abs(fixed + variable - annual) > Decimal("1"):
        raise CalculationError("Fixed CTC + Variable CTC must equal Annual CTC")
    if variable < 0:
        raise CalculationError("Variable CTC cannot be negative, and Fixed CTC cannot be more than Annual CTC")
    if fixed <= 0:
        raise CalculationError("Fixed CTC must be more than zero")
    return annual, fixed, variable


def calculate_split(components, *, annual_ctc=None, fixed_ctc=None, variable_ctc=None, variable_percent=None):
    """Breakdown from Annual / Fixed / Variable CTC. Gross is solved so that gross + employer contributions and other
    CTC provisions equal the monthly Fixed CTC; variable components share the Variable CTC and are shown for reference.
    Formulas can use CTC, FIXED and VARIABLE (annual amounts) besides GROSS and earlier component codes."""
    annual, fixed, variable = resolve_split(annual_ctc, fixed_ctc, variable_ctc, variable_percent)
    base = {"CTC": annual, "FIXED": fixed, "VARIABLE": variable}
    target = (fixed / 12).quantize(CENT, rounding=ROUND_HALF_UP)
    low, high = Decimal(0), target
    for _ in range(60):
        middle = ((low + high) / 2).quantize(CENT, rounding=ROUND_HALF_UP)
        _, _, _, extra = evaluate(components, {**base, "GROSS": middle})
        if middle + extra > target:
            high = middle
        else:
            low = middle
        if high - low <= CENT:
            break
    gross = low
    lines, totals, earnings, extra = evaluate(components, {**base, "GROSS": gross})
    if earnings != gross:
        raise CalculationError("Earnings must add up to the gross salary; set one earning (usually Special allowance) as the balancing component")
    if gross <= 0:
        raise CalculationError("Gross salary must be more than zero; employer contributions use up the whole Fixed CTC")
    if totals["deduction"] > gross:
        raise CalculationError("Employee deductions cannot be more than the gross salary")
    has_variable_lines = any(line["kind"] == "variable" for line in lines)
    monthly_variable = totals["variable"] if has_variable_lines else (variable / 12).quantize(CENT, rounding=ROUND_HALF_UP)
    monthly_fixed = gross + extra
    result = {"lines": lines, "basis": "split", "gross": format(gross, ".2f"), "annual_gross": format(gross * 12, ".2f"),
              "deductions": format(totals["deduction"], ".2f"), "net_take_home": format(gross - totals["deduction"], ".2f"),
              "net_before_unconfigured_deductions": format(gross - totals["deduction"], ".2f"),
              "reimbursements": format(totals["reimbursement"], ".2f"), "employer_contributions": format(totals["employer"], ".2f"),
              "benefits": format(totals["benefit"], ".2f"), "monthly_employer_cost": format(gross + totals["employer"], ".2f"),
              "monthly_fixed": format(monthly_fixed, ".2f"), "annual_fixed": format(fixed, ".2f"),
              "monthly_variable": format(monthly_variable, ".2f"), "annual_variable": format(variable, ".2f"),
              "monthly_ctc": format(monthly_fixed + monthly_variable, ".2f"), "annual_ctc": format(annual, ".2f"),
              "fixed_difference": format(fixed - monthly_fixed * 12, ".2f"), "currency": "INR", "status": "structure_preview",
              "notice": "Variable pay is shown for reference and is paid only when earned. Statutory eligibility, taxes and attendance are not calculated here."}
    if has_variable_lines and abs(totals["variable"] * 12 - variable) > Decimal("12"):
        result["variable_difference"] = format(variable - totals["variable"] * 12, ".2f")
    return result
