"""Probation records, independent decisions and saved review evidence."""
from calendar import monthrange
from datetime import date, timedelta
from typing import Literal
from uuid import uuid4

from fastapi import Depends, HTTPException
from pydantic import Field
from sqlalchemy import select

from app.core.compatibility_routing import APIRouter
from app.core.imported_identity import linked_employee
from app.data.database import get_db
from app.data.imported import find, table
from app.modules.workforce.imported_assets import admin, insert, now, rows
from app.modules.workforce.imported_leave import staff
from app.modules.workforce.imported_attendance import calendar_date
from app.modules.workforce.imported_employee_profile import details, full_name
from app.modules.workforce.imported_leave import Input, output
from app.modules.workforce.imported_onboarding import onboarding_lock
from app.modules.workforce.imported_organization import update
from app.modules.workforce.imported_shared import bridge_user

router = APIRouter(prefix='/api', tags=['HRMS probation'])


def formatted(day):
    return f'{day.day} {day:%b %Y}'


def json_items(value):
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


TERMINATION = 'Probation Termination'


def termination_of(db, record):
    """The live exit opened by terminating this probation, if any (a rejected one no longer counts)."""
    tbl = table(db, 'ExitRequest')
    found = rows(db, 'ExitRequest', (tbl.c.employeeId == record['employeeId']) & (tbl.c.exitType == TERMINATION) & (tbl.c.status != 'REJECTED'),
                 order=tbl.c.createdAt.desc())
    return found[0] if found else None


