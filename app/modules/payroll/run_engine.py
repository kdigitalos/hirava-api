"""Monthly pay for one employee: salary structure prorated for the days paid, statutory deductions from the approved
rule master, projected income tax and manual adjustments. Pure calculation; the router supplies the inputs.

How a payslip is built
  1. The structure's full-month breakdown is calculated from the employee's own amount (gross, CTC, fixed or basic).
  2. Paid days = days employed in the month (joining / leaving dates) minus loss-of-pay days.
  3. Earnings and reimbursements are prorated by paid days / days in the period.
  4. Employer contributions and deductions are re-calculated from the prorated earnings with the structure's own formulas,
     except statutory items, which follow the approved rules when they exist:
       PF   - not deducted when the profile says PF does not apply; rule rates and wage ceiling when the PF rule is approved
       ESI  - only when the full-month gross is within the ESI ceiling; rule rates, rounded up to the next rupee
       PT   - the state's slab for the earned gross (gender and month-specific amounts included)
       LWF  - the state's amounts in the months it is collected
       TDS  - the year's projected tax for the regime the employee chose, spread over twelve months
     Statutory items missing from the structure (ESI, PT, LWF, TDS) are added when their rule applies.
  5. Adjustments (arrears, bonus, recoveries) are added last and change net pay only.
Variable pay (incentives) is not paid automatically: add it as an adjustment in the month it is earned.
"""
import calendar
import re
from datetime import date
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal

from .engine import CalculationError, bounded, calculate, formula

CENT = Decimal("0.01")
ZERO = Decimal(0)
FAMILIES = {
    "PF": re.compile(r"(^|_)(E?PF|PROVIDENT)(_|$)", re.I),
    "ESI": re.compile(r"(^|_)ESI(C)?(_|$)", re.I),
    "PT": re.compile(r"^(PT|PROF(ESSIONAL)?_?TAX)(_|$)", re.I),
    "LWF": re.compile(r"(^|_)LWF(_|$)", re.I),
    "TDS": re.compile(r"(^|_)(TDS|INCOME_?TAX)(_|$)", re.I),
}


def family(code):
    return next((name for name, pattern in FAMILIES.items() if pattern.search(code or "")), None)


def money(value, rounding="rupee"):
    value = Decimal(value)
    if rounding == "rupee":
        return value.quantize(Decimal("1"), rounding=ROUND_HALF_UP).quantize(CENT)
    if rounding == "half":
        return ((value * 2).quantize(Decimal("1"), rounding=ROUND_HALF_UP) / 2).quantize(CENT)
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def month_bounds(period):
    first = period.replace(day=1)
    return first, first.replace(day=calendar.monthrange(first.year, first.month)[1])


def employed_days(period, hire_date=None, termination_date=None):
    first, last = month_bounds(period)
    start = max(first, hire_date) if hire_date else first
    end = min(last, termination_date) if termination_date else last
    return max(0, (end - start).days + 1)


def overlap_days(period, start, end):
    first, last = month_bounds(period)
    start, end = max(first, start), min(last, end)
    return max(0, (end - start).days + 1)


def slab_amount(params, gross, gender, month):
    for slab in params.get("slabs") or []:
        if slab.get("gender") and gender and slab["gender"] != gender:
            continue
        if slab.get("gender") and not gender:
            continue
        low, high = Decimal(str(slab["min"])), slab.get("max")
        if gross >= low and (high is None or gross <= Decimal(str(high))):
            return Decimal(str((slab.get("month_amounts") or {}).get(str(month), slab["amount"])))
    return ZERO


def annual_tax(params, taxable):
    """Tax for a year on `taxable` income under the slabs, with the rebate, surcharge and cess. Marginal relief is not applied."""
    taxable = max(ZERO, taxable)
    tax, lower = ZERO, ZERO
    for slab in params["slabs"]:
        upper = Decimal(str(slab["upto"])) if slab.get("upto") is not None else None
        if taxable > lower:
            band = (min(taxable, upper) if upper is not None else taxable) - lower
            tax += band * Decimal(str(slab["rate"])) / 100
        if upper is None or taxable <= upper:
            break
        lower = upper
    if taxable <= Decimal(str(params["rebate_income_limit"])):
        tax = max(ZERO, tax - Decimal(str(params["rebate_maximum"])))
    surcharge, lower = ZERO, ZERO
    for slab in params.get("surcharge") or []:
        upper = Decimal(str(slab["upto"])) if slab.get("upto") is not None else None
        if upper is None or taxable <= upper:
            surcharge = Decimal(str(slab["rate"]))
            break
    tax += tax * surcharge / 100
    tax += tax * Decimal(str(params["cess_percent"])) / 100
    return tax.quantize(Decimal("1"), rounding=ROUND_HALF_UP)


