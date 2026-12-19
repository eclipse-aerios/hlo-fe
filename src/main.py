# Copyright (c) 2024 Contributors to the Eclipse Foundation
#
# See the NOTICE file(s) distributed with this work for additional
# information regarding copyright ownership.
#
# This program and the accompanying materials are made available under
# the terms of the Apache License, Version 2.0, which is available at
# https://www.apache.org/licenses/LICENSE-2.0
#
# SPDX-License-Identifier: Apache-2.0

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
