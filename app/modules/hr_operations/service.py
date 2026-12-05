"""Leave-day counting and balance movements shared by leave approval, accrual and carry-forward."""
from datetime import date, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import select

from app.data.imported import has_table, table
from app.modules.workforce.imported_organization import update


def as_date(value):
    return value.date() if isinstance(value, datetime) else value


def holidays_between(db, start, end):
    holidays = table(db, "PublicHoliday")
    if not has_table(db, holidays):
        return set()
    return {as_date(day) for day in db.scalars(select(holidays.c.date).where(holidays.c.date >= start, holidays.c.date <= end))}


def leave_days(db, start, end):
    """Working days (Monday to Friday) in an inclusive range, excluding company holidays."""
    start, end = as_date(start), as_date(end)
    closed = holidays_between(db, start, end)
    return sum(1 for offset in range((end - start).days + 1)
               if (day := start + timedelta(days=offset)).weekday() < 5 and day not in closed)


def balance_row(db, employee_id, leave_type_id, year, lock=True):
    balances = table(db, "LeaveBalance")
    query = select(balances).where(balances.c.employeeId == employee_id, balances.c.leaveTypeId == leave_type_id,
                                   balances.c.year == year)
    return db.execute(query.with_for_update() if lock else query).mappings().first()


def move_balance(db, request, sign):
    """Deduct (sign=-1) or restore (sign=+1) an approved request's days from a tracked balance.

    Leave types without a balance row for that employee and year are untracked and unaffected.
    """
    start = as_date(request["startDate"])
    row = balance_row(db, request["employeeId"], request["leaveTypeId"], start.year)
    if row is None:
        return None
    balances = table(db, "LeaveBalance")
    days = leave_days(db, request["startDate"], request["endDate"])
    remaining = float(row[balances.c.balanceDays]) + sign * days
    if remaining < 0:
        raise HTTPException(409, f"Insufficient leave balance: {float(row[balances.c.balanceDays]):g} day(s) left, "
                                 f"{days} working day(s) requested")
    update(db, "LeaveBalance", row[balances.c.id], {"balanceDays": round(remaining, 2)})
    return days


def year_month(value: str):
    try:
        parsed = datetime.strptime(value, "%Y-%m")
    except ValueError:
        raise HTTPException(422, "Use a YYYY-MM period") from None
    return date(parsed.year, parsed.month, 1)


def distance_m(lat1, lon1, lat2, lon2):
    """Great-circle distance in metres (haversine)."""
    from math import asin, cos, radians, sin, sqrt
    dlat, dlon = radians(lat2 - lat1), radians(lon2 - lon1)
    a = sin(dlat / 2) ** 2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(dlon / 2) ** 2
    return 2 * 6371000 * asin(sqrt(a))


MODES = ("location", "network", "either", "both")


def attendance_rule(db, customer_id):
    from app.modules.hr_operations.models import AttendanceRule
    return db.scalar(select(AttendanceRule).where(AttendanceRule.customer_id == customer_id))


def _location_check(sites, location):
    """Nearest site within its radius (up to 100 m of reported GPS inaccuracy is tolerated); else an error message."""
    if location is None:
        return None, None, "Share your location to check in or out. Allow location access in your browser and try again."
    site, distance = min(((site, distance_m(location.latitude, location.longitude, site.latitude, site.longitude)) for site in sites),
                         key=lambda pair: pair[1])
    if distance - min(location.accuracy or 0, 100) > site.radius_m:
        far = f"{round(distance / 1000, 1)} km" if distance >= 1000 else f"{round(distance)} m"
        return site, distance, f"You are about {far} from {site.name}. Check in from a work site."
    return site, distance, None


def place_punch(db, customer_id, location, address=None, employee_id=None):
    """Verify a self-service punch against the company's rule while any work site is active.

    Returns (site, distance, network_site). Modes: location (inside a site's radius), network (from an office
    network), either, or both. Exempt employees (remote or field staff) may punch from anywhere.
    """
    from app.core.client_ip import matches
    from app.modules.hr_operations.models import WorkSite
    sites = db.scalars(select(WorkSite).where(WorkSite.customer_id == customer_id, WorkSite.active.is_(True))).all()
    rule = attendance_rule(db, customer_id)
    mode = rule.mode if rule and rule.mode in MODES else "location"
    on_network = next((site for site in sites if matches(address, site.networks)), None)
    near = distance = None
    if location is not None and sites:
        near, distance, _ = _location_check(sites, location)
    if not sites or (rule and employee_id and employee_id in (rule.exempt_employee_ids or [])):
        return near, distance, on_network
    network_error = "Connect to the office network (office Wi-Fi or LAN) to check in or out."
    if mode == "network":
        if not on_network:
            raise HTTPException(422, network_error)
        return near, distance, on_network
    if mode == "either" and on_network:
        return near, distance, on_network
    near, distance, location_error = _location_check(sites, location)
    if location_error:
        raise HTTPException(422, location_error if mode != "either"
                            else f"{location_error.rstrip('.')}, or connect to the office network.")
    if mode == "both" and not on_network:
        raise HTTPException(422, network_error)
    return near, distance, on_network
