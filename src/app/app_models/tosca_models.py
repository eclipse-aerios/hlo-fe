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
Pydantic models for validating input data and return objects
The ultimate task is to validate TOSCA yaml request payload for POST and PUT endpoints.
So we can know that incoming payload conforms to what is expected as an IoT deployment request
and we can map it to aerOS  knwoledge graph.

aerOS TOSCA example:
tosca_definitions_version: tosca_simple_yaml_1_3
description: TOSCA for app test
serviceOverlay: false
node_templates:
  web-gui:
    type: tosca.nodes.Container.Application
    requirements:
    - network:
        properties:
          ports:
            webgui:
              properties:
                protocol:
                - tcp
                source: 8000
          exposePorts: true
    - host:
        node_filter:
          capabilities:
          - host:
              properties:
                cpu_usage:
                  less_or_equal: 0.4
                cpu_arch:
                  equal: x64
                mem_size:
                  greater_or_equal: '1024'
                realtime:
                  equal: false
                energy_efficiency:
                  greater_or_equal: '0'
                green:
                  greater_or_equal: '0'
                domain_id:
                  equal: urn:ngsi-ld:Domain:ncsrd01
    artifacts:
      application_image:
        file: image_container:latest
        type: tosca.artifacts.Deployment.Image.Container.Docker
        repository: ghcr.io/some_user
        is_private: true
        username: some_user
        password: ghp_some_password
    interfaces:
      Standard:
        create:
          implementation: application_image
          inputs:
            cliArgs: []
            envVars:
            - NODE_ENV: production
            - SERVER_PORT: '8000'
            - MQTT_USERNAME: admin
            - MQTT_PASSWORD: some_password
            - MQTT_LINK: mqtt://mqtt:1883
            - DB_LINK: http://influxdb:8086
            - DB_USERNAME: db_user
            - DB_PASSWORD: projectPassword
            - DB_DATABASE: testing
            - GRAFANA_LINK: http://172.25.18.61:32300
    isJob: false
