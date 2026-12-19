"""Offline SAFE-format Helm PATCH API tests using real persistence and publisher."""
import asyncio
import ast
import copy
from contextlib import contextmanager
import importlib
import json
import os
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch

import yaml
from fastapi import BackgroundTasks
from nats.aio.client import Client
from nats.aio.msg import Msg
from nats.errors import TimeoutError as NatsTimeoutError
from nats.js.api import PubAck
from nats.js.errors import ServiceUnavailableError as JetStreamError


ROOT = Path(__file__).resolve().parents[1]
SERVICE = "urn:ngsi-ld:Service:abc123"
COMPONENT = SERVICE + ":Component:web-chart"
SECOND = SERVICE + ":Component:other-chart"
NATIVE = SERVICE + ":Component:native"
ASSIGNED = "urn:ngsi-ld:InfrastructureElement:actually-assigned"
RUNNING = "urn:ngsi-ld:ServiceComponentStatus:Running"
UPDATING = "urn:ngsi-ld:ServiceComponentStatus:Updating"
SUBJECT = "fe2data"


def broker_fixture():
    """Requirements intentionally differ from the actual deployed allocation."""
    broker = {SERVICE: dict(id=SERVICE, type="Service", actionType="DEPLOYED", hasOverlay=False)}
    # The cross-repository pipeline uses this same assigned IE. Keep its full
    # fixture metadata stable so enrichment does not look like a PATCH write.
    broker[ASSIGNED] = dict(
        id=ASSIGNED, type="InfrastructureElement", hostname="actually-assigned",
        containerTechnology="Kubernetes", domain="urn:ngsi-ld:Domain:assigned-domain",
        lowLevelOrchestrator="urn:ngsi-ld:LowLevelOrchestrator:assigned-domain",
        internalIpAddress="10.0.0.1", macAddress="00:00", cpuCores=4,
        currentCpuUsage=5, ramCapacity=1024, availableRam=900, currentRamUsage=124,
        avgPowerConsumption=10, currentPowerConsumption=10, realTimeCapable=False,
        cpuArchitecture="x64", operatingSystem=None, infrastructureElementTier=None,
        infrastructureElementStatus="urn:ngsi-ld:InfrastructureElementStatus:Ready",
        location=None)
    for identity in (COMPONENT, SECOND, NATIVE):
        broker[identity] = dict(id=identity, type="ServiceComponent", service=SERVICE,
            serviceComponentStatus=RUNNING, infrastructureElement=ASSIGNED,
            infrastructureElementRequirements=identity + ":InfrastructureElementRequirements",
            containerType="Docker" if identity == NATIVE else "HelmChart",
            containerImage="https://charts.invalid|nginx:1.0.0", containerResource="https://charts.invalid|nginx:1.0.0",
            envVars=[dict(key="OTHER", value="keep"), dict(key="VALUES", value={"replicaCount": 1, "keep": True})],
            namespace="existing", timeout="90", isPrivate=True, repoUsername="existing-user",
            repoPassword="existing-password", isJob=False, exposePorts=True, networkPorts=[])
        broker[broker[identity]["infrastructureElementRequirements"]] = dict(
            id=broker[identity]["infrastructureElementRequirements"], type="InfrastructureElementRequirements",
            infrastructureElement=["urn:ngsi-ld:InfrastructureElement:original-candidate"])
    return broker


class MemoryBroker:
    def __init__(self, entities=None):
        self.entities = copy.deepcopy(entities if entities is not None else broker_fixture())
        self.patches = []
        self.result = 204
        self.error = None

    def query_entity(self, entity_id, params=None):
        if self.error:
            raise self.error
        return copy.deepcopy(self.entities.get(entity_id))

    def query_entities(self, params=None):
        if (params or {}).get("type") == "Domain":
            return [{"id": "urn:ngsi-ld:Domain:host", "type": "Domain"}]
        service_id = (params or {}).get("q", '').split('"')
        service_id = service_id[1] if len(service_id) > 1 else SERVICE
        return [copy.deepcopy(e) for e in self.entities.values()
                if e.get("type") == "ServiceComponent" and e.get("service") == service_id]

    def create_entity(self, create_object):
        entity = copy.deepcopy(create_object)
        for key, attr in entity.items():
            if isinstance(attr, dict):
                entity[key] = attr.get("value", attr.get("object"))
            elif isinstance(attr, list):
                entity[key] = [item["object"] for item in attr]
        self.entities[entity["id"]] = entity
        return 201

    def patch_entity(self, entity_id, upd_object):
        self.patches.append((entity_id, copy.deepcopy(upd_object)))
        if self.result == 204:
            for key, value in upd_object.items():
                self.entities[entity_id][key] = copy.deepcopy(value.get("value", value.get("object")))
        return self.result

    def check_broker_is_reachable(self, **kwargs):
        return True


