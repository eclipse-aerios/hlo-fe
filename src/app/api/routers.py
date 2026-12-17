# Copyright 2024 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

'''
  HLO-FE endpoints
  aerOS REST API for aerOS Service LCM
  OpenAPI: https://aeros-public.pages.aeros-project.eu/openapis/#/hlo_fe
'''
from asyncio import to_thread
from typing import Any
from fastapi import HTTPException, APIRouter, Body, BackgroundTasks, Query
from fastapi.responses import JSONResponse
from app.app_models.tosca_models import ServiceNotFound, validate_tosca,\
    TOSCA_YAML_EXAMPLE, TOSCA_EXAMPLE
from app.api_clients import nats_client
from app.services import continuum
from app.utils.log import get_app_logger
from app.utils import errors
from app.app_models.aeros_continuum import ServiceComponentStatusEnum, ServiceStatusResponse
import app.services.aerOS_contrinuum_generator as aeros_json_generator
import app.services.aeros_ngsild as aeros_ngsild
from app.app_models.aeros_continuum import ServiceActionTypeEnum, ServiceComponentStatus

logger = get_app_logger()

router = APIRouter()


@router.get("/hlo_fe/services/{service_id}",
            response_model=list[ServiceStatusResponse],
            responses={
                200: {
                    "description": "Success"
                },
                404: {
                    "model": ServiceNotFound,
                    "description": "Bad Request"
                }
            })
async def get_service_status(service_id):
    '''
    Get service status.
    Response: List of service components status
    '''
    try:
        continuum.check_service_exists(service_id=service_id)
        return continuum.get_service_status(service_id=service_id)
    except errors.aeriosError as ex:
        if isinstance(ex, errors.ResourceNotFoundError):
            raise HTTPException(
                status_code=404,
                detail=f"Service with ID {service_id} not found") from ex
        raise HTTPException(status_code=_http_status_for_app_error(ex),
                            detail=str(ex)) from ex


# ----------------------------
# Error → HTTP mapping
# ----------------------------


def _http_status_for_app_error(err: "errors.aeriosError") -> int:
    if isinstance(err, errors.InvalidArgumentError):
        return 400
    if isinstance(err, errors.UnauthenticatedError):
        return 401
    if isinstance(err, errors.PermissionDeniedError):
        return 403
    if isinstance(err, errors.ResourceNotFoundError):
        return 404
    if isinstance(err, errors.ConflictError):
        return 409
    if isinstance(err, errors.ServiceUnavailableError):
        return 503
    return 500


def _is_in_progress_status(status: str) -> bool:
    return status in {
        ServiceComponentStatusEnum.RUNNING,
        ServiceComponentStatusEnum.STARTING,
        ServiceComponentStatusEnum.MIGRATING,
        ServiceComponentStatusEnum.LOCATING,
        ServiceComponentStatusEnum.REMOVING,
    }


# ----------------------------
# Rollback
# ----------------------------


def _rollback_failed(service_id: str) -> None:
    """
    Best-effort rollback:
      - set all service components to FAILED
      - set service actionType to FINISHED (per your implementation)
    """
    try:
        continuum.set_service_failed(service_id)
    except errors.aeriosError as ex:
        logger.error(
            "Rollback failed while marking service %s as FAILED with error: %s",
            service_id, _http_status_for_app_error(ex))


# ----------------------------
# POST Background worker
# ----------------------------


