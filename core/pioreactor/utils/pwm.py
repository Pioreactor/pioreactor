# -*- coding: utf-8 -*-
import atexit
import signal
import threading
from contextlib import contextmanager
from contextlib import suppress
from os import getpid
from time import sleep
from typing import Any
from typing import Callable
from typing import cast
from typing import Iterator

from msgspec.json import encode
from pioreactor import types as pt
from pioreactor.exc import PWMError
from pioreactor.exc import PWMLockedError
from pioreactor.hardware import determine_gpiochip
from pioreactor.hardware import get_pwm_to_pin_map
from pioreactor.logging import create_logger
from pioreactor.logging import CustomLogger
from pioreactor.pubsub import Client
from pioreactor.pubsub import create_client
from pioreactor.structs import PWMDutyCycles
from pioreactor.types import GpioPin
from pioreactor.utils import append_signal_handlers
from pioreactor.utils import clamp
from pioreactor.utils import is_lock_owner_alive
from pioreactor.utils import local_intermittent_storage
from pioreactor.utils import remove_signal_handlers
from pioreactor.utils.locks import local_file_lock
from pioreactor.utils.timing import current_utc_datetime
from pioreactor.whoami import get_assigned_experiment_name
from pioreactor.whoami import get_unit_name
from pioreactor.whoami import is_testing_env

if is_testing_env():
    from pioreactor.utils.mock import MockPWMOutputDevice


_publisher = threading.local()


@contextmanager
def _pwm_publication_lock() -> Iterator[None]:
    # A signal can interrupt a publish and clean up every PWM on this thread.
    # Opening the same flock again would deadlock shutdown against itself.
    if getattr(_publisher, "active", False):
        yield
        return

    _publisher.active = True
    try:
        with local_file_lock("pwm-telemetry.lock"):
            yield
    finally:
        _publisher.active = False


class HardwarePWMOutputDevice:
    HARDWARE_PWM_CHANNELS: dict[GpioPin, int] = {12: 0, 13: 1}
    _started = False

    def __init__(self, pin: GpioPin, frequency: float = 100) -> None:
        if pin not in self.HARDWARE_PWM_CHANNELS:  # Only GPIO pins 18 and 19 are supported for hardware PWM
            raise ValueError("Only GPIO pins 12 (PWM channel 0) and 13 (PWM channel 1) are supported.")

        pwm_channel = self.HARDWARE_PWM_CHANNELS[pin]

        import platform
        from pioreactor.version import rpi_version_info

        if rpi_version_info.startswith("Raspberry Pi 5") and "Linux-6.6" in platform.platform():
            # default is chip=0 for all except RPi5 on Kernel 6.6 (which is 2)
            from rpi_hardware_pwm import HardwarePWM  # type: ignore

            self._hardware_pwm = HardwarePWM(pwm_channel, hz=frequency, chip=2)
        else:
            from rpi_hardware_pwm import HardwarePWM  # type: ignore

            self._hardware_pwm = HardwarePWM(pwm_channel, hz=frequency, chip=0)

    def start(self, initial_dc: pt.FloatBetween0and100) -> None:
        self._started = True
        self._retry_on_permission_error(lambda: self._hardware_pwm.start(initial_dc))
        self._dc = initial_dc

    def off(self) -> None:
        self.dc = 0.0

    @property
    def dc(self) -> pt.FloatBetween0and100:
        return self._dc

    @dc.setter
    def dc(self, dc: pt.FloatBetween0and100) -> None:
        if self._started:
            dc = clamp(0.0, dc, 100.0)
            self._retry_on_permission_error(lambda: self._hardware_pwm.change_duty_cycle(dc))
            self._dc = dc
        elif dc == 0:
            pass
        else:
            raise ValueError("must call .start() first!")

    def close(self) -> None:
        self._started = False
        self._hardware_pwm.stop()

    @staticmethod
    def _retry_on_permission_error(action: Callable[[], None]) -> None:
        for attempt in range(3):
            try:
                action()
                return
            except PermissionError:
                sleep(0.05 * (attempt + 1))
        action()


