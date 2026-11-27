from typing import Any

from fastapi import APIRouter, Body, Request

from app.api.dependencies import (
    create_default_mongo_container_manager,
    create_default_mongo_replica_set_manager,
    execute_action,
    get_or_init_state,
)
from app.core.logger import log
from app.managers.replica_set import ReplicaSetAddMembersRequest, ReplicaSetInitRequest


router = APIRouter(prefix="/mongo", tags=["mongo"])


@router.post("/start")
def start_mongo_container(request: Request) -> dict[str, Any]:
    """Start the MongoDB Docker container if it does not already exist/run."""
    log.info("Received request: POST /mongo/start")
    manager = get_or_init_state(
        request, "mongo_container_manager", create_default_mongo_container_manager
    )
    return execute_action("start Mongo container", manager.start_container)


@router.delete("")
def delete_mongo_container(request: Request) -> dict[str, Any]:
    """Delete the MongoDB Docker container if it exists."""
    log.info("Received request: DELETE /mongo")
    manager = get_or_init_state(
        request, "mongo_container_manager", create_default_mongo_container_manager
    )
    return execute_action("delete Mongo container", manager.delete_container)


@router.post("/replica-set")
def init_mongo_replica_set(
    request: Request,
    payload: ReplicaSetInitRequest | None = Body(default=None),
) -> dict[str, Any]:
    """Initialize the MongoDB replica set with this node only."""
    log.info("Received request: POST /mongo/replica-set")
    manager = get_or_init_state(
        request, "mongo_replica_set_manager", create_default_mongo_replica_set_manager
    )
    rs_name = payload.rs_name if payload is not None else None
    host = payload.host if payload is not None else None
    return execute_action(
        "initialize MongoDB replica set",
        lambda: manager.initiate(rs_name=rs_name, host=host),
    )


@router.post("/replica-set/members")
def add_mongo_replica_set_members(
    request: Request,
    payload: ReplicaSetAddMembersRequest | None = Body(default=None),
) -> dict[str, Any]:
    """Add the secondary MongoDB node and arbitor to the replica set."""
    log.info("Received request: POST /mongo/replica-set/members")
    manager = get_or_init_state(
        request, "mongo_replica_set_manager", create_default_mongo_replica_set_manager
    )
    members = payload.members if payload is not None else None
    return execute_action(
        "add MongoDB replica set members",
        lambda: manager.add_members(members=members),
    )
