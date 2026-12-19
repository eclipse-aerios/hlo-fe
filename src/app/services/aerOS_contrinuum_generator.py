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

"""
    Class that transforms TOSCA to aerOS JSON entities.
"""
import re
import uuid
from typing import List, Dict, Tuple, Optional
from app.app_models import tosca_models
import app.app_models.aeros_continuum as aeros_c
import app.services.continuum as c_utils
from app.utils.log import get_app_logger


def extract_number(text):
    """
        Get e.g. "2048 MB" and return 2048
    """
    match = re.search(r'\d+', text)
    if match:
        return int(match.group())
    return None


def adapt_service_component_name_to_k8s(raw: str) -> str:
    """
    Adapt a service component name to be compatible with Kubernetes naming conventions.
    Needed because aerOS service component names may contain characters not allowed in 
        Kubernetes resource names.
    Essential for LLO later in the deployment process.
    :param raw: The raw service component name
    :return: A valid Kubernetes resource name
    """
    return k8s_name(raw)


def k8s_name(raw: str) -> str:
    '''
    Convert a raw string into a valid Kubernetes object name
    following RFC 1123 DNS label rules.
    :param raw: The raw string to convert
    :type raw: str
    :return: A valid Kubernetes object name
    :rtype: str
    '''
    # Lowercase
    name = raw.lower()

    # Replace invalid characters with "-"
    # Allowed: lowercase letters, digits, and hyphen
    name = re.sub(r"[^a-z0-9-]", "-", name)

    # Collapse multiple "-" into one
    name = re.sub(r"-+", "-", name)

    # Strip non-alphanumeric characters from start and end
    name = re.sub(r"^[^a-z0-9]+", "", name)
    name = re.sub(r"[^a-z0-9]+$", "", name)

    # Enforce Kubernetes DNS label max length (63 chars)
    name = name[:63]

    # Ensure it still ends with an alphanumeric character after truncation
    name = re.sub(r"[^a-z0-9]+$", "", name)

    return name


ALLOWED_PROTOCOLS = {"TCP", "UDP", "SCTP"}
DEFAULT_PROTOCOL = "TCP"


def normalize_port_protocol(raw: str | None) -> str:
    '''
    Docstring for normalize_port_protocol
    
    :param raw: Protocol string to normalize (e.g., "tcp", "UDP", "sctp")
    :type raw: str | None
    :return: Normalized protocol string in uppercase if valid, otherwise default protocol
    :rtype: str
    '''
    p = (raw or "").strip().upper()
    if p in ALLOWED_PROTOCOLS:
        return p
    # if p:  # non-empty but invalid
    # logger.warning("Unknown port protocol '%s'; defaulting to %s", p, DEFAULT_PROTOCOL)
    return DEFAULT_PROTOCOL


