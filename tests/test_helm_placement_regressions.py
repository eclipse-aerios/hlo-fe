"""Real TOSCA-to-broker placement regressions across the sibling HLO checkouts.

Only Orion and messaging boundaries are mocked. Separate processes isolate generated
protobuf packages while retaining the production parser, generators, aggregator
and first-candidate allocator.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap
import unittest

import yaml

from test_helm_pipeline import AGGREGATOR_SETUP, ALLOCATOR_SETUP


ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = ROOT.parent
SERVICE = "urn:ngsi-ld:Service:helm-fixture"
PREFIX = "urn:ngsi-ld:InfrastructureElement:"
NULL_IE = "urn:ngsi-ld:null"


FRONTEND = """
import test_helm_deployment as fe
descriptor = json.load(sys.stdin)
model = fe.TOSCA.TOSCA(**descriptor)
node_filter = model.node_templates['Web_Chart'].requirements[0].host.node_filter
entities = fe.GENERATOR.AerOSContinuumEnitiesGenerator(fe.SERVICE, model).run()
requirement = next(e for e in entities if isinstance(e, fe.MODELS.InfrastructureElementRequirements))
writer = fe.NGSI.AerosNgsild(entities)
assert writer.run()
raw = [call.kwargs['create_object'] for call in writer.cb_client.create_entity.call_args_list]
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
print(json.dumps(dict(parsed_properties=node_filter.properties,
                     generated_requirements=requirement.model_dump(),
                     persisted_requirements=next(e for e in raw if e['id'] == requirement.id),
                     broker={e['id']: simplify(e) for e in raw})))
"""


AGGREGATOR = AGGREGATOR_SETUP + """
import copy
import re
from unittest.mock import Mock, patch
payload = json.load(sys.stdin)
broker = payload['broker']
discoverable = []
for spec in payload['candidates']:
    name, technology, domain = spec['name'], spec['technology'], spec.get('domain', 'one')
    ie = da.candidate(name, technology).model_dump()
    domain_id = 'urn:ngsi-ld:Domain:' + domain
    llo_id = 'urn:ngsi-ld:LowLevelOrchestrator:' + domain
    org_id = 'urn:ngsi-ld:Organization:placement'
    broker[domain_id] = dict(ie['domain'], id=domain_id, owner=[org_id])
    broker[llo_id] = dict(ie['lowLevelOrchestrator'], id=llo_id, domain=domain_id)
    broker[org_id] = dict(id=org_id, type='Organization', name='Placement')
    ie.update(domain=domain_id, lowLevelOrchestrator=llo_id,
              cpuArchitecture='urn:ngsi-ld:CpuArchitecture:x64')
    ie.update(spec.get('overrides', {}))
    broker[ie['id']] = ie
    discoverable.append(ie)
queries = []
def query_entities(*args, **kwargs):
    query = kwargs.get('ngsild_params', args[0] if args else '')
    if 'type=ServiceComponent' in query:
        return [copy.deepcopy(e) for e in broker.values() if e['type'] == 'ServiceComponent']
    assert 'type=InfrastructureElement' in query, query
    queries.append(query)
    # Emulate Orion's domain predicate. Other fixture capabilities satisfy the
    # generated constraints, which are asserted by the calling regression.
    domain = re.search(r'domain=="([^"]+)"', query)
    return [copy.deepcopy(e) for e in discoverable
            if domain is None or e['domain'] == domain.group(1)]
client = Mock()
client.query_entity.side_effect = lambda entity_id, **kwargs: copy.deepcopy(broker[entity_id])
client.query_entities.side_effect = query_entities
with patch.object(da.NGSI, 'CBClient', return_value=client), patch.object(da.NGSI.c_utils, 'set_service_failed') as failed:
    requirements = da.NGSI.create_hlo_allocator_py('urn:ngsi-ld:Service:helm-fixture')
    payload.update(queries=queries, failed=failed.call_count,
                   candidates=None if requirements is None else
                       [ie.id for ie in requirements[0].infrastructure_element_candidates],
                   wire=None if requirements is None else
                       serializer.create_hloallocator_output(requirements).SerializeToString().hex())
