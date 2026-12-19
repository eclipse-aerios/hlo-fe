"""Native PATCH preflight through real frontend models, persistence and publisher.

The committed Helm fixture supplies the broker and offline NATS connection.
Only external transport is mocked; both public handlers, native classification
and the omission-aware merger run as production code.
"""
import asyncio
import copy
from contextlib import contextmanager
import unittest
from unittest.mock import patch

import yaml
from nats.errors import NoServersError

import test_helm_patch as helm


SERVICE = helm.SERVICE
DOCKER = helm.NATIVE
KUBERNETES = SERVICE + ":Component:kubernetes-worker"
DOCKER_IE = "urn:ngsi-ld:InfrastructureElement:docker-assigned"
KUBERNETES_IE = "urn:ngsi-ld:InfrastructureElement:kubernetes-assigned"
PORT = "urn:ngsi-ld:NetworkPort:existing-native-port"
NATIVE_TYPE = "tosca.artifacts.Deployment.Image.Container.Docker"
HELM_TYPE = "tosca.artifacts.Deployment.Image.Container.HelmChart"
INITIATED = {"status": "service allocation parameters change initiated"}


def native_fixture():
    entities = helm.broker_fixture()
    entities[helm.ASSIGNED] = dict(
        id=helm.ASSIGNED, type="InfrastructureElement", hostname="helm-node",
        containerTechnology="Kubernetes", domain="urn:ngsi-ld:Domain:helm")
    for identity, assignment, technology in (
            (DOCKER, DOCKER_IE, "Docker"),
            (KUBERNETES, KUBERNETES_IE, "Kubernetes")):
        entity = copy.deepcopy(entities[helm.NATIVE])
        entity.update(
            id=identity, containerType="Docker",
            containerImage="registry.example:5000/team/worker:1.0",
            containerResource=None, infrastructureElement=assignment,
            infrastructureElementRequirements=identity + ":InfrastructureElementRequirements",
            envVars=[dict(key="KEEP", value="retained"),
                     dict(key="MODE", value="old"),
                     dict(key="VALUES", value="native-value")],
            cliArgs=[dict(key="--existing", value="argument")],
            isPrivate=True, repoUsername="native-user", repoPassword="native-password",
            isJob=False, exposePorts=True, networkPorts=[PORT])
        entity.pop("namespace", None)
        entity.pop("timeout", None)
        entities[identity] = entity
        entities[entity["infrastructureElementRequirements"]] = dict(
            id=entity["infrastructureElementRequirements"],
            type="InfrastructureElementRequirements",
            infrastructureElement=["urn:ngsi-ld:InfrastructureElement:old-candidate"])
        entities[assignment] = dict(
            id=assignment, type="InfrastructureElement", hostname="native-worker",
            containerTechnology=technology,
            domain="urn:ngsi-ld:Domain:" + technology.lower(),
            lowLevelOrchestrator="urn:ngsi-ld:LowLevelOrchestrator:" + technology.lower())
    entities[PORT] = dict(id=PORT, type="NetworkPort", portNumber=1883,
                          portProtocol="TCP")
    return entities


@contextmanager
def native_runtime(entities=None):
    broker = helm.MemoryBroker(entities if entities is not None else native_fixture())
    with helm.load_patch_runtime(broker=broker) as runtime:
        yield runtime


def native_update(image=None, **inputs):
    node = helm.node_update(**inputs)
    if image is not None:
        node["artifacts"] = {"application_image": {"file": image}}
    return node


def invoke(runtime, endpoint, node, name="native"):
    if endpoint == "component":
        return asyncio.run(runtime.router.update_service_component(
            SERVICE, name, yaml.safe_dump(node, sort_keys=False), None))
    body = helm.service_update({name: node})
    return asyncio.run(runtime.router.change_service_allocation_paramters(
        SERVICE, yaml.safe_dump(body, sort_keys=False), None))


def invoke_service(runtime, nodes):
    return asyncio.run(runtime.router.change_service_allocation_paramters(
        SERVICE, yaml.safe_dump(helm.service_update(nodes), sort_keys=False), None))


