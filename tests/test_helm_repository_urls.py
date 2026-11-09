"""Helm repository validation against the SAFE-6G CRD's repository forms."""
import asyncio
import copy
import unittest

import yaml

from test_helm_deployment import TOSCA, component, fixture, generate
from test_helm_patch import (COMPONENT, SERVICE, call_service,
                             load_patch_runtime, service_update)


HTTP_REPOSITORIES = (
    "http://charts.example.invalid",
    "http://charts.example.invalid:8080/public",
    "https://charts.example.invalid/",
    "https://charts.example.invalid/public/chart-repo_v1.2~stable/",
)
OCI_REPOSITORIES = (
    "oci://registry.example.invalid/charts",
    "oci://localhost:5000/team/charts_v1/chart.repo-2",
)
# Repository references in SAFE-6G's checked-in Helm TOSCA examples.
SAFE_REPOSITORIES = (
    "https://charts.bitnami.com/bitnami",
    "oci://registry-1.docker.io/bitnamicharts",
    "https://gitlab.aeros-project.eu/api/v4/projects/65/packages/helm/stable",
)
QUERY_OR_FRAGMENT_REPOSITORIES = tuple(
    base + suffix
    for base in ("http://charts.example.invalid/public",
                 "https://charts.example.invalid/public",
                 "oci://registry.example.invalid/charts")
    for suffix in ("?token=test", "#fragment", "?", "#")
)
OTHER_UNSUPPORTED_REPOSITORIES = (
    "ftp://charts.example.invalid/public",
    "https://user:password@charts.example.invalid/public",
    "https://charts.example.invalid/public%20charts",
    "https://charts.example.invalid/public charts",
    "https://charts.example.invalid/public|other",
    "https://charts.example.invalid:bad/public",
    "https://charts.example.invalid/public\n",
    "oci://registry.example.invalid",
    "oci://registry.example.invalid/Charts",
    "oci://registry.example.invalid/charts/",
    "oci://registry.example.invalid/charts//other",
)


def create_descriptor(repository):
    data = fixture()
    data["node_templates"]["Web_Chart"]["artifacts"]["application_image"]["repository"] = repository
    return data


def update_descriptor(repository):
    return {"artifacts": {"application_image": {"repository": repository}}}


class HelmRepositoryURLTests(unittest.TestCase):
    def assert_create_accepts(self, repositories):
        for repository in repositories:
            with self.subTest(repository=repository):
                data = create_descriptor(repository)
                self.assertIsNotNone(TOSCA.validate_tosca(yaml.safe_dump(data)))
                self.assertEqual(component(generate(data)).containerResource,
                                 repository + "|nginx:18.2.4")

    def test_http_and_https_create_repositories_are_preserved(self):
        self.assert_create_accepts(HTTP_REPOSITORIES)

    def test_supported_oci_create_references_are_preserved(self):
        self.assert_create_accepts(OCI_REPOSITORIES)

    def test_existing_safe_6g_repository_examples_are_preserved(self):
        self.assert_create_accepts(SAFE_REPOSITORIES)

    def test_create_rejects_queries_and_fragments_before_generation(self):
        for repository in QUERY_OR_FRAGMENT_REPOSITORIES:
            with self.subTest(repository=repository):
                self.assertIsNone(TOSCA.validate_tosca(
                    yaml.safe_dump(create_descriptor(repository))))

    def test_create_rejects_other_repository_forms_outside_the_crd_contract(self):
        for repository in OTHER_UNSUPPORTED_REPOSITORIES:
            with self.subTest(repository=repository):
                self.assertIsNone(TOSCA.validate_tosca(
                    yaml.safe_dump(create_descriptor(repository))))

    def test_service_patch_accepts_supported_repositories_without_normalizing(self):
        for repository in HTTP_REPOSITORIES + OCI_REPOSITORIES + SAFE_REPOSITORIES:
            with self.subTest(repository=repository), load_patch_runtime() as runtime:
                call_service(runtime, service_update({"Web_Chart": update_descriptor(repository)}))
                self.assertEqual(runtime.broker.entities[COMPONENT]["containerResource"],
                                 repository + "|nginx:1.0.0")
                self.assertEqual(len(runtime.producer.messages), 1)

    def test_component_patch_accepts_supported_repositories_without_normalizing(self):
        for repository in HTTP_REPOSITORIES + OCI_REPOSITORIES + SAFE_REPOSITORIES:
            with self.subTest(repository=repository), load_patch_runtime() as runtime:
                asyncio.run(runtime.router.update_service_component(
                    SERVICE, "Web_Chart", yaml.safe_dump(update_descriptor(repository)), None))
                self.assertEqual(runtime.broker.entities[COMPONENT]["containerResource"],
                                 repository + "|nginx:1.0.0")
                self.assertEqual(len(runtime.producer.messages), 1)

    def test_both_patch_endpoints_reject_unsupported_urls_without_writes_or_publication(self):
        for repository in QUERY_OR_FRAGMENT_REPOSITORIES + OTHER_UNSUPPORTED_REPOSITORIES:
            for endpoint in ("service", "component"):
                with self.subTest(repository=repository, endpoint=endpoint), load_patch_runtime() as runtime:
                    before = copy.deepcopy(runtime.broker.entities)
                    node = update_descriptor(repository)
                    with self.assertRaises(runtime.router.HTTPException) as caught:
                        if endpoint == "service":
                            call_service(runtime, service_update({"Web_Chart": node}))
                        else:
                            asyncio.run(runtime.router.update_service_component(
                                SERVICE, "Web_Chart", yaml.safe_dump(node), None))
                    self.assertEqual(caught.exception.status_code, 400)
                    self.assertEqual(runtime.broker.entities, before)
                    self.assertEqual(runtime.broker.patches, [])
                    self.assertEqual(runtime.producer.messages, [])

    def test_native_container_repository_validation_is_unchanged(self):
        for repository in ("docker_hub", "ghcr.io/team", "registry.example.invalid/team?tag=x#latest"):
            with self.subTest(repository=repository):
                artifact = TOSCA.ArtifactModel(
                    file="busybox:1.36", repository=repository,
                    type="tosca.artifacts.Deployment.Image.Container.Docker")
                self.assertEqual(artifact.repository, repository)


if __name__ == "__main__":
    unittest.main()