def run_allocate_service(service_id: str, tosca_obj: Any) -> None:
    """
    Async pipeline executed after returning 202:
      1) Generate NGSI-LD entities
      2) Push to Orion-LD
      3) Publish NATS message (ESSENTIAL)
    On any failure: rollback to FAILED.
    """
    logger.info("Starting allocation pipeline for service %s", service_id)
    try:
        # (a) Generate entities
        aeros = aeros_json_generator.AerOSContinuumEnitiesGenerator(
            service_id=service_id,
            tosca_obj=tosca_obj,
        )
        json_entities = aeros.run()
        if not json_entities:
            raise errors.ConflictError(
                "Entity generation produced no entities")

        # (b) Push to broker
        aeros_json_ld = aeros_ngsild.AerosNgsild(json_entities)
        created_all_entities = aeros_json_ld.run()
        if not created_all_entities:
            raise errors.ServiceUnavailableError(
                "Failed to create all entities in broker")
        logger.info("Entities created for service %s", service_id)

        # (c) NATS (essential)
        nats_client.produce_message(service_id=service_id)
        logger.info("Allocation pipeline started for service %s", service_id)

    except errors.aeriosError as ex:
        logger.error("Allocation failed for service %s (app error): %s",
                     service_id, ex)
        _rollback_failed(service_id)
        return

    except Exception as ex:
        logger.error("Allocation failed for service %s (unexpected): %s",
                     service_id, ex)
        _rollback_failed(service_id)
        return


# ----------------------------
# POST endpoint
# ----------------------------


@router.post(
    "/hlo_fe/services/{service_id}",
    responses={
        202: {
            "description":
            "Service allocation initiated (async). Poll Location for service component status.",
            "headers": {
                "Location": {
                    "description": "URL to retrieve service components status",
                    "schema": {
                        "type": "string",
                        "format": "uri"
                    },
                },
                "Retry-After": {
                    "description": "Suggested polling interval (seconds)",
                    "schema": {
                        "type": "integer",
                        "example": 2
                    },
                },
            },
        },
        400: {
            "description": "Invalid Service Parameters"
        },
        401: {
            "description": "Unauthorized"
        },
        403: {
            "description": "Forbidden"
        },
        409: {
            "description": "Allocation already in progress or running"
        },
        503: {
            "description":
            "Upstream dependency unavailable (e.g., Orion-LD broker down)"
        },
        500: {
            "description": "Internal server error"
        },
    },
    openapi_extra={
        "requestBody": {
            "content": {
                "application/x-yaml": {
                    "example": TOSCA_YAML_EXAMPLE,
                }
            },
            "required": True,
        },
    },
)
async def allocate_service(
    background_tasks: BackgroundTasks,
    service_id: str,
    tosca_yaml: str = Body(...,
                           media_type="application/x-yaml",
                           examples=[TOSCA_EXAMPLE]),
):
    """
    Initiate service allocation across domains (asynchronous).
    The orchestration continues in the background; clients should poll the Location URL.
    """
    status_url = f"/hlo_fe/services/{service_id}"

    # 0) Validate service id is hex
    try:
        continuum.validate_service_id(service_id)
    except ValueError as ex:
        raise HTTPException(status_code=400, detail=str(ex)) from ex

    # 1) Validate request (sync)
    try:
        tosca_obj = validate_tosca(tosca_yaml=tosca_yaml)
    except errors.aeriosError as ex:
        raise HTTPException(status_code=_http_status_for_app_error(ex),
                            detail=str(ex)) from ex
    except Exception as ex:
        logger.error("TOSCA validation crashed for service %s", service_id)
        raise HTTPException(status_code=500,
                            detail="TOSCA validation error") from ex

    if not tosca_obj:
        raise HTTPException(status_code=400,
                            detail="Invalid Service Parameters")

    # 2) Idempotency / concurrency guard (sync)
    try:
        continuum.check_service_exists(service_id)
        statuses = continuum.get_service_status(service_id)
        if any(
                _is_in_progress_status(s.get("serviceComponentStatus"))
                for s in statuses):
            raise HTTPException(
                status_code=409,
                detail="Service allocation already in progress or running",
                headers={"Location": status_url},
            )
    except errors.aeriosError as ex:
        if isinstance(ex, errors.ResourceNotFoundError):
            # If service doesn't exist, that's expected for allocation, so continue.
            pass
        else:
            raise HTTPException(status_code=_http_status_for_app_error(ex),
                                detail=str(ex)) from ex
    except Exception as ex:
        logger.error("Idempotency guard crashed for service %s", service_id)
        raise HTTPException(status_code=500,
                            detail="Failed to check service state") from ex

    # 3) Broker health gate (sync): if broker is down, fail fast and do nothing.
    try:
        continuum.broker_ping()
    except errors.aeriosError as ex:
        raise HTTPException(status_code=_http_status_for_app_error(ex),
                            detail=str(ex)) from ex
    except Exception as ex:
        logger.error("Broker health check crashed for service %s", service_id)
        raise HTTPException(status_code=500,
                            detail="Broker health check error") from ex

    # 4) Enqueue async pipeline
    background_tasks.add_task(run_allocate_service, service_id, tosca_obj)

    # 5) 202 + headers for polling
    resp = JSONResponse(
        status_code=202,
        content={
            "serviceId": service_id,
            "status": "accepted",
            "message":
            "Allocation initiated. Poll the Location URL for service component status.",
            "url": status_url,
        },
    )
    resp.headers["Location"] = status_url
    resp.headers["Retry-After"] = "2"
    return resp


