"""DELETE/PATCH conflict regressions through real FE helpers and publisher."""
import asyncio
import copy
import unittest
from unittest.mock import patch

from nats.errors import TimeoutError as NatsTimeoutError

from test_helm_patch import (
    COMPONENT, NATIVE, SECOND, SERVICE, UPDATING, MemoryBroker,
    broker_fixture, load_patch_runtime,
)


REMOVING = "urn:ngsi-ld:ServiceComponentStatus:Removing"
FAILED = "urn:ngsi-ld:ServiceComponentStatus:Failed"
STARTING = "urn:ngsi-ld:ServiceComponentStatus:Starting"
OVERLOAD = "urn:ngsi-ld:ServiceComponentStatus:Overload"


class HelmDeleteGuardTests(unittest.TestCase):
    def assert_delete_conflict(self, *, force=False, mixed=True,
                               action="DEPLOYED"):
        entities = broker_fixture()
        if not mixed:
            entities = {key: value for key, value in entities.items()
                        if value.get("type") != "ServiceComponent" or key == COMPONENT}
        # Put UPDATING last: a one-pass mutate/check loop would already have
        # marked both other components REMOVING before detecting the conflict.
        identity = NATIVE if mixed else COMPONENT
        entities[identity]["serviceComponentStatus"] = UPDATING
        entities[SERVICE]["actionType"] = action
        broker = MemoryBroker(entities)
        with load_patch_runtime(broker=broker) as rt:
            before = copy.deepcopy(broker.entities)
            with self.assertRaises(rt.router.HTTPException) as caught:
                asyncio.run(rt.router.deallocate_service(SERVICE, force=force))
            self.assertEqual(caught.exception.status_code, 409)
            self.assertIn("UPDATING", caught.exception.detail)
            self.assertEqual(broker.entities, before)
            self.assertEqual(broker.patches, [])
            # No work reaches JetStream, so neither an update nor a removal can
            # start in the mocked downstream pipeline for this DELETE.
            self.assertEqual(rt.producer.messages, [])

    def test_normal_delete_rejects_single_updating_component(self):
        self.assert_delete_conflict(mixed=False)

    def test_forced_delete_rejects_single_updating_component(self):
        self.assert_delete_conflict(force=True, mixed=False)

    def test_normal_delete_rejects_mixed_service_before_any_mutation(self):
        self.assert_delete_conflict()

    def test_forced_delete_rejects_mixed_service_before_any_mutation(self):
        self.assert_delete_conflict(force=True)

    def test_already_destroying_does_not_bypass_updating_guard(self):
        for force in (False, True):
            with self.subTest(force=force):
                self.assert_delete_conflict(force=force, action="DESTROYING")

    def test_removal_helper_checks_all_components_before_writes(self):
        for force in (False, True):
            with self.subTest(force=force), load_patch_runtime() as rt:
                rt.broker.entities[NATIVE]["serviceComponentStatus"] = UPDATING
                before = copy.deepcopy(rt.broker.entities)
                with self.assertRaises(rt.errors.ConflictError):
                    rt.continuum.set_service_components_removing(SERVICE, force=force)
                self.assertEqual(rt.broker.entities, before)
                self.assertEqual(rt.broker.patches, [])
                self.assertEqual(rt.producer.messages, [])

    def test_update_observed_by_second_check_still_rejects_without_writes(self):
        for force in (False, True):
            with self.subTest(force=force), load_patch_runtime() as rt:
                real_gate = rt.continuum.can_deallocate_service

                def update_after_gate(*args, **kwargs):
                    decision = real_gate(*args, **kwargs)
                    rt.broker.entities[NATIVE]["serviceComponentStatus"] = UPDATING
                    return decision

                with patch.object(rt.continuum, "can_deallocate_service",
                                  side_effect=update_after_gate):
                    with self.assertRaises(rt.router.HTTPException) as caught:
                        asyncio.run(rt.router.deallocate_service(SERVICE, force=force))
                self.assertEqual(caught.exception.status_code, 409)
                self.assertEqual(rt.broker.patches, [])
                self.assertEqual(rt.producer.messages, [])
                self.assertEqual(rt.broker.entities[SERVICE]["actionType"], "DEPLOYED")

    def test_normal_delete_without_updating_preserves_existing_pipeline(self):
        with load_patch_runtime() as rt:
            response = asyncio.run(rt.router.deallocate_service(SERVICE, force=False))
            self.assertEqual(response.status_code, 202)
            self.assertEqual(response.headers["location"], f"/hlo_fe/services/{SERVICE}")
            self.assertEqual(rt.broker.entities[SERVICE]["actionType"], "DESTROYING")
            for identity in (COMPONENT, SECOND, NATIVE):
                self.assertEqual(rt.broker.entities[identity]["serviceComponentStatus"], REMOVING)
            self.assertEqual(len(rt.producer.messages), 1)
            message = rt.nats.front_end_pb2.HLODataAggregatorOutput.FromString(
                rt.producer.messages[0]["payload"])
            self.assertEqual(message.service.id, SERVICE)

    def test_delete_ack_timeout_reverts_only_deallocation_intent(self):
        with load_patch_runtime() as rt:
            rt.broker.entities[SECOND]["serviceComponentStatus"] = FAILED
            before = copy.deepcopy(rt.broker.entities)
            rt.producer.publish_error = NatsTimeoutError()
            with self.assertRaises(rt.router.HTTPException) as caught:
                asyncio.run(rt.router.deallocate_service(SERVICE, force=False))
            self.assertEqual(caught.exception.status_code, 503)
            self.assertIsInstance(caught.exception.__cause__, rt.errors.ServiceUnavailableError)
            self.assertEqual(len(rt.producer.messages), 1)
            self.assertEqual(rt.broker.entities, before)
            self.assertNotIn(SECOND, [identity for identity, _ in rt.broker.patches])

    def test_forced_delete_retains_existing_non_updating_status_rules(self):
        with load_patch_runtime() as rt:
            rt.broker.entities[COMPONENT]["serviceComponentStatus"] = FAILED
            rt.broker.entities[SECOND]["serviceComponentStatus"] = STARTING
            rt.broker.entities[NATIVE]["serviceComponentStatus"] = OVERLOAD
            response = asyncio.run(rt.router.deallocate_service(SERVICE, force=True))
            self.assertEqual(response.status_code, 202)
            self.assertEqual(rt.broker.entities[SERVICE]["actionType"], "DESTROYING")
            self.assertEqual(rt.broker.entities[COMPONENT]["serviceComponentStatus"], REMOVING)
            self.assertEqual(rt.broker.entities[SECOND]["serviceComponentStatus"], REMOVING)
            # Existing forced behavior leaves other blocked states untouched.
            self.assertEqual(rt.broker.entities[NATIVE]["serviceComponentStatus"], OVERLOAD)
            self.assertEqual(len(rt.producer.messages), 1)

    def test_already_destroying_without_updating_remains_idempotent(self):
        with load_patch_runtime() as rt:
            rt.broker.entities[SERVICE]["actionType"] = "DESTROYING"
            before = copy.deepcopy(rt.broker.entities)
            response = asyncio.run(rt.router.deallocate_service(SERVICE, force=True))
            self.assertEqual(response.status_code, 202)
            self.assertEqual(rt.broker.entities, before)
            self.assertEqual(rt.broker.patches, [])
            self.assertEqual(rt.producer.messages, [])


if __name__ == "__main__":
    unittest.main()
