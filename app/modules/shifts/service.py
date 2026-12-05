"""Which shift an employee works on a day, and how a day's attendance compares with it.

Shift times are Indian local times; attendance instants are stored in UTC."""
from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import or_, select

from app.modules.shifts.models import Shift, ShiftAssignment
from app.modules.workforce.attendance_time import IST

DEFAULT_DAY_MINUTES = 8 * 60


def shift_for(db, customer_id, employee_id, day):
    """The most recent assignment covering the day wins, so a short rota overrides a default shift."""
    row = db.execute(select(Shift).join(ShiftAssignment, ShiftAssignment.shift_id == Shift.id).where(
        ShiftAssignment.customer_id == customer_id, ShiftAssignment.employee_id == employee_id, ShiftAssignment.start_date <= day,
        or_(ShiftAssignment.end_date.is_(None), ShiftAssignment.end_date >= day))
        .order_by(ShiftAssignment.start_date.desc(), ShiftAssignment.created_at.desc()).limit(1)).scalar()
    return row


def window(shift, day):
    start = datetime.combine(day, shift.start_time, IST)
    end = datetime.combine(day, shift.end_time, IST)
    if end <= start:
        end += timedelta(days=1)
    return start, end


def shift_minutes(shift):
    start, end = window(shift, date(2000, 1, 3))
    return int((end - start).total_seconds() // 60) - shift.break_minutes


def aware(value):
    if value is None:
        return None
    return (value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value).astimezone(IST)


def standard_minutes(db, customer_id, day):
    """Working minutes for a day without a shift, from the approved overtime rule when one exists."""
    from app.modules.payroll.statutory import effective_rule
    rule = effective_rule(db, customer_id, "OVERTIME", day)
    return int(float(rule.params.get("hours_per_day", 8)) * 60) if rule else DEFAULT_DAY_MINUTES


def evaluate(shift, day, check_in, check_out, standard=DEFAULT_DAY_MINUTES):
    """Late, early-leaving, worked and overtime minutes for one day."""
    check_in, check_out = aware(check_in), aware(check_out)
    # Without a shift, Saturday and Sunday are treated as weekly offs.
    off = day.weekday() in (shift.weekly_offs or []) if shift is not None else day.weekday() >= 5
    result = {"date": day.isoformat(), "shift": None, "weekly_off": off, "check_in": check_in.isoformat() if check_in else None,
              "check_out": check_out.isoformat() if check_out else None, "late_minutes": 0, "early_minutes": 0,
              "worked_minutes": 0, "overtime_minutes": 0, "status": "off" if off else "absent"}
    expected = standard
    if shift is not None:
        start, end = window(shift, day)
        expected = shift_minutes(shift)
        result["shift"] = {"id": shift.id, "code": shift.code, "name": shift.name, "start": shift.start_time.strftime("%H:%M"),
                           "end": shift.end_time.strftime("%H:%M"), "color": shift.color}
    if check_in is None:
        return result
    if check_out is None:
        result["status"] = "incomplete"
        if shift is not None and not off:
            result["late_minutes"] = max(0, int((check_in - start).total_seconds() // 60)) if check_in > start + timedelta(minutes=shift.grace_minutes) else 0
        return result
    breaks = shift.break_minutes if shift is not None else 60
    worked = max(0, int((check_out - check_in).total_seconds() // 60) - (breaks if (check_out - check_in) > timedelta(hours=5) else 0))
    result["worked_minutes"] = worked
    if shift is not None and not off:
        grace = timedelta(minutes=shift.grace_minutes)
        result["late_minutes"] = max(0, int((check_in - start).total_seconds() // 60)) if check_in > start + grace else 0
        result["early_minutes"] = max(0, int((end - check_out).total_seconds() // 60)) if check_out < end - grace else 0
    threshold = shift.overtime_after_minutes if shift is not None else 30
    extra = worked if off else worked - expected
    result["overtime_minutes"] = extra if extra >= threshold else 0
    half_day = shift.half_day_minutes if shift is not None else expected // 2
    result["status"] = "off" if off else "half_day" if worked < expected and worked >= half_day and worked < expected - 60 else \
        "short" if worked < half_day else "late" if result["late_minutes"] else "present"
    return result


def attendance_rows(db, customer_id, employee_ids, start, end):
    """Evaluated days for employees between two dates (inclusive)."""
    from app.data.imported import table
    records = table(db, "AttendanceRecord")
    found = {}
    for row in db.execute(select(records.c.employeeId, records.c.workDate, records.c.checkIn, records.c.checkOut).where(
            records.c.employeeId.in_(list(employee_ids)), records.c.workDate >= datetime.combine(start, time.min),
            records.c.workDate <= datetime.combine(end, time.max))):
        work_day = row[1].date() if isinstance(row[1], datetime) else row[1]
        found[(row[0], work_day)] = (row[2], row[3])
    standard = standard_minutes(db, customer_id, end)
    result = []
    for employee_id in employee_ids:
        day = start
        while day <= end:
            check_in, check_out = found.get((employee_id, day), (None, None))
            row = evaluate(shift_for(db, customer_id, employee_id, day), day, check_in, check_out, standard)
            if row["status"] == "absent" and day >= datetime.now(IST).date():
                row["status"] = "not_yet"
            result.append({"employee_id": employee_id, **row})
            day += timedelta(days=1)
    return result