# ----------------------------
# PUT endpoint
# ----------------------------


@router.put(
    "/hlo_fe/services/{service_id}",
    responses={
        202: {
            "description":
            "Service re-allocation initiated (async). Poll Location for service component status.",
            "headers": {
                "Location": {
                    "description": "URL to retrieve service components status",
                    "schema": {
                        "type": "string",
                        "format": "uri"
                    },
                },
                "Retry-After": {
                    "description": "Suggested polling interval (seconds)",
                    "schema": {
                        "type": "integer",
                        "example": 2
                    },
                },
            },
        },
        404: {
            "description": "Service not found"
        },
        409: {
            "description": "Re-allocation already in progress or running"
        },
        503: {
            "description":
            "Upstream dependency unavailable (e.g., Orion-LD broker down)"
        },
        500: {
            "description": "Internal server error"
        },
    },
)
async def re_allocate(background_tasks: BackgroundTasks, service_id: str):
    """
    Re-allocate an existing service (asynchronous).
    The re-allocation continues in the background; clients should poll the Location URL.
    """
    status_url = f"/hlo_fe/services/{service_id}"

    # 0) Service must exist
    try:
        continuum.check_service_exists(service_id=service_id)
    except errors.aeriosError as ex:
        if isinstance(ex, errors.ResourceNotFoundError):
            raise HTTPException(
                status_code=404,
                detail=f"Service with ID {service_id} not found") from ex
        raise HTTPException(status_code=_http_status_for_app_error(ex),
                            detail=str(ex)) from ex
    except Exception as ex:
        logger.error("Service existence check crashed for %s", service_id)
        raise HTTPException(status_code=500,
                            detail="Failed to check service existence") from ex

    # 1) Concurrency guard (recommended)
    # If any component is in-progress, don't start another re-allocation.
    try:
        statuses = continuum.get_service_status(service_id=service_id)
        if any(
                _is_in_progress_status(s.get("serviceComponentStatus"))
                for s in statuses):
            raise HTTPException(
                status_code=409,
                detail="Service re-allocation already in progress or running",
                headers={"Location": status_url},
            )
    except errors.aeriosError as ex:
        raise HTTPException(status_code=_http_status_for_app_error(ex),
                            detail=str(ex)) from ex
    except Exception as ex:
        logger.error("Failed to evaluate service status for %s", service_id)
        raise HTTPException(status_code=500,
                            detail="Failed to read service status") from ex

    # 2) Broker health gate (sync): fail fast and do nothing
    try:
        continuum.broker_ping()
    except errors.aeriosError as ex:
        raise HTTPException(status_code=_http_status_for_app_error(ex),
                            detail=str(ex)) from ex
    except Exception as ex:
        logger.error("Broker health check crashed for service %s", service_id)
        raise HTTPException(status_code=500,
                            detail="Broker health check error") from ex

    # 3) Enqueue background re-allocation
    background_tasks.add_task(run_re_allocate_service, service_id=service_id)

    # 4) 202 + headers
    resp = JSONResponse(
        status_code=202,
        content={
            "serviceId": service_id,
            "status": "accepted",
            "message":
            "Service re-allocation initiated. Poll the Location URL for component status.",
            "url": status_url,
        },
    )
    resp.headers["Location"] = status_url
    resp.headers["Retry-After"] = "2"
    return resp