def payslip(*, period, components, profile, structure, hire_date=None, termination_date=None, lop_days=ZERO,
            policy=None, rules=None, regime="new", declared_deductions=ZERO, adjustments=()):
    """The payslip figures for one employee and month. `rules` maps PF / ESI / PT / LWF / TDS to approved rule params
    (or None); `profile` is the employee's payroll profile."""
    policy = policy or {}
    rules = rules or {}
    rounding = policy.get("rounding") or "rupee"
    first, last = month_bounds(period)
    calendar_days = (last - first).days + 1
    employed = employed_days(period, hire_date, termination_date)
    days = Decimal(policy.get("fixed_days") or 30) if policy.get("day_basis") == "fixed" else Decimal(calendar_days)
    worked = Decimal(employed) if employed < calendar_days else days
    lop = min(max(Decimal(str(lop_days or 0)), ZERO), worked)
    paid = worked - lop
    factor = (paid / days) if days else ZERO
    warnings = []

    full = calculate(components, None, basis=profile.pay_basis, amount=profile.pay_amount)
    full_gross = Decimal(full["gross"])
    values = {"CTC": Decimal(str(profile.pay_amount)) if profile.pay_basis == "ctc" else ZERO, "VARIABLE": ZERO,
              "FIXED": Decimal(str(profile.pay_amount)) if profile.pay_basis in ("ctc", "fixed") else ZERO}
    lines, present = [], set()
    earned = ZERO
    # 1. Earnings and reimbursements, prorated.
    for line in full["lines"]:
        if line["kind"] in ("earning", "reimbursement"):
            amount = money(Decimal(line["amount"]) * factor, rounding)
            values[line["code"]] = amount
            if line["kind"] == "earning" and line.get("in_gross", True):
                earned += amount
            lines.append({"code": line["code"], "name": line["name"], "kind": line["kind"], "full": line["amount"],
                          "amount": format(amount, ".2f"), "source": "structure"})
    # A rounding difference on the balancing earning keeps earnings equal to the prorated gross.
    target = money(full_gross * factor, rounding)
    if earned != target and lines:
        balancing = next((l for l in reversed(lines) if l["kind"] == "earning"), None)
        if balancing is not None:
            fixed = Decimal(balancing["amount"]) + target - earned
            if fixed >= 0:
                balancing["amount"] = format(fixed, ".2f")
                values[balancing["code"]] = fixed
                earned = target
    values["GROSS"] = earned
    gender = (profile.gender or "").lower() or None

    def statutory(code, kind, current):
        """The amount for a statutory component, or None to keep the structure's formula."""
        name = family(code)
        employer = kind == "employer"
        if name == "PF":
            if not profile.pf_applicable:
                return ZERO, "PF does not apply to this employee"
            rule = rules.get("PF")
            if not rule:
                return None
            wage = values.get("BASIC", ZERO) + values.get("DA", ZERO)
            if (profile.pf_wage_mode or "ceiling") == "ceiling":
                wage = min(wage, Decimal(str(rule["wage_ceiling"])))
            rate = Decimal(str(rule["employer_rate" if employer else "employee_rate"]))
            return money(wage * rate / 100), f"PF {rate}% of {format(wage, '.2f')}"
        if name == "ESI":
            if not profile.esi_applicable:
                return ZERO, "ESI does not apply to this employee"
            rule = rules.get("ESI")
            if not rule:
                return None
            if full_gross > Decimal(str(rule["eligibility_ceiling"])):
                return ZERO, f"Gross above the ESI ceiling of {rule['eligibility_ceiling']}"
            rate = Decimal(str(rule["employer_rate" if employer else "employee_rate"]))
            return (earned * rate / 100).quantize(Decimal("1"), rounding=ROUND_CEILING).quantize(CENT), f"ESI {rate}% of {format(earned, '.2f')}"
        if name == "PT" and not employer:
            if not profile.pt_applicable:
                return ZERO, "Professional tax does not apply to this employee"
            rule = rules.get("PT")
            if not rule:
                return None
            months = rule.get("deduction_months") or []
            if rule.get("frequency", "monthly") != "monthly" and months and period.month not in months:
                return ZERO, "Professional tax is not collected this month"
            return slab_amount(rule, earned, gender, period.month).quantize(CENT), "Professional tax slab for the earned gross"
        if name == "LWF":
            rule = rules.get("LWF")
            if not profile.lwf_applicable:
                return ZERO, "LWF does not apply to this employee"
            if not rule:
                return None
            if period.month not in (rule.get("deduction_months") or []):
                return ZERO, "Labour welfare fund is not collected this month"
            return Decimal(str(rule["employer_amount" if employer else "employee_amount"])).quantize(CENT), "Labour welfare fund"
        if name == "TDS" and not employer:
            if not profile.tds_applicable:
                return ZERO, "Income tax is not deducted for this employee"
            rule = rules.get("TDS")
            if not rule:
                return None
            # Projection: this month's full gross for the year, less the standard deduction and approved declarations.
            taxable = full_gross * 12 - Decimal(str(rule["standard_deduction"])) - (declared_deductions if regime == "old" else ZERO)
            tax = annual_tax(rule, taxable)
            return money(tax / 12), f"Projected yearly tax {format(tax, '.2f')} ({regime} regime) / 12"
        return None

    # 2. Employer contributions and deductions from the prorated figures.
    for component in components:
        if component.get("enabled") is False or component["kind"] not in ("employer", "deduction", "benefit"):
            continue
        override = statutory(component["code"], component["kind"], None)
        if override is not None:
            amount, why = override
            source = "statutory rule"
        else:
            try:
                amount = bounded(component, formula(component["formula"], values))
            except CalculationError as exc:
                raise CalculationError(f"{component['code']}: {exc}") from exc
            why, source = None, "structure"
        values[component["code"]] = amount
        present.add(family(component["code"]))
        lines.append({"code": component["code"], "name": component["name"], "kind": component["kind"],
                      "amount": format(amount, ".2f"), "source": source, **({"basis": why} if why else {})})
    # 3. Statutory deductions the structure does not have, when their rule applies.
    extra = [("ESI", "EMPLOYEE_ESI", "Employee ESI", "deduction"), ("ESI", "EMPLOYER_ESI", "Employer ESI", "employer"),
             ("PT", "PT", "Professional tax", "deduction"), ("LWF", "LWF", "Labour welfare fund", "deduction"),
             ("LWF", "EMPLOYER_LWF", "Employer LWF", "employer"), ("TDS", "TDS", "Income tax (TDS)", "deduction")]
    for name, code, label, kind in extra:
        if name in present or not rules.get(name):
            continue
        result = statutory(code, kind, None)
        if result is None:
            continue
        amount, why = result
        if amount > 0:
            lines.append({"code": code, "name": label, "kind": kind, "amount": format(amount, ".2f"), "source": "statutory rule", "basis": why})
    applies = {"PF": profile.pf_applicable, "ESI": profile.esi_applicable, "PT": profile.pt_applicable, "TDS": profile.tds_applicable}
    for name, label in (("PF", "PF"), ("ESI", "ESI"), ("PT", "Professional tax"), ("TDS", "Income tax")):
        if applies[name] and not rules.get(name) and (name in present or name == "TDS"):
            warnings.append(f"{label}: no approved rule, so the structure's own formula was used" if name in present
                            else "Income tax: no approved tax rule, so no tax was deducted")

    # 4. Adjustments.
    extra_earnings = extra_deductions = ZERO
    for item in adjustments:
        amount = Decimal(str(item["amount"])).quantize(CENT)
        if item["kind"] == "earning":
            extra_earnings += amount
        else:
            extra_deductions += amount
        lines.append({"code": "ADJ", "name": item["label"], "kind": "adjustment_" + item["kind"], "amount": format(amount, ".2f"),
                      "source": "adjustment", "basis": item.get("reason")})

    deductions = sum((Decimal(l["amount"]) for l in lines if l["kind"] == "deduction"), ZERO) + extra_deductions
    employer = sum((Decimal(l["amount"]) for l in lines if l["kind"] == "employer"), ZERO)
    reimbursements = sum((Decimal(l["amount"]) for l in lines if l["kind"] == "reimbursement"), ZERO)
    net = earned + extra_earnings + reimbursements - deductions
    if net < 0:
        warnings.append("Deductions are more than the pay for this month; net pay is negative")
    if lop > 0:
        warnings.append(f"{format(lop.normalize(), 'f')} day(s) loss of pay")
    if employed < calendar_days:
        warnings.append(f"Employed {employed} of {calendar_days} days this month (joined or left during the month)")
    return {"days_in_period": days, "employed_days": Decimal(employed), "lop_days": lop, "paid_days": paid, "lines": lines,
            "full_gross": full_gross, "gross": earned + extra_earnings, "deductions": deductions, "reimbursements": reimbursements,
            "employer_contributions": employer, "net_pay": net, "warnings": warnings, "structure_status": full.get("status")}
