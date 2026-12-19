# -*- coding: utf-8 -*-
# test_pubsub.py
import socket
from typing import Callable
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest
from pioreactor.pubsub import add_hash_suffix
from pioreactor.pubsub import Client
from pioreactor.pubsub import create_client
from pioreactor.pubsub import delete_from
from pioreactor.pubsub import delete_from_leader
from pioreactor.pubsub import get_from
from pioreactor.pubsub import get_from_leader
from pioreactor.pubsub import patch_into
from pioreactor.pubsub import patch_into_leader
from pioreactor.pubsub import post_into
from pioreactor.pubsub import post_into_leader
from pioreactor.pubsub import prune_retained_messages
from pioreactor.pubsub import put_into
from pioreactor.pubsub import put_into_leader
from pioreactor.pubsub import subscribe
from pioreactor.pubsub import subscribe_and_callback
from tests.conftest import capture_requests


def test_add_hash_suffix() -> None:
    s = "test_string"
    result = add_hash_suffix(s)
    assert len(result) == len(s) + 5  # 4 random characters and a hyphen
    assert result[: len(s)] == s
    assert result[len(s)] == "-"


def test_prune_retained_messages_clears_more_than_one_inflight_batch() -> None:
    prefix = "pioreactor/unit1/test_prune"
    with create_client() as client:
        for index in range(100):
            message = client.publish(f"{prefix}/job/setting_{index}", b"old", retain=True, qos=1)
        message.wait_for_publish(timeout=5)
        assert message.is_published()
    assert subscribe(f"{prefix}/job/setting_99", timeout=1) is not None
    prune_retained_messages(["pioreactor/unit2/test_prune/#", f"{prefix}/#"])
    assert subscribe(f"{prefix}/#", timeout=0.25) is None


@pytest.fixture
def mock_client():
    with patch("pioreactor.pubsub.Client") as mock_client:
        yield mock_client


def test_create_client_default_behavior(mock_client) -> None:
    hostname = "test_hostname"
    client_instance = MagicMock(spec=Client)
    mock_client.return_value = client_instance

    create_client(hostname=hostname)

    client_instance.username_pw_set.assert_called_with("pioreactor", "raspberry")
    client_instance.connect.assert_called_with(hostname, 1883, keepalive=60)
    client_instance.loop_start.assert_called_once()


def test_create_client_with_last_will(mock_client) -> None:
    hostname = "test_hostname"
    client_instance = MagicMock(spec=Client)
    mock_client.return_value = client_instance

    last_will = {"topic": "test/topic", "payload": "test_payload", "retain": True}

    create_client(hostname=hostname, last_will=last_will)

    client_instance.will_set.assert_called_with(**last_will)


def test_create_client_with_custom_on_connect(mock_client) -> None:
    hostname = "test_hostname"
    client_instance = MagicMock(spec=Client)
    mock_client.return_value = client_instance

    on_connect = MagicMock()
    create_client(hostname=hostname, on_connect=on_connect)

    assert client_instance.on_connect == on_connect


def test_create_client_with_custom_on_message(mock_client) -> None:
    hostname = "test_hostname"
    client_instance = MagicMock(spec=Client)
    mock_client.return_value = client_instance

    on_message = MagicMock()
    create_client(hostname=hostname, on_message=on_message)

    assert client_instance.on_message == on_message


def test_create_client_max_connection_attempts_logs_locally(mock_client) -> None:
    hostname = "test_hostname"
    client_instance = MagicMock(spec=Client)
    mock_client.return_value = client_instance
    client_instance.connect.side_effect = socket.gaierror("Unable to resolve broker")

    max_connection_attempts = 3
    with patch("pioreactor.pubsub.create_logger") as create_logger:
        client = create_client(
            hostname=hostname,
            client_id="test-client",
            max_connection_attempts=max_connection_attempts,
        )

    assert client is client_instance
    assert client_instance.connect.call_count == max_connection_attempts
    client_instance.loop_start.assert_not_called()
    create_logger.assert_called_once_with("pubsub.create_client", to_mqtt=False)
    create_logger.return_value.warning.assert_called_once_with(
        "Unable to connect to MQTT broker at test_hostname:1883 after 3 attempts. "
        "Returning a disconnected client. client_id=test-client, tls=False. "
        "Last error: Unable to resolve broker"
    )