def run_re_allocate_service(service_id: str) -> None:
    """
    Background re-allocation worker.

    Policy:
      - NATS is essential: if NATS publish fails -> rollback FAILED.
      - If service is already RUNNING/STARTING -> noop (do not reset).
      - Otherwise reset component statuses and service deploying state, then publish NATS.
    """
    try:
        # Defensive: if service disappeared, rollback doesn't help much, but log and exit.
        continuum.check_service_exists(service_id=service_id)
    except errors.aeriosError as ex:
        if isinstance(ex, errors.ResourceNotFoundError):
            logger.error(
                "Service %s not found during re-allocation worker execution",
                service_id)
            return
    try:
        # If any component RUNNING/STARTING, noop
        for scomponent_id in continuum.get_service_components_list(service_id):
            st = continuum.get_service_component_status(
                service_component_id=scomponent_id)
            if st in {
                    ServiceComponentStatusEnum.RUNNING,
                    ServiceComponentStatusEnum.STARTING
            }:
                logger.info(
                    "Service Component %s already started/starting (%s); skipping re-allocation",
                    scomponent_id, st)
                return

        # Reset states (your existing logic)
        continuum.reset_service_component_starting(entity_id=service_id)
        continuum.reset_service_deploying(entity_id=service_id)

        # NATS publish (essential)
        nats_client.produce_message(service_id=service_id)
        logger.info("Re-allocation pipeline started for service %s",
                    service_id)

    except errors.aeriosError as ex:
        logger.error("Re-allocation failed for %s (app error): %s", service_id,
                     ex)
        _rollback_failed(service_id)
        return
    except Exception as ex:
        logger.error("Re-allocation failed for %s (unexpected): %s",
                     service_id, ex)
        _rollback_failed(service_id)
        return


# ----------------------------
# PATCH endpoint
# ----------------------------


@router.patch(
    "/hlo_fe/services/{service_id}",
    responses={
        200: {
            "description": "Success"
        },
        400: {
            "description": "Invalid Service Parameters"
        },
        404: {
            "model": ServiceNotFound,
            "description": "Bad Request"
        }
    },
    openapi_extra={
        "requestBody": {
            "content": {
                "application/x-yaml": {
                    "example": TOSCA_YAML_EXAMPLE
                }
            },
            "required": True,
        },
    },
)
async def change_service_allocation_paramters(service_id: str,
                                              tosca_yaml: str = Body(
                                                  ...,
                                                  examples=[TOSCA_YAML_EXAMPLE])):
    '''
    NOT READYET - needs proper implementation and integration in flow.
    Update service allocation parameters
    '''
    raise HTTPException(status_code=501, detail="Not implemented")


def revert_deallocate_intent(service_id: str) -> None:
    """
    Roll back deallocation *intent* after NATS failure.

    Goal:
      - if service actionType is DESTROYING: revert to DEPLOYED
      - revert only components currently REMOVING back to RUNNING
        (do not overwrite FAILED/OVERLOAD/etc.)

    Best-effort. Does not raise.
    """
    try:
        a = continuum.get_service_action_type(service_id)
    except errors.aeriosError as ex:
        logger.error(
            "Failed reading actionType for %s; skipping revert, error: %s",
            service_id, _http_status_for_app_error(ex))
        return

    if a != ServiceActionTypeEnum.DESTROYING:
        # Do not revert if we are not in deallocation intent
        return

    try:
        for scomponent_id in continuum.get_service_components_list(service_id):
            try:
                st = continuum.get_service_component_status(
                    service_component_id=scomponent_id)
            except errors.aeriosError as ex:
                logger.error(
                    "Failed reading component status for %s; error: %s",
                    scomponent_id, _http_status_for_app_error(ex))
                continue

            if st == ServiceComponentStatus.REMOVING:
                try:
                    continuum.set_service_component_status(
                        scomponent_id=scomponent_id,
                        scomponent_status=ServiceComponentStatus.RUNNING,
                    )
                except errors.aeriosError as ex:
                    logger.error("Failed reverting %s to RUNNING; error: %s",
                                 scomponent_id, _http_status_for_app_error(ex))
    except errors.aeriosError as ex:
        logger.error("Failed reverting component statuses for %s; error: %s",
                     service_id, _http_status_for_app_error(ex))

    try:
        continuum.set_service_deployed(service_id)
    except errors.aeriosError as ex:
        logger.error("Failed reverting service actionType for %s; error: %s",
                     service_id, _http_status_for_app_error(ex))


