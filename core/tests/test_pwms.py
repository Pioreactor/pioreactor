# -*- coding: utf-8 -*-
# test_pwms
import gc
import json
import logging
import multiprocessing
import signal
import sys
import threading
import types
import weakref
from multiprocessing.synchronize import Event
from pathlib import Path
from typing import Any

import pytest
from pioreactor import pubsub
from pioreactor.exc import NoWorkerFoundError
from pioreactor.exc import PWMError
from pioreactor.types import MQTTMessage
from pioreactor.utils import local_intermittent_storage
from pioreactor.utils import pwm as pwm_module
from pioreactor.utils.locks import local_file_lock
from pioreactor.utils.pwm import PWM
from pioreactor.utils.pwm import SoftwarePWMOutputDevice
from pioreactor.whoami import get_unit_name
from tests.utils import FakeMQTTClient
from tests.utils import FakeMQTTMessageInfo
from tests.utils import wait_for


def test_updates_cache() -> None:
    exp = "test_updates_cache"
    unit = get_unit_name()

    pwm12 = PWM(12, 10, experiment=exp, unit=unit)
    pwm12.lock()
    pwm12.start(50)

    with local_intermittent_storage("pwm_dc") as cache:
        assert cache[12] == 50

    pwm12.change_duty_cycle(20)

    with local_intermittent_storage("pwm_dc") as cache:
        assert cache[12] == 20

    pwm12.change_duty_cycle(0)

    with local_intermittent_storage("pwm_dc") as cache:
        assert 12 not in cache

    pwm12.clean_up()


def test_channel_telemetry_uses_worker_mapping_and_keeps_pin_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pwm_module, "get_pwm_to_pin_map", lambda: {"1": 22, "4": 23})
    mqtt_client = FakeMQTTClient()
    experiment = "test_channel_telemetry_uses_worker_mapping_and_keeps_pin_cache"

    with PWM(22, 10, experiment=experiment, pub_client=mqtt_client) as first:
        with PWM(23, 10, experiment=experiment, pub_client=mqtt_client) as second:
            # Wiring is resolved before activation, not during start/stop.
            monkeypatch.setattr(
                pwm_module, "get_pwm_to_pin_map", lambda: pytest.fail("Mapping reloaded during activation")
            )
            first.start(15)
            second.start(55)
            assert json.loads(mqtt_client.published[-1][1])["channels"] == {"1": 15, "4": 55}
            with local_intermittent_storage("pwm_dc") as cache:
                assert cache[22] == 15
                assert cache[23] == 55
            second.stop()
            assert json.loads(mqtt_client.published[-1][1])["channels"] == {"1": 15}

    assert json.loads(mqtt_client.published[-1][1])["channels"] == {}
    assert all(topic.endswith("/pwms/channel_dc") and retain for topic, _, retain in mqtt_client.published)


def _stop_first_pwm(held: Event, release: Event, retained: Path) -> None:
    def hold_snapshot(topic: str, payload: bytes) -> None:
        assert json.loads(payload)["channels"] == {"4": 75}
        held.set()
        assert release.wait(5)
        retained.write_bytes(payload)

    client = FakeMQTTClient()
    with PWM(17, 10, experiment="concurrent_stop", pub_client=client, logger=logging.getLogger()) as pwm:
        pwm.start(50)
        client.on_publish = hold_snapshot
        pwm.stop()
        assert client.message_infos[-1].wait_calls == [0.05]


def test_concurrent_pwm_stops_retain_idle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TESTING", "1")
    ctx = multiprocessing.get_context("spawn")
    held, release = ctx.Event(), ctx.Event()
    retained = tmp_path / "retained.json"
    first = ctx.Process(target=_stop_first_pwm, args=(held, release, retained))
    client = FakeMQTTClient(on_publish=lambda topic, payload: retained.write_bytes(payload))
    with PWM(12, 10, experiment="concurrent_stop", pub_client=client) as second:
        second.start(75)
        first.start()
        try:
            assert held.wait(10)
            second.stop(serialize=False)
            assert second._pwm.dc == 0
            # If the first writer owns the lock, release it so the second can proceed.
            # Otherwise let idle publish first to deterministically reproduce the race.
            try:
                with local_file_lock("pwm-telemetry.lock", blocking=False):
                    pass
            except BlockingIOError:
                release.set()
            second._serialize()
        finally:
            release.set()
            first.join(timeout=5)

    assert json.loads(retained.read_bytes())["channels"] == {}
    assert first.exitcode == 0


