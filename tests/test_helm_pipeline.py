"""Run the four real HLO stages offline in separate protobuf import contexts.

Run with unittest discovery from hlo-fe; sibling checkouts are optional outside
the multi-repository workspace. External broker/HTTP clients are mocked by each
repository's deployment test loader, while parsing and wire conversion are real.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = ROOT.parent
SIBLINGS = ("hlo-data-aggregator", "hlo-allocator", "hlo-deployment-engine")
SERVICE = "urn:ngsi-ld:Service:helm-fixture"


FRONTEND = """
import test_helm_deployment as fe
entities = fe.generate(json.load(sys.stdin))
writer = fe.NGSI.AerosNgsild(entities)
assert writer.run()
def simplify(entity):
    result = {}
    for key, value in entity.items():
        if isinstance(value, dict) and value.get('type') in ('Property', 'Relationship'):
            result[key] = value.get('value', value.get('object'))
        elif isinstance(value, list) and value and isinstance(value[0], dict) and value[0].get('type') == 'Relationship':
            result[key] = [entry['object'] for entry in value]
        else:
            result[key] = value
    return result
broker = {call.kwargs['create_object']['id']: simplify(call.kwargs['create_object'])
          for call in writer.cb_client.create_entity.call_args_list}
print(json.dumps(broker))
"""


# The sibling Helm test loader exposes its real protobuf serializer under
# the transport name. Older checkouts still export it as KAFKA.
AGGREGATOR_SETUP = """
import test_helm_deployment as da
serializer = da.NATS if hasattr(da, 'NATS') else da.KAFKA
"""


AGGREGATOR = AGGREGATOR_SETUP + """
import copy
from unittest.mock import Mock, patch
broker = json.load(sys.stdin)
for name, technology in [('k8s-first', 'Kubernetes'), ('k8s-second', 'Kubernetes'), ('docker-worker', 'Docker')]:
    ie = da.candidate(name, technology).model_dump()
    domain_id = 'urn:ngsi-ld:Domain:' + name
    llo_id = 'urn:ngsi-ld:LowLevelOrchestrator:' + name
    org_id = 'urn:ngsi-ld:Organization:fixture'
    broker[domain_id] = dict(ie['domain'], id=domain_id, publicUrl='https://' + name + '.invalid', owner=[org_id])
    broker[llo_id] = dict(ie['lowLevelOrchestrator'], id=llo_id, domain=domain_id)
    broker[org_id] = dict(id=org_id, type='Organization', name='Fixture')
    ie.update(domain=domain_id, lowLevelOrchestrator=llo_id)
    broker[ie['id']] = ie
client = Mock()
client.query_entity.side_effect = lambda entity_id, **kwargs: copy.deepcopy(broker[entity_id])
client.query_entities.side_effect = lambda *args, **kwargs: [copy.deepcopy(e) for e in broker.values() if e['type'] == 'ServiceComponent']
with patch.object(da.NGSI, 'CBClient', return_value=client):
    requirements = da.NGSI.create_hlo_allocator_py('urn:ngsi-ld:Service:helm-fixture')
assert requirements is not None
wire = serializer.create_hloallocator_output(requirements).SerializeToString().hex()
print(json.dumps(dict(broker=broker, wire=wire)))
"""


# The allocator fixture imports a legacy reader using the protobuf 3 API.
# Limit compatibility to its import in the child process, using the same
# descriptor and real protobuf 7 message class.
ALLOCATOR_SETUP = """
from google.protobuf import message_factory
from unittest.mock import patch
if hasattr(message_factory.MessageFactory, 'GetPrototype'):
    import test_helm_allocation as alloc
else:
    with patch.object(message_factory.MessageFactory, 'GetPrototype',
                      staticmethod(message_factory.GetMessageClass), create=True):
        import test_helm_allocation as alloc
"""


ALLOCATOR = ALLOCATOR_SETUP + """
payload = json.load(sys.stdin)
message = alloc.ALLOCATOR.HLOAllocatorInput.FromString(bytes.fromhex(payload['wire']))
with patch.object(alloc.OUTPUT, 'CBClient') as client:
    client.return_value.query_entity.return_value = {'serviceComponentStatus': alloc.MODELS.ServiceComponentStatusEnum.STARTING}
    output = alloc.OUTPUT.create_service_component_allocation(message.service_component_requirements)