class OfflineNats(Client):
    """Keep nats-py's JetStream requests and PubAck decoding, stub the wire."""

    def __init__(self):
        super().__init__()
        self.messages = []
        self.publish_error = None
        self.drain = AsyncMock()

    async def request(self, subject, payload=b"", *, timeout, headers=None):
        if subject == "$JS.API.STREAM.INFO.HLO":
            response = {"config": {"name": "HLO", "subjects": [SUBJECT]},
                        "state": {"messages": 0, "bytes": 0, "first_seq": 0,
                                  "last_seq": 0, "consumer_count": 0}}
        elif subject == SUBJECT:
            self.messages.append(dict(subject=subject, payload=payload, timeout=timeout, headers=headers))
            if isinstance(self.publish_error, Exception):
                raise self.publish_error
            response = ({"error": self.publish_error} if self.publish_error else
                        {"stream": "HLO", "seq": len(self.messages)})
        else:
            raise AssertionError(f"Unexpected NATS request on {subject}")
        return Msg(self, data=json.dumps(response).encode())


@contextmanager
def load_patch_runtime(broker=None, producer=None):
    """Import real FE routing, validators, broker helpers and NATS publisher."""
    broker = broker if broker is not None else MemoryBroker()
    producer = producer if producer is not None else OfflineNats()
    modules = {}
    for name in ("app", "app.app_models", "app.services", "app.api_clients", "app.utils", "app.api"):
        module = types.ModuleType(name)
        module.__path__ = [str(ROOT / "src" / name.replace(".", "/"))]
        modules[name] = module
    for name, attrs in {
        "app.utils.log": {"get_app_logger": lambda: Mock()},
        "app.api_clients.cb_client": {"CBClient": lambda: broker},
    }.items():
        module = types.ModuleType(name)
        module.__dict__.update(attrs)
        modules[name] = module
    env = {"PRODUCER_TOPIC": SUBJECT, "STREAM_NAME": "HLO",
           "BOOTSTRAP_SERVERS": "nats://offline.invalid:4222"}
    connect = AsyncMock(return_value=producer)
    with patch.dict(os.environ, env), patch.dict(sys.modules, modules), patch("nats.connect", connect):
        for name in list(sys.modules):
            if name.startswith("app.") and name not in modules:
                del sys.modules[name]
        load = importlib.import_module
        runtime = types.SimpleNamespace(
            broker=broker, producer=producer, connect=connect,
            router=load("app.api.routers"), continuum=load("app.services.continuum"),
            nats=load("app.api_clients.nats_client"),
            generator=load("app.services.aerOS_contrinuum_generator"),
            ngsi=load("app.services.aeros_ngsild"), models=load("app.app_models.tosca_models"),
            errors=load("app.utils.errors"))
        try:
            yield runtime
        finally:
            # Each isolated import owns its own lazy producer loop.
            if runtime.nats._loop is not None:
                runtime.nats.reset_producer()
                runtime.nats._loop.call_soon_threadsafe(runtime.nats._loop.stop)
                runtime.nats._loop_thread.join(timeout=5)
                runtime.nats._loop.close()


def node_update(**inputs):
    return dict(type="tosca.nodes.Container.Application",
                interfaces={"Standard": {"create": {"inputs": inputs}}})


def service_update(nodes=None):
    return dict(tosca_definitions_version="tosca_simple_yaml_1_3",
                node_templates=nodes if nodes is not None else {"Web_Chart": node_update(envVars=[{"VALUES": {"replicaCount": 2}}])})


def call_service(runtime, body=None, to_delete=None):
    return asyncio.run(runtime.router.change_service_allocation_paramters(
        SERVICE, yaml.safe_dump(body if body is not None else service_update()), to_delete))