# -------------------------------------------------------------------
# DELETE endpoint (async orchestration trigger, polling via GET)
# -------------------------------------------------------------------


@router.delete(
    "/hlo_fe/services/{service_id}",
    responses={
        202: {
            "description":
            "Service deallocation initiated (async). Poll Location for status.",
            "headers": {
                "Location": {
                    "description": "URL to retrieve service components status",
                    "schema": {
                        "type": "string",
                        "format": "uri"
                    },
                },
                "Retry-After": {
                    "description": "Suggested polling interval (seconds)",
                    "schema": {
                        "type": "integer",
                        "example": 2
                    },
                },
            },
        },
        404: {
            "description": "Service not found"
        },
        409: {
            "description":
            "Conflict - Service cannot be deallocated in current state"
        },
        503: {
            "description": "Upstream dependency unavailable (broker/NATS)"
        },
        500: {
            "description": "Internal server error"
        },
    },
)
async def deallocate_service(service_id: str, force: bool = Query(False)):
    """
    Deallocate an existing service across domains (async).
    Clients should poll GET /hlo_fe/services/{service_id} (Location) for progress.
    """
    status_url = f"/hlo_fe/services/{service_id}"
    logger.info("Deallocate service id=%s force=%s", service_id, force)

    # 0) Broker health gate: fail fast, do nothing
    try:
        continuum.broker_ping()
    except errors.aeriosError as ex:
        raise HTTPException(status_code=_http_status_for_app_error(ex),
                            detail=str(ex)) from ex
    except Exception as ex:
        logger.error("Broker health check crashed for service %s", service_id)
        raise HTTPException(status_code=500,
                            detail="Broker health check error") from ex

    # 1) Service exists?
    try:
        continuum.check_service_exists(service_id=service_id)
    except errors.ResourceNotFoundError as ex:
        raise HTTPException(
            status_code=404,
            detail=f"Service with id {service_id} not found") from ex
    except errors.aeriosError as ex:
        raise HTTPException(status_code=_http_status_for_app_error(ex),
                            detail=str(ex)) from ex
    except Exception as ex:
        logger.error("Service existence check crashed for %s", service_id)
        raise HTTPException(status_code=500,
                            detail="Failed to check service existence") from ex

    # 2) Deallocation gate: can we deallocate this service in its current state?
    allowed, reason = continuum.can_deallocate_service(service_id, force=force)
    if not allowed:
        raise HTTPException(status_code=409, detail=reason)

    # If already DESTROYING, return 202 idempotently
    try:
        a = continuum.get_service_action_type(service_id)
        if a == ServiceActionTypeEnum.DESTROYING:
            resp = JSONResponse(
                status_code=202,
                content={
                    "serviceId": service_id,
                    "status": "accepted",
                    "message":
                    "Service already destroying (idempotent deallocate)",
                    "url": status_url,
                },
            )
            resp.headers["Location"] = status_url
            resp.headers["Retry-After"] = "2"
            return resp

    # 3) Mutate broker state to reflect deallocation intent
        ok, set_reason = continuum.set_service_components_removing(
            entity_id=service_id, force=force)
        if not ok and not force:
            raise HTTPException(status_code=409, detail=set_reason)

        # Set service actionType=DESTROYING so pollers see intent immediately
        continuum.set_service_destroying(service_id)
    except errors.aeriosError as ex:
        raise HTTPException(status_code=_http_status_for_app_error(ex),
                            detail=str(ex)) from ex
    except Exception as ex:
        logger.error("Failed to set deallocation intent for %s", service_id)
        raise HTTPException(status_code=500,
                            detail="Failed to initiate deallocation") from ex

    # 4) NATS is essential: if it fails, revert deallocation intent
    try:
        nats_client.produce_message(service_id=service_id)
    except errors.aeriosError as ex:
        logger.error(
            "NATS publish failed during deallocation for %s",
            service_id,
        )
        revert_deallocate_intent(service_id)
        raise HTTPException(
            status_code=503,
            detail=f"NATS failure, deallocation not initiated: {ex}",
        ) from ex
    except Exception as ex:
        logger.error(
            "Unexpected NATS publish failure during deallocation for %s",
            service_id,
        )
        revert_deallocate_intent(service_id)
        raise HTTPException(
            status_code=500,
            detail=f"Unexpected NATS error, deallocation not initiated: {ex}",
        ) from ex

    # 5) 202 + Location
    resp = JSONResponse(
        status_code=202,
        content={
            "serviceId": service_id,
            "status": "accepted",
            "message":
            "Service deallocation initiated. Poll the Location URL for component status.",
            "url": status_url,
        },
    )
    resp.headers["Location"] = status_url
    resp.headers["Retry-After"] = "2"
    return resp


