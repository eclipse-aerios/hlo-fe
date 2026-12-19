"""Offline PATCH integration across the four independent HLO repositories.

Each stage runs in a separate interpreter because their protobuf envelopes share
message names. The real serializers, update handlers and executor are exercised;
only broker, producer and HTTP boundaries are mocked.
"""
import json
from pathlib import Path
import unittest

import test_helm_pipeline as deployment_pipeline


WORKSPACE = Path(__file__).resolve().parents[2]
SERVICE = "urn:ngsi-ld:Service:abc123"
TARGET = SERVICE + ":Component:web-chart"
ASSIGNED = "urn:ngsi-ld:InfrastructureElement:actually-assigned"


FRONTEND = """
import asyncio, copy
import yaml
import test_helm_patch as fe
scenario = json.load(sys.stdin)
entities = fe.broker_fixture()
if scenario.get('single'):
    for identity in (fe.SECOND, fe.NATIVE):
        del entities[identity]
if scenario.get('automatic'):
    entities[entities[fe.COMPONENT]['infrastructureElementRequirements']].pop('infrastructureElement')
broker = fe.MemoryBroker(entities)
before = copy.deepcopy(broker.entities)
node = fe.node_update(envVars=[{'VALUES': {'replicaCount': 3, 'enabled': False}}], namespace='updated', timeout=180)
node['artifacts'] = {'application_image': {'file': 'nginx:2.0.0'}}
with fe.load_patch_runtime(broker) as rt:
    if scenario.get('component_endpoint'):
        response = asyncio.run(rt.router.update_service_component(
            fe.SERVICE, 'Web_Chart', yaml.safe_dump(node), None))
    else:
        response = fe.call_service(rt, fe.service_update({'Web_Chart': node}))
    assert 'initiated' in response['status']
    assert len(rt.producer.messages) == 1
    assert rt.producer.messages[0]['subject'] == fe.SUBJECT
    wire = rt.producer.messages[0]['payload']
    assert rt.nats.front_end_pb2.HLODataAggregatorOutput.FromString(wire).service.id == fe.SERVICE
    assert broker.entities[fe.COMPONENT]['serviceComponentStatus'] == fe.UPDATING
print(json.dumps(dict(broker=broker.entities, before=before, fe_wire=wire.hex(), scenario=scenario)))
"""


AGGREGATOR = deployment_pipeline.AGGREGATOR_SETUP + """
import copy
from unittest.mock import Mock, patch
payload = json.load(sys.stdin)
broker = payload['broker']
ie = da.candidate('actually-assigned').model_dump()
domain_id = 'urn:ngsi-ld:Domain:assigned-domain'
llo_id = 'urn:ngsi-ld:LowLevelOrchestrator:assigned-domain'
org_id = 'urn:ngsi-ld:Organization:fixture'
broker[domain_id] = dict(ie['domain'], id=domain_id, publicUrl='https://assigned-domain.invalid', owner=[org_id])
broker[llo_id] = dict(ie['lowLevelOrchestrator'], id=llo_id, domain=domain_id)
broker[org_id] = dict(id=org_id, type='Organization', name='Fixture')
ie.update(domain=domain_id, lowLevelOrchestrator=llo_id)
broker[ie['id']] = ie
client = Mock()
client.query_entity.side_effect = lambda entity_id, **kwargs: copy.deepcopy(broker[entity_id])
client.query_entities.side_effect = lambda *args, **kwargs: [copy.deepcopy(e) for e in broker.values() if e['type'] == 'ServiceComponent']
service_id = serializer.parse_from_bytes(bytes.fromhex(payload['fe_wire'])).service.id
with patch.object(da.NGSI, 'CBClient', return_value=client), patch.object(da.NGSI, 'get_helm_candidate') as initial_filter:
    requirements = da.NGSI.create_hlo_allocator_py(service_id)
initial_filter.assert_not_called()
assert requirements is not None
assert len(requirements) == 1
assert requirements[0].infrastructure_element_candidates == []
assert requirements[0].service_component_definition.infrastructureElement.id == ie['id']
assert all(call.kwargs.get('entity_id', call.args[0] if call.args else '') not in [
    e['infrastructureElementRequirements'] for e in broker.values() if e['type'] == 'ServiceComponent']
    for call in client.query_entity.call_args_list)
payload['wire'] = serializer.create_hloallocator_output(requirements).SerializeToString().hex()
print(json.dumps(payload))
"""


