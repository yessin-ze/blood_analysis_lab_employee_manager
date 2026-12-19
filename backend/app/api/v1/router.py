from fastapi import APIRouter

from app.api.v1 import absences, auth, compensation, schedules, staff, swaps

api_router = APIRouter()
api_router.include_router(auth.router)
api_router.include_router(staff.router)
api_router.include_router(absences.router)
api_router.include_router(schedules.router)
api_router.include_router(swaps.router)
api_router.include_router(compensation.router)