class SoftwarePWMOutputDevice:
    _started = False

    def __init__(self, pin: GpioPin, frequency: float = 100) -> None:
        import lgpio

        self.pin = pin
        self.frequency = frequency
        self._handle = lgpio.gpiochip_open(determine_gpiochip())

        lgpio.gpio_claim_output(self._handle, self.pin)
        lgpio.tx_pwm(self._handle, self.pin, self.frequency, 0)

    def start(self, initial_dc: pt.FloatBetween0and100) -> None:
        self._started = True
        self.dc = initial_dc

    def off(self) -> None:
        self.dc = 0.0

    @property
    def dc(self) -> pt.FloatBetween0and100:
        return self._dc

    @dc.setter
    def dc(self, dc: pt.FloatBetween0and100) -> None:
        import lgpio

        dc = clamp(0.0, dc, 100.0)
        if self._started:
            try:
                lgpio.tx_pwm(self._handle, self.pin, self.frequency, dc)
            except lgpio.error as e:
                raise PWMError(
                    f"Failed to set software PWM on GPIO-{self.pin} to {dc:.5g}% duty cycle at {self.frequency:.5g} Hz."
                ) from e
            self._dc = dc
        elif dc == 0:
            self._dc = 0.0
        else:
            raise ValueError("must call .start() first!")

    def close(self) -> None:
        import lgpio

        self._started = False

        # Best effort to force a deterministic low level before releasing the gpiochip.
        tx_pwm_error: Exception | None = None
        gpio_write_error: Exception | None = None
        forced_low = False
        try:
            try:
                lgpio.tx_pwm(self._handle, self.pin, self.frequency, 0)
            except lgpio.error as e:
                tx_pwm_error = e

            try:
                lgpio.gpio_write(self._handle, self.pin, 0)
            except (AttributeError, lgpio.error) as e:
                gpio_write_error = e
            else:
                self._dc = 0.0
                forced_low = True

            if not forced_low:
                logger = create_logger("pwm", to_mqtt=False)
                if tx_pwm_error is None:
                    logger.info(
                        "Stopped software PWM on GPIO-%s, but unable to confirm low level (gpio_write_error=%s). Keeping previous software duty cycle state.",
                        self.pin,
                        repr(gpio_write_error) if gpio_write_error is not None else "None",
                    )
                else:
                    logger.warning(
                        "Unable to confirm GPIO-%s low during software PWM close (tx_pwm_error=%s, gpio_write_error=%s). Keeping previous software duty cycle state.",
                        self.pin,
                        repr(tx_pwm_error),
                        repr(gpio_write_error) if gpio_write_error is not None else "None",
                    )
                    raise PWMError(
                        f"Unable to stop software PWM on GPIO-{self.pin} during close."
                    ) from tx_pwm_error
        finally:
            with suppress(lgpio.error):
                lgpio.gpiochip_close(self._handle)