payload['wire'] = output.SerializeToString().hex()
print(json.dumps(payload))
"""


# The sibling Deployment Engine still imports its old consumer at module
# load. These subprocesses supply serialized inputs directly to its planner.
DEPLOYMENT_SETUP = """
from types import ModuleType
from unittest.mock import Mock, patch
consumer_module = ModuleType('confluent_kafka')
consumer_module.Consumer = Mock(side_effect=AssertionError('Unexpected live consumer'))
consumer_module.KafkaException = type('KafkaException', (Exception,), {})
sys.modules[consumer_module.__name__] = consumer_module
import test_helm_deployment as de
"""


DEPLOYMENT = DEPLOYMENT_SETUP + """
import asyncio
import yaml
payload = json.load(sys.stdin)
broker = payload['broker']
result = []
with de.load_runtime() as rt:
    rt.cb.return_value.query_entity.side_effect = lambda entity_id, **kwargs: broker[entity_id]
    rt.cb.return_value.query_entity_attrs.side_effect = lambda entity_id, **kwargs: broker[entity_id]
    message = rt.envelopes.HLODeploymentEngineInput.FromString(bytes.fromhex(payload['wire']))
    plan = rt.loop._build_execution_plan(message)
    for entry in plan['component_level_calls']:
        with patch.object(rt.client.requests, 'post') as domain_post:
            getattr(entry['client'], entry['method_name'])(**entry['kwargs'])
            request = domain_post.call_args.kwargs
        assert set(request['json']) == {'service_component'}
        component = rt.models.ServiceComponentAllocation(**request['json']['service_component'])
        with patch.object(rt.llo.requests, 'post') as llo_post:
            llo_post.return_value.status_code = 201
            llo_post.return_value.json.return_value = {'message': 'Successful deployment'}
            response = asyncio.run(rt.routers.allocate_service_component(
                component.id.rsplit(':Component:', 1)[0], component))
            assert response.status_code == 201
            llo_request = llo_post.call_args
        result.append(dict(domain_url=request['url'], domain_body=request['json'],
                           llo_url=llo_request.args[0], headers=llo_request.kwargs['headers'],
                           cr=yaml.safe_load(llo_request.kwargs['data'])))
print(json.dumps(result))
"""


@unittest.skipUnless(all((WORKSPACE / name / 'tests').is_dir() for name in SIBLINGS),
                     'Cross-repository deployment tests need the sibling HLO checkouts')
class HelmPipelineTests(unittest.TestCase):
    def stage(self, repository, source, payload):
        script = 'import json, sys\nsys.path.insert(0, "tests")\n' + textwrap.dedent(source)
        run = subprocess.run([sys.executable, '-c', script], cwd=WORKSPACE / repository,
                             input=json.dumps(payload), text=True, capture_output=True,
                             env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'), timeout=30)
        self.assertEqual(run.returncode, 0, repository + ':\n' + run.stderr)
        return json.loads(run.stdout)

    def deploy(self, descriptor):
        broker = self.stage('hlo-fe', FRONTEND, descriptor)
        aggregated = self.stage('hlo-data-aggregator', AGGREGATOR, broker)
        allocated = self.stage('hlo-allocator', ALLOCATOR, aggregated)
        deployed = self.stage('hlo-deployment-engine', DEPLOYMENT, allocated)
        return broker, deployed

    def test_mixed_private_helm_and_image_reach_llo_with_original_metadata(self):
        descriptor = yaml.safe_load((ROOT / 'tests/fixtures/helm_service.yaml').read_text())
        broker, result = self.deploy(descriptor)
        self.assertEqual(len(result), 2)
        helm, image = result
        self.assertEqual(helm['domain_url'], 'https://k8s-first.invalid/hlo_al/services/' + SERVICE)
        self.assertEqual(image['domain_url'], 'https://docker-worker.invalid/hlo_al/services/' + SERVICE)
        self.assertEqual(helm['cr']['kind'], 'ServiceComponentHelm')
        self.assertEqual(helm['cr']['metadata']['name'], 'aeros-service-helm-fixture-component-web-chart')
        self.assertEqual(helm['cr']['spec'], {
            'selectedIE': {'id': 'urn:ngsi-ld:InfrastructureElement:k8s-first'},
            'repoUrl': 'https://charts.example.invalid/public', 'chart': 'nginx', 'version': '18.2.4',
            'namespace': 'workloads', 'timeout': '90', 'username': 'fixture-user',
            'password': 'fixture-password',
            'envVars': json.dumps(broker[SERVICE + ':Component:web-chart']['envVars'][1]['value'])})
        for deployed in result:
            self.assertTrue(deployed['llo_url'].endswith('/v1/service-components'))
            self.assertEqual(deployed['headers']['Content-Type'], 'application/yaml')
            self.assertIsInstance(deployed['domain_body']['service_component']['infrastructure_element'], dict)
        self.assertEqual(image['cr']['kind'], 'ServiceComponentDocker')
        self.assertEqual(image['cr']['spec']['image'], 'busybox:1.36')
        self.assertTrue(image['cr']['spec']['isJob'])
        self.assertTrue(image['cr']['spec']['exposePorts'])
        self.assertEqual(image['cr']['spec']['ports'], [{'number': 53, 'protocol': 'UDP'}])
        self.assertEqual(image['cr']['spec']['envVars'], [{'key': 'MODE', 'value': 'production'}])

    def test_public_oci_chart_without_optional_values_uses_safe_defaults(self):
        descriptor = yaml.safe_load((ROOT / 'tests/fixtures/helm_service.yaml').read_text())
        node = descriptor['node_templates']['Web_Chart']
        node['artifacts']['application_image'].update(
            repository='oci://registry.example.invalid/charts', file='nginx', is_private=False)
        node['interfaces'] = {'Standard': {'create': {}}}
        _, result = self.deploy(descriptor)
        self.assertEqual(result[0]['cr']['spec'], {
            'selectedIE': {'id': 'urn:ngsi-ld:InfrastructureElement:k8s-first'},
            'repoUrl': 'oci://registry.example.invalid/charts', 'chart': 'nginx', 'envVars': '{}'})


if __name__ == '__main__':
    unittest.main()
