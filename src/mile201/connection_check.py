"""On-demand local capability checks. No external provider calls or account access."""
from collections.abc import Callable

from fastapi import APIRouter, HTTPException, Request

from mile201.account_access import AccountAccess
from mile201.device_auth import request_device_id
from mile201.life import LifeStore
from mile201.scheduler import SchedulerConfiguration

PATH = "/api/connections/check"
SERVICES = ("mail", "calendar", "telegram", "briefing")


def build_connection_router(
    modules: Callable[[], list[dict]], life: LifeStore, scheduler: SchedulerConfiguration,
    accounts: AccountAccess | None = None,
) -> APIRouter:
    router = APIRouter()

    @router.get(PATH)
    def check(request: Request) -> dict:
        if not request_device_id(request):
            raise HTTPException(403, "device_required")
        query = request.query_params
        service = query.get("service")
        if len(query.multi_items()) != 1 or service not in SERVICES:
            raise HTTPException(400, "choose_one_service")

        if accounts and service in ("mail", "calendar"):
            binding = accounts.binding(request_device_id(request), service)
            if binding:
                return {"service": service, "scope": "local_capabilities", "reason": "account_check_available",
                        "account_verified": False, "binding": binding}
        if service == "mail":
            reason = "mail_provider_missing"
        elif service == "calendar":
            reason = "internal_calendar_only" if life.reason_code is None else "calendar_module_missing"
        elif service == "telegram":
            present = any(row["id"] == "connectors" and row["enabled"] and row["status"] == "available"
                          for row in modules())
            reason = "delivery_setup_blocked" if present else "messaging_module_missing"
        elif scheduler.module_reason is not None:
            reason = "scheduler_module_missing"
        elif scheduler.routines is None or scheduler.routines.failed:
            reason = "schedule_execution_blocked"
        else:
            # Do not read schedules or task lists. The form checks agent and store before saving.
            reason = "briefing_template_available"
        return {"service": service, "scope": "local_capabilities", "reason": reason, "account_verified": False}

    return router