'''

from enum import Enum
import json
import re
from typing import List, Dict, Any, Union, Optional
from pydantic import BaseModel, Field, ValidationError, model_validator
import yaml
from app.utils.log import get_app_logger


class ServiceNotFound(BaseModel):
    '''
    Docstring
    '''
    detail: str = "Service not found"


class CPUComparisonOperator(BaseModel):
    """
        CPU requirment for now is that usage should be less than
    """
    less_or_equal: Union[float, None] = None


class CPUArchComparisonOperator(BaseModel):
    """
        CPU arch requirment, equal to str
    """
    equal: Union[str, None] = None


class MEMComparisonOperator(BaseModel):
    """
        RAM requirment for now is that available RAM should be more than
    """
    greater_or_equal: Union[str, None] = None


class EnergyEfficienyComparisonOperator(BaseModel):
    """
        Energy Efficiency requirment for now is that IE should have energy efficiency more than a %
    """
    greater_or_equal: Union[str, None] = None


class GreenComparisonOperator(BaseModel):
    """
        IE Green requirment for now is that IE should have green energy mix which us more than a %
    """
    greater_or_equal: Union[str, None] = None


class RTComparisonOperator(BaseModel):
    """
        Real Time requirment T/F
    """
    equal: Union[bool, None] = None


class CpuArch(str, Enum):
    '''
    Enumeration with possible cpu types
    '''
    x86_64 = "x86_64"
    arm64 = "arm64"
    arm32 = "arm32"


class Coordinates(BaseModel):
    '''
    IE coordinate requirements
    '''
    coordinates: List[List[float]]


class DomainIdOperator(BaseModel):
    """
        CPU arch requirment, equal to str
    """
    equal: Union[str, None] = None


class Property(BaseModel):
    '''
    IE capabilities
    '''
    cpu_usage: CPUComparisonOperator = Field(
        default_factory=CPUComparisonOperator)
    cpu_arch: CPUArchComparisonOperator = Field(
        default_factory=CPUArchComparisonOperator)
    mem_size: MEMComparisonOperator = Field(
        default_factory=MEMComparisonOperator)
    realtime: RTComparisonOperator = Field(
        default_factory=RTComparisonOperator)
    area: Coordinates = None
    energy_efficiency: EnergyEfficienyComparisonOperator = Field(
        default_factory=EnergyEfficienyComparisonOperator)
    green: GreenComparisonOperator = Field(
        default_factory=GreenComparisonOperator)
    domain_id: DomainIdOperator = Field(default_factory=DomainIdOperator)

    # @field_validator('mem_size')
    # def validate_mem_size(cls, v):
    #     if not v or "MB" not in v:
    #         raise ValueError("mem_size must be in MB and specified")
    #     mem_size_value = int(v.split(" ")[0])
    #     if mem_size_value < 2000:
    #         raise ValueError("mem_size must be greater or equal to 2000 MB")
    #     return v


class HostCapability(BaseModel):
    '''
    Host properties
    '''
    properties: Property


class NodeFilter(BaseModel):
    '''
    Node filter,
    How to filter continuum IE and select canditate list
    '''
    properties: Optional[Dict[str, List[str]]] = None
    capabilities: Optional[List[Dict[str, HostCapability]]] = None


class HostRequirement(BaseModel):
    '''
    capabilities of node
    '''
    # node_filter: Dict[str, List[Dict[str, HostCapability]]]
    node_filter: NodeFilter


class PortProperties(BaseModel):
    '''
    Workload port description
    '''
    protocol: List[str] = Field(...)
    source: int = Field(...)


class ExposedPort(BaseModel):
    '''
    Workload exposed network ports
    '''
    properties: PortProperties = Field(...)


class NetworkProperties(BaseModel):
    '''
    Dict of network requirments, name of port and protperty = [protocol, port] mapping
    '''
    ports: Dict[str, ExposedPort] = Field(...)
    exposePorts: Optional[bool]


class NetworkRequirement(BaseModel):
    '''
    Top level key of network requirments
    '''
    properties: NetworkProperties


class CustomRequirement(BaseModel):
    '''
    Define a custom requirement type that can be either a host or a network requirement  
    '''
    host: HostRequirement = None
    network: NetworkRequirement = None


# Repository forms supported by the SAFE-6G ServiceComponentHelm CRD.
HELM_REPOSITORY_PATTERN = re.compile(
    r"(?:https?://[a-zA-Z0-9.-]+(?::[0-9]+)?(?:/[a-zA-Z0-9._~/\-]*)?"
    r"|oci://[a-z0-9.-]+(?::[0-9]+)?/[a-z0-9]+(?:[._-][a-z0-9]+)*"
    r"(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*)"
)


class ArtifactModel(BaseModel):
    '''
    Artifact has a useer defined id and then a dict with the following keys:
    '''
    file: str
    type: str
    repository: str
    is_private: Optional[bool] = False
    username: Optional[str] = None
    password: Optional[str] = None

    @model_validator(mode="after")
    def validate_helm_artifact(self):
        if not is_helm_artifact(self):
            return self
        if not HELM_REPOSITORY_PATTERN.fullmatch(self.repository):
            raise ValueError("Helm repository must be a supported HTTP(S) or OCI URL without query or fragment")
        chart, separator, version = self.file.partition(":")
        if (not re.fullmatch(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?", chart)
                or "|" in self.file or any(c.isspace() for c in self.file)
                or (separator and (not version or ":" in version))):
            raise ValueError("Helm file must be chart or chart:version")
        if self.is_private and (not self.username or not self.password):
            raise ValueError("Private Helm repositories require username and password")
        return self


def is_helm_artifact(artifact: ArtifactModel) -> bool:
    """Use the SAFE-6G artifact discriminator, independent of host technology."""
    return "HelmChart" in artifact.type


def parse_helm_values(value) -> dict:
    """Accept an object or SAFE-6G JSON values, including JSON encoded twice."""
    if isinstance(value, str):
        value = json.loads(value)
        if isinstance(value, str):
            value = json.loads(value)
    if not isinstance(value, dict):
        raise ValueError("Helm VALUES must be a JSON object or dictionary")
    # Ensure dictionary input is JSON serializable before broker persistence.
    try:
        json.dumps(value, allow_nan=False)
    except TypeError as exc:
        raise ValueError("Helm VALUES must contain only JSON-compatible values") from exc
    return value


class NodeTemplate(BaseModel):
    '''
    Node template "tosca.nodes.Container.Application"
    '''
    type: str
    requirements: List[CustomRequirement]
    artifacts: Dict[str, ArtifactModel]
    interfaces: Dict[str, Any]
    isJob: Optional[bool] = False

    @model_validator(mode="after")
    def validate_helm_inputs(self):
        if not any(is_helm_artifact(a) for a in self.artifacts.values()):
            return self
        if len(self.artifacts) != 1:
            raise ValueError("A Helm component must define exactly one artifact")
        if self.isJob:
            raise ValueError("HLO isJob is not supported for Helm workloads")
        values_count = 0
        for interface in self.interfaces.values():
            if not isinstance(interface, dict):
                raise ValueError("Helm interfaces must contain create inputs")
            create = interface.get("create", {})
            if not isinstance(create, dict):
                raise ValueError("Helm create interface must be an object")
            inputs = create.get("inputs", {})
            if not isinstance(inputs, dict):
                raise ValueError("Helm create inputs must be an object")
            env_vars = inputs.get("envVars", [])
            if not isinstance(env_vars, list):
                raise ValueError("Helm envVars must be a list of mappings")
            for env in env_vars:
                if not isinstance(env, dict):
                    raise ValueError("Helm envVars entries must be mappings")
                if "VALUES" in env:
                    parse_helm_values(env["VALUES"])
                    values_count += 1
            if inputs.get("namespace") is not None:
                namespace = inputs["namespace"]
                if (not isinstance(namespace, str)
                        or not re.fullmatch(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?", namespace)):
                    raise ValueError("Helm namespace must be a DNS label of at most 63 characters")
            if inputs.get("timeout") is not None:
                timeout = inputs["timeout"]
                if isinstance(timeout, bool) or not str(timeout).isdigit() or int(timeout) <= 0:
                    raise ValueError("Helm timeout must be positive seconds")
        if values_count > 1:
            raise ValueError("Helm must define at most one VALUES entry")
        return self


class TOSCA(BaseModel):
    '''
    The TOSCA structure
    '''
    tosca_definitions_version: str
    description: str
    serviceOverlay: Optional[bool] = False
    node_templates: Dict[str, NodeTemplate]

    @model_validator(mode="after")
    def validate_helm_overlay(self):
        if self.serviceOverlay and any(
                is_helm_artifact(a) for node in self.node_templates.values()
                for a in node.artifacts.values()):
            raise ValueError("HLO-managed serviceOverlay is not supported for Helm workloads")
        return self


class HelmArtifactUpdate(BaseModel):
    """Supplied artifact fields in the SAFE-6G TOSCA update format."""
    model_config = {"extra": "forbid"}
    file: Optional[str] = None
    type: Optional[str] = None
    repository: Optional[str] = None
    is_private: Optional[bool] = None
    username: Optional[str] = None
    password: Optional[str] = None


class HelmNodeUpdate(BaseModel):
    """Partial node descriptor; omitted fields never acquire CREATE defaults."""
    model_config = {"extra": "forbid"}
    type: Optional[str] = None
    requirements: Optional[List[CustomRequirement]] = None
    artifacts: Optional[Dict[str, HelmArtifactUpdate]] = None
    interfaces: Optional[Dict[str, Any]] = None
    isJob: Optional[bool] = None


class HelmServiceUpdate(BaseModel):
    """Service descriptor containing only the existing nodes to update."""
    model_config = {"extra": "forbid"}
    tosca_definitions_version: str
    description: Optional[str] = None
    serviceOverlay: Optional[bool] = None
    node_templates: Dict[str, HelmNodeUpdate] = Field(min_length=1)


def validate_tosca_update(tosca_yaml: str, component: bool = False):
    """Validate a TOSCA service/node update, preserving explicit field presence."""
    data = yaml.safe_load(tosca_yaml)
    if not isinstance(data, dict):
        raise ValueError("A TOSCA update must be a YAML object")
    def reject_deletion(value):
        if isinstance(value, dict):
            if "to_delete" in value:
                raise ValueError("Field deletion through to_delete is not supported")
            for key, nested in value.items():
                # Chart values are opaque application configuration, not TOSCA
                # update directives; a chart may legitimately use this key.
                if key != "VALUES":
                    reject_deletion(nested)
        elif isinstance(value, list):
            for nested in value:
                reject_deletion(nested)
    reject_deletion(data)
    return (HelmNodeUpdate if component else HelmServiceUpdate)(**data)


def validate_tosca(tosca_yaml) -> TOSCA:
    '''
    Get Tosca yaml from REST endpoint.
    Load in yaml.
    Validate and cretae TOSCA typed pydantic model.
    Return TOSCA oject or None
    '''
    logger = get_app_logger()
    # Load yaml to json
    try:
        data = yaml.safe_load(tosca_yaml)
    except yaml.YAMLError as e:
        logger.error("Error while loading yaml: %s", str(e))
        return None
    # Validate and create Pydantic (typed) object
    try:
        tosca_obj = TOSCA(**data)
        return tosca_obj
    except ValidationError as e:
        logger.error('TOSCA validation error: %s', e.json())
        return None
    except Exception as e:
        logger.error('TOSCA execption: %s', str(e))
        return None


TOSCA_YAML_EXAMPLE = """
aerOS TOSCA example:
description: A test service for testing TOSCA generation
node_templates:
  auto-component:
    isJob: False
    artifacts:
      application_image:
        file: aeros-public/common-deployments/nginx:latest
        repository: registry.gitlab.aeros-project.eu
        type: tosca.artifacts.Deployment.Image.Container.Docker
    interfaces:
      Standard:
        create:
          implementation: application_image
          inputs:
            cliArgs:
            - -a: aa
            envVars:
            - URL: bb
    requirements:
    - network:
        properties:
          ports:
            port1:
              properties:
                protocol:
                - tcp
                source: 80
            port2:
              properties:
                protocol:
                - tcp
                source: 443
          exposePorts: True
    - host:
        node_filter:
          capabilities:
          - host:
              properties:
                cpu_arch:
                  equal: x64
                realtime:
                  equal: false
                cpu_usage:
                  less_or_equal: '0.4'
                mem_size:
                  greater_or_equal: '1'
                domain_id:
                  equal: urn:ngsi-ld:Domain:NCSRD
                energy_efficiency:
                  greater_or_equal: '0.5'
                green:
                    greater_or_equal: '0.5'
          properties: null
    type: tosca.nodes.Container.Application

  manual-sc:
    artifacts:
      application_image:
        file: mosquitto:latest
        repository: docker_hub
        type: tosca.artifacts.Deployment.Image.Container.Docker
    interfaces:
      Standard:
        create:
          implementation: application_image
          inputs:
            cliArgs:
            - -a: aa
            envVars:
            - AA: aa
    requirements:
    - network:
        properties:
          ports:
            port1:
              properties:
                protocol:
                - tcp
                source: 1883
          exposePorts: False
    - host:
        node_filter:
          capabilities: null
          properties:
            id: urn:ngsi-ld:InfrastructureElement:NCSRD:fac2b1a81a2e
    type: tosca.nodes.Container.Application
tosca_definitions_version: tosca_simple_yaml_1_3


"""

TOSCA_EXAMPLE = {
    "tosca_definitions_version": "tosca_simple_yaml_1_3",
    "description":
    "TOSCA simple container application with ports and hosts requirements",
    "node_templates": {
        "simple_application": {
            "type":
            "tosca.nodes.Container.Application",
            "requirements": [{
                "host": {
                    "node_filter": {
                        "capabilities": [{
                            "host": {
                                "properties": {
                                    "cpu_usage": {
                                        "greater_or_equal": 0.3
                                    },
                                    "cpu_arch": {
                                        "equal": "x86_64"
                                    },
                                    "mem_size": {
                                        "greater_or_equal": "2000 MB"
                                    },
                                    "realtime": {
                                        "equal": True
                                    },
                                    "area": {
                                        "coordinates": [
                                            [
                                                -0.3411743020092746,
                                                39.48103451588121
                                            ],
                                            [
                                                -0.3411743020092746,
                                                39.4103451588121
                                            ],
                                            [
                                                -0.3411743020092746,
                                                39.48103451588121
                                            ],
                                            [
                                                -0.3411743020092746,
                                                39.48103451588121
                                            ]
                                        ]
                                    }
                                }
                            }
                        }]
                    }
                }
            }, {
                "network": {
                    "properties": {
                        "ports": {
                            "exposedport1": {
                                "properties": {
                                    "protocol": ["udp"],
                                    "source": 1625
                                }
                            },
                            "exposedport2": {
                                "properties": {
                                    "protocol": ["udp", "tcp"],
                                    "source": 35
                                }
                            }
                        }
                    }
                }
            }],
            "artifacts": {
                "application_image": {
                    "file": "busybox",
                    "type":
                    "tosca.artifacts.Deployment.Image.Container.Docker",
                    "repository": "docker_hub"
                }
            },
            "interfaces": {
                "Standard": {
                    "create": {
                        "implementation": "application_image",
                        "inputs": {
                            "cliArgs": [{
                                "RTperiodicity": 123
                            }, {
                                "RTdeadline": 23
                            }],
                            "envVars": [{
                                "Var1": 22
                            }]
                        }
                    }
                }
            }
        }
    }
}