print(json.dumps(payload))
"""


ALLOCATOR = ALLOCATOR_SETUP + """
payload = json.load(sys.stdin)
message = alloc.ALLOCATOR.HLOAllocatorInput.FromString(bytes.fromhex(payload['wire']))
with patch.object(alloc.OUTPUT, 'CBClient') as client:
    client.return_value.query_entity.return_value = {'serviceComponentStatus': alloc.MODELS.ServiceComponentStatusEnum.STARTING}
    output = alloc.OUTPUT.create_service_component_allocation(message.service_component_requirements)
payload['selected'] = output.service_component_allocations[0].new_allocated_service_component.infrastructure_element.id
print(json.dumps(payload))
"""


def descriptor(ids=None, domain=None, native=False):
    data = yaml.safe_load((ROOT / 'tests/fixtures/helm_service.yaml').read_text())
    node = data['node_templates']['Web_Chart']
    data['node_templates'] = {'Web_Chart': node}
    if ids is not None:
        node_filter = {'properties': {'id': ids}}
    else:
        properties = dict(cpu_arch={'equal': 'x64'}, realtime={'equal': False},
                          cpu_usage={'less_or_equal': '0.4'}, mem_size={'greater_or_equal': '1'})
        if domain is not None:
            properties['domain_id'] = {'equal': domain}
        node_filter = {'properties': None, 'capabilities': [{'host': {'properties': properties}}]}
    node['requirements'] = [{'host': {'node_filter': node_filter}}]
    if native:
        node['artifacts'] = {'application_image': dict(file='busybox:1.36', repository='docker_hub',
            type='tosca.artifacts.Deployment.Image.Container.Docker')}
        node['interfaces'] = {'Standard': {'create': {'inputs': {'envVars': [{'MODE': 'production'}]}}}}
    return data


def candidate(name, technology='Kubernetes', domain='one', **overrides):
    return dict(name=name, technology=technology, domain=domain, overrides=overrides)


@unittest.skipUnless(all((WORKSPACE / name / 'tests').is_dir()
                         for name in ('hlo-data-aggregator', 'hlo-allocator')),
                     'Placement integration checks need sibling HLO checkouts')
class HelmPlacementRegressionTests(unittest.TestCase):
    def stage(self, repository, source, payload):
        script = 'import json, sys\nsys.path.insert(0, "tests")\n' + textwrap.dedent(source)
        result = subprocess.run([sys.executable, '-c', script], cwd=WORKSPACE / repository,
                                input=json.dumps(payload), text=True, capture_output=True,
                                env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'), timeout=30)
        self.assertEqual(result.returncode, 0, repository + ':\n' + result.stderr)
        return json.loads(result.stdout)

    def aggregate(self, tosca, candidates):
        payload = self.stage('hlo-fe', FRONTEND, tosca)
        payload['candidates'] = candidates
        return self.stage('hlo-data-aggregator', AGGREGATOR, payload)

    def assert_selected(self, result, name):
        self.assertEqual(result['failed'], 0)
        allocated = self.stage('hlo-allocator', ALLOCATOR, result)
        self.assertEqual(allocated['selected'], PREFIX + name)

    def test_explicit_single_ie_uses_the_selected_candidate(self):
        result = self.aggregate(descriptor([PREFIX + 'second']), [candidate('first'), candidate('second')])
        self.assertEqual(result['queries'], [])
        self.assertEqual(result['candidates'], [PREFIX + 'second'])
        self.assert_selected(result, 'second')

    def test_explicit_ordered_list_preserves_restricted_order(self):
        result = self.aggregate(descriptor([PREFIX + 'second', PREFIX + 'first']),
                                [candidate('first'), candidate('second'), candidate('outside-list')])
        self.assertEqual(result['queries'], [])
        self.assertEqual(result['candidates'], [PREFIX + 'second', PREFIX + 'first'])
        self.assert_selected(result, 'second')

    def test_automatic_null_tosca_discovers_after_real_frontend_sentinel(self):
        result = self.aggregate(descriptor(), [candidate('first'), candidate('second')])
        self.assertIsNone(result['parsed_properties'])
        self.assertEqual(result['generated_requirements']['infrastructureElement'], [NULL_IE])
        self.assertEqual(result['persisted_requirements']['infrastructureElement'],
                         [{'type': 'Relationship', 'object': NULL_IE}])
        self.assertEqual(len(result['queries']), 1)
        for constraint in ('currentCpuUsage<40', 'availableRam>1',
                           'cpuArchitecture=="urn:ngsi-ld:CpuArchitecture:x64"'):
            self.assertIn(constraint, result['queries'][0])
        self.assertIs(result['generated_requirements']['realTimeCapable'], False)
        self.assertEqual(result['candidates'], [PREFIX + 'first', PREFIX + 'second'])
        self.assert_selected(result, 'first')

    def test_domain_restricted_automatic_uses_existing_query(self):
        domain = 'urn:ngsi-ld:Domain:restricted'
        result = self.aggregate(descriptor(domain=domain),
                                [candidate('outside'), candidate('allowed', domain='restricted'),
                                 candidate('allowed-second', domain='restricted')])
        self.assertEqual(result['generated_requirements']['domainId'], domain)
        self.assertIn('domain=="' + domain + '"', result['queries'][0])
        self.assertEqual(result['candidates'], [PREFIX + 'allowed', PREFIX + 'allowed-second'])
        self.assert_selected(result, 'allowed')

    def test_automatic_helm_filters_kubernetes_and_routing_in_place(self):
        result = self.aggregate(descriptor(), [candidate('docker', 'Docker'),
                                candidate('unroutable', hostname=''), candidate('eligible'),
                                candidate('eligible-second')])
        self.assertEqual(result['candidates'], [PREFIX + 'eligible', PREFIX + 'eligible-second'])
        self.assert_selected(result, 'eligible')

    def test_restricted_helm_filters_without_discovering_outside_list(self):
        result = self.aggregate(descriptor([PREFIX + 'docker', PREFIX + 'second', PREFIX + 'first']),
                                [candidate('first'), candidate('docker', 'Docker'), candidate('second'),
                                 candidate('outside')])
        self.assertEqual(result['queries'], [])
        self.assertEqual(result['candidates'], [PREFIX + 'second', PREFIX + 'first'])
        self.assert_selected(result, 'second')

    def test_invalid_explicit_ie_fails_without_automatic_fallback(self):
        for invalid in ('not-an-ie', PREFIX + 'missing', 'urn:ngsi-ld:Domain:one'):
            with self.subTest(identifier=invalid):
                result = self.aggregate(descriptor([invalid]), [candidate('eligible')])
                self.assertIsNone(result['candidates'])
                self.assertEqual(result['queries'], [])
                self.assertEqual(result['failed'], 1)

    def test_mixed_null_and_explicit_list_does_not_become_automatic(self):
        result = self.aggregate(descriptor([NULL_IE, PREFIX + 'eligible']), [candidate('eligible')])
        self.assertIsNone(result['candidates'])
        self.assertEqual(result['queries'], [])
        self.assertEqual(result['failed'], 1)

    def test_empty_automatic_discovery_uses_existing_failure_handling(self):
        result = self.aggregate(descriptor(), [])
        self.assertIsNone(result['candidates'])
        self.assertEqual(len(result['queries']), 1)
        self.assertEqual(result['failed'], 1)

    def test_no_eligible_helm_candidates_fails_after_discovery(self):
        result = self.aggregate(descriptor(), [candidate('docker', 'Docker')])
        self.assertIsNone(result['candidates'])
        self.assertEqual(len(result['queries']), 1)
        self.assertEqual(result['failed'], 1)

    def test_native_docker_automatic_selection_keeps_existing_order(self):
        result = self.aggregate(descriptor(native=True), [candidate('docker', 'Docker'), candidate('k8s')])
        self.assertEqual(result['candidates'], [PREFIX + 'docker', PREFIX + 'k8s'])
        self.assertEqual(len(result['queries']), 1)
        self.assert_selected(result, 'docker')

    def test_native_image_automatic_can_still_select_kubernetes(self):
        result = self.aggregate(descriptor(native=True), [candidate('k8s'), candidate('docker', 'Docker')])
        self.assertEqual(result['candidates'], [PREFIX + 'k8s', PREFIX + 'docker'])
        self.assertEqual(len(result['queries']), 1)
        self.assert_selected(result, 'k8s')


if __name__ == '__main__':
    unittest.main()
