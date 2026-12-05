"""Effective responsibilities of an account.

An account has one primary role plus optional assigned roles (admin, hr, recruiter, finance, payroll_manager). Staff
accounts also gain responsibilities from data rather than configuration:

* employee    - linked to an employee record, so self-service works for every staff member;
* manager     - someone in the employee directory reports to them;
* interviewer - assigned to at least one interview or interview panel;
* clearance   - named as an exit clearance owner for a department (IT, Admin, Finance or HR).

`current_user` resolves these once per request; checks use `has_role` instead of the primary role.
"""
from sqlalchemy import exists, or_, select
from sqlalchemy.exc import SQLAlchemyError

ASSIGNABLE = ("admin", "hr", "recruiter", "finance", "payroll_manager")


def account_roles(account) -> set[str]:
    """Configured roles only; used for other accounts, where data-derived roles are not needed."""
    return {account.role, *(role for role in (getattr(account, "extra_roles", None) or []) if role in ASSIGNABLE)}


def roles_of(user) -> frozenset[str]:
    resolved = getattr(user, "effective_roles", None)
    return resolved if resolved is not None else frozenset(account_roles(user))


def has_role(user, *roles) -> bool:
    return not roles_of(user).isdisjoint(roles)


def is_staff(account) -> bool:
    return account.active and account.role != "candidate"


def _imported_employee_roles(db, user) -> set[str]:
    from app.data.imported import table
    employee, bridge = table(db, "Employee"), table(db, "User")
    subject = user.auth_subject or f"local|{user.id}"
    try:
        # A missing retained directory (for example a fresh database) must not block sign-in.
        with db.begin_nested():
            own = db.scalar(select(employee.c.id).join(bridge, employee.c.userId == bridge.c.id)
                            .where(bridge.c.auth0Sub == subject))
            if own is None:
                return set()
            reports = db.scalar(select(exists().where(employee.c.reportsToEmployeeId == own,
                                                      employee.c.status != "TERMINATED")))
    except SQLAlchemyError:
        return set()
    return {"employee", "manager"} if reports else {"employee"}


def resolve_roles(db, user) -> frozenset[str]:
    roles = account_roles(user)
    if user.role != "candidate":
        from app.agents.models import InterviewPanelFeedback
        from app.modules.interviews.models import Interview
        if db.scalar(select(or_(exists().where(Interview.interviewer_id == user.id),
                                exists().where(InterviewPanelFeedback.reviewer_id == user.id)))):
            roles.add("interviewer")
        roles |= _imported_employee_roles(db, user)
        from app.modules.offboarding.models import ClearanceOwner
        if db.scalar(select(exists().where(ClearanceOwner.user_id == user.id, ClearanceOwner.customer_id == user.customer_id))):
            roles.add("clearance")
    return frozenset(roles)


def legacy_role(user) -> str:
    """Single role stored on the retained directory bridge (ADMIN, HR, MANAGER or EMPLOYEE)."""
    roles = roles_of(user)
    return next((legacy for role, legacy in (("admin", "ADMIN"), ("hr", "HR"), ("manager", "MANAGER")) if role in roles), "EMPLOYEE")
