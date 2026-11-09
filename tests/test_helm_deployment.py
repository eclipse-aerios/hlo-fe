"""Offline TOSCA -> component -> NGSI-LD deployment tests, without app startup."""
import importlib.util
from datetime import date
import json
import pathlib
import sys
import types
import unittest
from unittest.mock import Mock, patch

import yaml
from pydantic import ValidationError


ROOT = pathlib.Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/helm_service.yaml"


def load_frontend():
    """Stub external clients, leaving the production parser and generators intact."""
    modules = {}
    for name in ("app", "app.app_models", "app.services", "app.api_clients", "app.utils"):
        package = types.ModuleType(name)
        package.__path__ = []
        modules[name] = package
    for name, attrs in {
        "app.utils.log": {"get_app_logger": lambda: Mock()},
        "app.services.continuum": {"get_host_domain": lambda: "urn:ngsi-ld:Domain:host"},
        "app.api_clients.cb_client": {"CBClient": lambda: Mock(create_entity=Mock(return_value=201))},
        "app.config": {"DEV": False},
    }.items():
        module = types.ModuleType(name)
        module.__dict__.update(attrs)
        modules[name] = module
    loaded = {}
    with patch.dict(sys.modules, modules):
        for name, path in (
            ("app.app_models.aeros_continuum", "app_models/aeros_continuum.py"),
            ("app.app_models.tosca_models", "app_models/tosca_models.py"),
            ("app.services.aerOS_contrinuum_generator", "services/aerOS_contrinuum_generator.py"),
            ("app.services.aeros_ngsild", "services/aeros_ngsild.py"),
        ):
            spec = importlib.util.spec_from_file_location(name, ROOT / "src/app" / path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            parent, _, child = name.rpartition(".")
            setattr(sys.modules[parent], child, module)
            spec.loader.exec_module(module)
            loaded[child] = module
    return loaded


MODULES = load_frontend()
TOSCA = MODULES["tosca_models"]
MODELS = MODULES["aeros_continuum"]
GENERATOR = MODULES["aerOS_contrinuum_generator"]
NGSI = MODULES["aeros_ngsild"]
SERVICE = "urn:ngsi-ld:Service:helm-fixture"


def fixture():
    return yaml.safe_load(FIXTURE.read_text())


def generate(data):
    model = TOSCA.TOSCA(**data)
    return GENERATOR.AerOSContinuumEnitiesGenerator(SERVICE, model).run()


def component(entities, suffix="web-chart"):
    return next(e for e in entities if isinstance(e, MODELS.ServiceComponent)
                and e.id.endswith(":" + suffix))


class HelmFrontendTests(unittest.TestCase):
    def test_mixed_service_preserves_identities_placement_and_image_job(self):
        entities = generate(fixture())
        helm = component(entities)
        image = component(entities, "image-worker")
        self.assertEqual(helm.id, SERVICE + ":Component:web-chart")
        self.assertEqual(helm.service, SERVICE)
        self.assertEqual(helm.infrastructureElementRequirements,
                         helm.id + ":InfrastructureElementRequirements")
        requirements = next(e for e in entities if isinstance(e, MODELS.InfrastructureElementRequirements)
                            and e.id == helm.infrastructureElementRequirements)
        self.assertEqual(requirements.infrastructureElement,
                         ["urn:ngsi-ld:InfrastructureElement:k8s-first",
                          "urn:ngsi-ld:InfrastructureElement:k8s-second"])
        self.assertEqual(image.containerImage, "busybox:1.36")
        self.assertEqual(image.containerType, "Docker")
        self.assertIsNone(image.containerResource)
        self.assertTrue(image.isJob)
        self.assertTrue(image.exposePorts)
        self.assertEqual([(e.key, e.value) for e in image.envVars], [("MODE", "production")])
        self.assertEqual([(e.key, e.value) for e in image.cliArgs], [("--debug", "True")])
        port = next(e for e in entities if isinstance(e, MODELS.NetworkPort))
        self.assertEqual((port.portNumber, port.portProtocol), (53, "UDP"))

    def test_helm_chart_values_and_private_credentials(self):
        helm = component(generate(fixture()))
        self.assertEqual(helm.containerType, "HelmChart")
        self.assertEqual(helm.containerImage, "https://charts.example.invalid/public|nginx:18.2.4")
        self.assertEqual(helm.containerResource, helm.containerImage)
        self.assertEqual((helm.namespace, helm.timeout), ("workloads", "90"))
        self.assertTrue(helm.isPrivate)
        self.assertEqual((helm.repoUsername, helm.repoPassword), ("fixture-user", "fixture-password"))
        values = next(e.value for e in helm.envVars if e.key == "VALUES")
        self.assertEqual(values["service"], {"type": "NodePort"})
        self.assertIs(values["enabled"], True)

    def test_values_accept_dictionary_and_double_encoded_json(self):
        for value in ({"replicas": 2}, json.dumps(json.dumps({"replicas": 2}))):
            with self.subTest(value=value):
                data = fixture()
                data["node_templates"]["Web_Chart"]["interfaces"]["Standard"]["create"]["inputs"]["envVars"] = [{"VALUES": value}]
                self.assertEqual(component(generate(data)).envVars[0].value, {"replicas": 2})

    def test_helm_values_survive_other_interface_environment_entries(self):
        data = fixture()
        data["node_templates"]["Web_Chart"]["interfaces"]["Additional"] = {
            "create": {"inputs": {"envVars": [{"OTHER": "metadata"}]}}}
        helm = component(generate(data))
        self.assertEqual(next(e.value for e in helm.envVars if e.key == "VALUES")["fullnameOverride"],
                         "nginx-test")

    def test_optional_inputs_values_and_version_can_be_absent(self):
        data = fixture()
        node = data["node_templates"]["Web_Chart"]
        node["interfaces"] = {"Standard": {"create": {}}}
        node["artifacts"]["application_image"]["file"] = "nginx"
        helm = component(generate(data))
        self.assertEqual(helm.containerImage, "https://charts.example.invalid/public|nginx")
        self.assertEqual(helm.envVars, [])
        self.assertIsNone(helm.namespace)
        self.assertIsNone(helm.timeout)

    def test_oci_repository_is_preserved(self):
        data = fixture()
        data["node_templates"]["Web_Chart"]["artifacts"]["application_image"]["repository"] = "oci://registry.example.invalid/charts"
        self.assertEqual(component(generate(data)).containerResource,
                         "oci://registry.example.invalid/charts|nginx:18.2.4")

    def test_ngsild_persists_helm_metadata_and_legacy_image_fields(self):
        helm = component(generate(fixture()))
        writer = NGSI.AerosNgsild([])
        writer.create_service_component_entity(helm)
        entity = writer.cb_client.create_entity.call_args.kwargs["create_object"]
        self.assertTrue(writer.success)
        for key in ("containerImage", "containerResource", "containerType", "namespace", "timeout"):
            self.assertEqual(entity[key], {"type": "Property", "value": getattr(helm, key)})
        self.assertEqual(entity["service"], {"type": "Relationship", "object": SERVICE})
        self.assertEqual(entity["envVars"]["value"], [e.model_dump() for e in helm.envVars])
        self.assertEqual(entity["repoUsername"]["value"], "fixture-user")
        self.assertEqual(entity["repoPassword"]["value"], "fixture-password")

    def test_private_image_conventions_remain_unchanged(self):
        data = fixture()
        image = data["node_templates"]["image-worker"]["artifacts"]["application_image"]
        image.update(repository="ghcr.io/team", is_private=True, username="image-user", password="image-password")
        result = component(generate(data), "image-worker")
        self.assertEqual(result.containerImage, "ghcr.io/team/busybox:1.36")
        self.assertEqual((result.isPrivate, result.repoUsername, result.repoPassword),
                         (True, "image-user", "image-password"))

    def test_image_only_overlay_jobs_and_values_strings_are_unchanged(self):
        data = fixture()
        del data["node_templates"]["Web_Chart"]
        data["serviceOverlay"] = True
        inputs = data["node_templates"]["image-worker"]["interfaces"]["Standard"]["create"]["inputs"]
        inputs["envVars"] = [{"VALUES": "ordinary-string"}]
        entities = generate(data)
        self.assertTrue(next(e for e in entities if isinstance(e, MODELS.Service)).hasOverlay)
        self.assertEqual(component(entities, "image-worker").envVars[0].value, "ordinary-string")

    def test_invalid_helm_artifacts_are_rejected_by_existing_validation_entry(self):
        cases = ({"file": ""}, {"file": "nginx:"}, {"file": "nginx|bad"},
                 {"file": "bad/chart"}, {"file": "Bad_Name"}, {"file": "-bad"},
                 {"file": "nginx:1:2"}, {"repository": ""},
                 {"repository": "not-a-url"}, {"repository": "https://example.invalid|other"},
                 {"is_private": True, "password": None})
        for changes in cases:
            with self.subTest(changes=changes):
                data = fixture()
                data["node_templates"]["Web_Chart"]["artifacts"]["application_image"].update(changes)
                self.assertIsNone(TOSCA.validate_tosca(yaml.safe_dump(data)))

    def test_invalid_helm_inputs_are_rejected(self):
        cases = ({"envVars": [{"VALUES": "{bad-json}"}]},
                 {"envVars": [{"VALUES": "[]"}]}, {"envVars": [{"VALUES": None}]},
                 {"envVars": [{"VALUES": {}}, {"VALUES": {}}]},
                 {"envVars": "wrong-shape"}, {"namespace": 12},
                 {"namespace": ""}, {"namespace": "bad namespace"},
                 {"namespace": "bad_name"}, {"namespace": "a" * 64},
                 {"timeout": "5m"}, {"timeout": 0},
                 {"timeout": True})
        for changes in cases:
            with self.subTest(changes=changes):
                data = fixture()
                data["node_templates"]["Web_Chart"]["interfaces"]["Standard"]["create"]["inputs"].update(changes)
                with self.assertRaises(ValidationError):
                    TOSCA.TOSCA(**data)

    def test_helm_overlay_and_isjob_are_rejected(self):
        for overlay, job in ((True, False), (False, True)):
            with self.subTest(overlay=overlay, job=job):
                data = fixture()
                data["serviceOverlay"] = overlay
                data["node_templates"]["Web_Chart"]["isJob"] = job
                with self.assertRaises(ValidationError):
                    TOSCA.TOSCA(**data)

    def test_yaml_values_with_non_json_types_use_existing_validation_failure(self):
        for value in ({"releaseDate": date(2026, 11, 6)}, {"features": {"a", "b"}}):
            with self.subTest(value=value):
                data = fixture()
                data["node_templates"]["Web_Chart"]["interfaces"]["Standard"]["create"]["inputs"]["envVars"] = [{"VALUES": value}]
                with self.assertRaises(ValidationError):
                    TOSCA.TOSCA(**data)
                self.assertIsNone(TOSCA.validate_tosca(yaml.safe_dump(data)))

    def test_requirements_based_placement_is_preserved(self):
        data = fixture()
        properties = {"cpu_usage": {"less_or_equal": 0.4}, "cpu_arch": {"equal": "x86_64"},
                      "mem_size": {"greater_or_equal": "2048 MB"}, "energy_efficiency": {"greater_or_equal": "0"},
                      "green": {"greater_or_equal": "0"}, "realtime": {"equal": False},
                      "domain_id": {"equal": "urn:ngsi-ld:Domain:k8s"},
                      "area": {"coordinates": []}}
        data["node_templates"]["Web_Chart"]["requirements"][0]["host"]["node_filter"] = {
            "capabilities": [{"host": {"properties": properties}}]}
        entities = generate(data)
        helm = component(entities)
        req = next(e for e in entities if isinstance(e, MODELS.InfrastructureElementRequirements)
                   and e.id == helm.infrastructureElementRequirements)
        self.assertEqual((req.requiredCpuUsage, req.requiredRam), (40, 2048))
        self.assertEqual(req.cpuArchitecture, "urn:ngsi-ld:CpuArchitecture:x64")
        self.assertEqual(req.domainId, "urn:ngsi-ld:Domain:k8s")


if __name__ == "__main__":
    unittest.main()