class AerOSContinuumEnitiesGenerator:
    """
        Class genrates aerOS NGSILD entities from TOSCA
        FIXME: Needs beeter TOSCA typing and checks
    """

    def __init__(self, service_id, tosca_obj: tosca_models.TOSCA):
        self.logger = get_app_logger()
        self.ngsi_ld_entities: List[Dict] = []
        self.service_id = service_id
        self.tosca_obj = tosca_obj
        self.host_domain = c_utils.get_host_domain()
        self.expose_ports = False

    def get_scomponent_env_vars(self, env_vars: List,
                                container_type: str = "Docker") -> List[Dict]:
        '''
            Get service component container environment variables
        '''
        # FIXME : tooo many conventions, needs stronger typing
        # aerOS tosca interfaces has Standard, create,
        #   implementation with ref to artifact, inputs and then envVars
        scomponent_env_vars = []
        for env_var in env_vars:
            for key, value in env_var.items():
                if container_type == "HelmChart" and key == "VALUES":
                    value = tosca_models.parse_helm_values(value)
                else:
                    value = str(value)
                item = {'key': str(key), 'value': value}
                scomponent_env_vars.append(item)
        return scomponent_env_vars

    def get_scomponent_cli_args(self, cli_args: List) -> List[Dict]:
        '''
            Get service component container cli arguments
        '''
        # FIXME : tooo many conventions, needs stronger typing
        # aerOS tosca interfaces has Standard, create,
        #   implementation with ref to artifact, inputs and then cliArgs
        scomponent_cli_args = []
        for cli_arg in cli_args:
            for key, value in cli_arg.items():
                item = {'key': str(key), 'value': str(value)}
                scomponent_cli_args.append(item)
        return scomponent_cli_args

    def get_container_image_and_credentials(
        self, artifact: Dict[str, tosca_models.ArtifactModel]
    ) -> Tuple[str, Optional[str], Optional[str], Optional[bool]]:
        """
        Get container image, credentials, and is_private flag.

        Returns:
            (image: str, username: Optional[str], password: Optional[str], is_private: Optional[bool])
        """
        repo = ''
        username = None
        password = None
        is_private = None

        for _, item in artifact.items():
            image = item.file
            if item.repository and 'docker' not in item.repository:
                repo = item.repository

            # Pull explicitly defined values
            is_private = getattr(item, 'is_private', None)
            if is_private:
                username = getattr(item, 'username', None)
                password = getattr(item, 'password', None)

            full_image = f"{repo}/{image}" if repo else image
            return full_image, username, password, is_private

        return "", None, None, None

    def get_container_resource(self, artifacts):
        """Keep image conventions; Helm uses SAFE-6G's repository|chart:version."""
        for artifact in artifacts.values():
            if tosca_models.is_helm_artifact(artifact):
                username = artifact.username if artifact.is_private else None
                password = artifact.password if artifact.is_private else None
                return (f"{artifact.repository}|{artifact.file}", "HelmChart",
                        username, password, artifact.is_private)
            break
        image, username, password, private = self.get_container_image_and_credentials(artifacts)
        return image, "Docker", username, password, private

    @classmethod
    def update_native_component(cls, component_id, node, existing):
        """Prepare native image/env/CLI changes without mutating stored data.

        Workload and assigned-backend checks belong to the PATCH preflight.
        This merger deliberately does not apply CREATE defaults, reinterpret
        native VALUES as Helm data, or add an UPDATING status. An empty result
        means the effective native descriptor is unchanged.
        """
        if node.type is not None and node.type != "tosca.nodes.Container.Application":
            raise ValueError("Only container application nodes support native updates")
        for field in node.model_fields_set:
            if getattr(node, field) is None:
                raise ValueError(f"Field deletion is not supported: {field}")
        if existing.get("containerType") not in (None, "", "Docker"):
            raise ValueError("PATCH cannot convert Helm workloads to image workloads")
        for field in ("exposePorts", "isPrivate", "isJob"):
            value = existing.get(field)
            if value is not None and not isinstance(value, bool):
                raise ValueError("Invalid stored native runtime flag")
        if existing.get("isJob"):
            raise ValueError("Native Job updates are not supported")
        if "isJob" in node.model_fields_set or "requirements" in node.model_fields_set:
            raise ValueError("Native PATCH cannot modify jobs, networking or placement requirements")

        previous_env = existing.get("envVars")
        previous_env = [] if previous_env is None else previous_env
        previous_cli = existing.get("cliArgs")
        previous_cli = [] if previous_cli is None else previous_cli
        # A changed image also forwards stored env/CLI downstream. Reject
        # malformed persisted values even if this request omits those fields.
        cls._native_key_values(previous_env, environment=True)
        cls._native_key_values(previous_cli)

        changes = {}
        if node.artifacts is not None:
            if len(node.artifacts) != 1:
                raise ValueError("A native update must define exactly one artifact")
            supplied = next(iter(node.artifacts.values())).model_dump(exclude_unset=True)
            if set(supplied) - {"file", "type", "repository"}:
                raise ValueError("Native PATCH cannot modify registry credentials")
            if any(value is None or value == "" for value in supplied.values()):
                raise ValueError("Artifact field deletion is not supported")
            if "type" in supplied:
                if "HelmChart" in supplied["type"]:
                    raise ValueError("PATCH cannot convert image workloads to Helm workloads")
                if supplied["type"] != "tosca.artifacts.Deployment.Image.Container.Docker":
                    raise ValueError("Unsupported native image artifact type")
            if "repository" in supplied and "file" not in supplied:
                raise ValueError("Native repository changes require an explicit image file")
            if "file" in supplied:
                image = supplied["file"]
                repository = supplied.get("repository")
                if repository:
                    if (any(c.isspace() for c in repository) or "|" in repository
                            or "://" in repository or "\x00" in repository):
                        raise ValueError("Native repository must be an image registry or path")
                    # The established TOSCA default is a Docker Hub sentinel.
                    # A real registry containing 'docker' is still a registry;
                    # do not copy CREATE's substring-based omission here.
                    if repository != "docker_hub":
                        image = f"{repository.rstrip('/')}/{image.lstrip('/')}"
                cls._validate_native_image_reference(image)
                if image != existing.get("containerImage"):
                    changes["containerImage"] = image
                    if (existing.get("containerResource")
                            and existing["containerResource"] == existing.get("containerImage")):
                        changes["containerResource"] = image

        requested_env = {}
        requested_cli = None
        for interface in (node.interfaces or {}).values():
            if not isinstance(interface, dict) or set(interface) - {"create"}:
                raise ValueError("Native updates use the TOSCA create interface inputs")
            create = interface.get("create", {})
            if not isinstance(create, dict) or set(create) - {"implementation", "inputs"}:
                raise ValueError("Invalid native create interface")
            inputs = create.get("inputs", {})
            if not isinstance(inputs, dict) or set(inputs) - {"envVars", "cliArgs"}:
                raise ValueError("Unsupported native update inputs")
            if "envVars" in inputs:
                entries = inputs["envVars"]
                if (not isinstance(entries, list) or not entries
                        or any(not isinstance(entry, dict) or not entry for entry in entries)):
                    raise ValueError("Native envVars must be a nonempty list of mappings")
                for entry in entries:
                    for key, value in entry.items():
                        if not isinstance(key, str) or not key or "=" in key or "\x00" in key:
                            raise ValueError("Native environment names must be nonempty strings")
                        if value is None or not isinstance(value, (str, int, float, bool)):
                            raise ValueError("Native environment values must be strings or scalars")
                        if key in requested_env:
                            raise ValueError("Duplicate native environment entries are not supported")
                        requested_env[key] = str(value)
            if "cliArgs" in inputs:
                entries = inputs["cliArgs"]
                if (not isinstance(entries, list) or not entries
                        or any(not isinstance(entry, dict) or not entry for entry in entries)):
                    raise ValueError("Native cliArgs must be a nonempty list of mappings")
                if requested_cli is not None:
                    raise ValueError("Native CLI replacement may be supplied only once")
                requested_cli = []
                for entry in entries:
                    for key, value in entry.items():
                        if not isinstance(key, str) or not key or "\x00" in key:
                            raise ValueError("Native CLI argument names must be nonempty strings")
                        if value is None or not isinstance(value, (str, int, float, bool)):
                            raise ValueError("Native CLI argument values must be strings or scalars")
                        requested_cli.append({"key": key, "value": str(value)})

        if requested_env:
            # Update in place logically, retaining entry positions. Reordering a
            # same-valued variable must not fabricate a native update/no-op.
            env_vars = [dict(entry) for entry in previous_env]
            present = set()
            for entry in env_vars:
                key = entry["key"]
                present.add(key)
                if key in requested_env:
                    entry["value"] = requested_env[key]
            env_vars.extend({"key": key, "value": value}
                            for key, value in requested_env.items() if key not in present)
            if (cls._native_key_values(env_vars, environment=True)
                    != cls._native_key_values(previous_env, environment=True)):
                changes["envVars"] = env_vars

        if (requested_cli is not None
                and cls._native_key_values(requested_cli)
                != cls._native_key_values(previous_cli)):
            changes["cliArgs"] = requested_cli
        return changes

    @staticmethod
    def _native_key_values(entries, *, environment=False):
        """Compare the effective string representation used by native transport."""
        if (not isinstance(entries, list)
                or any(not isinstance(entry, dict)
                       or not isinstance(entry.get("key"), str) or not entry["key"]
                       or "\x00" in entry["key"] or (environment and "=" in entry["key"])
                       or (entry.get("value") is not None
                           and not isinstance(entry["value"], str))
                       for entry in entries)):
            raise ValueError("The stored native key/value configuration is invalid")
        return [(entry["key"], str(entry.get("value"))
                 if entry.get("value") is not None else "") for entry in entries]

    @staticmethod
    def _validate_native_image_reference(image):
        """Check reference structure without parsing Helm tags or doing IO."""
        error = "Native image must be a complete container image reference"
        if (not isinstance(image, str) or not image
                or not re.fullmatch(r"[A-Za-z0-9._+:/@\[\]-]+", image)
                or "://" in image or image.count("@") > 1):
            raise ValueError(error)
        name_tag, digest_separator, digest = image.partition("@")
        if digest_separator:
            algorithm, separator, encoded = digest.partition(":")
            if (not separator or not re.fullmatch(r"[a-z][a-z0-9_+.-]*", algorithm)
                    or not re.fullmatch(r"[a-fA-F0-9]{32,}", encoded)):
                raise ValueError(error)
            digest_lengths = {"sha256": 64, "sha384": 96, "sha512": 128}
            if algorithm in digest_lengths and len(encoded) != digest_lengths[algorithm]:
                raise ValueError(error)
        if name_tag.rfind(":") > name_tag.rfind("/"):
            name, tag = name_tag.rsplit(":", 1)
            if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", tag):
                raise ValueError(error)
        else:
            name = name_tag
        components = name.split("/")
        if not name or any(not component for component in components):
            raise ValueError(error)
        if (len(components) > 1 and ("." in components[0] or ":" in components[0]
                                    or components[0] == "localhost" or components[0].startswith("["))):
            registry = components.pop(0)
            if registry.startswith("["):
                import ipaddress
                host, bracket, suffix = registry[1:].partition("]")
                try:
                    ipaddress.IPv6Address(host)
                except ValueError as exc:
                    raise ValueError(error) from exc
                if not bracket or (suffix and not suffix.startswith(":")):
                    raise ValueError(error)
                port = suffix[1:] if suffix else None
            else:
                host, separator, port_value = registry.partition(":")
                if any(not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?", part)
                       for part in host.split(".")):
                    raise ValueError(error)
                port = port_value if separator else None
            if port is not None and (not port.isascii() or not port.isdigit()
                                     or not 1 <= int(port) <= 65535):
                raise ValueError(error)
        if (len(name) > 255 or not components
                or any(not re.fullmatch(r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*", component)
                       for component in components)):
            raise ValueError(error)
        return image

    @classmethod
    def update_helm_component(cls, component_id, node, existing,
                              persisted_requirements=None):
        """Merge the supported TOSCA update fields without changing placement.

        Unlike CREATE, omitted inputs and artifact credentials retain the stored
        descriptor. The complete merged Helm inputs use the CREATE validators.
        """
        if node.type is not None and node.type != "tosca.nodes.Container.Application":
            raise ValueError("Only container application nodes support Helm updates")
        for field in node.model_fields_set:
            if getattr(node, field) is None:
                raise ValueError(f"Field deletion is not supported: {field}")
        if node.isJob or existing.get("isJob"):
            raise ValueError("HLO isJob is not supported for Helm workloads")
        if node.requirements is not None:
            cls._validate_update_requirements(component_id, node.requirements,
                                              persisted_requirements, existing)

        reference = existing.get("containerResource") or existing.get("containerImage", "")
        repository, delimiter, chart = reference.partition("|")
        if not delimiter or not repository or not chart:
            raise ValueError("The stored Helm chart reference is invalid")
        artifact_data = dict(file=chart, repository=repository,
                             type="tosca.artifacts.Deployment.Image.Container.HelmChart",
                             is_private=bool(existing.get("isPrivate")),
                             username=existing.get("repoUsername"), password=existing.get("repoPassword"))
        changes = {}
        if node.artifacts is not None:
            if len(node.artifacts) != 1:
                raise ValueError("A Helm update must define exactly one artifact")
            supplied = next(iter(node.artifacts.values())).model_dump(exclude_unset=True)
            if not supplied:
                raise ValueError("A Helm artifact update must contain fields")
            if any(value is None or value == "" for value in supplied.values()):
                raise ValueError("Artifact field deletion is not supported")
            if existing.get("isPrivate") and supplied.get("is_private") is False:
                raise ValueError("Removing private repository credentials is not supported")
            # No version field was supplied when file contains only the chart.
            # Preserve the old version instead of requesting unsupported deletion.
            if "file" in supplied and ":" not in supplied["file"] and ":" in chart:
                supplied["file"] += ":" + chart.partition(":")[2]
            artifact_data.update(supplied)
            artifact = tosca_models.ArtifactModel(**artifact_data)
            if not tosca_models.is_helm_artifact(artifact):
                raise ValueError("PATCH cannot convert Helm workloads to image workloads")
            reference = f"{artifact.repository}|{artifact.file}"
            changes.update(containerImage=reference, containerResource=reference,
                           containerType="HelmChart")
            for source, target in (("is_private", "isPrivate"), ("username", "repoUsername"),
                                   ("password", "repoPassword")):
                if source in supplied:
                    changes[target] = supplied[source]

        env_vars = [dict(entry) for entry in (existing.get("envVars") or [])]
        merged_inputs = {}
        for interface in (node.interfaces or {}).values():
            if not isinstance(interface, dict) or set(interface) - {"create"}:
                raise ValueError("Helm updates use the TOSCA create interface inputs")
            create = interface.get("create", {})
            if not isinstance(create, dict) or set(create) - {"implementation", "inputs"}:
                raise ValueError("Invalid Helm create interface")
            inputs = create.get("inputs", {})
            if not isinstance(inputs, dict) or set(inputs) - {"envVars", "namespace", "timeout", "cliArgs"}:
                raise ValueError("Unsupported Helm update inputs")
            if any(value is None for value in inputs.values()):
                raise ValueError("Field deletion is not supported")
            if "cliArgs" in inputs:
                if (not isinstance(inputs["cliArgs"], list)
                        or any(not isinstance(item, dict) for item in inputs["cliArgs"])):
                    raise ValueError("Helm CLI arguments must retain their existing value")
                cli_args = cls.get_scomponent_cli_args(None, inputs["cliArgs"])
                if cli_args != (existing.get("cliArgs") or []):
                    raise ValueError("Helm CLI argument updates or deletion are not supported")
            if "envVars" in inputs:
                entries = inputs["envVars"]
                if not isinstance(entries, list) or any(not isinstance(e, dict) for e in entries):
                    raise ValueError("Helm envVars must be a list of mappings")
                supplied_env = []
                for entry in entries:
                    for key, value in entry.items():
                        if value is None:
                            raise ValueError("Environment field deletion is not supported")
                        value = tosca_models.parse_helm_values(value) if key == "VALUES" else str(value)
                        supplied_env.append(dict(key=str(key), value=value))
                keys = [item["key"] for item in supplied_env]
                if len(keys) != len(set(keys)) or ("VALUES" in keys and "VALUES" in merged_inputs):
                    raise ValueError("Duplicate Helm environment entries are not supported")
                if "VALUES" in keys:
                    merged_inputs["VALUES"] = True
                if not entries:
                    env_vars = []
                else:
                    env_vars = [entry for entry in env_vars if entry["key"] not in keys] + supplied_env
                changes["envVars"] = env_vars
            for key in ("namespace", "timeout"):
                if key in inputs:
                    merged_inputs[key] = inputs[key]
                    changes[key] = str(inputs[key]) if key == "timeout" else inputs[key]

        validation_inputs = {key: existing[key] for key in ("namespace", "timeout")
                             if existing.get(key) is not None}
        validation_inputs.update({key: value for key, value in merged_inputs.items() if key != "VALUES"})
        validation_inputs["envVars"] = [{entry["key"]: entry["value"]} for entry in env_vars]
        tosca_models.NodeTemplate(
            type="tosca.nodes.Container.Application", requirements=[],
            artifacts={"application_image": artifact_data}, isJob=False,
            interfaces={"Standard": {"create": {"inputs": validation_inputs}}})
        if not changes:
            raise ValueError("The request contains no supported Helm changes")
        changes["serviceComponentStatus"] = aeros_c.ServiceComponentStatusEnum.UPDATING
        return changes

    @classmethod
    def _validate_update_requirements(cls, component_id, requirements, persisted, existing):
        """Allow unchanged SAFE descriptors while rejecting placement changes."""
        if not requirements:
            raise ValueError("Removing infrastructure requirements is not supported")
        generator = cls.__new__(cls)
        generator.ngsi_ld_entities = []
        generator.expose_ports = existing.get("exposePorts", False)
        try:
            generator.get_custom_requrierement(requirements, component_id)
        except (TypeError, AttributeError, KeyError) as exc:
            raise ValueError("Helm placement requirements must retain the existing descriptor") from exc
        generated = next((item for item in generator.ngsi_ld_entities
                          if isinstance(item, aeros_c.InfrastructureElementRequirements)), None)
        if generated is None or not isinstance(persisted, dict):
            raise ValueError("Existing infrastructure requirements could not be validated")
        previous = aeros_c.InfrastructureElementRequirements(**persisted)
        ignored = {"id", "type", "area"}
        if generated.model_dump(exclude=ignored) != previous.model_dump(exclude=ignored):
            raise ValueError("PATCH cannot change placement requirements; use service reallocation")
        if any(item.network is not None for item in requirements):
            raise ValueError("Helm network requirement updates are not supported")

    def get_network_requrierements(
            self, requirements: List[tosca_models.NetworkRequirement]) -> List:
        """
            Get service component network requirements
        """
        ports_id_list = []
        net_properties: tosca_models.NetworkProperties
        exposed_port: tosca_models.ExposedPort
        port_properties: tosca_models.PortProperties
        for _, net_properties in requirements:  # _ => "network" literal
            for item in net_properties:
                cap_key, value = item  # cap_key is either ports or exposePorts
                if cap_key == "exposePorts":
                    self.expose_ports = value
                elif cap_key == "ports":
                    exposed_port = value  # just for clarity
                    for _, port_properties in exposed_port.items():
                        uid = uuid.uuid4().hex[:8]
                        port_id = f"urn:ngsi-ld:NetworkPort:{uid}"
                        port_type = "NetworkPort"
                        port_number = port_properties.properties.source
                        # FIXME aerOS continuum has it as string, tosca sends list[str].
                        #       So we assume one protocol per port.
                        raw_protocol = port_properties.properties.protocol[
                            0] if port_properties.properties.protocol else None
                        protocol = normalize_port_protocol(raw_protocol)
                        ports_id_list.append(port_id)
                        network_port = aeros_c.NetworkPort(
                            id=port_id,
                            type=port_type,
                            portNumber=port_number,
                            portProtocol=protocol)
                        self.ngsi_ld_entities.append(network_port)
        return ports_id_list

    def get_ie_requrierement(
        self,
        properties: Dict[str, str],
        capabilities: List[Dict[str,
                                tosca_models.HostCapability]],  # capabilities
        scomponent_id,
    ) -> str:
        """
            Get service component host requirements
        """
        if properties and "id" in properties:
            selected_ie_list = properties.get("id")
            if not isinstance(selected_ie_list, list):
                selected_ie_list = [selected_ie_list]
        else:
            selected_ie_list = []
        ie_requirment_id = f'{scomponent_id}:InfrastructureElementRequirements'
        ie_requirment = "ngsi-ld:null"
        if selected_ie_list:
            ie_requirment = aeros_c.InfrastructureElementRequirements(
                id=ie_requirment_id,
                type="InfrastructureElementRequirements",
                infrastructureElement=selected_ie_list
                if selected_ie_list else None)
        else:
            selected_ie_id = "urn:ngsi-ld:null"
            for capability in capabilities:
                # cap_key is either host or energy
                for cap_key, host_capabilities in capability.items():
                    if cap_key == "host":
                        ie_requirements = host_capabilities.properties
                        # My guess is that TOSCA send % of cpu_usage mapped to range [0,1]
                        cpu_usage = 100 * (
                            ie_requirements.cpu_usage.less_or_equal)
                        _cpu = ie_requirements.cpu_arch.equal
                        if _cpu == "x86_64":
                            _cpu = "x64"
                        cpu_arch = f"urn:ngsi-ld:CpuArchitecture:{_cpu}"
                        mem_size = extract_number(
                            ie_requirements.mem_size.greater_or_equal)
                        energy_efficiency_ratio = ie_requirements.energy_efficiency.greater_or_equal
                        green_energy_ratio = ie_requirements.green.greater_or_equal
                        realtime = ie_requirements.realtime.equal
                        domain_id = ie_requirements.domain_id.equal
                        # FIXME: parse this too
                        # area = ie_requirements.area
                        area = {"type": "Polygon", "coordinates": [[[]]]}
                        ie_requirment = aeros_c.InfrastructureElementRequirements(
                            id=ie_requirment_id,
                            type="InfrastructureElementRequirements",
                            infrastructureElement=selected_ie_id,
                            requiredCpuUsage=cpu_usage,
                            requiredRam=mem_size,
                            cpuArchitecture=cpu_arch,
                            realTimeCapable=realtime,
                            energyEfficiencyRatio=energy_efficiency_ratio,
                            greenEnergyRatio=green_energy_ratio,
                            domainId=domain_id,
                            area=area)
                    # elif cap_key == "energy":
                    #     # Energy requirements integrated in host capabilities
                    #     pass
        self.ngsi_ld_entities.append(ie_requirment)
        return ie_requirment_id

    def get_custom_requrierement(
            self, requirements: List[tosca_models.CustomRequirement],
            scomponent_id):
        """
            Get service component custom requirements
            FIXME: Needs some more careful update
        """
        custom_requirements = {}
        network_ports_ids = None
        ie_req_id = ""

        for item in requirements:
            # TOSCA CustomRequirement is a tuple: (host, network)
            host_requirement, network_requirement = item
            # req_key: 'host', req_value: HostRequirments
            req_value: tosca_models.HostRequirement
            req_host_key, req_value = host_requirement
            if req_value:
                ie_req_id = self.get_ie_requrierement(
                    properties=req_value.node_filter.properties,
                    capabilities=req_value.node_filter.capabilities,
                    scomponent_id=scomponent_id)

            req_net_key, req_value = network_requirement
            if req_value:
                network_ports_ids = self.get_network_requrierements(
                    requirements=req_value)
            elif network_ports_ids is None:
                network_ports_ids = []

        custom_requirements[req_host_key] = ie_req_id
        custom_requirements[req_net_key] = network_ports_ids
        return custom_requirements

    def create_service_components(self):
        """
            Create aerOS representation for each Service Component
        """
        scomponent_specs: tosca_models.NodeTemplate
        for scomponent_name, scomponent_specs in self.tosca_obj.node_templates.items(
        ):
            if scomponent_specs.type == "tosca.nodes.Container.Application":
                # uid = uuid.uuid4().hex[:8]
                # scomponent_id = self.service_id + f':Component:{uid}'
                scomponent_id = self.service_id + f':Component:{adapt_service_component_name_to_k8s(scomponent_name)}'
                scomponent_type = "ServiceComponent"
                service_component_status = aeros_c.ServiceComponentStatusEnum.STARTING
                container_image, container_type, repo_username, repo_password, is_private = self.get_container_resource(
                    scomponent_specs.artifacts)
                custom_requirments = self.get_custom_requrierement(
                    requirements=scomponent_specs.requirements,
                    scomponent_id=scomponent_id)
                network_ports = custom_requirments["network"]
                infrastructure_element_requirements = custom_requirments[
                    "host"]

                env_vars = []
                cli_args = []
                namespace = None
                timeout = None
                # sla = []
                for _, value in scomponent_specs.interfaces.items():
                    # Helm inputs are optional in the SAFE-6G contract.
                    inputs = (value.get('create', {}).get('inputs', {})
                              if container_type == "HelmChart" else value['create']['inputs'])
                    #     env_vars =  value['create']['inputs']['envVars']
                    #     cli_args =  value['create']['inputs']['cliArgs']
                    if 'cliArgs' in inputs:
                        cli_args = self.get_scomponent_cli_args(
                            inputs['cliArgs'])
                    if 'envVars' in inputs:
                        parsed_env_vars = self.get_scomponent_env_vars(
                            inputs['envVars'], container_type)
                        if container_type == "HelmChart":
                            env_vars.extend(parsed_env_vars)
                        else:
                            env_vars = parsed_env_vars
                    if container_type == "HelmChart":
                        namespace = inputs.get('namespace', namespace)
                        if inputs.get('timeout') is not None:
                            timeout = str(inputs['timeout'])

                scomponent = aeros_c.ServiceComponent(
                    id=scomponent_id,
                    type=scomponent_type,
                    service=self.service_id,
                    serviceComponentStatus=service_component_status,
                    containerImage=container_image,
                    containerResource=container_image if container_type == "HelmChart" else None,
                    containerType=container_type,
                    namespace=namespace,
                    timeout=timeout,
                    networkPorts=network_ports,
                    infrastructureElementRequirements=
                    infrastructure_element_requirements,
                    cliArgs=cli_args,
                    envVars=env_vars,
                    exposePorts=self.expose_ports,
                    isJob=scomponent_specs.isJob,
                    isPrivate=is_private,
                    repoUsername=repo_username,
                    repoPassword=repo_password)
                self.ngsi_ld_entities.append(scomponent)

    def create_aeros_service_entity(self):
        """
            Create ngsi-ld entites representing aerOS continuum objects
        """
        service = aeros_c.Service(
            id=self.service_id,
            type="Service",
            name=f'aeros_service_{self.service_id}',
            description=self.tosca_obj.description,
            domainHandler=self.host_domain,
            actionType=aeros_c.ServiceActionTypeEnum.DEPLOYING,
            hasOverlay=self.tosca_obj.serviceOverlay)
        self.ngsi_ld_entities.append(service)

    def run(self):
        """
            Ruuner for ll the job
        """
        try:
            self.create_aeros_service_entity()
            self.create_service_components()
            return self.ngsi_ld_entities
        except (KeyError, TypeError, AttributeError) as e:
            error_msg = f"Failed to create continuum entities. Error: {e.__class__.__name__}"
            self.logger.exception(" %s", error_msg)
            return None

    # print("###################################################")

    # print(json.dumps(json.loads(tosca_obj.json()), indent=4))
    # print("###################################################")