def milestones(record):
    """Mid review halfway through; final review 14 days before the end, but never before the three-quarter point."""
    start, end = record['probationStart'], record['probationEnd']
    mid = start + (end - start) // 2
    return mid, max(end - timedelta(days=14), mid + (end - mid) // 2)


def policy(db):
    from app.data.imported import has_table
    if not has_table(db, table(db, 'ProbationPolicySettings')):
        return DEFAULTS
    return find(db, 'ProbationPolicySettings', 'default', required=False) or DEFAULTS


def completed_review(record, word):
    return any(word in (item.get('title') or '').lower() and item.get('status') == 'Completed' for item in json_items(record['reviewsJson']))


def probation_payload(db, record, full=False):
    employee = find(db, 'Employee', record['employeeId'])
    department = find(db, 'Department', employee['departmentId'], required=False)
    days = (record['probationEnd'] - now().date()).days
    confirmed = record['status'] == 'CONFIRMED'
    exit_record = None if confirmed else termination_of(db, record)
    status = ('Confirmed' if confirmed else ('Terminated' if exit_record['status'] == 'COMPLETED' else 'Termination in progress') if exit_record
              else 'Overdue' if days < 0 else 'Extended' if record['extensions'] or record['status'] == 'EXTENDED' else 'Active Probation')
    metadata = details(employee)
    photo = metadata.get('employeePhoto')
    linked_user = find(db, 'User', employee['userId'], required=False)
    # Same manager as the directory and profile: org chart, then the profile's typed manager, then the name typed on this record.
    manager = find(db, 'Employee', employee['reportsToEmployeeId'], required=False) if employee['reportsToEmployeeId'] else None
    avatar = (photo if photo.startswith(('https://', 'http://')) else '/api/uploads/' + photo.lstrip('/')) if isinstance(photo, str) and photo else (linked_user or {}).get('picture')
    result = {'id': record['id'], 'name': full_name(employee), 'empId': employee['employeeCode'],
        'initials': (employee['firstName'][:1] + employee['lastName'][:1]).upper() or '?',
        'avatarColor': 'bg-indigo-200 text-indigo-700', 'avatarPhoto': avatar,
        'location': metadata.get('location') or employee['workLocation'] or '—', 'department': (department or {}).get('name') or '—',
        'reportingManager': full_name(manager) if manager else (metadata.get('manager') or '').strip() or record['reportingManager'], **{key: formatted(record[key]) for key in ('joiningDate', 'probationStart', 'probationEnd')},
        'extensions': record['extensions'], 'status': status, 'daysRemaining': 'completed' if confirmed or exit_record else days, 'confirmedAt': record['confirmedAt'],
        'termination': {'exitId': exit_record['id'], 'exitStatus': exit_record['status'], 'reason': exit_record['reason'],
                        'lastWorkingDate': formatted(exit_record['lastWorkingDate']) if exit_record['lastWorkingDate'] else None} if exit_record else None}
    if not full:
        return result
    title = find(db, 'JobTitle', employee['jobTitleId'], required=False)
    result['role'] = (title or {}).get('name') or '—'
    start, end = record['probationStart'], record['probationEnd']
    result['durationMonths'] = max(1, (end.year - start.year) * 12 + end.month - start.month)
    reviews = []
    for item in json_items(record['reviewsJson']):
        try:
            review_date = calendar_date(item.get('date', ''))
        except (HTTPException, TypeError):
            review_date = None
        reviews.append({**item, 'id': item.get('id') or f'rev-{len(reviews)}', 'title': item.get('title') or 'Review',
            'date': formatted(review_date) if review_date else '—', 'dateSort': review_date.isoformat() if review_date else '1970-01-01',
            'status': item.get('status') or 'Pending', 'description': item.get('description') or '', 'reviewedBy': item.get('reviewedBy') or ''})
    result['reviews'] = sorted(reviews, key=lambda item: item['dateSort'])
    extensions = []
    for item in json_items(record['extensionEventsJson']):
        try:
            event_day = calendar_date(item.get('date', ''))
        except (HTTPException, TypeError):
            event_day = None
        extensions.append({**item, 'date': formatted(event_day) if event_day else '—'})
    result['extensionHistory'] = extensions
    result['maxExtensions'] = policy(db)['maxExtensions']
    mid, final = milestones(record)
    steps = [('Joining Date', record['joiningDate']), ('Probation Start', start), ('Mid Review', mid), ('Final Review', final), ('Confirmation', end)]
    # Review completion requires saved evidence; crossing a date is not a review.
    completed = [now().date() >= record['joiningDate'], now().date() >= start,
        any('mid' in r['title'].lower() and r['status'] == 'Completed' for r in reviews),
        any('final' in r['title'].lower() and r['status'] == 'Completed' for r in reviews), confirmed]
    current = next((index for index, value in enumerate(completed) if not value), len(completed))
    result['timeline'] = [{'id': f's{index + 1}', 'label': label, 'date': formatted(day),
        'state': 'completed' if completed[index] else 'current' if index == current else 'upcoming'} for index, (label, day) in enumerate(steps)]
    return result


@router.get('/probation-records')
def probation_records(user=Depends(admin), db=Depends(get_db)):
    send_reminders(db, user)
    return output([probation_payload(db, item) for item in rows(db, 'ProbationRecord', order=table(db, 'ProbationRecord').c.probationEnd)])


class ProbationInput(Input):
    employeeId: str = Field(min_length=1, max_length=255)
    reportingManager: str = Field(min_length=1, max_length=1000)
    joiningDate: str
    probationStart: str
    probationEnd: str
    extensions: int = Field(0, ge=0, le=100, strict=True)
    status: Literal['ACTIVE_PROBATION', 'EXTENDED', 'CONFIRMED'] = 'ACTIVE_PROBATION'


@router.post('/probation-records', status_code=201)
def create_probation(body: ProbationInput, user=Depends(admin), db=Depends(get_db)):
    find(db, 'Employee', body.employeeId, lock=True)
    values = body.model_dump()
    for key in ('joiningDate', 'probationStart', 'probationEnd'):
        values[key] = calendar_date(values[key])
    if values['probationEnd'] < values['probationStart']:
        raise HTTPException(422, 'Probation end must be on or after its start date')
    own = linked_employee(db, user, required=False)
    if body.status == 'CONFIRMED' and own and own['id'] == body.employeeId:
        raise HTTPException(403, 'You cannot confirm your own probation')
    tbl = table(db, 'ProbationRecord')
    if db.scalar(select(tbl.c.id).where(tbl.c.employeeId == body.employeeId, tbl.c.status.in_(['ACTIVE_PROBATION', 'EXTENDED'])).limit(1)):
        raise HTTPException(409, 'This employee already has an active probation record')
    values['confirmedAt'] = now() if body.status == 'CONFIRMED' else None
    return output(probation_payload(db, insert(db, 'ProbationRecord', values)))


@router.get('/probation-records/filter-options')
def probation_options(user=Depends(admin), db=Depends(get_db)):
    locations = {item['city'] for item in rows(db, 'Branch', table(db, 'Branch').c.isActive.is_(True))}
    employees = rows(db, 'Employee')
    managers = {item['reportingManager'] for item in rows(db, 'ProbationRecord')}
    by_id = {item['id']: item for item in employees}
    for employee in employees:
        metadata = details(employee)
        locations.update([employee['workLocation'], metadata.get('location')])
        managers.add(metadata.get('manager'))
        if employee['reportsToEmployeeId'] in by_id:
            managers.add(full_name(by_id[employee['reportsToEmployeeId']]))
    clean = lambda values: sorted({item.strip() for item in values if isinstance(item, str) and item.strip()}, key=str.casefold)
    return {'departments': clean(item['name'] for item in rows(db, 'Department')), 'locations': clean(locations), 'managers': clean(managers)}


def team_record(db, own, record_id, lock=False):
    record = find(db, 'ProbationRecord', record_id, lock=lock)
    employee = find(db, 'Employee', record['employeeId'])
    if employee['reportsToEmployeeId'] != own['id'] or employee['id'] == own['id']:
        raise HTTPException(403, 'Only the reporting manager can review this probation')
    return record, employee


def team_item(db, record):
    data = probation_payload(db, record, True)
    mid, final = milestones(record)
    due = [(title, day) for title, word, day in (('Mid Review', 'mid', mid), ('Final Review', 'final', final)) if not completed_review(record, word)]
    return {key: data[key] for key in ('id', 'name', 'empId', 'role', 'department', 'probationStart', 'probationEnd', 'status', 'daysRemaining', 'extensions')} | {
        'nextReview': {'title': due[0][0], 'date': formatted(due[0][1]), 'dueSoon': (due[0][1] - now().date()).days <= 7, 'overdue': due[0][1] < now().date()} if due else None,
        'reviews': [{key: item.get(key) for key in ('id', 'title', 'date', 'recommendation', 'performanceRating', 'reviewedBy')} for item in data['reviews']]}


def outcome(percent):
    """Rating guide: 80% or above → confirm, 65–79% → extend, below 65% → terminate."""
    return None if percent is None else 'CONFIRM' if percent >= 80 else 'EXTEND' if percent >= 65 else 'TERMINATE'


@router.get('/probation-records/mine')
def my_probation(user=Depends(staff), db=Depends(get_db)):
    """The signed-in employee's own open probation with their reviews, or null. A termination in progress is not shown here."""
    own = linked_employee(db, user, required=False)
    if not own:
        return None
    tbl = table(db, 'ProbationRecord')
    records = rows(db, 'ProbationRecord', (tbl.c.employeeId == own['id']) & tbl.c.status.in_(['ACTIVE_PROBATION', 'EXTENDED']),
                   order=tbl.c.createdAt.desc())
    if not records or termination_of(db, records[0]):
        return None
    record = records[0]
    data = probation_payload(db, record, True)
    reviews = []
    for item in data['reviews']:
        if item.get('status') != 'Completed':
            continue
        rating = item.get('performanceRating') if isinstance(item.get('performanceRating'), int) else None
        # Older reviews did not record their author: the reporting manager's name marks theirs, the rest came from HR.
        by = item.get('by') or ('manager' if item['reviewedBy'] and item['reviewedBy'] == data['reportingManager'] else 'hr')
        reviews.append({'id': item['id'], 'title': item['title'], 'date': item['date'], 'reviewedBy': item['reviewedBy'] or None,
            # Reviews used a 1-5 scale before the 1-10 scale; ratingScale tells them apart.
            'percent': round(rating * 100 / (item.get('ratingScale') or 5)) if rating else None, 'performanceRating': rating,
            'ratingScale': item.get('ratingScale') or 5, 'attendanceRating': item.get('attendanceRating'),
            'managerComments': item['managerComments'] if 'managerComments' in item else item['description'] if by == 'manager' else None,
            'hrComments': item['hrComments'] if 'hrComments' in item else item['description'] if by == 'hr' else None,
            'recommendation': item.get('recommendation'), 'recommendationReason': item.get('recommendationReason')})
    rated = [item['percent'] for item in reviews if item['percent'] is not None]
    overall = round(sum(rated) / len(rated)) if rated else None
    return {'name': data['name'], 'role': data['role'], 'reportingManager': data['reportingManager'], 'probationStart': data['probationStart'],
            'probationEnd': data['probationEnd'], 'endDate': record['probationEnd'].isoformat(), 'daysRemaining': data['daysRemaining'],
            'extended': bool(record['extensions']) or record['status'] == 'EXTENDED', 'timeline': data['timeline'],
            'overallPercent': overall, 'guide': outcome(overall), 'reviews': reviews,
            # Extension reasons HR chose to share with the employee.
            'hrNotes': [{'date': item['date'], 'note': item.get('note') or ''} for item in data['extensionHistory'] if item.get('notifyEmployee') and item.get('note')]}


@router.get('/probation-records/team')
def team_probations(user=Depends(staff), db=Depends(get_db)):
    """Open probations of the signed-in manager's direct reports, with the next review due."""
    own = linked_employee(db, user, required=False)
    if not own:
        return []
    send_reminders(db, user)
    tbl, people = table(db, 'ProbationRecord'), table(db, 'Employee')
    reports = select(people.c.id).where(people.c.reportsToEmployeeId == own['id'], people.c.id != own['id'])
    records = rows(db, 'ProbationRecord', tbl.c.employeeId.in_(reports) & tbl.c.status.in_(['ACTIVE_PROBATION', 'EXTENDED']), order=tbl.c.probationEnd)
    return output([team_item(db, record) for record in records if not termination_of(db, record)])


class ManagerReview(Input):
    title: Literal['Mid Review', 'Final Review']
    description: str = Field(min_length=3, max_length=500)
    performanceRating: int = Field(ge=1, le=10, strict=True)
    attendanceRating: Literal['Excellent', 'Good', 'Satisfactory', 'Needs Improvement', 'Poor']
    skills: list[str] = Field(min_length=1, max_length=20)
    recommendation: Literal['CONFIRM', 'EXTEND', 'TERMINATE']
    recommendationReason: str = Field(min_length=3, max_length=1000)


RECOMMENDS = {'CONFIRM': 'confirmation', 'EXTEND': 'an extension', 'TERMINATE': 'termination'}


@router.post('/probation-records/{id}/manager-review')
def manager_review(id: str, body: ManagerReview, user=Depends(staff), db=Depends(get_db)):
    """The reporting manager records the mid or final probation review; HR still makes the decision."""
    from app.core.notifications import notify_reviewers
    own = linked_employee(db, user)
    record, employee = team_record(db, own, id, lock=True)
    if record['status'] == 'CONFIRMED' or termination_of(db, record):
        raise HTTPException(409, 'This probation is already decided')
    if completed_review(record, body.title.split()[0].lower()):
        raise HTTPException(409, f'The {body.title.lower()} has already been submitted')
    skills = list(dict.fromkeys(item.strip()[:64] for item in body.skills if item.strip()))
    reviews = json_items(record['reviewsJson'])
    reviewer = full_name(own)
    reviews.append({'id': 'rev-' + uuid4().hex, 'title': body.title, 'date': now().date().isoformat(), 'status': 'Completed',
        'description': body.description.strip(), 'reviewedBy': reviewer, 'reviewerId': bridge_user(db, user)['id'],
        'by': 'manager', 'ratingScale': 10, 'recordedAt': now().isoformat() + 'Z', 'performanceRating': body.performanceRating, 'attendanceRating': body.attendanceRating,
        'skills': skills, 'recommendation': body.recommendation, 'recommendationReason': body.recommendationReason.strip(),
        'managerComments': body.description.strip(), 'hrComments': None})
    record = update(db, 'ProbationRecord', id, {'reviewsJson': reviews})
    notify_reviewers(db, user, f"{reviewer} submitted the {body.title.lower()} for {full_name(employee)} and recommends {RECOMMENDS[body.recommendation]}.",
                     f'/HRMS/Admin/EmployeeManagement/probation-management/{id}')
    return output(team_item(db, record))


def already_sent(db, user_id, message):
    from app.core.models import Notification
    return db.scalar(select(Notification.id).where(Notification.user_id == user_id, Notification.message == message[:250]).limit(1)) is not None


def send_reminders(db, actor):
    """Remind managers of due mid/final reviews and HR of probations ending (30/15/7 days, per the settings), each once."""
    from app.core.access import account_roles
    from app.core.business_time import company_today
    from app.core.models import User
    from app.core.notifications import deliver
    from app.modules.offboarding.service import linked_account
    tbl = table(db, 'ProbationRecord')
    settings, today = policy(db), company_today(db)
    windows = sorted(days for days, key in ((30, 'reminder30Enabled'), (15, 'reminder15Enabled'), (7, 'reminder7Enabled')) if settings.get(key))
    hr_ids = [person.id for person in db.scalars(select(User).where(User.customer_id == actor.customer_id, User.active.is_(True)))
              if not account_roles(person).isdisjoint(('admin', 'hr'))]

    def send(user_id, message, href):
        if user_id and not already_sent(db, user_id, message):
            deliver(db, actor, user_id, message, href)

    for record in rows(db, 'ProbationRecord', tbl.c.status.in_(['ACTIVE_PROBATION', 'EXTENDED'])):
        if termination_of(db, record):
            continue
        employee = find(db, 'Employee', record['employeeId'])
        who, end = full_name(employee), record['probationEnd']
        manager = find(db, 'Employee', employee['reportsToEmployeeId'], required=False) if employee['reportsToEmployeeId'] else None
        account = linked_account(db, manager, actor.customer_id) if manager else None
        for title, word, day in zip(('Mid Review', 'Final Review'), ('mid', 'final'), milestones(record)):
            if account and not completed_review(record, word) and (day - today).days <= 7:
                send(account.id, f"The {title.lower()} for {who}'s probation is due on {formatted(day)}. Submit it under Team approvals.",
                     '/HRMS/Employee/team-leave-approvals')
        left = (end - today).days
        crossed = [days for days in windows if left <= days]
        if left < 0:
            message = f"{who}'s probation ended on {formatted(end)} without a decision. Confirm, extend or terminate it."
        elif crossed:
            message = f"{who}'s probation ends on {formatted(end)} ({min(crossed)}-day reminder). Confirm, extend or terminate it."
        else:
            continue
        for user_id in hr_ids:
            send(user_id, message, f"/HRMS/Admin/EmployeeManagement/probation-management/{record['id']}")


def reminders_job(sessions, customer_id):
    """Scheduled run with a system actor (no signed-in user)."""
    from types import SimpleNamespace
    with sessions.begin() as db:
        send_reminders(db, SimpleNamespace(id=None, customer_id=customer_id))


@router.get('/probation-records/{id}')
def probation_record(id: str, user=Depends(admin), db=Depends(get_db)):
    return output(probation_payload(db, find(db, 'ProbationRecord', id), True))


class DecisionInput(Input):
    action: Literal['confirm', 'extend', 'add-review', 'terminate']
    lastWorkingDate: str | None = None
    noticeWaived: bool = False
    monthsAdded: int | None = Field(None, ge=1, le=6, strict=True)
    newProbationEnd: str | None = None
    note: str | None = Field(None, max_length=10000)
    notifyEmployee: bool = True
    title: str | None = Field(None, max_length=120)
    date: str | None = None
    status: Literal['Pending', 'Completed'] = 'Completed'
    description: str | None = Field(None, max_length=500)
    reviewedBy: str | None = Field(None, max_length=1000)
    performanceRating: int | None = Field(None, ge=1, le=10, strict=True)
    attendanceRating: Literal['Excellent', 'Good', 'Satisfactory', 'Needs Improvement', 'Poor'] | None = None
    skills: list[str] = Field(default_factory=list, max_length=100)
    recommendation: Literal['CONFIRM', 'EXTEND', 'TERMINATE'] | None = None
    hrComments: str | None = Field(None, max_length=2000)
    recommendationReason: str | None = Field(None, max_length=1000)


@router.patch('/probation-records/{id}')
def decide_probation(id: str, body: DecisionInput, user=Depends(admin), db=Depends(get_db)):
    record = find(db, 'ProbationRecord', id)
    find(db, 'Employee', record['employeeId'], lock=True)
    record = find(db, 'ProbationRecord', id, lock=True)
    own = linked_employee(db, user, required=False)
    if own and own['id'] == record['employeeId']:
        raise HTTPException(403, 'You cannot review or decide your own probation')
    if record['status'] == 'CONFIRMED':
        raise HTTPException(409, 'Confirmed probation is closed')
    if termination_of(db, record) and body.action != 'add-review':
        raise HTTPException(409, 'This probation is being terminated; reject that exit first to confirm or extend instead')
    if body.action == 'terminate':
        return terminate(db, user, record, body)
    if body.action == 'confirm':
        values = {'status': 'CONFIRMED', 'confirmedAt': now()}
    elif body.action == 'extend':
        if not body.monthsAdded or not body.note:
            raise HTTPException(422, 'Enter an extension of 1–6 months and its reason')
        limit = policy(db)['maxExtensions']
        if record['extensions'] >= limit:
            raise HTTPException(409, f'Probation can be extended at most {limit} time{"" if limit == 1 else "s"} (see Probation settings)')
        previous = record['probationEnd']
        if body.newProbationEnd:
            end = calendar_date(body.newProbationEnd)
        else:
            year, month = divmod(previous.year * 12 + previous.month - 1 + body.monthsAdded, 12)
            end = date(year, month + 1, min(previous.day, monthrange(year, month + 1)[1]))
        if end <= previous:
            raise HTTPException(422, 'New probation end must be after the current end date')
        events = json_items(record['extensionEventsJson'])
        events.append({'id': 'ext-' + uuid4().hex, 'date': now().date().isoformat(), 'monthsAdded': body.monthsAdded,
            'note': body.note, 'notifyEmployee': body.notifyEmployee, 'newEnd': end.isoformat(),
            'reviewerId': bridge_user(db, user)['id'], 'recordedAt': now().isoformat() + 'Z'})
        values = {'probationEnd': end, 'extensions': record['extensions'] + 1, 'status': 'EXTENDED', 'extensionEventsJson': events}
    else:
        skills = list(dict.fromkeys(item.strip() for item in body.skills if item.strip()))
        reason = (body.recommendationReason or '').strip()
        if not body.description or not body.performanceRating or not body.attendanceRating or not skills or any(len(item) > 64 for item in skills) or not body.recommendation:
            raise HTTPException(422, 'Provide comments, performance and attendance ratings, skills and a recommendation')
        if len(reason) < 3:
            raise HTTPException(422, 'Give the reason for the recommendation')
        day = calendar_date(body.date) if body.date else now().date()
        reviews = json_items(record['reviewsJson'])
        reviews.append({'id': 'rev-' + uuid4().hex, 'title': body.title or 'Manager Review', 'date': day.isoformat(), 'status': body.status,
            'description': body.description, 'reviewedBy': user.name or user.email, 'reviewerId': bridge_user(db, user)['id'],
            'by': 'hr', 'ratingScale': 10, 'recordedAt': now().isoformat() + 'Z', 'performanceRating': body.performanceRating, 'attendanceRating': body.attendanceRating,
            'skills': skills, 'recommendation': body.recommendation, 'recommendationReason': reason,
            'managerComments': body.description, 'hrComments': (body.hrComments or '').strip() or None})
        values = {'reviewsJson': reviews}
    return output(probation_payload(db, update(db, 'ProbationRecord', id, values), True))


def terminate(db, user, record, body):
    """Ending employment during probation opens an exit (type Probation Termination) that follows the normal exit
    path: approval by another HR person or an administrator, clearance and Full & Final settlement."""
    from app.core.business_time import company_today
    from app.modules.workforce.imported_exits import record_filing
    reason = (body.note or '').strip()
    if not reason or not body.lastWorkingDate:
        raise HTTPException(422, 'Enter the reason for termination and the last working day')
    today, last = company_today(db), calendar_date(body.lastWorkingDate)
    if last < today or (last == today and not body.noticeWaived):
        raise HTTPException(422, 'The last working day must be after today, or today when notice is waived')
    exits = table(db, 'ExitRequest')
    if db.scalar(select(exits.c.id).where(exits.c.employeeId == record['employeeId'], exits.c.isDraft.is_(False),
                                          exits.c.status.notin_(['REJECTED', 'COMPLETED'])).limit(1)):
        raise HTTPException(409, 'This employee already has an exit in progress')
    exit_row = insert(db, 'ExitRequest', {'employeeId': record['employeeId'], 'status': 'PENDING', 'exitType': TERMINATION,
        'resignationDate': today, 'lastWorkingDate': last, 'reason': reason, 'noticeWaived': body.noticeWaived,
        'policyAccepted': True, 'isDraft': False})
    record_filing(db, user, exit_row, filed_for_other=True)
    return output(probation_payload(db, find(db, 'ProbationRecord', record['id']), True))


class DepartmentDuration(Input):
    departmentId: str = Field(min_length=1, max_length=255)
    durationMonths: int = Field(ge=1, le=24, strict=True)


class WorkflowStep(Input):
    order: int = Field(ge=1, le=20, strict=True)
    roleKey: str = Field(min_length=1, max_length=100)
    label: str = Field(min_length=1, max_length=255)


class SettingsInput(Input):
    defaultDurationMonths: int = Field(ge=1, le=24, strict=True)
    maxExtensions: int = Field(ge=0, le=10, strict=True)
    fullTimeDurationMonths: int = Field(ge=1, le=24, strict=True)
    contractDurationMonths: int = Field(ge=1, le=24, strict=True)
    autoConfirmationEnabled: bool
    reminder30Enabled: bool
    reminder15Enabled: bool
    reminder7Enabled: bool
    departmentDurations: list[DepartmentDuration] = Field(default_factory=list, max_length=500)
    approvalWorkflow: list[WorkflowStep] = Field(min_length=1, max_length=20)


DEFAULTS = {'id': 'default', 'defaultDurationMonths': 6, 'maxExtensions': 2, 'fullTimeDurationMonths': 6, 'contractDurationMonths': 3,
    'autoConfirmationEnabled': False, 'reminder30Enabled': True, 'reminder15Enabled': True, 'reminder7Enabled': True, 'departmentDurations': [],
    'approvalWorkflow': [{'order': index + 1, 'roleKey': key, 'label': label} for index, (key, label) in enumerate([
        ('reporting_manager', 'Reporting Manager'), ('hr_manager', 'HR Manager'), ('department_head', 'Department Head')])]}


@router.get('/probation-settings')
def probation_settings(user=Depends(admin), db=Depends(get_db)):
    record = find(db, 'ProbationPolicySettings', 'default', required=False)
    return output(record or {**DEFAULTS, 'updatedAt': None})


@router.put('/probation-settings')
def save_probation_settings(body: SettingsInput, user=Depends(admin), db=Depends(get_db)):
    onboarding_lock(db)
    values = body.model_dump()
    if len({item.departmentId for item in body.departmentDurations}) != len(body.departmentDurations) or len({item.order for item in body.approvalWorkflow}) != len(body.approvalWorkflow):
        raise HTTPException(422, 'Department durations and approval step numbers must be unique')
    for item in body.departmentDurations:
        find(db, 'Department', item.departmentId)
    values['approvalWorkflow'].sort(key=lambda item: item['order'])
    record = find(db, 'ProbationPolicySettings', 'default', required=False)
    return output(update(db, 'ProbationPolicySettings', 'default', values) if record else insert(db, 'ProbationPolicySettings', {'id': 'default', **values}))
