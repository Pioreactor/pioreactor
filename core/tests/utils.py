# -*- coding: utf-8 -*-
import time
from contextlib import contextmanager
from typing import Any
from typing import Callable
from typing import cast

from msgspec.json import decode
from msgspec.json import encode
from pioreactor import bioreactor
from pioreactor import pubsub
from pioreactor import structs
from pioreactor import types as pt
from pioreactor.hardware import get_pwm_to_pin_map
from pioreactor.pump_registry import for_device
from pioreactor.pump_registry import installed
from pioreactor.pump_registry import Pump
from pioreactor.utils import local_persistent_storage

# These ports differ from the [PWM] section in the dev config, so reading a pump's port from config fails.
TEST_PUMPS = [
    Pump(id="media_pump", name="media", port="2", tracking="inflow", role="media"),
    Pump(id="waste_pump", name="waste", port="3", tracking="outflow", role="waste"),
    Pump(id="alt_media_pump", name="alt_media", port="4", tracking="inflow", role="alt_media"),
]


def install_pumps(pumps: list[Pump]) -> None:
    with local_persistent_storage("pumps") as storage:
        storage["installed"] = encode(pumps)


def installed_pump_pin(device: str) -> pt.GpioPin:
    pump = for_device(installed(), device)
    assert pump is not None
    return get_pwm_to_pin_map()[cast(pt.PwmChannel, pump.port)]


class FakeMQTTMessageInfo:
    def __init__(
        self,
        wait_error: Exception | None = None,
        published: bool = True,
        on_wait: Callable[[float | None], Any] | None = None,
    ) -> None:
        self.rc = 0
        self.wait_error = wait_error
        self.published = published
        self.on_wait = on_wait
        self.wait_calls: list[float | None] = []

    def wait_for_publish(self, timeout: float | None = None) -> None:
        self.wait_calls.append(timeout)
        if self.on_wait is not None:
            self.on_wait(timeout)
        if self.wait_error is not None:
            raise self.wait_error

    def is_published(self) -> bool:
        return self.published


class FakeMQTTClient:
    def __init__(
        self,
        *,
        on_publish: Callable[..., Any] | None = None,
        message_info_factory: Callable[[], FakeMQTTMessageInfo] | None = None,
    ) -> None:
        self.on_publish = on_publish
        self.on_disconnect: Callable[..., None] | None = None
        self.message_info_factory = message_info_factory or FakeMQTTMessageInfo
        self.published: list[tuple[str, Any, bool]] = []
        self.publish_calls: list[dict[str, Any]] = []
        self.message_infos: list[FakeMQTTMessageInfo] = []
        self.callbacks: dict[str, object] = {}
        self.subscriptions: list[str] = []
        self.unsubscribed: list[str] = []
        self.shutdown_called = False

    def __enter__(self) -> "FakeMQTTClient":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def publish(
        self, topic: str, payload: Any = None, retain: bool = True, **kwargs: Any
    ) -> FakeMQTTMessageInfo:
        self.published.append((topic, payload, retain))
        self.publish_calls.append(
            {
                "topic": topic,
                "payload": payload,
                "retain": retain,
                "kwargs": kwargs,
            }
        )
        if self.on_publish is not None:
            self.on_publish(topic, payload, **kwargs)
        message_info = self.message_info_factory()
        self.message_infos.append(message_info)
        return message_info

    def message_callback_add(self, topic: str, callback: object) -> None:
        self.callbacks[topic] = callback

    def message_callback_remove(self, topic: str) -> None:
        self.callbacks.pop(topic, None)

    def subscribe(self, topic: str, *args: Any, **kwargs: Any) -> None:
        self.subscriptions.append(topic)

    def unsubscribe(self, topic: str) -> None:
        self.unsubscribed.append(topic)

    def shutdown(self) -> None:
        self.shutdown_called = True


def wait_for_broker(client: pubsub.Client) -> None:
    """Wait until Mosquitto has processed earlier packets on this connection."""
    receipt = client.publish("pytest/sync", qos=1)
    receipt.wait_for_publish(timeout=5)
    if not receipt.is_published():
        raise TimeoutError("Timed out waiting for Mosquitto to acknowledge the test client")


def assert_no_retained_message(topic: str) -> None:
    # Mosquitto queues retained messages at QoS 0 before the next publish acknowledgement.
    payloads: list[bytes] = []
    with pubsub.subscribe_and_callback(lambda msg: payloads.append(msg.payload), topic, qos=0) as client:
        wait_for_broker(client)
    assert not payloads, (topic, payloads)


def wait_for(predicate: Callable[[], bool], timeout: float = 5.0, check_interval: float = 0.01) -> bool:
    """
    Poll `predicate` until it returns True or timeout expires.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if predicate():
                return True
        except Exception:
            # predicates used in tests may raise intermittently while state warms up
            pass
        time.sleep(check_interval)
    return False


@contextmanager
def dosing_events_to_bioreactor_projector(unit: str, experiment: str):
    """
    Test-only helper that mirrors dosing events into shared bioreactor state.

    This replicates the monitor job's events/dosing -> bioreactor projection without
    bringing up the full monitor background job and its unrelated side effects.
    """

    listener_client = None
    publisher_client = pubsub.create_client(client_id=f"{unit}_{experiment}_bioreactor_projector_pub")

    def on_message(message) -> None:
        assert publisher_client is not None
        dosing_event = decode(message.payload, type=structs.DosingEvent)
        if dosing_event.source_of_event == "pump_calibration":
            return
        bioreactor.apply_dosing_event_to_bioreactor(
            unit,
            experiment,
            dosing_event,
            mqtt_client=publisher_client,
        )

    listener_client = pubsub.subscribe_and_callback(
        on_message,
        f"pioreactor/{unit}/{experiment}/events/dosing",
        allow_retained=False,
        client_id=f"{unit}_{experiment}_bioreactor_projector",
    )

    try:
        yield listener_client
    finally:
        listener_client.shutdown()
        publisher_client.shutdown()