class PWM:
    """
    This class abstracts out the Rpi's PWM library details


    Notes
    -------
    There is a soft locking feature, `lock` and `is_locked`, that a program can use to
    present other programs from using the PWM channel. This may move to a hard lock in the future.


    Example
    -----------
    > from pioreactor.utils.pwm import PWM
    > pwm = PWM(12, 50)
    > pwm.start(20) # 20% duty cycle
    >
    > pwm.change_duty_cycle(25) # 25% duty cycle
    >
    > pwm.stop()
    > pwm.clean_up() # make sure to cleanup! Or use context manager, see below.


    Use as a context manager:

    >with PMW(12, 15) as pwm:
    >    pwm.start(100)
    >    time.sleep(10)
    >    pwm.stop()


    > # locking
    > pwm.lock()
    > pwm.is_locked() # true, and will be true for any other PWM on this channel.
    > pwm.unlock()
    > pwm.is_locked() # false, .clean_up() and Python's deconstruction will also unlock.
    >
    > with pwm.lock_temporarily():
    >    # do stuff, will unlock on exit of context statement.
    >
    """

    HARDWARE_PWM_CHANNELS: set[GpioPin] = {12, 13}

    def __init__(
        self,
        pin: GpioPin,
        hz: float,
        unit: str | None = None,
        experiment: str | None = None,
        always_use_software: bool = False,
        pub_client: Client | None = None,
        logger: CustomLogger | None = None,
        exclusive: bool = False,
    ) -> None:
        self._lifecycle_lock = threading.RLock()
        self._telemetry_lock = threading.RLock()
        self._closing = False
        self._last_serialized_dc: float | None = None
        self._recovered_lock = False
        self._is_cleaned_up = True  # No resources to release if mapping resolution fails.
        self.unit = unit or get_unit_name()
        self.experiment = experiment or get_assigned_experiment_name(self.unit)
        # Resolve channel wiring before any hardware is activated. Locks and the
        # shared cache remain pin-based; telemetry contains configured channels only.
        self._pwm_to_pin = get_pwm_to_pin_map()

        if pub_client is None:
            self._external_client = False
            self.pub_client = create_client(client_id=f"pwm-{self.unit}-{experiment}-{pin}")
        else:
            self._external_client = True
            self.pub_client = pub_client

        if logger is None:
            self.logger = create_logger(f"PWM@GPIO-{pin}", experiment=self.experiment, unit=self.unit)
        else:
            self.logger = logger

        self.pin: GpioPin = pin
        self.hz = hz
        self.duty_cycle = 0.0
        self._is_cleaned_up = False
        self._lock_id = f"{getpid()}:{id(self)}"
        self._registered_signal_handlers = False
        self._registered_sighup_handler = False
        self._registered_atexit_handler = False

        if exclusive:
            try:
                self.lock()
            except BaseException:
                self._is_cleaned_up = True
                if not self._external_client:
                    self.pub_client.shutdown()
                raise
        elif self.is_locked():
            msg = f"GPIO-{self.pin} is currently locked but a task is overwriting it. Either too many jobs are trying to access this pin, or a job didn't clean up properly. If your confident you can release it, use `pio cache purge pwm_locks {self.pin} --as-int` on the command line for `{self.unit}`."

            self.logger.error(msg)
            self._is_cleaned_up = True
            if not self._external_client:
                self.pub_client.shutdown()
            raise PWMLockedError(msg)

        try:
            self._pwm: HardwarePWMOutputDevice | SoftwarePWMOutputDevice | MockPWMOutputDevice

            if is_testing_env():
                self._pwm = MockPWMOutputDevice(self.pin, self.hz)
            elif (not always_use_software) and (pin in self.HARDWARE_PWM_CHANNELS):
                self._pwm = HardwarePWMOutputDevice(self.pin, self.hz)
            else:
                if self.hz >= 1000:
                    self.logger.warning(
                        "Setting a PWM to a very high frequency with software. Did you mean to use a hardware PWM?"
                    )

                self._pwm = SoftwarePWMOutputDevice(self.pin, self.hz)

            self.logger.debug(
                f"Initialized GPIO-{self.pin} using {'hardware' if self.using_hardware else 'software'}-timing, initial frequency = {self.hz} hz."
            )
            if self._recovered_lock and self.using_hardware:
                # A dead process may leave hardware PWM enabled. Force it off before reuse.
                self._pwm.close()
            self._set_up_exit_protocol()
        except BaseException:
            self.clean_up()
            raise

    @property
    def using_hardware(self) -> bool:
        try:
            return isinstance(self._pwm, HardwarePWMOutputDevice)
        except AttributeError:
            return False

    @property
    def is_cleaned_up(self) -> bool:
        return self._is_cleaned_up or self._closing

    def _serialize(self) -> None:
        # Storage and network work must never hold the hardware mutex.
        # All pins share one retained snapshot, even across independent job processes.
        with self._telemetry_lock, _pwm_publication_lock():
            with self._lifecycle_lock:
                if self._is_cleaned_up:
                    return
                duty_cycle = self.duty_cycle
            if self._last_serialized_dc == duty_cycle:
                return
            # don't send 0 values to MQTT - waste of space and time
            if duty_cycle > 0:
                current_values = {self.pin: duty_cycle}
            else:
                current_values = {}

            with local_intermittent_storage("pwm_dc") as cache:
                if duty_cycle > 0:
                    cache[self.pin] = duty_cycle
                elif duty_cycle == 0:
                    cache.pop(self.pin)

                for k in cache:
                    if k == self.pin:
                        continue
                    # we use get here because if two processes are updating the cache, and one of them deletes from the cache,
                    # this will raise a keyerror when we try to retrieve it.
                    value = cache.get(k, 0)
                    if value != 0:
                        duty_cycle_value = cast(float | int | str, value)
                        current_values[cast(pt.GpioPin, k)] = float(duty_cycle_value)

            channel_values = {
                channel: current_values[pin]
                for channel, pin in self._pwm_to_pin.items()
                if pin in current_values
            }
            message = self.pub_client.publish(
                f"pioreactor/{self.unit}/{self.experiment}/pwms/channel_dc",
                encode(PWMDutyCycles(timestamp=current_utc_datetime(), channels=channel_values)),
                retain=True,
            )
            # QoS 0 publish queues a write. Give it time to leave this client's
            # socket before the next writer publishes, without waiting on the broker.
            if message.rc == 0:
                message.wait_for_publish(timeout=0.05)
            self._last_serialized_dc = duty_cycle

    def start(self, duty_cycle: pt.FloatBetween0and100, *, serialize: bool = True) -> None:
        if not (0.0 <= duty_cycle <= 100.0):
            raise PWMError("duty_cycle should be between 0 and 100, inclusive.")

        with self._lifecycle_lock:
            if self._is_cleaned_up or self._closing:
                raise PWMError(f"GPIO-{self.pin} PWM is closed.")
            self._pwm.start(duty_cycle)
            self.duty_cycle = round(float(duty_cycle), 5)
        if serialize:
            self._serialize()

    def stop(self, *, serialize: bool = True) -> None:
        with self._lifecycle_lock:
            if self._is_cleaned_up or self._closing:
                return
            self._pwm.off()
            self.duty_cycle = 0.0
        if serialize:
            self._serialize()

    def change_duty_cycle(self, duty_cycle: pt.FloatBetween0and100) -> None:
        if not (0.0 <= duty_cycle <= 100.0):
            raise PWMError("duty_cycle should be between 0 and 100, inclusive.")
        with self._lifecycle_lock:
            if self._is_cleaned_up or self._closing:
                raise PWMError(f"GPIO-{self.pin} PWM is closed.")
            rounded_duty_cycle = round(float(duty_cycle), 5)
            if rounded_duty_cycle == self.duty_cycle:
                return
            self._pwm.dc = duty_cycle
            self.duty_cycle = rounded_duty_cycle
        self._serialize()

    def _exit(self, reason: int | str, *args: Any) -> None:
        if self._is_cleaned_up:
            return

        if isinstance(reason, int):
            self.logger.debug(f"Exiting PWM caused by signal {signal.strsignal(reason)}.")
        elif isinstance(reason, str):
            self.logger.debug(f"Exiting PWM caused by {reason}.")

        with suppress(Exception):
            self.clean_up()

    @staticmethod
    def _ignore_future_sighups(*args: Any) -> None:
        signal.signal(signal.SIGHUP, signal.SIG_IGN)

    def _set_up_exit_protocol(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            return

        atexit.register(self._exit, "Python atexit")
        self._registered_atexit_handler = True

        # terminate command, ex: pkill, kill
        append_signal_handlers(signal.SIGTERM, [self._exit])

        # keyboard interrupt
        append_signal_handlers(signal.SIGINT, [self._exit])
        self._registered_signal_handlers = True

        try:
            # ssh closes
            append_signal_handlers(
                signal.SIGHUP,
                [
                    self._exit,
                    # add a "ignore all future SIGHUPs" onto the top of the stack.
                    self._ignore_future_sighups,
                ],
            )
            self._registered_sighup_handler = True
        except AttributeError:
            # SIGHUP is only available on unix machines
            pass

    def _remove_exit_protocol(self) -> None:
        if self._registered_atexit_handler:
            atexit.unregister(self._exit)
            self._registered_atexit_handler = False

        if threading.current_thread() is not threading.main_thread():
            return

        if self._registered_signal_handlers:
            remove_signal_handlers(signal.SIGTERM, [self._exit])
            remove_signal_handlers(signal.SIGINT, [self._exit])
            self._registered_signal_handlers = False

        if self._registered_sighup_handler:
            remove_signal_handlers(signal.SIGHUP, [self._exit, self._ignore_future_sighups])
            self._registered_sighup_handler = False

    def clean_up(self, *, serialize: bool = True) -> None:
        with self._lifecycle_lock:
            if self._is_cleaned_up or self._closing:
                return
            self._closing = True
        output_closed = not hasattr(self, "_pwm")
        try:
            with self._lifecycle_lock:
                if hasattr(self, "_pwm"):
                    try:
                        with suppress(ValueError):
                            self._pwm.off()
                    finally:
                        self._pwm.close()
                        self.duty_cycle = 0.0
                        output_closed = True
        finally:
            # Stop hardware first, then drain telemetry before releasing ownership.
            # No queued serializer can subsequently erase a new owner's pin state.
            with self._telemetry_lock:
                try:
                    if output_closed and serialize:
                        self._serialize()
                finally:
                    self._is_cleaned_up = True
                    if output_closed:
                        with local_intermittent_storage("pwm_dc") as cache:
                            cache.pop(self.pin, None)
                        self.unlock()
                        self.logger.debug(f"Cleaned up GPIO-{self.pin}.")
                    else:
                        self.logger.error(f"Unable to close GPIO-{self.pin}; retaining its PWM lock.")
                    self._remove_exit_protocol()
                    if not self._external_client:
                        self.pub_client.shutdown()

    def is_locked(self) -> bool:
        with local_intermittent_storage("pwm_locks") as locks:
            owner = locks.get(self.pin)
            return owner is not None and is_lock_owner_alive(owner)

    def lock(self) -> None:
        with local_intermittent_storage("pwm_locks") as locks, locks.transaction():
            owner = locks.get(self.pin)
            if owner == self._lock_id:
                return
            if owner is not None and is_lock_owner_alive(owner):
                raise PWMLockedError(f"GPIO-{self.pin} is currently locked by another task ({owner}).")
            self._recovered_lock = owner is not None
            locks[self.pin] = self._lock_id

    def unlock(self) -> None:
        with local_intermittent_storage("pwm_locks") as locks, locks.transaction():
            if locks.get(self.pin) == self._lock_id:
                locks.pop(self.pin)

    @contextmanager
    def lock_temporarily(self) -> Iterator[None]:
        try:
            self.lock()
            yield
        finally:
            self.unlock()

    def __exit__(self, *args: Any) -> None:
        self.clean_up()

    def __enter__(self) -> "PWM":
        return self

    def __del__(self) -> None:
        self._exit("Python __del__")
