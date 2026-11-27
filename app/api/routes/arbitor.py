from typing import Any

from fastapi import APIRouter, Request

from app.api.dependencies import (
    create_default_arbitor_container_manager,
    execute_action,
    get_or_init_state,
)
from app.core.logger import log


router = APIRouter(prefix="/arbitor", tags=["arbitor"])


@router.post("/start")
def start_arbitor_container(request: Request) -> dict[str, Any]:
    """Start the MongoDB Arbitor Docker container if it does not already exist/run."""
    log.info("Received request: POST /arbitor/start")
    manager = get_or_init_state(
        request, "arbitor_container_manager", create_default_arbitor_container_manager
    )
    return execute_action("start Arbitor container", manager.start_container)


@router.delete("")
def delete_arbitor_container(request: Request) -> dict[str, Any]:
    """Delete the MongoDB Arbitor Docker container if it exists."""
    log.info("Received request: DELETE /arbitor")
    manager = get_or_init_state(
        request, "arbitor_container_manager", create_default_arbitor_container_manager
    )
    return execute_action("delete Arbitor container", manager.delete_container)