ALLOCATOR = deployment_pipeline.ALLOCATOR_SETUP + """
payload = json.load(sys.stdin)
message = alloc.ALLOCATOR.HLOAllocatorInput.FromString(bytes.fromhex(payload['wire']))
expected = message.service_component_requirements[0].service_component_definition.SerializeToString()
with patch.object(alloc.OUTPUT, 'CBClient') as client:
    client.return_value.query_entity.side_effect = lambda entity_id, **kwargs: payload['broker'][entity_id]
    output = alloc.OUTPUT.create_service_component_allocation(message.service_component_requirements)
assert output.service_component_allocations[0].new_allocated_service_component.SerializeToString() == expected
payload['wire'] = output.SerializeToString().hex()
print(json.dumps(payload))
"""


DEPLOYMENT = deployment_pipeline.DEPLOYMENT_SETUP + """
import asyncio, copy
import requests, yaml
payload = json.load(sys.stdin)
broker = payload['broker']
domain_calls, llo_calls, writes = [], [], []
def broker_patch(entity_id, upd_object):
    writes.append(dict(id=entity_id, attrs=copy.deepcopy(upd_object)))
    for key, value in upd_object.items():
        broker[entity_id][key] = copy.deepcopy(value.get('value', value.get('object')))
    return 204
def http_response(code, body=None, url=''):
    response = requests.Response()
    response.status_code, response.url = code, url
    response._content = b'' if code == 204 else json.dumps(body or {}).encode()
    if code == 204:
        response.json = Mock(side_effect=AssertionError('A successful LLO PATCH has no JSON body'))
    return response
with de.load_runtime() as rt:
    rt.cb.return_value.query_entity.side_effect = lambda entity_id, **kwargs: copy.deepcopy(broker[entity_id])
    rt.cb.return_value.query_entity_attrs.side_effect = lambda entity_id, **kwargs: copy.deepcopy(broker[entity_id])
    rt.cb.return_value.patch_entity.side_effect = broker_patch
    def llo_patch(url, **kwargs):
        llo_calls.append(dict(url=url, body=yaml.safe_load(kwargs['data']), headers=kwargs['headers']))
        return http_response(payload['scenario'].get('llo_status', 204), {'error': 'LLO rejected update'}, url)
    def domain_put(url, **kwargs):
        domain_calls.append(dict(url=url, body=copy.deepcopy(kwargs['json'])))
        assert set(kwargs['json']) == {'service_component'}
        allocation = rt.models.ServiceComponentAllocation(**kwargs['json']['service_component'])
        try:
            result = asyncio.run(rt.routers.update_service_component(allocation.id.rsplit(':Component:', 1)[0], allocation))
        except rt.routers.HTTPException as exc:
            return http_response(exc.status_code, {'detail': exc.detail}, url)
        return http_response(200, result, url)
    message = rt.envelopes.HLODeploymentEngineInput.FromString(bytes.fromhex(payload['wire']))
    plan = rt.loop._build_execution_plan(message)
    assert len(plan['component_level_calls']) == 1
    assert plan['component_level_calls'][0]['method_name'] == 'request_update_scompenent'
    with patch.object(rt.llo.requests, 'patch', side_effect=llo_patch), \
         patch.object(rt.client.requests, 'put', side_effect=domain_put), \
         patch.object(rt.client.requests, 'post', side_effect=AssertionError('PATCH cannot create resources')), \
         patch.object(rt.client.requests, 'delete', side_effect=AssertionError('PATCH cannot delete resources')):
        result = rt.loop._execute_execution_plan(plan)
        rt.loop._finalize_execution_result(plan, result)
payload.update(domain_calls=domain_calls, llo_calls=llo_calls, writes=writes, result=result)
print(json.dumps(payload))
"""


