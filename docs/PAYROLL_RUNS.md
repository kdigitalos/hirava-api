# Monthly payroll runs

**HRMS → Payroll → Payroll runs** (payroll managers; finance can view).

## Before the first run

1. **Salary structures** — at least one structure in force for the month.
2. **Statutory rules** — load the standard rules, review them with your payroll professional, and have a second
   payroll manager approve PF, ESI, professional tax and labour welfare fund for your states, and the income-tax rules.
   Until a rule is approved the structure's own formula is used (and the payslip says so); income tax is not deducted.
3. **Employee payroll setup** — each employee needs a structure (directly or through a pay group), their amount
   (gross, CTC, fixed or basic), state, bank account and IFSC, PAN, UAN, gender (for gender-based professional tax).
4. **Unpaid leave** — name the leave type so it is recognisable as unpaid ("Loss of Pay", "Unpaid leave", "LOP",
   "Leave without pay"). Approved days of that type in the month become loss-of-pay days.

## Running a month

1. Choose the month and **All employees** or one pay group, then **Calculate payroll**. One run per month for everyone,
   or one per pay group (not both).
2. Review the payslips. **To check** lists payslips with notes (loss of pay, joined or left mid-month, missing bank
   details, rules not approved). **Not paid** lists employees who cannot be paid yet and why (no profile, no
   structure, no amount).
3. Open a payslip to override loss-of-pay days or add a bonus, arrears or a recovery (with a reason). **Recalculate**
   after fixing profiles or leave; manual changes are kept.
4. **Send for approval.** A different payroll manager approves it (an administrator approving their own run is
   recorded as self-approved), or returns it with a note.
5. **Publish payslips.** Employees are notified and see the payslip under **My Finances → My pay**, where they can
   print it or save it as PDF. A published run can no longer be changed.
6. **Salary register (CSV)** downloads every component per employee (no bank or identity numbers).

## How a payslip is calculated

- Paid days = days employed in the month (joining and leaving dates) − loss-of-pay days. Days in the period follow the
  approved payroll policy (calendar days by default, or a fixed number of days).
- Earnings and reimbursements are the full-month amounts × paid days ÷ days in the period, to the rupee; employer
  contributions and deductions are recalculated from those prorated earnings.
- PF: rule rates on basic (+ DA) up to the wage ceiling when the employee's PF wage mode is "ceiling"; nothing when PF
  does not apply to the employee.
- ESI: only when the full-month gross is within the ESI ceiling; contributions on the earned gross, rounded up.
- Professional tax: the employee's state slab for the earned gross (gender and month-specific amounts included).
- Labour welfare fund: the state's amounts in the months it is collected.
- Income tax: this month's gross × 12, less the standard deduction (and, in the old regime, approved declarations),
  taxed on the regime the employee chose in **Tax declarations** (new regime if none), with the rebate, surcharge and
  cess, divided by 12. Marginal relief and year-to-date true-up are not applied; review tax at year end.
- Variable pay is not paid automatically; add it as an adjustment in the month it is earned.

## Not covered yet

Bank payment files, statutory returns (ECR, ESI, PT challans), Form 16, arrears from back-dated salary revisions,
and full-and-final settlement through the payroll run.