class NativePatchFrontendTests(unittest.TestCase):
    def assert_rejected_without_side_effects(self, runtime, callback, status=400):
        before = copy.deepcopy(runtime.broker.entities)
        with self.assertRaises(runtime.router.HTTPException) as caught:
            callback()
        self.assertEqual(caught.exception.status_code, status)
        self.assertEqual(runtime.broker.entities, before)
        self.assertEqual(runtime.broker.patches, [])
        self.assertEqual(runtime.producer.messages, [])

    def test_both_public_routes_accept_each_native_backend_and_keep_assignments(self):
        for endpoint in ("service", "component"):
            for name, identity in (("native", DOCKER),
                                   ("kubernetes-worker", KUBERNETES)):
                with self.subTest(endpoint=endpoint, backend=name), native_runtime() as rt:
                    before = copy.deepcopy(rt.broker.entities)
                    result = invoke(rt, endpoint, native_update("busybox:1.36"), name)
                    self.assertEqual(result, INITIATED)
                    current = rt.broker.entities[identity]
                    self.assertEqual(current["containerImage"], "busybox:1.36")
                    self.assertEqual(current["serviceComponentStatus"], helm.UPDATING)
                    self.assertEqual(current["containerType"], "Docker")
                    self.assertEqual(current["infrastructureElement"],
                                     before[identity]["infrastructureElement"])
                    self.assertEqual(current["service"], SERVICE)
                    self.assertEqual(current["id"], identity)
                    for key, entity in before.items():
                        if key != identity:
                            self.assertEqual(rt.broker.entities[key], entity, key)
                    self.assertEqual([item[0] for item in rt.broker.patches], [identity])
                    self.assertEqual(len(rt.producer.messages), 1)
                    message = rt.nats.front_end_pb2.HLODataAggregatorOutput.FromString(
                        rt.producer.messages[0]["payload"])
                    self.assertEqual(message.service.id, SERVICE)

    def test_legacy_missing_and_empty_types_use_actual_native_assignment(self):
        for label, value in (("missing", None), ("empty", ""), ("null", None)):
            for identity, name in ((DOCKER, "native"),
                                   (KUBERNETES, "kubernetes-worker")):
                with self.subTest(legacy_type=label, identity=identity):
                    entities = native_fixture()
                    if label == "missing":
                        entities[identity].pop("containerType")
                    else:
                        entities[identity]["containerType"] = value
                    with native_runtime(entities) as rt:
                        self.assertEqual(invoke(rt, "component", native_update("busybox:1.36"), name),
                                         INITIATED)
                        self.assertEqual(rt.broker.entities[identity]["containerImage"],
                                         "busybox:1.36")
                        self.assertEqual(rt.broker.entities[identity].get("containerType"),
                                         entities[identity].get("containerType"))

    def test_unknown_or_ambiguous_workload_and_assignment_are_rejected(self):
        changes = [
            {"containerType": "Kubernetes"},
            {"containerType": "Unknown"},
            {"containerType": 0},
            {"containerType": False},
            {"containerType": "", "containerImage": "https://charts.invalid|chart:1"},
            {"containerType": "", "containerResource": "https://charts.invalid|chart:1"},
            {"containerImage": ""},
            {"infrastructureElement": "urn:ngsi-ld:null"},
            {"infrastructureElement": ""},
        ]
        for fields in changes:
            with self.subTest(fields=fields):
                entities = native_fixture()
                entities[DOCKER].update(fields)
                with native_runtime(entities) as rt:
                    self.assert_rejected_without_side_effects(
                        rt, lambda: invoke(rt, "component", native_update("busybox:1.36")),
                        status=409 if "infrastructureElement" in fields else 400)
        for technology in ("containerd", "", None):
            with self.subTest(technology=technology):
                entities = native_fixture()
                entities[DOCKER_IE]["containerTechnology"] = technology
                with native_runtime(entities) as rt:
                    self.assert_rejected_without_side_effects(
                        rt, lambda: invoke(rt, "service", native_update("busybox:1.36")))
        entities = native_fixture()
        entities.pop(DOCKER_IE)
        with native_runtime(entities) as rt:
            self.assert_rejected_without_side_effects(
                rt, lambda: invoke(rt, "component", native_update("busybox:1.36")))

    def test_existing_helm_target_cannot_use_a_docker_assignment(self):
        entities = native_fixture()
        entities[helm.ASSIGNED]["containerTechnology"] = "Docker"
        with native_runtime(entities) as rt:
            self.assert_rejected_without_side_effects(
                rt, lambda: invoke(rt, "component", helm.node_update(timeout=120), "Web_Chart"))

    def test_registry_port_and_digest_are_complete_native_image_replacements(self):
        references = ["registry.example:5443/team/subteam/worker:2.3",
                      "registry.example:5443/team/worker@sha256:" + "a" * 64]
        for endpoint in ("service", "component"):
            for reference in references:
                with self.subTest(endpoint=endpoint, reference=reference), native_runtime() as rt:
                    old = copy.deepcopy(rt.broker.entities[DOCKER])
                    invoke(rt, endpoint, native_update(reference))
                    entity = rt.broker.entities[DOCKER]
                    self.assertEqual(entity["containerImage"], reference)
                    for key in ("envVars", "cliArgs", "isPrivate", "repoUsername",
                                "repoPassword", "exposePorts", "isJob", "networkPorts",
                                "infrastructureElement", "containerResource"):
                        self.assertEqual(entity[key], old[key], key)

    def test_environment_merge_preserves_image_other_values_and_native_values_string(self):
        for endpoint in ("service", "component"):
            with self.subTest(endpoint=endpoint), native_runtime() as rt:
                before = copy.deepcopy(rt.broker.entities[DOCKER])
                node = native_update(envVars=[{"MODE": "new"}, {"ADDED": "yes"},
                                             {"VALUES": "not Helm JSON"}])
                invoke(rt, endpoint, node)
                current = rt.broker.entities[DOCKER]
                self.assertEqual(current["containerImage"], before["containerImage"])
                self.assertEqual(current["cliArgs"], before["cliArgs"])
                self.assertEqual({entry["key"]: entry["value"] for entry in current["envVars"]},
                                 {"KEEP": "retained", "MODE": "new", "ADDED": "yes",
                                  "VALUES": "not Helm JSON"})
                self.assertTrue(all(isinstance(e["value"], str) for e in current["envVars"]))

    def test_cli_replacement_preserves_order_duplicates_and_omitted_configuration(self):
        supplied = [{"--label": "one"}, {"--label": "two"}, {"input": "first"},
                    {"--flag": ""}]
        expected = [dict(key=next(iter(item)), value=next(iter(item.values())))
                    for item in supplied]
        for endpoint in ("service", "component"):
            with self.subTest(endpoint=endpoint), native_runtime() as rt:
                before = copy.deepcopy(rt.broker.entities[DOCKER])
                invoke(rt, endpoint, native_update(cliArgs=supplied))
                current = rt.broker.entities[DOCKER]
                self.assertEqual(current["cliArgs"], expected)
                self.assertEqual(current["containerImage"], before["containerImage"])
                self.assertEqual(current["envVars"], before["envVars"])

    def test_unsupported_native_inputs_and_clearing_fail_before_mutation(self):
        invalid = [
            native_update(envVars=[]), native_update(cliArgs=[]),
            native_update(envVars=None), native_update(cliArgs=None),
            native_update(envVars=[{"VALUES": {"replicaCount": 2}}]),
            native_update(namespace="other"), native_update(timeout=120),
            native_update(ports=[{"number": 80, "protocol": "TCP"}]),
            native_update(exposePorts=False), native_update(cpu=1),
            native_update(memory="256Mi"), native_update(resources={"limits": {"cpu": "1"}}),
            native_update(privileged=True), native_update(networkOverlay={"dns": "other"}),
            native_update(infrastructureElement=KUBERNETES_IE),
            dict(native_update("busybox:1.36"), isJob=True),
            dict(native_update("busybox:1.36"), requirements=[]),
            dict(native_update("busybox:1.36"), requirements=[
                {"host": {"node_filter": {"properties": {"id": [KUBERNETES_IE]}}}}]),
        ]
        for endpoint in ("service", "component"):
            for node in invalid:
                with self.subTest(endpoint=endpoint, node=node), native_runtime() as rt:
                    self.assert_rejected_without_side_effects(
                        rt, lambda: invoke(rt, endpoint, node))

    def test_native_artifact_credentials_repository_only_and_type_conversion_are_rejected(self):
        artifacts = [
            {"repository": "registry.example:5000/other"},
            {"file": "busybox:1.36", "is_private": False},
            {"file": "busybox:1.36", "username": "other"},
            {"file": "busybox:1.36", "username": "native-user"},
            {"file": "busybox:1.36", "password": ""},
            {"file": "chart:2", "type": HELM_TYPE,
             "repository": "https://charts.invalid"},
        ]
        for endpoint in ("service", "component"):
            for artifact in artifacts:
                with self.subTest(endpoint=endpoint, artifact=artifact), native_runtime() as rt:
                    node = native_update()
                    node["artifacts"] = {"application_image": artifact}
                    self.assert_rejected_without_side_effects(
                        rt, lambda: invoke(rt, endpoint, node))
        with native_runtime() as rt:
            node = native_update("nginx:2")
            node["artifacts"]["application_image"]["type"] = NATIVE_TYPE
            self.assert_rejected_without_side_effects(
                rt, lambda: invoke(rt, "component", node, "Web_Chart"))

    def test_existing_native_job_is_not_submitted_for_update(self):
        entities = native_fixture()
        entities[KUBERNETES]["isJob"] = True
        with native_runtime(entities) as rt:
            self.assert_rejected_without_side_effects(
                rt, lambda: invoke(rt, "component", native_update("busybox:1.36"),
                                   "kubernetes-worker"))

    def test_mixed_service_can_update_all_three_workload_types(self):
        with native_runtime() as rt:
            before = copy.deepcopy(rt.broker.entities)
            nodes = {"Web_Chart": helm.node_update(timeout=120),
                     "native": native_update("busybox:1.36"),
                     "kubernetes-worker": native_update(envVars=[{"MODE": "new"}])}
            self.assertEqual(invoke_service(rt, nodes), INITIATED)
            expected = [helm.COMPONENT, DOCKER, KUBERNETES]
            self.assertEqual([p[0] for p in rt.broker.patches], expected)
            self.assertEqual(len(rt.producer.messages), 1)
            for identity in expected:
                self.assertEqual(rt.broker.entities[identity]["serviceComponentStatus"], helm.UPDATING)
                self.assertEqual(rt.broker.entities[identity]["infrastructureElement"],
                                 before[identity]["infrastructureElement"])
            for key, value in before.items():
                if key not in expected:
                    self.assertEqual(rt.broker.entities[key], value, key)

    def test_mixed_patch_connection_failure_marks_only_changed_targets_failed(self):
        with native_runtime() as rt:
            before = copy.deepcopy(rt.broker.entities)
            rt.connect.side_effect = NoServersError()
            with self.assertRaises(rt.router.HTTPException) as caught:
                invoke_service(rt, {
                    "Web_Chart": helm.node_update(timeout=120),
                    "native": native_update(before[DOCKER]["containerImage"]),
                    "kubernetes-worker": native_update("busybox:1.36")})
            self.assertEqual(caught.exception.status_code, 503)
            self.assertIsInstance(caught.exception.__cause__.__cause__, NoServersError)
            rt.connect.assert_awaited_once()
            self.assertEqual(rt.producer.messages, [])
            for identity in (helm.COMPONENT, KUBERNETES):
                current = rt.broker.entities[identity]
                self.assertEqual(current["serviceComponentStatus"], "urn:ngsi-ld:ServiceComponentStatus:Failed")
                self.assertEqual(current["infrastructureElement"], before[identity]["infrastructureElement"])
            for identity in (DOCKER, helm.SECOND, SERVICE):
                self.assertEqual(rt.broker.entities[identity], before[identity])

    def test_invalid_final_target_in_mixed_request_prevents_every_write_and_publication(self):
        for final in (native_update(namespace="unsupported"),
                      native_update(cliArgs=[]),
                      {"artifacts": {"image": {"file": "chart:2", "type": HELM_TYPE}}}):
            with self.subTest(final=final), native_runtime() as rt:
                nodes = {"Web_Chart": helm.node_update(timeout=120),
                         "native": native_update("busybox:1.36"),
                         "kubernetes-worker": final}
                self.assert_rejected_without_side_effects(rt, lambda: invoke_service(rt, nodes))
        entities = native_fixture()
        entities[KUBERNETES_IE]["containerTechnology"] = "unknown"
        with native_runtime(entities) as rt:
            self.assert_rejected_without_side_effects(rt, lambda: invoke_service(rt, {
                "Web_Chart": helm.node_update(timeout=120),
                "native": native_update("busybox:1.36"),
                "kubernetes-worker": native_update("busybox:1.36")}))

    def test_native_noops_return_existing_response_without_any_dispatch(self):
        for endpoint in ("service", "component"):
            for name, identity in (("native", DOCKER),
                                   ("kubernetes-worker", KUBERNETES)):
                for kind in ("image", "environment", "cli"):
                    with self.subTest(endpoint=endpoint, name=name, kind=kind), native_runtime() as rt:
                        before = copy.deepcopy(rt.broker.entities)
                        if kind == "image":
                            node = native_update(before[identity]["containerImage"])
                        elif kind == "environment":
                            node = native_update(envVars=[{"MODE": "old"}])
                        else:
                            node = native_update(cliArgs=[{"--existing": "argument"}])
                        self.assertEqual(invoke(rt, endpoint, node, name), INITIATED)
                        self.assertEqual(rt.broker.entities, before)
                        self.assertEqual(rt.broker.patches, [])
                        self.assertEqual(rt.producer.messages, [])
                        self.assertEqual(rt.broker.entities[identity]["serviceComponentStatus"],
                                         helm.RUNNING)

    def test_mixed_noops_are_skipped_without_suppressing_changed_native_or_helm_targets(self):
        with native_runtime() as rt:
            before = copy.deepcopy(rt.broker.entities)
            nodes = {"native": native_update(before[DOCKER]["containerImage"]),
                     "Web_Chart": helm.node_update(timeout=120),
                     "kubernetes-worker": native_update(envVars=[{"MODE": "new"}])}
            self.assertEqual(invoke_service(rt, nodes), INITIATED)
            self.assertEqual([p[0] for p in rt.broker.patches], [helm.COMPONENT, KUBERNETES])
            self.assertEqual(rt.broker.entities[DOCKER], before[DOCKER])
            self.assertEqual(len(rt.producer.messages), 1)

    def test_all_native_noop_targets_do_not_publish(self):
        with native_runtime() as rt:
            before = copy.deepcopy(rt.broker.entities)
            self.assertEqual(invoke_service(rt, {
                "native": native_update(before[DOCKER]["containerImage"]),
                "kubernetes-worker": native_update(before[KUBERNETES]["containerImage"])}), INITIATED)
            self.assertEqual(rt.broker.entities, before)
            self.assertEqual(rt.broker.patches, [])
            self.assertEqual(rt.producer.messages, [])
            rt.connect.assert_not_awaited()

    def test_noop_still_validates_later_targets_before_success(self):
        with native_runtime() as rt:
            before = rt.broker.entities[DOCKER]["containerImage"]
            self.assert_rejected_without_side_effects(rt, lambda: invoke_service(rt, {
                "native": native_update(before),
                "kubernetes-worker": native_update(cliArgs=[])}))

    def test_duplicate_canonical_targets_are_rejected_even_when_first_is_noop(self):
        with native_runtime() as rt:
            image = rt.broker.entities[DOCKER]["containerImage"]
            self.assert_rejected_without_side_effects(rt, lambda: invoke_service(rt, {
                "native": native_update(image),
                "NaTiVe": native_update("busybox:1.36")}))

    def test_native_service_membership_and_identity_are_checked_before_changes(self):
        for field, value in (("service", "urn:ngsi-ld:Service:other"),
                             ("id", SERVICE + ":Component:other")):
            with self.subTest(field=field):
                entities = native_fixture()
                entities[DOCKER][field] = value
                with native_runtime(entities) as rt:
                    self.assert_rejected_without_side_effects(
                        rt, lambda: invoke(rt, "component", native_update("busybox:1.36")),
                        status=404)

    def test_busy_untouched_component_still_blocks_native_patch(self):
        for endpoint in ("service", "component"):
            with self.subTest(endpoint=endpoint):
                entities = native_fixture()
                entities[helm.SECOND]["serviceComponentStatus"] = helm.UPDATING
                with native_runtime(entities) as rt:
                    self.assert_rejected_without_side_effects(
                        rt, lambda: invoke(rt, endpoint, native_update("busybox:1.36")),
                        status=409)

    def test_existing_helm_identical_spec_semantics_are_not_changed(self):
        with native_runtime() as rt:
            self.assertEqual(invoke(rt, "component", helm.node_update(timeout=90), "Web_Chart"),
                             INITIATED)
            self.assertEqual(rt.broker.entities[helm.COMPONENT]["serviceComponentStatus"], helm.UPDATING)
            self.assertEqual(len(rt.broker.patches), 1)
            self.assertEqual(len(rt.producer.messages), 1)

    def test_native_update_does_not_query_original_candidate_requirements(self):
        with native_runtime() as rt:
            real_query = rt.broker.query_entity
            queried = []

            def track(entity_id, params=None):
                queried.append(entity_id)
                return real_query(entity_id, params)

            with patch.object(rt.broker, "query_entity", side_effect=track):
                invoke(rt, "component", native_update("busybox:1.36"))
            self.assertIn(DOCKER_IE, queried)
            self.assertNotIn(rt.broker.entities[DOCKER]["infrastructureElementRequirements"], queried)
            self.assertNotIn("urn:ngsi-ld:InfrastructureElement:old-candidate", queried)

    def test_explicit_service_overlay_field_is_rejected_for_native_targets(self):
        for has_overlay in (False, True):
            for name in ("native", "kubernetes-worker"):
                with self.subTest(has_overlay=has_overlay, target=name):
                    entities = native_fixture()
                    entities[SERVICE]["hasOverlay"] = has_overlay
                    with native_runtime(entities) as rt:
                        body = helm.service_update({name: native_update("busybox:1.36")})
                        body["serviceOverlay"] = False
                        self.assert_rejected_without_side_effects(rt, lambda: asyncio.run(
                            rt.router.change_service_allocation_paramters(
                                SERVICE, yaml.safe_dump(body, sort_keys=False), None)))

    def test_explicit_service_overlay_with_later_native_target_rejects_entire_batch(self):
        with native_runtime() as rt:
            body = helm.service_update({
                "Web_Chart": helm.node_update(timeout=120),
                "native": native_update("busybox:1.36")})
            body["serviceOverlay"] = False
            self.assert_rejected_without_side_effects(rt, lambda: asyncio.run(
                rt.router.change_service_allocation_paramters(
                    SERVICE, yaml.safe_dump(body, sort_keys=False), None)))

    def test_incomplete_native_image_references_are_rejected_before_writes(self):
        for endpoint in ("service", "component"):
            for reference in ("/", ":", "@", "registry.invalid/", "nginx@", "nginx:"):
                with self.subTest(endpoint=endpoint, reference=reference), native_runtime() as rt:
                    self.assert_rejected_without_side_effects(
                        rt, lambda: invoke(rt, endpoint, native_update(reference)))

    def test_native_mirrored_resource_remains_consistent_across_successive_updates(self):
        for endpoint in ("service", "component"):
            for identity, name in ((DOCKER, "native"),
                                   (KUBERNETES, "kubernetes-worker")):
                with self.subTest(endpoint=endpoint, target=name):
                    entities = native_fixture()
                    entities[identity]["containerResource"] = entities[identity]["containerImage"]
                    with native_runtime(entities) as rt:
                        assigned = rt.broker.entities[identity]["infrastructureElement"]
                        for image in ("registry.example:5443/team/next:2", "busybox:1.36"):
                            self.assertEqual(invoke(rt, endpoint, native_update(image), name), INITIATED)
                            current = rt.broker.entities[identity]
                            self.assertEqual(current["containerImage"], image)
                            self.assertEqual(current["containerResource"], image)
                            self.assertEqual(current["id"], identity)
                            self.assertEqual(current["infrastructureElement"], assigned)
                            # Simulate completion before the next independent request.
                            current["serviceComponentStatus"] = helm.RUNNING
                        self.assertEqual(len(rt.broker.patches), 2)
                        self.assertEqual(len(rt.producer.messages), 2)
                        rt.connect.assert_awaited_once()
                        self.assertEqual(rt.producer.messages[0], rt.producer.messages[1])

    def test_malformed_persisted_native_environment_is_rejected_before_env_edit(self):
        for endpoint in ("service", "component"):
            with self.subTest(endpoint=endpoint):
                entities = native_fixture()
                entities[DOCKER]["envVars"][0]["value"] = True
                with native_runtime(entities) as rt:
                    self.assert_rejected_without_side_effects(
                        rt, lambda: invoke(rt, endpoint, native_update(envVars=[{"MODE": "new"}])))

    def test_delete_guards_still_reject_native_updating_before_side_effects(self):
        for force in (False, True):
            for identity in (DOCKER, KUBERNETES):
                with self.subTest(force=force, identity=identity):
                    entities = native_fixture()
                    entities[identity]["serviceComponentStatus"] = helm.UPDATING
                    with native_runtime(entities) as rt:
                        self.assert_rejected_without_side_effects(
                            rt, lambda: asyncio.run(rt.router.deallocate_service(SERVICE, force=force)),
                            status=409)

    @staticmethod
    def invalid_retained_metadata():
        return [
            ("envVars", [{"key": "BAD=NAME", "value": "retained"}]),
            ("envVars", [{"key": "BAD\x00NAME", "value": "retained"}]),
            ("cliArgs", [{"key": "BAD\x00ARG", "value": "retained"}]),
            ("exposePorts", "false"), ("exposePorts", 0),
            ("isPrivate", "false"), ("isPrivate", 0), ("isJob", 0),
        ]

    def test_image_only_patch_rejects_invalid_retained_native_metadata_before_writes(self):
        for endpoint in ("service", "component"):
            for identity, name in ((DOCKER, "native"), (KUBERNETES, "kubernetes-worker")):
                for field, value in self.invalid_retained_metadata():
                    with self.subTest(endpoint=endpoint, target=name, field=field, value=value):
                        entities = native_fixture()
                        entities[identity][field] = copy.deepcopy(value)
                        with native_runtime(entities) as rt:
                            self.assert_rejected_without_side_effects(
                                rt, lambda: invoke(rt, endpoint, native_update("busybox:1.36"), name))

    def test_invalid_retained_metadata_in_late_mixed_target_prevents_every_write(self):
        for field, value in self.invalid_retained_metadata():
            with self.subTest(field=field, value=value):
                entities = native_fixture()
                entities[KUBERNETES][field] = copy.deepcopy(value)
                with native_runtime(entities) as rt:
                    self.assert_rejected_without_side_effects(rt, lambda: invoke_service(rt, {
                        "Web_Chart": helm.node_update(timeout=120),
                        "native": native_update("busybox:1.36"),
                        "kubernetes-worker": native_update("alpine:3.20")}))

    def test_retained_boolean_or_none_flags_remain_supported_without_normalization(self):
        for endpoint in ("service", "component"):
            for identity, name in ((DOCKER, "native"), (KUBERNETES, "kubernetes-worker")):
                for value in (False, True, None):
                    with self.subTest(endpoint=endpoint, target=name, value=value):
                        entities = native_fixture()
                        entities[identity].update(exposePorts=value, isPrivate=value,
                                                  isJob=None if value is None else False)
                        with native_runtime(entities) as rt:
                            before = copy.deepcopy(rt.broker.entities[identity])
                            self.assertEqual(invoke(rt, endpoint, native_update("busybox:1.36"), name),
                                             INITIATED)
                            for field in ("exposePorts", "isPrivate", "isJob", "envVars", "cliArgs",
                                          "repoUsername", "repoPassword", "infrastructureElement"):
                                self.assertEqual(rt.broker.entities[identity][field], before[field], field)
                            self.assertEqual([entry[0] for entry in rt.broker.patches], [identity])
                            self.assertEqual(len(rt.producer.messages), 1)

    def test_retained_and_replacement_cli_equals_keys_preserve_order_and_repeats(self):
        for endpoint in ("service", "component"):
            for identity, name in ((DOCKER, "native"), (KUBERNETES, "kubernetes-worker")):
                with self.subTest(endpoint=endpoint, target=name):
                    entities = native_fixture()
                    retained = [{"key": "--option=one", "value": "first"},
                                {"key": "--option=one", "value": "second"}]
                    entities[identity]["cliArgs"] = copy.deepcopy(retained)
                    with native_runtime(entities) as rt:
                        self.assertEqual(invoke(rt, endpoint, native_update("busybox:1.36"), name),
                                         INITIATED)
                        self.assertEqual(rt.broker.entities[identity]["cliArgs"], retained)
                        rt.broker.entities[identity]["serviceComponentStatus"] = helm.RUNNING
                        replacement = [{"--option=two": "new-first"}, {"--option=two": "new-second"}]
                        self.assertEqual(invoke(rt, endpoint, native_update(cliArgs=replacement), name),
                                         INITIATED)
                        self.assertEqual(rt.broker.entities[identity]["cliArgs"], [
                            {"key": "--option=two", "value": "new-first"},
                            {"key": "--option=two", "value": "new-second"}])
                        self.assertEqual(rt.broker.entities[identity]["containerImage"], "busybox:1.36")


if __name__ == "__main__":
    unittest.main()
