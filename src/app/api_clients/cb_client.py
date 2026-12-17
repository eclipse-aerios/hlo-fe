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
 NGSI-LD REST API Client
'''
from urllib.parse import urljoin
import requests
from app import config
from app.utils.decorators import catch_requests_exceptions
from app.api_clients import k8s_shim_client


class CBClient:
    '''
        Client to query CB
          query entities/{entity_id}
             or
          query entities/
        ... ngsi-ld url params welcome
          patch entity
    '''

    def __init__(self):
        self.api_url = config.CB_URL
        self.api_port = config.CB_PORT
        self.url_version = config.URL_VERSION.rstrip('/')
        # Base URL ends with "/"
        self.base_url = f'{self.api_url}:{self.api_port}/{self.url_version}/'
        self.timeout = 15
        self.write_timeout = 15
        self.session = requests.Session()
        self.m2m_cb_token = k8s_shim_client.get_m2m_cb_token()
        self.headers = {
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'aerOS': 'true',
            'Authorization': f'Bearer {self.m2m_cb_token}'
        }

    def _entity_url(self, entity_id: str) -> str:
        return urljoin(self.base_url, f"entities/{entity_id}")

    def _entities_url(self) -> str:
        return urljoin(self.base_url, "entities")

    # -----------------------------
    # READ operations
    # -----------------------------
    @catch_requests_exceptions
    def query_entity(self, entity_id: str, params: dict | None = None) -> dict:
        """
        GET /entities/{entity_id} with optional query parameters.
        :param entity_id: The ID of the entity to query.
        :param params: Optional dictionary of query parameters.
        :return: The JSON response as a dictionary.
        :raises: requests.exceptions.RequestException for any HTTP errors.
        """
        url = self._entity_url(entity_id)
        r = self.session.get(
            url,
            headers=self.headers,
            params=params or {},
            timeout=self.timeout,
        )
        r.raise_for_status()
        return r.json()

    @catch_requests_exceptions
    def query_entities(self, params: dict | None = None):
        """
        GET /entities with query parameters.
        :param params: Optional dictionary of query parameters.
        :return: The JSON response as a dictionary.
        :raises: requests.exceptions.RequestException for any HTTP errors.
        """
        url = self._entities_url()
        r = self.session.get(
            url,
            headers=self.headers,
            params=params or {},
            timeout=self.timeout,
        )
        r.raise_for_status()
        return r.json()

    # -----------------------------
    # WRITE operations
    # -----------------------------
    @catch_requests_exceptions
    def patch_entity(self, entity_id: str, upd_object: dict) -> int:
        """
        PATCH /entities/{entity_id}
        :param entity_id: The ID of the entity to update.
        :param upd_object: The JSON object to update the entity with.
        :return: HTTP status code of the response.
        :raises: ValueError if entity_id is not provided, 
            TypeError if upd_object is not a dict,
            requests.exceptions.RequestException for any HTTP errors.
        """
        if not entity_id:
            raise ValueError("entity_id must be provided")
        if not isinstance(upd_object, dict):
            raise TypeError("upd_object must be a dict")

        url = self._entity_url(entity_id)
        r = self.session.patch(
            url,
            headers=self.headers,
            json=upd_object,
            timeout=self.write_timeout,
        )
        r.raise_for_status()
        return r.status_code

    @catch_requests_exceptions
    def create_entity(self, create_object: dict) -> int:
        """
        POST /entities
        Creates an entity. Returns HTTP status code.
        :param create_object: The JSON object to create the entity with.
        :return: HTTP status code of the response. Returns 409 if entity already exists.
        :raises: TypeError if create_object is not a dict,
            requests.exceptions.RequestException for any HTTP errors except 409. 
        """
        if not isinstance(create_object, dict):
            raise TypeError("create_object must be a dict")

        url = self._entities_url()
        r = self.session.post(
            url,
            headers=self.headers,
            json=create_object,
            timeout=self.write_timeout,
        )

        if r.status_code == 409:
            return 409

        r.raise_for_status()
        return r.status_code

    @catch_requests_exceptions
    def delete_entity(self, entity_id: str) -> int:
        """
        DELETE /entities/{entity_id}
        Deletes an entity. Returns HTTP status code.
        """
        if not entity_id:
            raise ValueError("Entity ID must be provided for deletion.")
        if not isinstance(entity_id, str):
            raise TypeError("Entity ID must be a string.")

        if not entity_id.startswith("urn:ngsi-ld:"):
            entity_id = f"urn:ngsi-ld:{entity_id}"

        url = self._entity_url(entity_id)
        r = self.session.delete(
            url,
            headers=self.headers,
            timeout=self.write_timeout,
        )
        r.raise_for_status()
        return r.status_code

    @catch_requests_exceptions
    def check_broker_is_reachable(self, timeout_s: float = 1.5) -> bool:
        """
        Health probe for Orion-LD.
        Returns True if reachable; otherwise @catch_requests_exceptions raises errors.*.
        """
        url = urljoin(self.base_url, "types")
        r = self.session.get(
            url,
            headers=self.headers,
            params={"limit": 1},
            timeout=timeout_s,
        )
        r.raise_for_status()
        return True
