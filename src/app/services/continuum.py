# Copyright (c) 2024 Contributors to the Eclipse Foundation
#
# See the NOTICE file(s) distributed with this work for additional
# information regarding copyright ownership.
#
# This program and the accompanying materials are made available under
# the terms of the Apache License, Version 2.0, which is available at
# https://www.apache.org/licenses/LICENSE-2.0
#
# SPDX-License-Identifier: Apache-2.0

'''
 Docstring
'''
import re
from typing import List, Dict, Tuple
from app.api_clients.cb_client import CBClient
import app.app_models.aeros_continuum as aeros_C
from app.app_models.aeros_continuum import ServiceComponentStatusEnum as status
from app.app_models.aeros_continuum import ServiceActionTypeEnum
from app.utils import errors

# -------------------------
# Small helpers / guardrails
# -------------------------
MAX_LIMIT = 200

HEX_PATTERN = re.compile(r'^[0-9a-fA-F]+$')


def validate_service_id(service_id: str) -> str:
    """
    Validate service id format:

        urn:ngsi-ld:Service:<hex>

    where <hex> is any hexadecimal string.
    """

    service_id = _nonempty(service_id, "service_id")

    prefix = "urn:ngsi-ld:Service:"

    if not service_id.startswith(prefix):
        raise ValueError(
            f"Invalid service_id '{service_id}'. Must start with '{prefix}'")

    hex_part = service_id[len(prefix):]

    if not HEX_PATTERN.fullmatch(hex_part):
        raise ValueError(
            f"Invalid service_id '{service_id}'. The suffix must be hexadecimal."
        )

    return service_id


def _nonempty(s: str, name: str) -> str:
    if not isinstance(s, str):
        raise TypeError(f"{name} must be a string")
    s = s.strip()
    if not s:
        raise ValueError(f"{name} must be non-empty")
    return s


def _cap_limit(limit: int) -> int:
    try:
        limit = int(limit)
    except Exception as e:
        raise ValueError("limit must be an integer") from e
    if limit < 1:
        raise ValueError("limit must be >= 1")
    return min(limit, MAX_LIMIT)


def _normalize_entity_id(entity_id: str) -> str:
    entity_id = _nonempty(entity_id, "entity_id")
    # Keep consistent with your delete() normalization.
    if not entity_id.startswith("urn:ngsi-ld:"):
        entity_id = f"urn:ngsi-ld:{entity_id}"
    return entity_id


def broker_ping():
    """
    Ping the broker to check if it's reachable.
    Returns True if the broker responds successfully, 
    Propagets exception if not reachable.
    """
    cb_client = CBClient()
    return cb_client.check_broker_is_reachable(timeout_s=1.5)


def check_service_exists(service_id: str) -> None:
    """
    Validate that the service exists.

    Raises:
        ResourceNotFoundError if service does not exist.
    """
    cb_client = CBClient()

    jsonld_params = {"format": "simplified"}

    service_json = cb_client.query_entity(
        entity_id=service_id,
        params=jsonld_params,
    )

    if service_json is None or service_json.get("type") is None:
        raise errors.ResourceNotFoundError(f"Service {service_id} not found")


def get_service_status(service_id: str):
    """
    Return a list of all components of a service with status
    :param service_id: id of service
    :return list of json objects
    [{
        "id": "urn:ngsi-ld:Service:1:Component:d8778501",
        "type": "ServiceComponent",
        "serviceComponentStatus": "urn:ngsi-ld:ServiceComponentStatus:Finished"
    }]
    """
    cb_client = CBClient()
    service_components_status_list = cb_client.query_entities(
        params={
            "type": "ServiceComponent",
            "attrs": "serviceComponentStatus",
            "q": f'service=="{service_id}"',
            "format": "simplified"
        })
    return service_components_status_list


def check_service_component_exists(service_id: str,
                                   service_component_id: str) -> bool:
    '''
    Check if service component exists
    :param  service_id: id of the service of which part is service component
    :param  service_component_id: id of the service component id
    :return True or False
    '''
    cb_client = CBClient()
    jsonld_params = {"format": "simplified", "q": f'service=="{service_id}"'}
    scomponent_json = cb_client.query_entity(entity_id=service_component_id,
                                             params=jsonld_params)
    if scomponent_json is not None and scomponent_json.get(
            'serviceComponentStatus') is not None:
        if scomponent_json.get('serviceComponentStatus') == status.RUNNING:
            return True
    return False


