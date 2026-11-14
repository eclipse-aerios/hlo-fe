"""Native PATCH merging is pure and preserves omission/transport semantics."""
import copy
import unittest

from test_helm_patch import load_patch_runtime, node_update, SERVICE


COMPONENT = SERVICE + ":Component:native"


def native_entity():
    return {
        "id": COMPONENT,
        "type": "ServiceComponent",
        "service": SERVICE,
        "containerType": "Docker",
        "containerImage": "registry.invalid:5000/team/app:old",
        "infrastructureElement": "urn:ngsi-ld:InfrastructureElement:assigned",
        "envVars": [{"key": "KEEP", "value": "retained"},
                    {"key": "MODE", "value": "before"},
                    {"key": "VALUES", "value": "ordinary string"}],
        "cliArgs": [{"key": "--old", "value": "argument"}],
        "isPrivate": True,
        "repoUsername": "existing-user",
        "repoPassword": "existing-password",
        "isJob": False,
        "exposePorts": True,
        "networkPorts": ["urn:ngsi-ld:NetworkPort:existing"],
    }


class NativePatchMergerTests(unittest.TestCase):
    def setUp(self):
        self.context = load_patch_runtime()
        self.rt = self.context.__enter__()
        self.addCleanup(self.context.__exit__, None, None, None)
        self.existing = native_entity()

    def merge(self, node, existing=None):
        existing = self.existing if existing is None else existing
        before = copy.deepcopy(existing)
        parsed = self.rt.models.HelmNodeUpdate(**node)
        try:
            return self.rt.generator.AerOSContinuumEnitiesGenerator.update_native_component(
                COMPONENT, parsed, existing)
        finally:
            self.assertEqual(existing, before)
            self.assertEqual(self.rt.broker.patches, [])
            self.assertEqual(self.rt.producer.messages, [])

    def test_full_image_replacement_retains_registry_ports_paths_tags_and_digests(self):
        for image in ("nginx:1.27", "docker.private.invalid:5000/team/app:2.0",
                      "registry.invalid:5443/team/app@sha256:" + "a" * 64,
                      "[2001:db8::1]:5000/team/app:latest"):
            with self.subTest(image=image):
                changes = self.merge({"artifacts": {"application_image": {"file": image}}})
                self.assertEqual(changes, {"containerImage": image})

    def test_mirrored_container_resource_tracks_successive_image_replacements(self):
        existing = native_entity()
        existing["containerResource"] = existing["containerImage"]
        for image in ("nginx:1.27", "registry.invalid:5000/team/app:next"):
            with self.subTest(image=image):
                changes = self.merge({"artifacts": {"image": {"file": image}}}, existing)
                self.assertEqual(changes, {"containerImage": image, "containerResource": image})
                existing.update(changes)
                self.assertEqual(self.merge({"artifacts": {"image": {"file": image}}}, existing), {})

    def test_image_replacement_does_not_introduce_omitted_or_empty_resource(self):
        for resource in (None, ""):
            with self.subTest(resource=resource):
                existing = native_entity()
                existing["containerResource"] = resource
                self.assertEqual(self.merge({"artifacts": {"image": {"file": "nginx:1.27"}}}, existing),
                                 {"containerImage": "nginx:1.27"})

    def test_explicit_repository_pair_does_not_drop_real_docker_registry(self):
        for repository, expected in (
                ("docker_hub", "nginx:1.27"),
                ("docker.private.invalid:5000/team", "docker.private.invalid:5000/team/nginx:1.27")):
            with self.subTest(repository=repository):
                changes = self.merge({"artifacts": {"application_image": {
                    "file": "nginx:1.27", "repository": repository,
                    "type": "tosca.artifacts.Deployment.Image.Container.Docker"}}})
                self.assertEqual(changes, {"containerImage": expected})

    def test_omitted_image_and_runtime_options_are_not_added_to_changes(self):
        changes = self.merge(node_update(envVars=[{"MODE": "after"}]))
        self.assertEqual(set(changes), {"envVars"})
        self.assertEqual(changes["envVars"], [
            {"key": "KEEP", "value": "retained"},
            {"key": "MODE", "value": "after"},
            {"key": "VALUES", "value": "ordinary string"},
        ])

    def test_environment_additions_preserve_positions_and_native_values_strings(self):
        changes = self.merge(node_update(envVars=[
            {"MODE": "after"}, {"VALUES": '{"replicas":2}'}, {"COUNT": 0}, {"ENABLED": False}]))
        self.assertEqual(changes["envVars"], [
            {"key": "KEEP", "value": "retained"},
            {"key": "MODE", "value": "after"},
            {"key": "VALUES", "value": '{"replicas":2}'},
            {"key": "COUNT", "value": "0"},
            {"key": "ENABLED", "value": "False"},
        ])

    def test_cli_replacement_keeps_order_and_repeated_arguments(self):
        changes = self.merge(node_update(cliArgs=[
            {"--set": "first"}, {"--flag": ""}, {"--set": "second"}]))
        self.assertEqual(changes, {"cliArgs": [
            {"key": "--set", "value": "first"},
            {"key": "--flag", "value": ""},
            {"key": "--set", "value": "second"},
        ]})

    def test_native_no_op_does_not_reorder_environment_or_add_updating(self):
        self.assertEqual(self.merge(node_update(envVars=[{"MODE": "before"}])), {})
        self.assertEqual(self.merge({"artifacts": {"image": {
            "file": self.existing["containerImage"]}}}), {})
        self.assertEqual(self.merge(node_update(cliArgs=[{"--old": "argument"}])), {})
        self.assertEqual(self.merge({}), {})

    def test_key_only_existing_argument_is_equivalent_to_empty_flag_value(self):
        for value in ({"key": "--flag"}, {"key": "--flag", "value": None}):
            with self.subTest(value=value):
                existing = native_entity()
                existing["cliArgs"] = [value]
                self.assertEqual(self.merge(node_update(cliArgs=[{"--flag": ""}]), existing), {})

    def test_malformed_stored_cli_is_rejected_as_validation_failure(self):
        for value in ("--old argument", ["--old"], [{"value": "missing key"}],
                      [{"key": "--old", "value": {"unsupported": True}}]):
            with self.subTest(value=value):
                existing = native_entity()
                existing["cliArgs"] = value
                with self.assertRaises(ValueError):
                    self.merge(node_update(cliArgs=[{"--new": "argument"}]), existing)

    def test_image_only_update_rejects_malformed_stored_environment_or_cli(self):
        for field in ("envVars", "cliArgs"):
            for stored in (False, {}, "bad configuration", [{"key": "VALUE", "value": True}],
                           [{"key": "VALUE", "value": 1}], [{"key": "VALUE", "value": {"bad": "shape"}}]):
                with self.subTest(field=field, stored=stored):
                    existing = native_entity()
                    existing[field] = stored
                    with self.assertRaises(ValueError):
                        self.merge({"artifacts": {"image": {"file": "nginx:1.27"}}}, existing)

    def test_rejects_ambiguous_repository_changes_and_credentials(self):
        artifacts = [{"repository": "registry.invalid/team"},
                     {"file": "nginx:1.27", "username": "new-user"},
                     {"file": "nginx:1.27", "password": ""},
                     {"file": "nginx:1.27", "is_private": False}]
        for artifact in artifacts:
            with self.subTest(artifact=artifact), self.assertRaises(ValueError):
                self.merge({"artifacts": {"application_image": artifact}})

    def test_rejects_helm_conversion_unknown_artifacts_and_invalid_image_references(self):
        artifacts = [{"type": "tosca.artifacts.Deployment.Image.Container.HelmChart"},
                     {"type": "unknown"}]
        artifacts.extend({"file": image} for image in
                         ("", "nginx:1 bad", "https://registry.invalid/nginx", "repo|nginx:1",
                          "/", ":", "@", "registry.invalid/", "nginx@", "nginx:",
                          "registry.invalid//app", "registry.invalid:bad/app", "nginx?tag=1",
                          "nginx@sha256:abc", "registry.invalid/team/:latest"))
        for artifact in artifacts:
            with self.subTest(artifact=artifact), self.assertRaises(ValueError):
                self.merge({"artifacts": {"application_image": artifact}})

    def test_rejects_collection_clears_and_unrepresentable_native_values(self):
        invalid = [node_update(envVars=[]), node_update(cliArgs=[]),
                   node_update(envVars=[{"VALUES": {"replicas": 2}}]),
                   node_update(envVars=[{"MODE": None}]),
                   node_update(envVars=[{"MODE": "one"}, {"MODE": "two"}]),
                   node_update(cliArgs=[{"--flag": None}])]
        for node in invalid:
            with self.subTest(node=node), self.assertRaises(ValueError):
                self.merge(node)

    def test_rejects_unsupported_native_fields_even_when_false(self):
        invalid = [node_update(namespace="other"), node_update(timeout=10),
                   node_update(exposePorts=False), node_update(privileged=False),
                   node_update(resources={"cpu": "1"}), node_update(ports=[]),
                   {"requirements": []}, {"isJob": False}]
        for node in invalid:
            with self.subTest(node=node), self.assertRaises(ValueError):
                self.merge(node)
        existing = native_entity()
        existing["isJob"] = True
        with self.assertRaises(ValueError):
            self.merge(node_update(envVars=[{"MODE": "after"}]), existing)

    def test_image_only_update_rejects_retained_key_characters_without_repair(self):
        for field, key in (("envVars", "BAD=NAME"), ("envVars", "BAD\x00NAME"),
                           ("cliArgs", "BAD\x00ARG")):
            with self.subTest(field=field, key=key):
                existing = native_entity()
                existing[field] = [{"key": key, "value": "retained"}]
                with self.assertRaises(ValueError):
                    self.merge({"artifacts": {"image": {"file": "nginx:1.27"}}}, existing)

    def test_retained_runtime_flags_reject_non_boolean_values_even_when_falsy(self):
        for field in ("exposePorts", "isPrivate", "isJob"):
            for value in ("false", "true", 0, 1, 0.0, "", [], {}):
                with self.subTest(field=field, value=value):
                    existing = native_entity()
                    existing[field] = value
                    with self.assertRaises(ValueError):
                        self.merge({"artifacts": {"image": {"file": "nginx:1.27"}}}, existing)

    def test_valid_retained_boolean_none_flags_and_cli_equals_allow_noops(self):
        for value in (False, True, None):
            with self.subTest(value=value):
                existing = native_entity()
                existing.update(exposePorts=value, isPrivate=value, isJob=None if value is None else False,
                                cliArgs=[{"key": "--set=value", "value": "first"},
                                         {"key": "--set=value", "value": "second"}])
                self.assertEqual(self.merge({}, existing), {})
                self.assertEqual(self.merge(node_update(cliArgs=[
                    {"--set=value": "first"}, {"--set=value": "second"}]), existing), {})

    def test_cli_equals_keys_can_be_replaced_with_repeated_ordered_values(self):
        self.assertEqual(self.merge(node_update(cliArgs=[
            {"--set=value": "first"}, {"--set=value": "second"}])), {"cliArgs": [
                {"key": "--set=value", "value": "first"},
                {"key": "--set=value", "value": "second"}]})


if __name__ == "__main__":
    unittest.main()
