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

"""
Protobuf and message-broker related functions.

The broker is NATS JetStream. This replaces the previous RedPanda/Kafka
implementation; function names mirror it (produce_message, nats_ping,
reset_producer) so callers only need to update the import.

Mapping to the previous Kafka semantics:
  topic                 -> JetStream subject (PRODUCER_TOPIC, e.g. "fe2data")
  acks=all + flush()    -> js.publish() returns only after persistence
  Producer singleton    -> one persistent NATS connection owned by a
                           background event loop thread, usable from both
                           sync (threadpool) and async (FastAPI) callers
"""

from __future__ import annotations

import asyncio
from concurrent.futures import TimeoutError as FutureTimeoutError
from threading import Lock, Thread
from typing import Optional

import nats
from nats.aio.client import Client as NatsClient
from nats.errors import Error as NatsError
from nats.js import JetStreamContext
from nats.js.api import RetentionPolicy, StorageType, StreamConfig
from nats.js.errors import APIError, NoStreamResponseError, NotFoundError

from app.config import PRODUCER_TOPIC, producer_config
from app.utils.log import get_app_logger
from app.utils import errors
from app.app_models.protobuf.generated import front_end_pb2

logger = get_app_logger()

_loop: Optional[asyncio.AbstractEventLoop] = None
_loop_thread: Optional[Thread] = None
_producer: Optional[NatsClient] = None
_producer_lock = Lock()
# Only the private event loop uses this lock. Concurrent requests can
# otherwise each open a connection while the first awaits stream setup.
_connect_lock = asyncio.Lock()


def create_fe2data_output(
        service_id: str) -> front_end_pb2.HLODataAggregatorOutput:
    """
    Create protobuf message for the broker towards HLO_DATA_AGGREGATOR.
    """
    message = front_end_pb2.HLODataAggregatorOutput()
    message.service.id = service_id
    return message


def serialize_to_bytes(
    feinput: front_end_pb2.HLODataAggregatorOutput, ) -> bytes:
    """
    Serialize protobuf message to bytes.
    """
    return feinput.SerializeToString()


# --------------------------------------------------------------------------- #
# Background event loop
# --------------------------------------------------------------------------- #
def _get_loop() -> asyncio.AbstractEventLoop:
    """
    Lazily start a daemon thread running a private event loop. nats-py is
    asyncio-only, and this lets the connection be reused across calls coming
    from threadpool workers and from FastAPI's own event loop alike.
    """
    global _loop, _loop_thread

    if _loop is None:
        with _producer_lock:
            if _loop is None:
                loop = asyncio.new_event_loop()
                thread = Thread(target=loop.run_forever,
                                name="nats-producer-loop",
                                daemon=True)
                thread.start()
                _loop, _loop_thread = loop, thread
                logger.info("NATS producer event loop started")

    return _loop


def _run(coro, timeout: float):
    """
    Run a coroutine on the background loop and block until it finishes.
    """
    future = asyncio.run_coroutine_threadsafe(coro, _get_loop())
    try:
        return future.result(timeout=timeout)
    except FutureTimeoutError:
        future.cancel()
        raise


# --------------------------------------------------------------------------- #
# Connection management (runs on the background loop)
# --------------------------------------------------------------------------- #
async def _ensure_stream(js: JetStreamContext) -> None:
    """
    Make sure the stream exists and covers PRODUCER_TOPIC (idempotent).
    """
    name = producer_config['stream']
    subjects = list(producer_config['stream.subjects'])
    if PRODUCER_TOPIC and PRODUCER_TOPIC not in subjects:
        subjects.append(PRODUCER_TOPIC)

    try:
        info = await js.stream_info(name)
    except NotFoundError:
        await js.add_stream(
            StreamConfig(
                name=name,
                subjects=subjects,
                retention=RetentionPolicy.WORK_QUEUE,
                storage=StorageType.FILE,
            ))
        logger.info("NATS stream %s created with subjects %s", name,
                    subjects)
        return

    existing = list(info.config.subjects or [])
    if PRODUCER_TOPIC and PRODUCER_TOPIC not in existing:
        info.config.subjects = existing + [PRODUCER_TOPIC]
        await js.update_stream(info.config)
        logger.info("NATS stream %s updated to include subject %s", name,
                    PRODUCER_TOPIC)


async def _connect() -> NatsClient:
    nc = await nats.connect(
        servers=producer_config['bootstrap.servers'],
        name=producer_config['client.id'],
        connect_timeout=producer_config['connect.timeout'],
        max_reconnect_attempts=producer_config['max.reconnect.attempts'],
        error_cb=_on_error,
        disconnected_cb=_on_disconnected,
        reconnected_cb=_on_reconnected,
    )
    try:
        await _ensure_stream(nc.jetstream())
    except (Exception, asyncio.CancelledError):
        # Until setup succeeds, reset_producer cannot see this connection.
        try:
            await nc.close()
        except Exception as ex:
            logger.warning("NATS close failed after stream setup failure: %s", ex)
        raise
    return nc