@pytest.mark.timeout(5)
def test_pwm_exit_during_publish_can_report_idle() -> None:
    client = FakeMQTTClient()
    with PWM(12, 10, experiment="exit_during_publish", pub_client=client) as pwm:

        def interrupt(timeout: float | None) -> None:
            client.message_info_factory = FakeMQTTMessageInfo
            pwm._exit(signal.SIGTERM)

        client.message_info_factory = lambda: FakeMQTTMessageInfo(on_wait=interrupt)
        pwm.start(75)
        assert pwm.is_cleaned_up
        assert json.loads(client.published[-1][1])["channels"] == {}


def test_unmapped_pin_is_omitted_from_channel_telemetry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pwm_module, "get_pwm_to_pin_map", lambda: {"1": 17})
    mqtt_client = FakeMQTTClient()
    with PWM(22, 10, experiment="test_unmapped_pin", pub_client=mqtt_client) as pwm:
        pwm.start(15)
        assert pwm.duty_cycle == 15
        with local_intermittent_storage("pwm_dc") as cache:
            assert cache[22] == 15
        assert json.loads(mqtt_client.published[-1][1])["channels"] == {}


def test_mapping_failure_precedes_hardware_initialization(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing_model() -> dict[str, int]:
        raise NoWorkerFoundError("Worker is not registered")

    monkeypatch.setattr(pwm_module, "get_pwm_to_pin_map", missing_model)
    monkeypatch.setattr(
        pwm_module, "MockPWMOutputDevice", lambda *args: pytest.fail("Hardware initialized before mapping")
    )
    with pytest.raises(NoWorkerFoundError):
        PWM(17, 10, experiment="test_mapping_failure", pub_client=FakeMQTTClient())


def test_change_duty_cycle_is_noop_when_rounded_value_is_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mqtt_client = FakeMQTTClient()
    pwm = PWM(
        12,
        10,
        experiment="test_change_duty_cycle_is_noop_when_rounded_value_is_unchanged",
        unit=get_unit_name(),
        pub_client=mqtt_client,
    )

    try:
        pwm.start(12.345674)

        assert pwm.duty_cycle == 12.34567
        assert len(mqtt_client.published) == 1

        initial_hardware_duty_cycle = pwm._pwm.dc
        with monkeypatch.context() as patch:
            patch.setattr(pwm, "_serialize", lambda: pytest.fail("PWM state should not be serialized"))

            pwm.change_duty_cycle(12.345671)

        assert pwm._pwm.dc == initial_hardware_duty_cycle
        assert pwm.duty_cycle == 12.34567
        assert len(mqtt_client.published) == 1

        pwm.change_duty_cycle(12.345676)

        assert pwm.duty_cycle == 12.34568
        assert pwm._pwm.dc == 12.345676
        assert len(mqtt_client.published) == 2
    finally:
        pwm.clean_up()


def test_pwm_update_mqtt() -> None:
    exp = "test_pwm_update_mqtt"
    unit = get_unit_name()
    updates: list[MQTTMessage] = []

    with pubsub.subscribe_and_callback(
        updates.append, f"pioreactor/{unit}/{exp}/pwms/channel_dc", allow_retained=False
    ):
        with PWM(12, 10, experiment=exp, unit=unit) as pwm12:
            pwm12.lock()
            pwm12.start(50)
            pwm12.change_duty_cycle(20)
        assert wait_for(lambda: len(updates) == 3)

    assert [json.loads(msg.payload)["channels"] for msg in updates] == [{"4": 50}, {"4": 20}, {}]


def test_pwm_update_mqtt_multiple_at_one() -> None:
    exp = "test_pwm_update_mqtt_multiple_at_one"
    unit = get_unit_name()
    updates: list[MQTTMessage] = []

    with pubsub.subscribe_and_callback(
        updates.append, f"pioreactor/{unit}/{exp}/pwms/channel_dc", allow_retained=False
    ):
        # The pins have independent MQTT connections. Observe delivery before
        # switching publishers so the final empty update cannot overtake pin 17.
        with PWM(12, 10, experiment=exp, unit=unit) as pwm12:
            pwm12.lock()
            pwm12.start(50)
            assert wait_for(lambda: len(updates) == 1)
            with PWM(17, 10, experiment=exp, unit=unit) as pwm17:
                pwm17.lock()
                pwm17.start(34)
                pwm17.change_duty_cycle(20)
            assert wait_for(lambda: len(updates) == 4)
        assert wait_for(lambda: len(updates) == 5)

    assert [json.loads(msg.payload)["channels"] for msg in updates] == [
        {"4": 50},
        {"4": 50, "1": 34},
        {"4": 50, "1": 20},
        {"4": 50},
        {},
    ]


def _install_fake_lgpio(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    fake_lgpio: Any = types.ModuleType("lgpio")

    class FakeLgpioError(Exception):
        pass

    state: dict[str, Any] = {
        "raise_when_dc": None,
        "raise_when_write": None,
        "tx_calls": [],
        "write_calls": [],
    }

    def gpiochip_open(_chip: int) -> int:
        return 1

    def gpio_claim_output(_handle: int, _pin: int) -> None:
        return

    def tx_pwm(_handle: int, _pin: int, _frequency: float, duty_cycle: float) -> None:
        tx_calls = state["tx_calls"]
        assert isinstance(tx_calls, list)
        tx_calls.append(duty_cycle)

        raise_when_dc = state["raise_when_dc"]
        if (raise_when_dc is not None) and (duty_cycle == raise_when_dc):
            raise FakeLgpioError("simulated lgpio tx_pwm failure")

    def gpio_write(_handle: int, _pin: int, level: int) -> None:
        write_calls = state["write_calls"]
        assert isinstance(write_calls, list)
        write_calls.append(float(level))

        raise_when_write = state["raise_when_write"]
        if (raise_when_write is not None) and (float(level) == raise_when_write):
            raise FakeLgpioError("simulated lgpio gpio_write failure")

    def gpiochip_close(_handle: int) -> None:
        return

    fake_lgpio.error = FakeLgpioError
    fake_lgpio.gpiochip_open = gpiochip_open
    fake_lgpio.gpio_claim_output = gpio_claim_output
    fake_lgpio.tx_pwm = tx_pwm
    fake_lgpio.gpio_write = gpio_write
    fake_lgpio.gpiochip_close = gpiochip_close

    monkeypatch.setitem(sys.modules, "lgpio", fake_lgpio)
    return state


def test_software_pwm_dc_errors_raise_pwm_error(monkeypatch: pytest.MonkeyPatch) -> None:
    state = _install_fake_lgpio(monkeypatch)
    pwm = SoftwarePWMOutputDevice(pin=17, frequency=100)
    pwm.start(0)

    state["raise_when_dc"] = 25.0

    with pytest.raises(PWMError, match="Failed to set software PWM"):
        pwm.dc = 25.0

    assert pwm.dc == 0.0


def test_software_pwm_stop_errors_raise_pwm_error(monkeypatch: pytest.MonkeyPatch) -> None:
    state = _install_fake_lgpio(monkeypatch)
    pwm = SoftwarePWMOutputDevice(pin=17, frequency=100)
    pwm.start(20)

    state["raise_when_dc"] = 0.0

    with pytest.raises(PWMError, match="Failed to set software PWM"):
        pwm.off()


def test_software_pwm_close_forces_low_even_if_stop_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    state = _install_fake_lgpio(monkeypatch)
    pwm = SoftwarePWMOutputDevice(pin=17, frequency=100)
    pwm.start(20)

    state["raise_when_dc"] = 0.0

    with pytest.raises(PWMError, match="Failed to set software PWM"):
        pwm.off()

    assert pwm.dc == 20.0
    pwm.close()

    write_calls = state["write_calls"]
    assert isinstance(write_calls, list)
    assert write_calls[-1] == 0.0
    assert pwm.dc == 0.0


def test_software_pwm_close_raises_and_keeps_dc_if_force_low_fails(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    state = _install_fake_lgpio(monkeypatch)
    pwm = SoftwarePWMOutputDevice(pin=17, frequency=100)
    pwm.start(20)

    state["raise_when_dc"] = 0.0
    state["raise_when_write"] = 0.0

    with pytest.raises(PWMError, match="Failed to set software PWM"):
        pwm.off()

    assert pwm.dc == 20.0

    with caplog.at_level(logging.WARNING, logger="pwm"):
        with pytest.raises(PWMError, match="Unable to stop software PWM"):
            pwm.close()

    assert pwm.dc == 20.0
    assert any(
        "Unable to confirm GPIO-17 low during software PWM close" in record.message
        for record in caplog.records
    )


def test_pwm_clean_up_unregisters_exit_protocol(monkeypatch: pytest.MonkeyPatch) -> None:
    register_call_count = 0
    unregister_call_count = 0

    def fake_register(callback: object, *args: object) -> None:
        nonlocal register_call_count
        register_call_count += 1

    def fake_unregister(callback: object) -> None:
        nonlocal unregister_call_count
        unregister_call_count += 1

    monkeypatch.setattr(
        pwm_module.atexit,
        "register",
        fake_register,
    )
    monkeypatch.setattr(
        pwm_module.atexit,
        "unregister",
        fake_unregister,
    )

    initial_sigterm_handler = signal.getsignal(signal.SIGTERM)
    initial_sigint_handler = signal.getsignal(signal.SIGINT)

    pwm_ref: weakref.ReferenceType[PWM] | None = None

    try:
        pwm = PWM(12, 10, experiment="test_pwm_cleanup", unit=get_unit_name(), pub_client=FakeMQTTClient())
        pwm_ref = weakref.ref(pwm)
        pwm.clean_up()
        del pwm
        gc.collect()

        assert register_call_count == 1
        assert unregister_call_count == 1
        assert signal.getsignal(signal.SIGTERM) == initial_sigterm_handler
        assert signal.getsignal(signal.SIGINT) == initial_sigint_handler
        assert pwm_ref is not None
        assert pwm_ref() is None
    finally:
        signal.signal(signal.SIGTERM, initial_sigterm_handler)
        signal.signal(signal.SIGINT, initial_sigint_handler)


def test_software_pwm_close_infos_if_pwm_stops_but_low_unconfirmed(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    state = _install_fake_lgpio(monkeypatch)
    pwm = SoftwarePWMOutputDevice(pin=17, frequency=100)
    pwm.start(20)

    state["raise_when_write"] = 0.0

    with caplog.at_level(logging.INFO, logger="pwm"):
        pwm.close()

    assert pwm.dc == 20.0
    assert any(
        "Stopped software PWM on GPIO-17, but unable to confirm low level" in record.message
        for record in caplog.records
    )
    assert not any(record.levelno >= logging.WARNING for record in caplog.records)


def test_cleanup_unlocks_even_if_stop_raises_pwm_error(monkeypatch: pytest.MonkeyPatch) -> None:
    state = _install_fake_lgpio(monkeypatch)
    monkeypatch.setattr(pwm_module, "is_testing_env", lambda: False)
    exp = "test_cleanup_unlocks_even_if_stop_raises_pwm_error"
    unit = get_unit_name()

    with local_intermittent_storage("pwm_locks") as cache:
        cache.pop(17, None)

    pwm = PWM(17, 10, experiment=exp, unit=unit)
    pwm.lock()
    pwm.start(20)

    state["raise_when_dc"] = 0.0

    with pytest.raises(PWMError, match="Failed to set software PWM"):
        pwm.clean_up()

    with local_intermittent_storage("pwm_locks") as cache:
        assert 17 not in cache


def test_cleanup_from_non_main_thread_unlocks_pwm(monkeypatch: pytest.MonkeyPatch) -> None:
    state = _install_fake_lgpio(monkeypatch)
    monkeypatch.setattr(pwm_module, "is_testing_env", lambda: False)
    exp = "test_cleanup_from_non_main_thread_unlocks_pwm"
    unit = get_unit_name()

    with local_intermittent_storage("pwm_locks") as cache:
        cache.pop(17, None)

    pwm = PWM(17, 10, experiment=exp, unit=unit)
    pwm.lock()
    pwm.start(20)

    cleanup_errors: list[Exception] = []

    def clean_up_pwm() -> None:
        try:
            pwm.clean_up()
        except Exception as error:
            cleanup_errors.append(error)

    thread = threading.Thread(target=clean_up_pwm)
    thread.start()
    thread.join()

    assert cleanup_errors == []
    assert pwm._is_cleaned_up is True

    tx_calls = state["tx_calls"]
    assert isinstance(tx_calls, list)
    assert tx_calls[-1] == 0.0

    with local_intermittent_storage("pwm_locks") as cache:
        assert 17 not in cache


def test_cleanup_failure_is_still_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    state = _install_fake_lgpio(monkeypatch)
    monkeypatch.setattr(pwm_module, "is_testing_env", lambda: False)
    exp = "test_cleanup_failure_is_still_terminal"
    unit = get_unit_name()

    pwm = PWM(17, 10, experiment=exp, unit=unit)
    pwm.lock()
    pwm.start(20)

    state["raise_when_dc"] = 0.0

    with pytest.raises(PWMError, match="Failed to set software PWM"):
        pwm.clean_up()

    assert pwm._is_cleaned_up is True

    tx_calls = state["tx_calls"]
    assert isinstance(tx_calls, list)
    tx_call_count_after_failed_cleanup = len(tx_calls)

    pwm._exit("test")

    assert len(tx_calls) == tx_call_count_after_failed_cleanup


def test_exit_path_cleans_up_pwm_to_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    state = _install_fake_lgpio(monkeypatch)
    monkeypatch.setattr(pwm_module, "is_testing_env", lambda: False)
    exp = "test_exit_path_cleans_up_pwm_to_zero"
    unit = get_unit_name()

    pwm = PWM(17, 10, experiment=exp, unit=unit)
    pwm.lock()
    pwm.start(20)
    pwm._exit(signal.SIGHUP)

    tx_calls = state["tx_calls"]
    assert isinstance(tx_calls, list)
    assert tx_calls[-1] == 0.0

    with local_intermittent_storage("pwm_locks") as cache:
        assert 17 not in cache

    with local_intermittent_storage("pwm_dc") as cache:
        assert 17 not in cache


def test_cleanup_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    state = _install_fake_lgpio(monkeypatch)
    monkeypatch.setattr(pwm_module, "is_testing_env", lambda: False)
    exp = "test_cleanup_is_idempotent"
    unit = get_unit_name()

    pwm = PWM(17, 10, experiment=exp, unit=unit)
    pwm.lock()
    pwm.start(20)
    pwm.clean_up()
    pwm.clean_up()

    tx_calls = state["tx_calls"]
    assert isinstance(tx_calls, list)
    assert tx_calls[-1] == 0.0


def test_lock_is_exclusive_after_creation() -> None:
    exp = "test_lock_is_exclusive_after_creation"
    unit = get_unit_name()

    pwm_first = PWM(12, 10, experiment=exp, unit=unit)
    pwm_second = PWM(12, 10, experiment=exp, unit=unit)

    pwm_first.lock()
    with pytest.raises(PWMError, match="GPIO-12 is currently locked"):
        pwm_second.lock()

    pwm_first.clean_up()
    pwm_second.clean_up()
