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
Decorators for handling exceptions in app functions, especially those involving HTTP requests.
'''
from functools import wraps
from requests.exceptions import (
    HTTPError,
    RequestException,
    Timeout,
    ConnectionError as RequestsConnectionError,
)
from app.utils.log import get_app_logger
from app.utils import errors


def catch_requests_exceptions(func):
    """
    Decorator to catch and translate requests exceptions into custom app errors.
    """
    logger = get_app_logger()

    @wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)

        except HTTPError as e:
            resp = getattr(e, "response", None)
            status_code = getattr(resp, "status_code", None)
            payload = getattr(resp, "text", "") if resp is not None else ""
            logger.error("HTTPError %s: %s", status_code, e)

            if status_code == 400:
                raise errors.InvalidArgumentError(
                    f"Bad request: {payload}") from e
            if status_code == 401:
                raise errors.UnauthenticatedError(
                    f"Unauthorized access: {payload}") from e
            if status_code == 403:
                raise errors.PermissionDeniedError(
                    f"Forbidden: {payload}") from e
            if status_code == 404:
                raise errors.ResourceNotFoundError(
                    f"Not found: {payload}") from e
            if status_code == 409:
                raise errors.ConflictError(f"Conflict: {payload}") from e
            if status_code == 503:
                raise errors.ServiceUnavailableError(
                    f"Service unavailable: {payload}") from e

            raise errors.aeriosError(
                f"Unhandled HTTP error {status_code}: {payload}") from e

        except Timeout as e:
            logger.warning("Timeout occurred: %s", e)
            raise errors.ServiceUnavailableError("Request timed out") from e

        except RequestsConnectionError as e:
            logger.warning("Connection error: %s", e)
            raise errors.ServiceUnavailableError(
                "Failed to connect to upstream service") from e

        except RequestException as e:
            logger.error("Request failed: %s", e)

            if e.response is not None:
                logger.error("Status Code: %s", e.response.status_code)
                logger.error("Response Body (raw): %s", e.response.text)

                try:
                    json_data = e.response.json()
                    logger.debug("Parsed JSON response: %s", json_data)
                except ValueError:
                    logger.warning("Response body is not valid JSON.")

            if e.request is not None:
                logger.error("Request URL: %s", e.request.url)
                logger.error("Request Method: %s", e.request.method)
                logger.error("Request Headers: %s", e.request.headers)
                logger.error("Request Body: %s", e.request.body)

            raise errors.ServiceUnavailableError(
                "Upstream request failed") from e

    return wrapper