async def _on_error(ex: Exception) -> None:
    logger.error("NATS client error: %s", ex)


async def _on_disconnected() -> None:
    logger.warning("NATS client disconnected")


async def _on_reconnected() -> None:
    logger.info("NATS client reconnected")


async def _get_producer_async() -> NatsClient:
    """
    Lazily initialize and reuse a single NATS connection.
    """
    global _producer

    async with _connect_lock:
        if _producer is not None and not _producer.is_closed:
            return _producer
        try:
            _producer = await _connect()
            logger.info("NATS producer initialized (%s)",
                        producer_config['bootstrap.servers'])
        except Exception as ex:
            _producer = None
            raise PublicationRejected(
                f"Failed to initialize NATS producer: {ex}") from ex

        return _producer


async def _close_producer_async() -> None:
    global _producer

    nc, _producer = _producer, None
    if nc is None or nc.is_closed:
        return
    try:
        await asyncio.wait_for(nc.drain(), timeout=2)
    except Exception as ex:
        logger.warning("NATS producer drain failed during reset: %s", ex)
        try:
            await nc.close()
        except Exception:
            pass


def _get_producer(timeout: float = 10.0) -> NatsClient:
    """
    Lazily initialize and reuse a single broker connection.
    """
    return _run(_get_producer_async(), timeout)


def reset_producer() -> None:
    """
    Drop the cached connection. The next call will recreate it.
    """
    if _loop is None:
        return
    try:
        _run(_close_producer_async(), timeout=5)
    except Exception as ex:
        logger.warning("NATS producer reset failed: %s", ex)
    logger.warning("NATS producer reset")


# --------------------------------------------------------------------------- #
# Public operations
# --------------------------------------------------------------------------- #
async def _ping_async() -> None:
    nc = await _get_producer_async()
    await nc.jetstream().account_info()


def nats_ping(timeout: float = 5.0) -> None:
    """
    Optional health check: verify the broker and JetStream respond.
    """
    try:
        _run(_ping_async(), timeout)
    except Exception as ex:
        reset_producer()
        raise errors.ServiceUnavailableError(
            f"NATS broker unavailable: {ex}") from ex


class PublicationRejected(errors.ServiceUnavailableError):
    """Setup failed before send, or JetStream explicitly rejected the request."""


async def _publish_async(service_id: str, timeout: float):
    nc = await _get_producer_async()
    try:
        js = nc.jetstream(timeout=timeout)
        protobuf_msg = serialize_to_bytes(create_fe2data_output(service_id=service_id))
    except Exception as ex:
        raise PublicationRejected(str(ex)) from ex
    logger.debug(
        "NATS protobuf payload prepared for service %s (%d bytes)",
        service_id,
        len(protobuf_msg),
    )

    # No Nats-Msg-Id dedup header on purpose: allocate / re-allocate /
    # deallocate publish identical payloads for a service_id and every one
    # of them must be delivered, exactly as with the previous Kafka setup.
    return await js.publish(PRODUCER_TOPIC, protobuf_msg, timeout=timeout)


def produce_message(service_id: str, timeout: float = 10.0) -> None:
    """
    Produce a protobuf message to the broker and wait for delivery
    confirmation.

    Returns only if JetStream has persisted the message.
    Raises ServiceUnavailableError on connect/publish/ack failure.
    """
    try:
        ack = _run(_publish_async(service_id, timeout), timeout + 1)
    except errors.aeriosError:
        raise
    except (APIError, NoStreamResponseError) as ex:
        reset_producer()
        raise PublicationRejected(f"NATS publish rejected: {ex}") from ex
    except (NatsError, asyncio.TimeoutError, FutureTimeoutError,
            OSError) as ex:
        reset_producer()
        logger.error("NATS delivery failed for service %s: %s", service_id,
                     ex)
        raise errors.ServiceUnavailableError(
            f"NATS publish failed: {ex}") from ex
    except Exception as ex:
        reset_producer()
        logger.error("Unexpected NATS failure for service %s: %s",
                     service_id, ex)
        raise errors.ServiceUnavailableError(
            f"Unexpected NATS publish failure: {ex}") from ex

    if ack.duplicate:
        logger.warning(
            "NATS reported duplicate for service %s (stream %s seq %s)",
            service_id,
            ack.stream,
            ack.seq,
        )

    logger.info(
        "NATS message delivered for service %s to %s stream %s seq %s",
        service_id,
        PRODUCER_TOPIC,
        ack.stream,
        ack.seq,
    )
