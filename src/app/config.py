# Copyright 2024 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

'''
    Docstring
'''
import os

# Set DEV to False when building production container images
DEV = False
if DEV:
    # CB_URL = 'https://ncsrd-mvp-domain.aeros-project.eu'
    # CB_PORT = '443'
    # URL_VERSION = ''
    CB_URL = 'http://10.220.2.101'  # <=== node IP for node port
    CB_PORT = '31026' # <== exposed node port
    URL_VERSION = 'ngsi-ld/v1/'
    PRODUCER_TOPIC = 'fe2data_dev'
    K8S_SHIM_URL = 'http://localhost'
    K8S_SHIM_PORT = '5000'
else:
    CB_URL = os.environ.get('CB_URL')
    CB_PORT = os.environ.get('CB_PORT')
    URL_VERSION = 'ngsi-ld/v1/'
    PRODUCER_TOPIC = os.environ.get('PRODUCER_TOPIC')
    K8S_SHIM_URL = os.environ.get('K8S_SHIM_URL')
    K8S_SHIM_PORT = os.environ.get('K8S_SHIM_PORT')

TOKEN_URL = f"{K8S_SHIM_URL}:{K8S_SHIM_PORT}/token"

PARENT_PATH = os.path.dirname(__file__)
LOG_PATH = PARENT_PATH + '/log/fe.log'

# NATS JetStream producer configuration
# BOOTSTRAP_SERVERS keeps its name but now holds the NATS URL(s).
# PRODUCER_TOPIC is used verbatim as the JetStream subject.
producer_config = {
    'bootstrap.servers':
    os.environ.get('BOOTSTRAP_SERVERS',
                   'nats://nats.nats.svc.cluster.local:4222'),
    'client.id':
    'python-producer',
    # Stream holding all HLO subjects; created on first publish if missing.
    'stream':
    os.environ.get('STREAM_NAME', 'HLO'),
    'stream.subjects':
    os.environ.get('STREAM_SUBJECTS',
                   'fe2data,data2allocator,allocator2deployment').split(','),
    'connect.timeout':
    5,  # Seconds to wait for the initial connection
    'max.reconnect.attempts':
    5,  # Reconnects before the client gives up and the producer is reset
}

existing_services = {}