class HelmPatchFrontendTests(unittest.TestCase):
    def setUp(self):
        self.context = load_patch_runtime()
        self.rt = self.context.__enter__()
        self.addCleanup(self.context.__exit__, None, None, None)

    def test_single_component_service_patch_preserves_unrelated_components_and_actual_ie(self):
        before = copy.deepcopy(self.rt.broker.entities)
        result = call_service(self.rt)
        self.assertIn("initiated", result["status"])
        current = self.rt.broker.entities[COMPONENT]
        self.assertEqual(current["serviceComponentStatus"], UPDATING)
        self.assertEqual(current["infrastructureElement"], ASSIGNED)
        self.assertEqual(next(e["value"] for e in current["envVars"] if e["key"] == "VALUES"), {"replicaCount": 2})
        for identity in (SECOND, NATIVE, SERVICE, before[COMPONENT]["infrastructureElementRequirements"]):
            self.assertEqual(self.rt.broker.entities[identity], before[identity])
        self.assertEqual(len(self.rt.producer.messages), 1)
        publication = self.rt.producer.messages[0]
        self.assertEqual(publication["subject"], SUBJECT)
        self.assertIsNone(publication["headers"])
        self.assertEqual(publication["timeout"], 10.0)
        wire = publication["payload"]
        self.assertIsInstance(wire, bytes)
        message = self.rt.nats.front_end_pb2.HLODataAggregatorOutput.FromString(wire)
        self.assertEqual(message.service.id, SERVICE)

    def test_multiple_component_patch_updates_only_requested_existing_helm_nodes(self):
        call_service(self.rt, service_update({"Web_Chart": node_update(timeout=120),
                                             "other-chart": node_update(namespace="updated")}))
        self.assertEqual(self.rt.broker.entities[COMPONENT]["timeout"], "120")
        self.assertEqual(self.rt.broker.entities[SECOND]["namespace"], "updated")
        self.assertEqual([p[0] for p in self.rt.broker.patches], [COMPONENT, SECOND])
        self.assertEqual(len(self.rt.producer.messages), 1)

    def test_component_patch_uses_canonical_identity_and_same_publisher(self):
        result = asyncio.run(self.rt.router.update_service_component(
            SERVICE, "Web_Chart", yaml.safe_dump(node_update(namespace="updated", timeout=150)), None))
        self.assertIn("initiated", result["status"])
        self.assertEqual(self.rt.broker.patches[0][0], COMPONENT)
        self.assertEqual(self.rt.broker.entities[COMPONENT]["namespace"], "updated")
        self.assertEqual(len(self.rt.producer.messages), 1)
        wire = self.rt.producer.messages[0]["payload"]
        self.assertEqual(self.rt.nats.front_end_pb2.HLODataAggregatorOutput.FromString(wire).service.id, SERVICE)

    def test_chart_version_and_omitted_credentials_and_boolean_fields_are_preserved(self):
        node = node_update()
        node["artifacts"] = {"application_image": {"file": "nginx:2.0.0"}}
        before = copy.deepcopy(self.rt.broker.entities[COMPONENT])
        call_service(self.rt, service_update({"Web_Chart": node}))
        current = self.rt.broker.entities[COMPONENT]
        self.assertEqual(current["containerResource"], "https://charts.invalid|nginx:2.0.0")
        for key in ("namespace", "timeout", "isPrivate", "repoUsername", "repoPassword", "isJob", "exposePorts", "envVars"):
            self.assertEqual(current[key], before[key], key)

    def test_bare_chart_preserves_existing_version_and_credential_updates_work(self):
        node = {"artifacts": {"application_image": {"file": "new-chart", "password": "new-password"}}}
        call_service(self.rt, service_update({"Web_Chart": node}))
        current = self.rt.broker.entities[COMPONENT]
        self.assertEqual(current["containerResource"], "https://charts.invalid|new-chart:1.0.0")
        self.assertEqual(current["repoPassword"], "new-password")
        self.assertEqual(current["repoUsername"], "existing-user")

    def test_empty_values_object_and_empty_environment_list_explicitly_reset_values(self):
        for value in ({}, []):
            with self.subTest(value=value), load_patch_runtime() as rt:
                env = [] if value == [] else [{"VALUES": value}]
                call_service(rt, service_update({"Web_Chart": node_update(envVars=env)}))
                self.assertEqual(rt.broker.entities[COMPONENT]["envVars"], [] if value == [] else
                                 [{"key": "OTHER", "value": "keep"}, {"key": "VALUES", "value": {}}])

    def test_unrelated_environment_entry_does_not_clear_omitted_values(self):
        call_service(self.rt, service_update({"Web_Chart": node_update(envVars=[{"OTHER": "changed"}])}))
        values = next(e["value"] for e in self.rt.broker.entities[COMPONENT]["envVars"] if e["key"] == "VALUES")
        self.assertEqual(values, {"replicaCount": 1, "keep": True})

    def test_existing_service_component_and_service_membership_are_validated(self):
        for identity in (SERVICE, COMPONENT):
            with self.subTest(identity=identity), load_patch_runtime() as rt:
                rt.broker.entities.pop(identity)
                with self.assertRaises(rt.router.HTTPException) as caught:
                    call_service(rt)
                self.assertEqual(caught.exception.status_code, 404)
                self.assertEqual(rt.broker.patches, [])
        self.rt.broker.entities[COMPONENT]["service"] = "other-service"
        with self.assertRaises(self.rt.router.HTTPException) as caught:
            call_service(self.rt)
        self.assertEqual(caught.exception.status_code, 404)

    def test_native_update_conversion_addition_and_canonical_collision_are_rejected(self):
        invalid = [{"native": node_update(timeout=1)}, {"missing": node_update(timeout=1)},
                   {"Web_Chart": {"artifacts": {"image": {"type": "tosca.artifacts.Deployment.Image.Container.Docker"}}}},
                   {"Web_Chart": node_update(timeout=1), "web-chart": node_update(timeout=2)}]
        for nodes in invalid:
            with self.subTest(nodes=nodes), self.assertRaises(self.rt.router.HTTPException):
                call_service(self.rt, service_update(nodes))
            self.assertEqual(self.rt.broker.patches, [])

    def test_running_target_is_eligible_and_transient_operations_conflict(self):
        for status in (UPDATING, "urn:ngsi-ld:ServiceComponentStatus:Starting",
                       "urn:ngsi-ld:ServiceComponentStatus:Removing"):
            with self.subTest(status=status), load_patch_runtime() as rt:
                rt.broker.entities[SECOND]["serviceComponentStatus"] = status
                with self.assertRaises(rt.router.HTTPException) as caught:
                    call_service(rt)
                self.assertEqual(caught.exception.status_code, 409)
                self.assertEqual(rt.broker.patches, [])

    def test_invalid_helm_inputs_and_unsupported_field_deletion_are_rejected(self):
        invalid = [node_update(namespace=None), node_update(namespace=""), node_update(timeout=None),
                   node_update(timeout=False), node_update(envVars=[{"VALUES": None}]),
                   node_update(envVars=[{"VALUES": "[]"}]), node_update(to_delete="namespace"),
                   {"artifacts": {"image": {"file": "nginx:"}}},
                   {"artifacts": {"image": {"is_private": False}}},
                   {"artifacts": {"image": {"username": ""}}},
                   {"isJob": True}, {"infrastructureElement": "other"}, {"requirements": []},
                   {"requirements": [{"host": {"node_filter": {}}}], "interfaces": node_update(timeout=120)["interfaces"]},
                   node_update(timeout=120, cliArgs=[1])]
        for node in invalid:
            with self.subTest(node=node), self.assertRaises(self.rt.router.HTTPException) as caught:
                call_service(self.rt, service_update({"Web_Chart": node}))
            self.assertEqual(caught.exception.status_code, 400)
        for deletion in ("namespace", ""):
            with self.assertRaises(self.rt.router.HTTPException) as caught:
                call_service(self.rt, to_delete=deletion)
            self.assertEqual(caught.exception.status_code, 400)
        self.assertEqual(self.rt.broker.patches, [])

    def test_nested_deletion_directives_and_clearing_existing_cli_are_rejected(self):
        node = node_update(timeout=120)
        node["requirements"] = [{"host": {"to_delete": "area", "node_filter": {"properties": {
            "id": ["urn:ngsi-ld:InfrastructureElement:original-candidate"]}}}}]
        with self.assertRaises(self.rt.router.HTTPException) as caught:
            call_service(self.rt, service_update({"Web_Chart": node}))
        self.assertEqual(caught.exception.status_code, 400)
        self.rt.broker.entities[COMPONENT]["cliArgs"] = [{"key": "--legacy"}]
        with self.assertRaises(self.rt.router.HTTPException) as caught:
            call_service(self.rt, service_update({"Web_Chart": node_update(timeout=120, cliArgs=[])}))
        self.assertEqual(caught.exception.status_code, 400)
        self.assertEqual(self.rt.broker.patches, [])

    def test_values_are_opaque_to_deletion_directive_detection(self):
        call_service(self.rt, service_update({"Web_Chart": node_update(
            envVars=[{"VALUES": {"to_delete": "application-owned-value"}}], cliArgs=[])}))
        self.assertEqual(self.rt.broker.entities[COMPONENT]["envVars"][-1]["value"],
                         {"to_delete": "application-owned-value"})

    def test_unchanged_manual_requirements_are_accepted_and_migration_is_rejected(self):
        node = node_update(timeout=120)
        node["requirements"] = [{"host": {"node_filter": {"properties": {
            "id": ["urn:ngsi-ld:InfrastructureElement:original-candidate"]}}}}]
        call_service(self.rt, service_update({"Web_Chart": node}))
        self.assertNotIn("infrastructureElementRequirements", self.rt.broker.patches[0][1])
        with load_patch_runtime() as rt:
            node["requirements"][0]["host"]["node_filter"]["properties"]["id"] = [ASSIGNED]
            with self.assertRaises(rt.router.HTTPException) as caught:
                call_service(rt, service_update({"Web_Chart": node}))
            self.assertEqual(caught.exception.status_code, 400)
            self.assertEqual(rt.broker.patches, [])

    def test_validation_of_all_nodes_precedes_any_persistence(self):
        body = service_update({"Web_Chart": node_update(timeout=120), "missing": node_update(timeout=1)})
        with self.assertRaises(self.rt.router.HTTPException):
            call_service(self.rt, body)
        self.assertEqual(self.rt.broker.patches, [])
        self.assertEqual(self.rt.producer.messages, [])

    def test_broker_persistence_and_nats_delivery_failures_are_not_success(self):
        self.rt.broker.result = 207
        with self.assertRaises(self.rt.router.HTTPException) as caught:
            call_service(self.rt)
        self.assertEqual(caught.exception.status_code, 503)
        self.assertEqual(self.rt.producer.messages, [])
        self.rt.connect.assert_not_awaited()
        for error, cause in (({"code": 503, "description": "delivery failed"}, JetStreamError),
                             (NatsTimeoutError(), NatsTimeoutError)):
            with self.subTest(error=error), load_patch_runtime() as rt:
                rt.producer.publish_error = error
                with self.assertRaises(rt.router.HTTPException) as caught:
                    call_service(rt)
                self.assertEqual(caught.exception.status_code, 503)
                self.assertIsInstance(caught.exception.__cause__, rt.errors.ServiceUnavailableError)
                self.assertIsInstance(caught.exception.__cause__.__cause__, cause)
                self.assertEqual(len(rt.producer.messages), 1)
                rt.producer.drain.assert_awaited_once()
                self.assertIsNone(rt.nats._producer)
                self.assertEqual(rt.broker.entities[COMPONENT]["serviceComponentStatus"],
                                 "urn:ngsi-ld:ServiceComponentStatus:Failed")
                self.assertEqual(rt.broker.entities[SECOND]["serviceComponentStatus"], RUNNING)

    def test_broker_app_errors_keep_existing_http_mapping(self):
        for error_type, status in ((self.rt.errors.ServiceUnavailableError, 503),
                                   (self.rt.errors.PermissionDeniedError, 403),
                                   (self.rt.errors.UnauthenticatedError, 401)):
            with self.subTest(status=status):
                self.rt.broker.error = error_type("broker error")
                with self.assertRaises(self.rt.router.HTTPException) as caught:
                    call_service(self.rt)
                self.assertEqual(caught.exception.status_code, status)

    def test_invalid_tosca_structure_and_missing_changes_are_bad_requests(self):
        for body in ({}, service_update({}), service_update({"Web_Chart": {}}),
                     dict(service_update(), serviceOverlay=True), dict(service_update(), serviceOverlay=None),
                     dict(service_update(), description=None), ["json-patch-operation"]):
            with self.subTest(body=body), self.assertRaises(self.rt.router.HTTPException) as caught:
                call_service(self.rt, body)
            self.assertEqual(caught.exception.status_code, 400)

    def test_existing_service_put_reallocation_remains_registered_and_unchanged(self):
        routes = {(route.path, frozenset(route.methods)) for route in self.rt.router.router.routes}
        self.assertIn(("/hlo_fe/services/{service_id}", frozenset({"PUT"})), routes)
        source = ast.parse((ROOT / "src/app/api/routers.py").read_text())
        current = {node.name: node for node in source.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
        self.assertEqual(current["re_allocate"].args.args[0].arg, "background_tasks")
        self.assertIn(("/hlo_fe/services/{service_id}/component/{service_component}", frozenset({"PATCH"})), routes)

    def test_existing_put_guard_blocks_running_and_updating_without_scheduling(self):
        for status in (RUNNING, UPDATING):
            with self.subTest(status=status):
                for identity in (COMPONENT, SECOND, NATIVE):
                    self.rt.broker.entities[identity]["serviceComponentStatus"] = status
                tasks = BackgroundTasks()
                with self.assertRaises(self.rt.router.HTTPException):
                    asyncio.run(self.rt.router.re_allocate(tasks, SERVICE))
                self.assertEqual(tasks.tasks, [])
                self.assertEqual(self.rt.broker.patches, [])
                self.assertEqual(self.rt.producer.messages, [])


class JetStreamConnectionTests(unittest.TestCase):
    def test_concurrent_first_publications_share_connection_and_receive_distinct_acks(self):
        with load_patch_runtime() as rt:
            async def connect(**kwargs):
                # Let the second publication start before the first connects.
                await asyncio.sleep(0)
                return OfflineNats()

            async def publish_pair():
                return await asyncio.gather(rt.nats._publish_async(SERVICE, 1),
                                            rt.nats._publish_async(SERVICE, 1))

            rt.connect.side_effect = connect
            acks = rt.nats._run(publish_pair(), timeout=5)
            rt.connect.assert_awaited_once()
            self.assertEqual(acks, [PubAck(stream="HLO", seq=1), PubAck(stream="HLO", seq=2)])

    def test_stream_lookup_failure_closes_uncached_connection_and_allows_retry(self):
        with load_patch_runtime() as rt:
            rt.producer.request = AsyncMock(side_effect=NatsTimeoutError())
            rt.producer.close = AsyncMock()
            with self.assertRaises(rt.errors.ServiceUnavailableError) as caught:
                rt.nats.produce_message(SERVICE)
            self.assertIsInstance(caught.exception.__cause__, NatsTimeoutError)
            rt.producer.close.assert_awaited_once()
            self.assertIsNone(rt.nats._producer)
            retry = OfflineNats()
            rt.connect.return_value = retry
            rt.nats.produce_message(SERVICE)
            self.assertEqual(len(retry.messages), 1)
            self.assertEqual(rt.connect.await_count, 2)


class AllocationPublicationTests(unittest.TestCase):
    def check_allocation(self, method, *, timeout):
        broker = MemoryBroker({} if method == "POST" else broker_fixture())
        with load_patch_runtime(broker) as rt:
            tasks = BackgroundTasks()
            if method == "POST":
                descriptor = (ROOT / "tests/fixtures/helm_service.yaml").read_text()
                response = asyncio.run(rt.router.allocate_service(tasks, SERVICE, descriptor))
                targets = {COMPONENT, SERVICE + ":Component:image-worker"}
            else:
                targets = {COMPONENT, SECOND, NATIVE}
                broker.entities[SERVICE]["actionType"] = "FINISHED"
                for identity in targets:
                    broker.entities[identity]["serviceComponentStatus"] = "urn:ngsi-ld:ServiceComponentStatus:Finished"
                response = asyncio.run(rt.router.re_allocate(tasks, SERVICE))

            self.assertEqual(response.status_code, 202)
            self.assertEqual(response.headers["location"], f"/hlo_fe/services/{SERVICE}")
            self.assertEqual(len(tasks.tasks), 1)
            rt.connect.assert_not_awaited()
            if timeout:
                rt.producer.publish_error = NatsTimeoutError()
            asyncio.run(tasks())
            self.assertEqual(broker.entities[COMPONENT]["containerType"], "HelmChart")
            self.assertEqual(broker.entities[SERVICE]["actionType"], "FINISHED" if timeout else "DEPLOYING")
            self.assertEqual(len(rt.producer.messages), 1)
            wire = rt.producer.messages[0]["payload"]
            self.assertEqual(rt.nats.front_end_pb2.HLODataAggregatorOutput.FromString(wire).service.id, SERVICE)

            statuses = asyncio.run(rt.router.get_service_status(SERVICE))
            expected = "urn:ngsi-ld:ServiceComponentStatus:" + ("Failed" if timeout else "Starting")
            self.assertEqual({s["id"]: s["serviceComponentStatus"] for s in statuses},
                             {identity: expected for identity in targets})
            self.assertEqual(len(rt.producer.messages), 1)

    def test_create_and_reallocate_publish_service_id_then_allow_status_polling(self):
        for method in ("POST", "PUT"):
            with self.subTest(method=method):
                self.check_allocation(method, timeout=False)

    def test_create_and_reallocate_mark_components_failed_on_ack_timeout(self):
        for method in ("POST", "PUT"):
            with self.subTest(method=method):
                self.check_allocation(method, timeout=True)


if __name__ == "__main__":
    unittest.main()