def test_subscribe_and_callback_registers_cleanup_for_existing_client() -> None:
    client = MagicMock(spec=Client)
    cleanup_callables: list[Callable[[], None]] = []

    subscribe_and_callback(
        lambda message: None,
        ["test/topic/1", "test/topic/2"],
        client=client,
        on_cleanup=cleanup_callables,
    )

    assert client.message_callback_add.call_count == 2
    assert client.subscribe.call_count == 2
    assert len(cleanup_callables) == 2

    for cleanup in cleanup_callables:
        cleanup()

    client.message_callback_remove.assert_any_call("test/topic/1")
    client.message_callback_remove.assert_any_call("test/topic/2")
    client.unsubscribe.assert_any_call("test/topic/1")
    client.unsubscribe.assert_any_call("test/topic/2")


def test_post_into() -> None:
    data = b'{"key": "value"}'

    with capture_requests() as bucket:
        post_into("pio01.local", "/api/my_endpoint", body=data)

    # Check that the request was made
    assert len(bucket) == 1
    captured_request = bucket[0]

    # Assert request details
    assert captured_request.method == "POST"
    assert captured_request.url == "http://pio01.local:4999/api/my_endpoint"
    assert captured_request.body == data


def test_post_into_leader() -> None:
    data = b'{"key": "value"}'

    with capture_requests() as bucket:
        post_into_leader("/api/my_endpoint", body=data)

    # Check that the request was made
    assert len(bucket) == 1
    captured_request = bucket[0]

    # Assert request details
    assert captured_request.method == "POST"
    assert captured_request.url == "http://localhost:4999/api/my_endpoint"
    assert captured_request.body == data


def test_get_from() -> None:
    with capture_requests() as bucket:
        get_from("pio01.local", "/api/my_endpoint")

    assert len(bucket) == 1
    req = bucket[0]
    assert req.method == "GET"
    assert req.url == "http://pio01.local:4999/api/my_endpoint"


def test_get_from_leader() -> None:
    with capture_requests() as bucket:
        get_from_leader("/api/my_endpoint")

    assert len(bucket) == 1
    req = bucket[0]
    assert req.method == "GET"
    assert req.url == "http://localhost:4999/api/my_endpoint"


def test_put_into() -> None:
    data = b"payload"
    with capture_requests() as bucket:
        put_into("pio01.local", "/api/put_endpoint", body=data, json={"a": 1})

    assert len(bucket) == 1
    req = bucket[0]
    assert req.method == "PUT"
    assert req.url == "http://pio01.local:4999/api/put_endpoint"
    assert req.body == data
    assert req.json == {"a": 1}


def test_put_into_leader() -> None:
    data = b"payload"
    with capture_requests() as bucket:
        put_into_leader("/api/put_endpoint", body=data, json={"a": 1})

    assert len(bucket) == 1
    req = bucket[0]
    assert req.method == "PUT"
    assert req.url == "http://localhost:4999/api/put_endpoint"
    assert req.body == data
    assert req.json == {"a": 1}


def test_patch_into_and_patch_into_leader() -> None:
    data = b"patch"
    with capture_requests() as bucket:
        patch_into("piolocal", "/api/patch_endpoint", body=data, json={"b": 2})
        patch_into_leader("/api/patch_endpoint", body=data, json={"b": 2})

    assert len(bucket) == 2
    req1, req2 = bucket
    assert req1.method == "PATCH"
    assert req1.url == "http://piolocal:4999/api/patch_endpoint"
    assert req1.body == data
    assert req1.json == {"b": 2}

    assert req2.method == "PATCH"
    assert req2.url == "http://localhost:4999/api/patch_endpoint"
    assert req2.body == data
    assert req2.json == {"b": 2}


def test_delete_from_and_delete_from_leader() -> None:
    with capture_requests() as bucket:
        delete_from("host1", "/api/del_endpoint")
        delete_from_leader("/api/del_endpoint")

    assert len(bucket) == 2
    req1, req2 = bucket
    assert req1.method == "DELETE"
    assert req1.url == "http://host1:4999/api/del_endpoint"

    assert req2.method == "DELETE"
    assert req2.url == "http://localhost:4999/api/del_endpoint"