def set_service_component_status(scomponent_id, scomponent_status: str):
    """
        Set the status for a service component in CB
    """
    cb_client = CBClient()
    data = {
        "serviceComponentStatus": {
            "type": "Relationship",
            "object": scomponent_status
        }
    }
    return cb_client.patch_entity(entity_id=scomponent_id, upd_object=data)


def set_service_component_ie(service_id, scomponent_id, allocated_ie_id: str):
    """
        Update IE for Service Component
        Create relationship upon allocation
        Delete relationship upon deallocation
    """
    cb_client = CBClient()
    data = {
        "infrastructureElement": {
            "type": "Relationship",
            "object": allocated_ie_id
        }
    }
    cb_client.patch_entity(entity_id=scomponent_id, upd_object=data)


def get_service_component_status(service_component_id: str,
                                 service_id: str = ""):
    '''
    Check if service component exists
    :param  service_id: id of the service of which part is service component
    :param  service_component_id: id of the service component id
    :return ServiceComponentStatusEnum
    '''
    cb_client = CBClient()
    jsonld_params = {"format": "simplified"}
    scomponent_json = cb_client.query_entity(entity_id=service_component_id,
                                             params=jsonld_params)
    if scomponent_json is not None and scomponent_json.get(
            'serviceComponentStatus') is not None:
        return scomponent_json.get('serviceComponentStatus')
    return None


def get_service_components_list(entity_id: str) -> List[str]:
    """
        Get a list with all ids of service components of a service
    """
    cb_client = CBClient()
    scomponents_id_list = []
    service_components_list_json = cb_client.query_entities(
        params={
            "type": "ServiceComponent",
            "format": "simplified",
            "q": f'service=="{entity_id}"'
        })
    for scomponent in service_components_list_json:
        scomponents_id_list.append(scomponent.get('id'))
    return scomponents_id_list


def reset_service_component_starting(
        entity_id) -> List[aeros_C.ServiceComponent]:
    """
    Get service components from CB
    """
    cb_client = CBClient()

    service_components_list_json = cb_client.query_entities(
        params={
            "type": "ServiceComponent",
            "format": "simplified",
            "q": f'service=="{entity_id}"'
        })
    service_components_py = [
        aeros_C.ServiceComponent(**item)
        for item in service_components_list_json
    ]
    for scomponent in service_components_py:
        if scomponent.serviceComponentStatus in [
                status.FAILED, status.FINISHED
        ]:
            set_service_component_status(scomponent_id=scomponent.id,
                                         scomponent_status=status.STARTING)


def _delete_components(service_id):
    client = CBClient()
    components = []
    while True:
        page = client.query_entities(params={
            "type": "ServiceComponent", "format": "simplified",
            "q": f'service=="{service_id}"', "limit": MAX_LIMIT, "offset": len(components),
        })
        components.extend(page)
        if len(page) < MAX_LIMIT:
            return components


def plan_component_removal(service_id, force=False):
    """Validate a fresh, complete snapshot before returning any writes."""
    components = _delete_components(service_id)
    if any(sc["serviceComponentStatus"] == status.UPDATING for sc in components):
        raise errors.ConflictError(
            "Service has UPDATING components; retry deletion after the update completes")
    if not components and not force:
        raise errors.ConflictError("No service components found")

    changes = {}
    blocked = []
    for component in components:
        identity = component["id"]
        previous = component["serviceComponentStatus"]
        if previous == status.RUNNING or (force and previous in (status.FAILED, status.STARTING)):
            changes[identity] = previous
        elif not force and previous not in (status.FAILED, status.STARTING, status.REMOVING):
            blocked.append(f"{identity}={previous}")
    if blocked:
        raise errors.ConflictError("Some components are not deallocatable: " + ", ".join(blocked))
    return changes


class DeleteIntent:
    """Request-local record of component and service writes, in application order."""

    def __init__(self):
        self.applied = []
        self.unconfirmed = None

    def write(self, identity, previous, intended, read, write):
        entry = (identity, previous, intended, read, write)
        self.unconfirmed = entry
        self._persist(write, identity, intended)
        self.applied.append(entry)
        self.unconfirmed = None

    @staticmethod
    def _persist(write, identity, value):
        code = write(identity, value)
        if code != 204:
            raise errors.ServiceUnavailableError(f"Unconfirmed DELETE intent write for {identity} (HTTP {code})")

    def compensate(self):
        unresolved = []
        # Restore components before releasing the parent DESTROYING guard.
        entries = self.applied + ([self.unconfirmed] if self.unconfirmed else [])
        for identity, previous, intended, read, write in entries:
            try:
                current = read(identity)
                if current == previous:
                    continue
                if previous is None or current != intended or (intended == ServiceActionTypeEnum.DESTROYING and unresolved):
                    unresolved.append(identity)
                    continue
                self._persist(write, identity, previous)
            except Exception:
                unresolved.append(identity)
        return unresolved