@unittest.skipUnless(all((WORKSPACE / name / 'tests').is_dir() for name in (
    'hlo-data-aggregator', 'hlo-allocator', 'hlo-deployment-engine')),
    'Cross-repository PATCH tests need the sibling HLO checkouts')
class HelmPatchPipelineTests(unittest.TestCase):
    stage = deployment_pipeline.HelmPipelineTests.stage

    def update(self, **scenario):
        payload = self.stage('hlo-fe', FRONTEND, scenario)
        payload = self.stage('hlo-data-aggregator', AGGREGATOR, payload)
        payload = self.stage('hlo-allocator', ALLOCATOR, payload)
        return self.stage('hlo-deployment-engine', DEPLOYMENT, payload)

    def check(self, payload, success=True):
        broker, before = payload['broker'], payload['before']
        self.assertEqual(broker[TARGET]['infrastructureElement'], ASSIGNED)
        self.assertEqual(broker[TARGET]['serviceComponentStatus'],
                         'urn:ngsi-ld:ServiceComponentStatus:' + ('Running' if success else 'Failed'))
        for identity, original in before.items():
            if identity != TARGET:
                self.assertEqual(broker[identity], original, identity)
        self.assertEqual(len(payload['domain_calls']), 1)
        domain = payload['domain_calls'][0]
        self.assertEqual(domain['url'], 'https://assigned-domain.invalid/hlo_al/services/' + SERVICE)
        nested = domain['body']['service_component']
        self.assertEqual(nested['infrastructure_element'], {'id': ASSIGNED, 'hostname': 'actually-assigned'})
        self.assertEqual(nested['orchestration_type'], 'ServiceComponentHelm')
        self.assertTrue(nested['isPrivate'])
        self.assertTrue(nested['exposePorts'])
        self.assertFalse(nested['isJob'])
        self.assertEqual(len(payload['llo_calls']), 1)
        call = payload['llo_calls'][0]
        self.assertTrue(call['url'].endswith('/aeros-service-abc123-component-web-chart?type=helm'))
        self.assertEqual(call['headers']['Content-Type'], 'application/yaml')
        spec = dict(call['body'])
        self.assertIsInstance(spec['envVars'], str)
        spec['envVars'] = json.loads(spec['envVars'])
        self.assertEqual(spec, dict(
            selectedIE={'id': ASSIGNED}, repoUrl='https://charts.invalid', chart='nginx', version='2.0.0',
            envVars={'replicaCount': 3, 'enabled': False}, namespace='updated', timeout='180',
            username='existing-user', password='existing-password'))
        for forbidden in ('apiVersion', 'kind', 'metadata', 'spec'):
            self.assertNotIn(forbidden, call['body'])
        self.assertTrue(all(write['id'] == TARGET for write in payload['writes']))
        results = payload['result']['component_level_results']
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]['success'], success)

    def test_single_helm_component_update_reaches_spec_only_llo_patch(self):
        self.check(self.update(single=True))

    def test_component_endpoint_updates_only_one_node_in_mixed_service(self):
        self.check(self.update(component_endpoint=True))

    def test_original_automatic_allocation_retains_actual_ie_and_domain(self):
        payload = self.update(automatic=True)
        self.check(payload)
        self.assertNotIn('infrastructureElement', payload['before'][
            payload['before'][TARGET]['infrastructureElementRequirements']])

    def test_llo_patch_failure_does_not_fail_unrelated_components(self):
        self.check(self.update(llo_status=500), success=False)


if __name__ == '__main__':
    unittest.main()
