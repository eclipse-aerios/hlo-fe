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
from app import app
from app import config
from app.utils.log import get_app_logger, check_log_path_exists

check_log_path_exists()
logger = get_app_logger()
logger.info('**HLO FE-EP engine started**')
logger.info("DEV_MODE: %s", config.DEV)
logger.info("CB URL: %s", config.CB_URL)
logger.info("CB PORT: %s", config.CB_PORT)
logger.info("NATS BROKER: %s", config.producer_config['bootstrap.servers'])
logger.info("PRODUCER_TOPIC: %s", config.PRODUCER_TOPIC)
logger.info("TOKEN_URL: %s", config.TOKEN_URL)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8081)