def get_host_domain():
    """
    Get local domain id
    local=true in ngsi-ld returns domain tha is localy registred in Orion-ld,
    The only locally registered domain is ...local domain
    Returns:
      id of host domain
    """
    cb_client = CBClient()
    jsonld_params = 'type=Domain&format=simplified&local=true&attrs=publicUrl'
    jsonld_params = {
        "type": "Domain",
        "format": "simplified",
        "local": "true",
        "attrs": "publicUrl"
    }
    domain_json = cb_client.query_entities(params=jsonld_params)
    # We are confident about [0] because each domain has just one domain registered locally
    if domain_json:
        return domain_json[0].get("id")
    else:
        return None


def set_service_destroying(entity_id):
    """
    Set the action type destroying for service  in CB
    Used when delete API endpoint for service called
    Reset to None in Deployment Engine when delete request is handled.
    """
    cb_client = CBClient()
    data = {
        "actionType": {
            "type": "Property",
            "value": ServiceActionTypeEnum.DESTROYING
        }
    }
    cb_client.patch_entity(entity_id=entity_id, upd_object=data)


def set_service_deployed(entity_id):
    """
    Set the action type deployed for service  in CB
    """
    cb_client = CBClient()
    data = {
        "actionType": {
            "type": "Property",
            "value": ServiceActionTypeEnum.DEPLOYED
        }
    }
    cb_client.patch_entity(entity_id=entity_id, upd_object=data)


def reset_service_deploying(entity_id):
    """
    Set the action type deploying for service  in CB
    Used when delete API endpoint for start service 
      called for a service that is already in CB but in a stopped (finished) state
    Reset to None in Deployment Engine when delete request is handled.
    """
    cb_client = CBClient()
    data = {
        "actionType": {
            "type": "Property",
            "value": ServiceActionTypeEnum.DEPLOYING
        },
        "domainHandler": {
            "type": "Relationship",
            "object": get_host_domain()
        }
    }
    cb_client.patch_entity(entity_id=entity_id, upd_object=data)


def check_service_can_be_purged(service_id: str, force=False) -> bool:
    """
    Check if a service can be purged (deleted) from the system.
    A service can be purged if it is in a 'FINISHED' state and has no components.
    :param service_id: ID of the service to check
    :return: True if the service can be purged, False otherwise
    """
    cb_client = CBClient()
    jsonld_params = {"format": "simplified", "attrs": "actionType"}
    # Get the status of the service
    service_status = cb_client.query_entity(entity_id=service_id,
                                            params=jsonld_params)
    if service_status.get('actionType') in [
            ServiceActionTypeEnum.FINISHED, ServiceActionTypeEnum.HANDLED,
            ServiceActionTypeEnum.DESTROYING
    ]:
        return True
    if not force:
        return False
    else:
        return True  # If force is True, we allow purging regardless of status


def get_service_components_for_delete(entity_id: str) -> Dict[str, List[str]]:
    '''
    Get all service components, network ports and infrastructure element requirements
    for a given service entity.
    :param entity_id: ID of the service entity
    :return: Dictionary with lists of IDs for service components, network ports, 
        and infrastructure element requirements
    '''
    cb_client = CBClient()

    # Initialize result structure
    result = {
        "serviceComponentsIds": [],
        "networkPortsList": [],
        "InfrastructureElementRequirementsList": []
    }

    # Query all ServiceComponent entities for this service
    jspnld_params = {
        "type": "ServiceComponent",
        "format": "simplified",
        "q": f'service=="{entity_id}"'
    }
    service_components_list_json = cb_client.query_entities(
        params=jspnld_params)

    # Iterate and collect IDs
    for scomponent in service_components_list_json:
        sc_id = scomponent.get("id")
        if sc_id:
            result["serviceComponentsIds"].append(sc_id)

        # Collect infrastructureElementRequirements (if present)
        ie_req = scomponent.get("infrastructureElementRequirements")
        if ie_req:
            result["InfrastructureElementRequirementsList"].append(ie_req)

        # Collect networkPorts (if present)
        network_ports = scomponent.get("networkPorts", [])
        if isinstance(network_ports, list):
            result["networkPortsList"].extend(network_ports)

    return result


