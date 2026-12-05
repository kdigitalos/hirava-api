from app.core.routing import APIRouter

from app.api.v1.health import router as health_router
from app.api.v1.reports import router as reports_router
from app.core.router import router as core_router
from app.core.invitations import router as invitations_router
from app.modules.organization.router import router as organization_router
from app.modules.recruiting.router import router as recruiting_router
from app.modules.recruiting.careers import router as careers_router
from app.modules.recruiting.job_import import router as job_import_router
from app.modules.interviews.router import router as interviews_router
from app.modules.offers.router import router as offers_router
from app.modules.conversion.router import router as conversion_router
from app.modules.workforce.router import router as workforce_router
from app.modules.workforce.profile import router as profile_router
from app.modules.leave.router import router as leave_router
from app.modules.hr_service.router import router as hr_service_router
from app.modules.performance.router import router as performance_router
from app.modules.learning.router import router as learning_router
from app.modules.claims.router import router as claims_router
from app.modules.improvement.router import router as improvement_router
from app.modules.rms_offers.router import public as offer_links_router, router as candidate_offers_router
from app.modules.tax.router import router as tax_router
from app.modules.interview_booking.router import public as booking_links_router, router as interview_invites_router

api_router = APIRouter()
api_router.include_router(health_router)
api_router.include_router(invitations_router)
api_router.include_router(job_import_router)
for router in (core_router, organization_router, recruiting_router, interviews_router, offers_router,
               conversion_router, workforce_router, leave_router, hr_service_router, performance_router,
               learning_router, reports_router, careers_router, profile_router, claims_router, improvement_router,
               candidate_offers_router, offer_links_router, tax_router, interview_invites_router, booking_links_router):
    api_router.include_router(router)