# ----------------------------
# DELETE for purge endpoint
# ----------------------------


@router.delete(
    "/hlo_fe/services/{service_id}/purge",
    responses={
        200: {
            "description": "Service purged successfully"
        },
        409: {
            "description": "Service cannot be purged in current state"
        },
        404: {
            "description": "Service not found"
        },
        503: {
            "description": "Upstream dependency unavailable (broker down)"
        },
        500: {
            "description": "Failed to purge service"
        },
    },
)
async def purge_service(service_id: str, force: bool = Query(False)):
    """
    Purge a service and its components from the Continuum (blocking call).
    Returns 200 only after entities are deleted.
    """
    # 0) Broker health gate: fail fast
    try:
        # NOT NEEDED HERE
        # continuum.validate_service_id(service_id)
        pass
    except ValueError as ex:
        raise HTTPException(status_code=400, detail=str(ex)) from ex

    try:
        continuum.broker_ping()
    except errors.aeriosError as ex:
        raise HTTPException(status_code=_http_status_for_app_error(ex),
                            detail=str(ex)) from ex
    except Exception as ex:
        logger.error("Broker health check crashed for purge %s", service_id)
        raise HTTPException(status_code=500,
                            detail="Broker health check error") from ex

    try:
        # 1) Existence
        continuum.check_service_exists(service_id=service_id)
        # 2) Gate: can be purged?
        if not continuum.check_service_can_be_purged(service_id=service_id,
                                                     force=force):
            raise HTTPException(
                status_code=409,
                detail="Service cannot be purged. Ensure it has been stopped.",
            )
    except errors.aeriosError as ex:
        if isinstance(ex, errors.ResourceNotFoundError):
            raise HTTPException(
                status_code=404,
                detail=f"No service with ID {service_id} found.") from ex
        else:
            raise HTTPException(status_code=_http_status_for_app_error(ex),
                                detail=str(ex)) from ex

    # 3) Purge (run sync delete in thread)
    try:
        await to_thread(continuum.delete_from_continuum_service_by_id,
                        service_id)
        return JSONResponse(
            status_code=200,
            content={
                "message":
                f"Service '{service_id}' has been purged successfully."
            },
        )
    except errors.aeriosError as ex:
        # If delete_from_continuum_service_by_id uses your decorator/app errors
        raise HTTPException(status_code=_http_status_for_app_error(ex),
                            detail=str(ex)) from ex
    except Exception as ex:
        logger.error("Failed to purge service %s", service_id)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to purge service {service_id}: {str(ex)}",
        ) from ex