def delete_from_continuum_service_by_id(service_id):
    """
    Purge service and all its components from continuum
    :param service_id: id of the service to delete
    :return: None
    """
    cb_client = CBClient()

    # Get all related IDs
    summary = get_service_components_for_delete(service_id)

    # Delete the main service entity
    cb_client.delete_entity(entity_id=service_id)

    # Delete all NetworkPort entities
    for port_id in summary.get("networkPortsList", []):
        cb_client.delete_entity(entity_id=port_id)

    # Delete all InfrastructureElementRequirements entities
    for ie_req_id in summary.get("InfrastructureElementRequirementsList", []):
        cb_client.delete_entity(entity_id=ie_req_id)

    # Delete all ServiceComponent entities
    for component_id in summary.get("serviceComponentsIds", []):
        cb_client.delete_entity(entity_id=component_id)


def set_all_service_components_failed(service_id: str) -> None:
    '''
    Set all service components of a service to failed status in CB
    
    :param service_id: The service ID for which all components should be set to failed
    :type service_id: str
    '''
    for scomponent_id in get_service_components_list(service_id):
        set_service_component_status(scomponent_id=scomponent_id,
                                     scomponent_status=status.FAILED)


def set_service_action_type(service_id: str, action_type: str) -> int:
    '''
    Set the action type of a service in CB
    
    :param service_id: The service ID for which the action type should be set
    :type service_id: str
    :param action_type: The action type to set (e.g., 'DEPLOYING', 'DESTROYING', 'FINISHED')
    :type action_type: str
    '''
    cb_client = CBClient()
    data = {
        "actionType": {
            "type": "Property",
            "value": action_type,
        }
    }
    return cb_client.patch_entity(entity_id=service_id, upd_object=data)


def set_service_failed(service_id: str) -> None:
    """
    Mark a service as failed:
    - set all its service components to FAILED
    - set the service actionType to FINISHED

    This is used as a rollback when service allocation fails.
    """
    set_all_service_components_failed(service_id)
    set_service_action_type(service_id, ServiceActionTypeEnum.FINISHED)


def is_service_running(service_id: str) -> bool:
    """
    Assumption: a service is considered running if any of its components
    is in RUNNING or STARTING state.
    """
    components = get_service_status(service_id)

    for comp in components:
        comp_status = comp.get("serviceComponentStatus")
        if comp_status in (status.RUNNING, status.STARTING):
            return True

    return False


def get_service_action_type(service_id: str) -> str | None:
    '''
    Get service overall status (action type) from CB
    
    :param service_id: service queried
    :type service_id: str
    :return: action type of the service (e.g., 'DEPLOYING', 'DESTROYING', 'FINISHED') 
                or None if not found
    :rtype: str | None
    '''
    cb_client = CBClient()
    jsonld_params = {"format": "simplified", "attrs": "actionType"}
    service_json = cb_client.query_entity(
        entity_id=service_id,
        params=jsonld_params,
    )
    if not service_json:
        return None
    return service_json.get("actionType")


def can_deallocate_service(service_id: str,
                           force: bool = False) -> Tuple[bool, str]:
    """
    Check if a service can be deallocated.

    Two-level gating:
      1) Service-level lifecycle gate via actionType
      2) Component-level operational gate via component statuses

    force=True overrides most checks, but never an in-progress update.

    Returns:
        (allowed: bool, reason: str)
    """

    try:
        action = get_service_action_type(service_id)
    except Exception:
        return False, "Failed reading service lifecycle state"

    # This guard also applies to forced and otherwise idempotent DELETEs.
    # Read component states before any deletion-state mutation or early return.
    try:
        components = _delete_components(service_id)
    except Exception:
        return False, "Failed reading service component states"

    if any(c.get("serviceComponentStatus") == status.UPDATING
           for c in components or []):
        return False, "Service has UPDATING components; retry deletion after the update completes"

    # -------------------------------------------------
    # 1) Idempotency: already destroying
    # -------------------------------------------------
    if action == ServiceActionTypeEnum.DESTROYING:
        return True, "Service already destroying (idempotent deallocate)"

    # -------------------------------------------------
    # 2) Already finalized lifecycle
    # -------------------------------------------------
    if action in (ServiceActionTypeEnum.FINISHED,
                  ServiceActionTypeEnum.HANDLED) and not force:
        return False, f"Service actionType={action}; deallocation not applicable (use force)"

    # -------------------------------------------------
    # 3) Component-level operational gate
    # -------------------------------------------------
    # We consider "running-like" states valid for deallocation trigger
    is_running_like = any(
        c.get("serviceComponentStatus") in (status.RUNNING, status.STARTING,
                                            status.OVERLOAD)
        for c in components or [])

    if not is_running_like and not force:
        return False, "Service is not running; deallocation not applicable (use force)"

    return True, "OK"
