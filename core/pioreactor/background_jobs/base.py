# -*- coding: utf-8 -*-
import atexit
import signal
import threading
import typing as t
from copy import copy
from math import isfinite
from os import environ
from os import getpid
from time import sleep
from time import time
from types import FunctionType
from typing import Self

from msgspec.json import decode as loads
from msgspec.json import encode as dumps
from paho.mqtt.client import error_string
from paho.mqtt.client import MQTTMessageInfo
from paho.mqtt.enums import MQTTErrorCode
from pioreactor import types as pt
from pioreactor.config import config
from pioreactor.config import leader_hostname
from pioreactor.exc import DodgingTimingError
from pioreactor.exc import JobPresentError
from pioreactor.exc import NotActiveWorkerError
from pioreactor.job_history import JobHistory
from pioreactor.job_history import tracks_setting
from pioreactor.logging import create_logger
from pioreactor.logging import CustomLogger
from pioreactor.pubsub import Client
from pioreactor.pubsub import create_client
from pioreactor.pubsub import QOS
from pioreactor.states import JobState
from pioreactor.utils import append_signal_handlers
from pioreactor.utils import get_running_pio_job_id
from pioreactor.utils import is_pio_job_running
from pioreactor.utils.job_manager import JobManager
from pioreactor.utils.locks import local_file_lock
from pioreactor.utils.timing import catchtime
from pioreactor.utils.timing import RepeatedTimer
from pioreactor.whoami import is_active
from pioreactor.whoami import UNIVERSAL_IDENTIFIER


# these are used elsewhere in our software
DISALLOWED_JOB_NAMES = {
    "run",
    "events",
    "leds",
    "unit_label",
    "pwm",
    "assignment",
}

SETTABLE_PUBLISHED_SETTING_DATATYPES = frozenset({"string", "float", "integer", "boolean", "json"})


def cast_bytes_to_type(value: bytes, type_: str) -> t.Any:
    if type_ == "string":
        return value.decode()
    elif type_ == "float":
        number = float(value)
        if not isfinite(number):
            raise ValueError("Expected a finite number.")
        return number
    elif type_ == "integer":
        return int(value)
    elif type_ == "boolean":
        decoded_value = value.decode().lower()
        if decoded_value in ("true", "1", "y", "on", "yes", "t"):
            return True
        elif decoded_value in ("false", "0", "n", "off", "no", "f"):
            return False
        raise ValueError(f"Unable to cast {value!r} to boolean.")
    elif type_ == "json":
        return loads(value)
    raise TypeError(f"{type_} not found.")


def format_with_optional_units(value: pt.PublishableSettingDataType, units: str | None) -> str:
    """
    Ex:
    > format_with_optional_units(25.0, "cm") # returns "25.0 cm"
    > format_with_optional_units(25.0, None) # returns "25.0"
    > format_with_optional_units("some_very_long_string___", None) # returns "some_very_long_stri..."
    """
    max_ = 40

    if units is None:
        s = f"{value}"
    elif units == "%":
        s = f"{value}{units}"
    else:
        s = f"{value} {units}"

    return s[:max_] + (s[max_:] and "...")


class LoggerMixin:
    def __init__(self, *args: t.Any, **kwargs: t.Any) -> None:
        super().__init__(*args, **kwargs)
        self._logger: CustomLogger | None = None
        self._external_logger: bool = False

    def add_external_logger(self, logger: CustomLogger) -> None:
        self._logger = logger
        self._external_logger = True

    @property
    def logger(self) -> CustomLogger:
        if self._logger is None:
            self._logger = create_logger(
                name=self._logger_name if hasattr(self, "_logger_name") else self.__class__.__name__
            )
            self._external_logger = False
        return self._logger

    def __del__(self) -> None:
        if self._logger and not self._external_logger:
            self._logger.clean_up()


class PostInitCaller(type):
    def __call__(cls, *args: t.Any, **kwargs: t.Any) -> t.Any:
        obj = type.__call__(cls, *args, **kwargs)
        try:
            obj.__post__init__()
            obj._start_history()
        except Exception:
            if hasattr(obj, "_is_cleaned_up"):
                try:
                    obj.clean_up()
                except Exception as cleanup_error:
                    if hasattr(obj, "logger"):
                        obj.logger.debug("Error while cleaning up after post-init failure:")
                        obj.logger.debug(cleanup_error, exc_info=True)
            raise
        return obj


class _BackgroundJob(metaclass=PostInitCaller):
    """
    State management & hooks
    ---------------------------

    So this class controls most of the state convention that we follow (st inspired by Homie):

                                        ┌──────────┐
                                        │          │
         ┌──────────────────────┬───────►   lost   ◄────────┐
         │                      │       │          │        │
         │                      │       └─────▲────┘        │
         │                      │             │             │
    ┌────┴─────┐          ┌─────┴──────┐      │     ┌───────┴──────┐
    │          │          │            │      │     │              │
    │   init   ├──────────►    ready   ├──────┼─────► disconnected │
    │          │          │            │      │     │              │
    └──────────┘          └────┬──▲────┘      │     └──────▲───────┘
                               │  │           │            │
                               │  │           │            │
                               │  │           │            │
                          ┌────▼──┴────┬──────┘            │
                          │            │                   │
                          │  sleeping  ├───────────────────┘
                          │            │
                          └────────────┘

    https://asciiflow.com/#/share/eJzNVEsKgzAQvYrM2lW7Uc%2BSjehQAmksmoIi3qJ4kC7F0%2FQkTS0tRE0crYuGWWSEeZ95wRpkfEaI5FUIH0RcYQ4R1AxKBlEYhD6DSt8OwVHfFJZKNww8wnnc%2BsViTBKhjOYzRqHYXm2nKURWqBdT2xFsGDrnDYytzLsioEzVjr5sQ7b2GoOyNWOGWCbn2pzewizaR0bmyCab%2BAJyyRVJ0PBSvBzjtFphQE%2BlvEgyKTFRmBrU%2B3rZIzXL%2B3Kn1t4dqXn2M6Cafqbu%2FxxicYHUSBZpHC0VoBCIFy5PP%2F9TV%2Bgkb87BBg00T7Hk%2FaY%3D)

    st-mermaid-diagram
        init --> ready
        init --> lost
        ready --> lost
        ready --> disconnected
        ready --> sleeping
        sleeping --> ready
        sleeping --> lost
        sleeping --> disconnected
        disconnected --> lost


    1. The job starts in `init`,
        - assignments to `published_settings` are sent to the broker and retained by default.
        - we set up how to disconnect
        - the subclass runs their __init__ method
    2. The job moves to `ready`, and can be paused by entering `sleeping`.
    3. We catch key interrupts and kill signals from the underlying machine, and set the state to `disconnected`.
    4. If the job exits otherwise (kill -9, power loss, bug), the state is `lost`, and a last-will saying so is broadcast.

    When changing state, it's recommend to use `set_state(new_state)`.

    When going from state S to state T, a function `on_{S}_to_{T}` is called, and then a
    function `on_{T}` is called. These can be overwritten in subclasses for specific usecases (ex: sleeping should turn off a motor,
    and  going from sleeping to ready should restart the motor.)


    Published settings
    ---------------------
    This class handles the fanning out of specific class attributes, called `published_settings`, and the setting of those attributes. Use
    `pioreactor/<unit>/<experiment>/<job_name>/<attr>/set` to set an attribute remotely.

    Hooks can be set up when property `p` changes. The function `set_p(self, new_value)`
    will be called (if defined) whenever `p` changes over MQTT.

    See `PublishableSetting` for typing.

    Ideally the CLI of the job should allow setting SETTABLE: TRUE attributes at start time (expect for $state setting).


    Best code practices of background jobs
    ---------------------------------------

    Because of the setup, connections, and tear downs of background jobs, the best practices of using
    background jobs is as follows:

    1. Use context managers

    > with Stirrer(duty_cycle=50, unit=unit, experiment=experiment) as stirrer:
    >     stirrer.start_stirring()
    >     ...
    >

    This will gracefully disconnect and cleanup the job, provided you clean up in the `on_disconnected` function.

    2. Clean up yourself. The following is **not** recommended as it does not cleanup connections and state even after the function exits:

    > def do_some_stirring():
    >     st = Stirrer(duty_cycle=50, unit=unit, experiment=experiment)
    >     return

    Instead do something like:

    > def do_some_stirring():
    >     st = Stirrer(duty_cycle=50, unit=unit, experiment=experiment)
    >     ...
    >     JobState.clean_up()
    >     return

    When Python exits, jobs will also clean themselves up, so this also works as a script:

    > if __name__ == "__main__":
    >    st = Stirrer(...)
    >

    If you want the script to pause until the job disconnects, use

    > if __name__ == "__main__":
    >    st = Stirrer(...)
    >
    >    JobState.block_until_disconnected()
    >



    Parameters
    -----------

    job_name: str
        the name of the job
    source: str
        the source of where this job lives. "app" if main code base, <plugin name> if from a plugin, etc. This is used in logging.
    experiment: str
    unit: str
    """

    # Homie lifecycle (normally per device (i.e. an rpi) but we are using it for "nodes", in Homie parlance)
    INIT: JobState = JobState.INIT
    READY: JobState = JobState.READY
    DISCONNECTED: JobState = JobState.DISCONNECTED
    SLEEPING: JobState = JobState.SLEEPING
    LOST: JobState = JobState.LOST

    # initial state is disconnected, set other metadata
    state = DISCONNECTED
    job_name = "background_job"  # this should be overwritten in subclasses
    _is_cleaned_up = False  # mqtt connections closed, JM cache is empty, logger closed, etc.
    _IS_LONG_RUNNING = False  # by default, jobs aren't long running (persistent over experiments)

    # published_settings is typically overwritten in the subclasses. Attributes here will
    # be published to MQTT and available settable attributes will be editable. See pt.PublishableSetting.
    published_settings: dict[str, pt.PublishableSetting] = dict()
    _history: JobHistory | None = None

    def __init_subclass__(cls, **kwargs: t.Any) -> None:
        super().__init_subclass__(**kwargs)
        orig_init = cls.__init__

        def wrapped_init(self: t.Any, *args: t.Any, **kwargs: t.Any) -> None:
            try:
                orig_init(self, *args, **kwargs)
            except Exception:
                if hasattr(self, "_is_cleaned_up"):
                    try:
                        self.clean_up()
                    except Exception as cleanup_error:
                        if hasattr(self, "logger"):
                            self.logger.debug("Error while cleaning up after constructor failure:")
                            self.logger.debug(cleanup_error, exc_info=True)
                raise

        setattr(cls, "__init__", t.cast(FunctionType, wrapped_init))

    def __init__(self, unit: pt.Unit, experiment: pt.Experiment, source: str = "app") -> None:
        # Current invariant: cleanup state exists before any constructor step that can fail.
        self._is_cleaned_up = False
        self._shutdown_started = False
        self._blocking_event = threading.Event()

        if self.job_name in DISALLOWED_JOB_NAMES:
            raise ValueError("Job name not allowed.")
        if not self.job_name.islower():
            raise ValueError("Job name should be all lowercase.")

        self.experiment = experiment
        self.unit = unit
        self._source = source
        self._job_source = environ.get(
            "JOB_SOURCE", default="user"
        )  # ex: could be JOB_SOURCE=experiment_profile, or JOB_SOURCE=external_provider.
        self._reconnect_callbacks_ready = False

        # why do we need two clients? Paho lib can't publish a message in a callback,
        # but this is critical to our usecase: listen for events, and fire a response (ex: state change)
        # so we split the listening and publishing. I've tried combining them and got stuck a lot
        # https://github.com/Pioreactor/pioreactor/blob/cb54974c9be68616a7f4fb45fe60fdc063c81238/pioreactor/background_jobs/base.py
        # See issue: https://github.com/eclipse/paho.mqtt.python/issues/527
        # The order we add them to the list is important too, as disconnects occur async,
        # we want to give the sub_client (has the will msg) as much time as possible to disconnect.
        self.pub_client = self._create_pub_client()

        self.logger = create_logger(
            self.job_name,
            unit=self.unit,
            experiment=self.experiment,
            source=self._source,
            pub_client=self.pub_client,
        )

        # Concurrent CLI starts must not both observe an unclaimed job name.
        try:
            with local_file_lock("background-job-registration.lock"):
                self._check_for_duplicate_activity()
                self.job_id = self._add_to_job_manager()
        except JobPresentError as error:
            self.logger.warning(str(error))
            raise

        # if we no-op in the _check_for_duplicate_activity, we don't want to fire the LWT, so we delay subclient until after.
        self.sub_client = self._create_sub_client()

        # add state
        self.published_settings = self.published_settings | {
            "state": {
                "datatype": "string",
                "settable": True,
                "persist": True,
            }
        }

        # this comes _after_ adding state to published settings
        self.set_state(JobState.INIT)

        self._set_up_exit_protocol()

        try:
            # this is one function in the __init__ that we may deliberately raise an error
            # if we do raise an error, the class needs to be cleaned up correctly
            # (hence the _cleanup bit, don't use set_state)
            # but we still raise the error afterwards.
            self._check_published_settings(self.published_settings)
        except ValueError as e:
            self.logger.debug(e, exc_info=True)
            self.logger.error(e)
            self._clean_up_resources()
            raise e

        # Current invariant: MQTT callbacks cannot observe partially initialized subclass state.
        # Listeners therefore start in __post__init__, after subclass constructors finish.

    def __post__init__(self) -> None:
        """
        This function is called AFTER the subclass' __init__ finishes successfully

        Typical sequence (doesn't represent calling stack, but "blocks of code" run)

        P == BackgroundJob (this class)
        C == calling class (a subclass)

        P.__init__() # check for duplicate job, among other checks
        C.__init__() # Note: risk of job failing here
        P.__post__init__()  # THIS FUNCTION
        P.on_init_to_ready()  # default noop - can be overwritten in sub class C
        P.ready()
        C.on_ready() # default noop
        """
        self._reconnect_callbacks_ready = True
        self._start_general_passive_listeners()
        self.start_passive_listeners()
        # setting READY should happen after we write to the job manager, since a job might do a long-running
        # task in on_ready, which delays writing to the db, which means `pio kill` might not see it.
        self.set_state(JobState.READY)

    def _start_history(self) -> None:
        # Wait until even the subclass post-init has succeeded. Reconnect replay
        # goes through _publish_setting and never passes through this path.
        if self._shutdown_started:
            return
        history = JobHistory(
            self.pub_client,
            self.unit,
            self.experiment,
            self.job_name,
            self._job_source,
            getattr(self, "automation_name", None),
        )
        with history.lock:
            self._history = history
            if self._shutdown_started:
                history.finish()
                return
            for name, props in self.published_settings.copy().items():
                if tracks_setting(name, props) and hasattr(self, name):
                    history.record(name, props, getattr(self, name), timestamp=history.run.started_at)

    @property
    def job_key(self) -> str:
        return f"{self.job_name}/{self.job_id}"

    @staticmethod
    def _ignore_future_sighups(*args: t.Any) -> None:
        signal.signal(signal.SIGHUP, signal.SIG_IGN)

    def start_passive_listeners(self) -> None:
        # overwrite this to in subclasses to subscribe to topics in MQTT
        # using this handles reconnects correctly.
        pass

    # subclasses to override these to perform certain actions on a state transfer
    def on_ready(self) -> None:
        # specific things to do when is ready (again)
        pass

    def on_init(self) -> None:
        # Note: this is called after this classes __init__, but before the subclasses __init__
        pass

    def on_sleeping(self) -> None:
        # specific things to do when a job sleeps / pauses
        pass

    def on_disconnected(self) -> None:
        # specific things to do when a job disconnects / exits
        pass

    def on_disconnected_to_ready(self) -> None:
        pass

    def on_ready_to_disconnected(self) -> None:
        pass

    def on_disconnected_to_sleeping(self) -> None:
        pass

    def on_sleeping_to_disconnected(self) -> None:
        pass

    def on_disconnected_to_init(self) -> None:
        pass

    def on_init_to_disconnected(self) -> None:
        pass

    def on_ready_to_sleeping(self) -> None:
        pass

    def on_ready_to_lost(self) -> None:
        pass

    def on_sleeping_to_lost(self) -> None:
        pass

    def on_init_to_lost(self) -> None:
        pass

    def on_disconnected_to_lost(self) -> None:
        pass

    def on_sleeping_to_ready(self) -> None:
        pass

    def on_ready_to_init(self) -> None:
        pass

    def on_init_to_ready(self) -> None:
        pass

    def on_sleeping_to_init(self) -> None:
        pass

    def on_init_to_sleeping(self) -> None:
        pass

    def publish(
        self,
        topic: str,
        payload: pt.PublishableSettingDataType | dict | bytes | None,
        qos: int = QOS.EXACTLY_ONCE,
        **kwargs: t.Any,
    ) -> MQTTMessageInfo:
        """
        Publish payload to topic.

        This will convert the payload to a json blob if MQTT does not allow its original type.
        """

        if not isinstance(payload, (str, bytearray, bytes, int, float)) and (payload is not None):
            payload = dumps(payload)

        return self.pub_client.publish(topic, payload=payload, qos=qos, **kwargs)

    def subscribe_and_callback(
        self,
        callback: t.Callable[[pt.MQTTMessage], None],
        subscriptions: list[str] | str,
        allow_retained: bool = True,
        qos: int = QOS.EXACTLY_ONCE,
        client: Client | None = None,
    ) -> None:
        """
        Parameters
        -------------
        callback: callable
            Callbacks only accept a single parameter, message.
        subscriptions: str, list of str
        allow_retained: bool
            if True, all messages are allowed, including messages that the broker has retained. Note
            that client can fire a msg with retain=True, but because the broker is serving it to a
            subscriber "fresh", it will have retain=False on the client side. More here:
            https://github.com/eclipse/paho.mqtt.python/blob/master/src/paho/mqtt/client.py#L364
        qos: int
            see pioreactor.pubsub.QOS
        """

        def wrap_callback[T](actual_callback: t.Callable[..., T]) -> t.Callable[..., T | None]:
            def _callback(client: Client, userdata: t.Any, message: pt.MQTTMessage) -> T | None:
                if not allow_retained and message.retain:
                    return None
                try:
                    return actual_callback(message)
                except Exception as e:
                    self.logger.error(e)
                    self.logger.debug(e, exc_info=True)
                    raise e

            return _callback

        assert callable(
            callback
        ), "callback should be callable - do you need to change the order of arguments?"

        subscriptions = [subscriptions] if isinstance(subscriptions, str) else subscriptions

        if client is None:
            client = self.sub_client
        for topic in subscriptions:
            client.message_callback_add(str(topic), wrap_callback(callback))
            client.subscribe(str(topic), qos=qos)
        return

    def set_state(self, new_state: JobState) -> None:
        """
        The preferred way to change st is to use this function (instead of self.state = state). Note:

         - no-op if in the same state
         - will call the transition callback

        """

        try:
            new_state_enum = JobState(new_state)
        except ValueError:
            self.logger.error(f"saw {new_state}: not a valid state")
            return

        # Once shutdown starts, disconnected is terminal. This prevents queued
        # state-control messages from reviving a job while its resources are closing.
        if new_state_enum == JobState.DISCONNECTED:
            self._shutdown_started = True
            history = self._history
            if history is not None:
                history.finish()
                self._history = None
        elif self._shutdown_started:
            return

        current_state = JobState(self.state)

        if new_state_enum == current_state:
            return

        transition_hook_name = f"on_{current_state}_to_{new_state_enum}"
        try:
            getattr(self, transition_hook_name)()
        except Exception as e:
            self.logger.debug(f"Error in {transition_hook_name}")
            self.logger.debug(e, exc_info=True)
            self.logger.error(e)

        getattr(self, new_state_enum)()

    def block_until_disconnected(self) -> None:
        """
        Own the foreground thread until disconnected() is called.

        The default implementation waits passively. Jobs with foreground work can
        override this method with a processing loop that observes `_blocking_event`.

        This will unblock if:

        1. a kill/keyboard interrupt signal is sent
        2. state is set to "disconnected" over MQTT or programmatically

        Useful for standalone jobs (and with click). Ex:

        > if __name__ == "__main__":
        >     job = Job(...)
        >     job.block_until_disconnected()


        """
        self.logger.debug(f"{self.job_name} is blocking until disconnected.")
        self._blocking_event.wait()

    def block_until_ready(self, timeout: float) -> bool:
        if self._shutdown_started or self.state == self.DISCONNECTED:
            return False

        deadline = time() + timeout
        while self.state != self.READY:
            if self._shutdown_started or self.state == self.DISCONNECTED:
                return False
            if time() >= deadline:
                self.logger.debug("Timed out waiting for READY.")
                return False
            sleep(0.5)

        return True

    def blink_error_code(self, error_code: int) -> None:
        """
        Publish the error code to `monitor` job s.t. it will make the Pioreactor blink.
        See pioreactor.error_codes
        """
        self.publish(
            f"pioreactor/{self.unit}/{self.experiment}/monitor/commands/blink_error",
            error_code,
        )

    def clean_up(self) -> None:
        """
        Disconnect from brokers, set state to "disconnected", stop any activity.
        """
        if self._is_cleaned_up:
            return

        self._shutdown_started = True

        if self.state != JobState.DISCONNECTED:
            try:
                self.set_state(JobState.DISCONNECTED)
            except Exception as e:
                if hasattr(self, "logger"):
                    self.logger.debug("Error while setting disconnected state during cleanup:")
                    self.logger.debug(e, exc_info=True)
                object.__setattr__(self, "state", JobState.DISCONNECTED)
                self._blocking_event.set()
        else:
            self._blocking_event.set()

        self._clean_up_resources()

    def add_to_published_settings(self, setting: str, props: pt.PublishableSetting) -> None:
        """
        Add a pair to self.published_settings.
        """
        new_setting_pair = {setting: props}
        self._check_published_settings(new_setting_pair)
        # we need create a new dict (versus just a key update), since published_settings is a class level prop, and editing this would have effects for other BackgroundJob classes.
        self.published_settings = self.published_settings | new_setting_pair
        if hasattr(self, setting):
            history = self._history
            if history is not None and tracks_setting(setting, props):
                with history.lock:
                    history.record(setting, props, self._publish_setting(setting))
            else:
                self._publish_setting(setting)

    def remove_from_published_settings(self, setting: str) -> None:
        props = self.published_settings.pop(setting, None)
        if props is not None:
            history = self._history
            if history is not None and tracks_setting(setting, props):
                with history.lock:
                    history.record(setting, props, None, removed=True)
            with JobManager() as jm:
                jm.upsert_setting(self.job_id, setting, None)
            if props.get("retain", True):
                self._unpublish_setting(setting)

    ########### Private #############

    @staticmethod
    def _check_published_settings(published_settings: dict[str, pt.PublishableSetting]) -> None:
        necessary_properties = {"datatype", "settable"}
        optional_properties = {"unit", "persist", "retain", "record_history"}
        all_properties = optional_properties.union(necessary_properties)
        for setting, properties in published_settings.items():
            # look for extra properties
            if not all_properties.issuperset(properties.keys()):
                raise ValueError(f"Found extra property in setting `{setting}`.")

            # look for missing properties
            if not set(properties.keys()).issuperset(necessary_properties):
                raise ValueError(
                    f"Missing necessary property in setting `{setting}`. All settings require at least {necessary_properties}"
                )

            if "record_history" in properties and not isinstance(properties["record_history"], bool):
                raise ValueError(f"record_history must be a bool for setting `{setting}`.")

            if properties["settable"] and properties["datatype"] not in SETTABLE_PUBLISHED_SETTING_DATATYPES:
                raise ValueError(
                    f"Settable setting `{setting}` has unsupported datatype `{properties['datatype']}`."
                )

            # correct syntax in setting name?
            if not all(ss.isalnum() for ss in setting.split("_")):
                # only alphanumeric separated by _ is allowed.
                raise ValueError(
                    f"setting {setting} has a bad name - must be alphanumeric, and only separated by underscore."
                )

    def _create_pub_client(self) -> Client:
        # see note above as to why we split pub and sub.
        client = create_client(
            client_id=f"{self.job_name}-pub-{self.unit}-{self.experiment}",
            keepalive=15 * 60,
        )

        return client

    def _create_sub_client(self) -> Client:
        # see note above as to why we split pub and sub.

        # we give the last_will to this sub client because when it reconnects, it
        # will republish state.
        last_will = {
            "topic": f"pioreactor/{self.unit}/{self.experiment}/{self.job_name}/$state",
            "payload": self.LOST,
            "qos": QOS.EXACTLY_ONCE,
            "retain": True,
        }

        # the client will try to automatically reconnect if something bad happens
        # when we reconnect to the broker, we want to republish our state
        # also reconnect to our old topics (see reconnect_protocol)
        # before we connect, we also want to set a new last_will (in case the existing one
        # was exhausted), so we reset the last will in the pre_connect callback.
        is_reconnecting = False

        def prepare_to_reconnect(client: Client, userdata: t.Any) -> None:
            nonlocal is_reconnecting
            is_reconnecting = True
            # we can only set last wills _before_ connecting, so we put this here.
            client.will_set(**last_will)  # type: ignore

        def reconnect_protocol(
            client: Client, userdata: t.Any, flags: t.Any, rc: int, properties: t.Any = None
        ) -> None:
            # The broker can acknowledge the first connection late, even while the job is stopping.
            # There is nothing to restore then, and republishing would undo the job's clean up.
            if not is_reconnecting or not self._reconnect_callbacks_ready:
                return
            self.logger.info("Sub client reconnected to the MQTT broker on leader.")
            self._publish_defined_settings_to_broker(self.published_settings)
            self._start_general_passive_listeners()
            self.start_passive_listeners()

        def on_disconnect(
            client: Client, userdata: t.Any, flags: t.Any, reason_code: int, properties: t.Any
        ) -> None:
            self._on_mqtt_disconnect(client, reason_code)

        client = create_client(
            client_id=f"{self.job_name}-sub-{self.unit}-{self.experiment}",
            last_will=last_will,
            keepalive=125,
            clean_session=False,  # this, in theory, will reconnect to old subs when we reconnect.
            on_connect=reconnect_protocol,
            on_disconnect=on_disconnect,
        )
        # we catch exceptions and report them in our software
        client.suppress_exceptions = True

        # on_pre_connect runs on reconnects, so we can assign it after initial connect
        client.on_pre_connect = prepare_to_reconnect  # type: ignore
        return client

    def _on_mqtt_disconnect(self, client: Client, reason_code: int) -> None:
        from paho.mqtt.enums import MQTTErrorCode as mqtt
        from paho.mqtt.client import error_string

        if reason_code == mqtt.MQTT_ERR_SUCCESS:
            # MQTT_ERR_SUCCESS means that the client disconnected using disconnect()
            self.logger.debug("Disconnected successfully from MQTT.")

        # we won't exit, but the client object will try to reconnect
        # Error codes are below, but don't always align
        # https://github.com/eclipse/paho.mqtt.python/blob/42f0b13001cb39aee97c2b60a3b4807314dfcb4d/src/paho/mqtt/client.py#L147
        elif reason_code == mqtt.MQTT_ERR_KEEPALIVE:
            self.logger.warning("Lost contact with MQTT server. Is the leader Pioreactor still online?")
        else:
            self.logger.debug(f"Disconnected from MQTT with {reason_code=}: {error_string(reason_code)}")
        return

    def _publish_setting(self, setting: str) -> t.Any:
        """
        Queue the current setting at QoS 2 and persist it locally without waiting for broker acknowledgement.
        Return the published value so history records the same reading of a property.
        """
        if setting == "state":
            setting_name = "$state"
        else:
            setting_name = setting
        value = getattr(self, setting)

        msg = self.publish(
            f"pioreactor/{self.unit}/{self.experiment}/{self.job_name}/{setting_name}",
            value,
            retain=self.published_settings[setting].get("retain", True),
            qos=QOS.EXACTLY_ONCE,
        )
        with JobManager() as jm:
            jm.upsert_setting(self.job_id, setting_name, value)

        if msg.rc != MQTTErrorCode.MQTT_ERR_SUCCESS:
            raise RuntimeError(f"Message publish failed: {error_string(msg.rc)}")
        return value

    def _set_up_exit_protocol(self) -> None:
        # here, we set up how jobs should disconnect and exit.
        def exit_gracefully(reason: int | str, *args: object) -> None:
            if self._is_cleaned_up:
                return

            if isinstance(reason, int):
                self.logger.debug(f"Exiting caused by signal {signal.strsignal(reason)}.")
            elif isinstance(reason, str):
                self.logger.debug(f"Exiting caused by {reason}.")

            self.clean_up()

            if (reason == signal.SIGTERM) or (reason == getattr(signal, "SIGHUP", None)):
                # wait for threads to clean up
                sleep(1)

                import sys

                sys.exit()
            return

        # signals only work in main thread - and if we set state via MQTT,
        # this would run in a thread - so just skip.
        if threading.current_thread() is threading.main_thread():
            atexit.register(exit_gracefully, "Python atexit")

            # terminate command, ex: pkill, kill
            append_signal_handlers(signal.SIGTERM, [exit_gracefully])

            # keyboard interrupt
            append_signal_handlers(
                signal.SIGINT,
                [exit_gracefully],
            )

            try:
                # ssh closes
                append_signal_handlers(
                    signal.SIGHUP,
                    [
                        exit_gracefully,
                        # add a "ignore all future SIGUPs" onto the top of the stack.
                        self._ignore_future_sighups,
                    ],
                )
            except AttributeError:
                # SIGHUP is only available on unix machines
                pass

    def init(self) -> None:
        self.state = JobState.INIT

        try:
            # we delay the specific on_init until after we have done our important protocols.
            self.on_init()
        except Exception as e:
            self.logger.error(e)
            self.logger.debug(e, exc_info=True)
            self.clean_up()
            raise e

    def ready(self) -> None:
        starting = self.state != JobState.SLEEPING
        self.state = JobState.READY

        try:
            self.on_ready()
        except Exception as e:
            self.logger.error(e)
            self.logger.debug("Error in on_ready:")
            self.logger.debug(e, exc_info=True)

        if starting:
            self.logger.info("Started.")

    def sleeping(self) -> None:
        self.state = JobState.SLEEPING

        try:
            self.on_sleeping()
        except Exception as e:
            self.logger.error(e)
            self.logger.debug("Error in on_sleeping:")
            self.logger.debug(e, exc_info=True)

    def lost(self) -> None:
        self.state = JobState.LOST
        self.logger.debug("Lost.")

    def disconnected(self) -> None:
        # call job specific on_disconnected to clean up subjobs, etc.
        # however, if it fails, nothing below executes, so we don't get a clean
        # disconnect, etc.
        # ideally, the on_disconnected shouldn't care what state it was in prior to being called.
        try:
            self.on_disconnected()
        except Exception as e:
            # since on_disconnected errors are common (see point below), we don't bother
            # making the visible to the user.
            # They are common when the user quickly starts a job then stops a job.
            self.logger.debug("Error in on_disconnected:")
            self.logger.debug(e, exc_info=True)

        self.state = JobState.DISCONNECTED
        self.logger.info("Stopped.")

        # we "set" the internal event, which will cause any event.waits to end blocking. This should happen last.
        self._blocking_event.set()

    def _remove_from_job_manager(self) -> None:
        if hasattr(self, "job_id"):
            with JobManager() as jm:
                jm.set_not_running(self.job_id)

    def _add_to_job_manager(self) -> int:
        # this registration use to be in post_init, and I feel like it was there for a good reason...
        try:
            with JobManager() as jm:
                return jm.register_and_set_running(
                    self.unit,
                    self.experiment,
                    self.job_name,
                    self._job_source,
                    getpid(),
                    leader_hostname,
                    self._IS_LONG_RUNNING,
                )
        except OSError as e:
            self.logger.error(e)
            raise e

    def _disconnect_from_loggers(self) -> None:
        # clean up logger handlers
        if hasattr(self, "logger"):
            self.logger.clean_up()

    def _disconnect_from_mqtt_clients(self) -> None:
        # disconnect from MQTT
        if hasattr(self, "sub_client"):
            self.sub_client.shutdown()

        # this HAS to happen last, because this contains our publishing client
        if hasattr(self, "pub_client"):
            self.pub_client.shutdown()

    def _clean_up_resources(self) -> None:
        try:
            # A rejected duplicate must leave the running job's retained settings intact.
            if hasattr(self, "job_id"):
                self._clear_caches()
        except Exception as e:
            if hasattr(self, "logger"):
                self.logger.debug("Error in _clear_caches:")
                self.logger.debug(e, exc_info=True)

        try:
            self._remove_from_job_manager()
        except Exception as e:
            if hasattr(self, "logger"):
                self.logger.debug("Error in _remove_from_job_manager:")
                self.logger.debug(e, exc_info=True)

        try:
            self._disconnect_from_mqtt_clients()
        except Exception as e:
            if hasattr(self, "logger"):
                self.logger.debug("Error in _disconnect_from_mqtt_clients:")
                self.logger.debug(e, exc_info=True)

        try:
            self._disconnect_from_loggers()
        except Exception as e:
            if hasattr(self, "logger"):
                self.logger.debug("Error in _disconnect_from_loggers:")
                self.logger.debug(e, exc_info=True)

        self._is_cleaned_up = True

    def _publish_defined_settings_to_broker(
        self, published_settings: dict[str, pt.PublishableSetting]
    ) -> None:
        for name, props in published_settings.items():
            if props.get("retain", True) and hasattr(self, name):
                self._publish_setting(name)

    def _set_attr_from_message(self, message: pt.MQTTMessage) -> None:
        def get_attr_from_topic(topic: str) -> str:
            pieces = topic.split("/")
            return pieces[4].lstrip("$")

        attr = get_attr_from_topic(message.topic)

        if attr not in self.published_settings:
            self.logger.debug(
                f"Unable to set `{attr}` in {self.job_name}. `{attr}` is not a published_setting."
            )
            return
        elif not self.published_settings[attr]["settable"]:
            self.logger.warning(f"Unable to set `{attr}` in {self.job_name}. `{attr}` is read-only.")
            return

        if not hasattr(self, attr):
            # for some reason, the attr isn't on the object yet. Could be a race condition, or the author forgot something.
            self.logger.debug(f"attribute `{attr}` is not a property of {self}.")
            return

        previous_value = copy(getattr(self, attr))
        datatype = self.published_settings[attr]["datatype"]
        try:
            new_value = cast_bytes_to_type(message.payload, datatype)
        except (TypeError, ValueError):
            self.logger.warning(
                f"Unable to set `{attr}` in {self.job_name}. Payload is not valid for datatype `{datatype}`."
            )
            return

        # a subclass may want to define a `set_<attr>` method that will be used instead
        # for example, see Stirring.set_target_rpm, and `set_state` here
        if hasattr(self, f"set_{attr}"):
            getattr(self, f"set_{attr}")(new_value)
        else:
            setattr(self, attr, new_value)

        if attr == "state":
            # pause/resume are logged only here, so programmatic sleep/ready toggles stay quiet.
            if (previous_value, self.state) == (JobState.READY, JobState.SLEEPING):
                self.logger.info("Paused.")
            elif (previous_value, self.state) == (JobState.SLEEPING, JobState.READY):
                self.logger.info("Resumed.")
            return

        units = self.published_settings[attr].get("unit")
        self.logger.info(
            f"Updated {attr} from {format_with_optional_units(previous_value, units)} to {format_with_optional_units(getattr(self, attr), units)}."
        )

    def _start_general_passive_listeners(self) -> None:
        # listen to changes in editable properties
        self.subscribe_and_callback(
            self._set_attr_from_message,
            [
                f"pioreactor/{self.unit}/{self.experiment}/{self.job_name}/+/set",
                # everyone listens to $BROADCAST
                f"pioreactor/{UNIVERSAL_IDENTIFIER}/{self.experiment}/{self.job_name}/+/set",
            ],
            allow_retained=False,
        )

        # Confirm broker state only after subclass construction, so the callback cannot
        # observe partially initialized subclass state.
        self.subscribe_and_callback(
            self._confirm_state_in_broker,
            f"pioreactor/{self.unit}/{self.experiment}/{self.job_name}/$state",
            qos=QOS.AT_MOST_ONCE,
        )

    def _confirm_state_in_broker(self, message: pt.MQTTMessage) -> None:
        if message.payload is None:
            return
        elif self.state == self.INIT:
            return

        state_in_broker = message.payload.decode()
        if self.state != state_in_broker == self.LOST:
            self.logger.debug(
                f"Job is in state {self.state}, but in state {state_in_broker} in broker. Attempting fix by publishing {self.state}."
            )
            sleep(1)
            self._publish_setting("state")

    def _unpublish_setting(self, setting: str) -> None:
        self.publish(
            f"pioreactor/{self.unit}/{self.experiment}/{self.job_name}/{setting}",
            None,
            retain=True,
        )

    def _clear_caches(self) -> None:
        """
        From homie: Devices can remove old properties and nodes by publishing a zero-length payload on the respective topics.
        Use "persist" to keep it from clearing.
        """

        # iterate twice since publish and upsert_setting are slow, and I don't want to block the db.
        for setting, metadata_on_attr in self.published_settings.items():
            if (
                metadata_on_attr.get("retain", True)
                and not metadata_on_attr.get("persist", False)
                and hasattr(self, setting)
                and (getattr(self, setting) is not None)
            ):
                self._unpublish_setting(setting)

        with JobManager() as jm:
            for setting, metadata_on_attr in self.published_settings.items():
                if (
                    not metadata_on_attr.get("persist", False)
                    and hasattr(self, setting)
                    and (getattr(self, setting) is not None)
                ):
                    jm.upsert_setting(self.job_id, setting, None)

    def _check_for_duplicate_activity(self) -> None:
        maybe_job_id = get_running_pio_job_id(self.job_name)
        if maybe_job_id is not None:
            raise JobPresentError(f"{self.job_name} is already running (job_id={maybe_job_id}). Skipping.")

    def __setattr__(self, name: str, value: t.Any) -> None:
        props = self.published_settings.get(name)
        history = self._history
        if props is not None and history is not None and tracks_setting(name, props):
            # Serialize concurrent assignments with publication of the effective value.
            with history.lock:
                super().__setattr__(name, value)
                history.record(name, props, self._publish_setting(name))
            return

        super().__setattr__(name, value)
        if props is not None:
            self._publish_setting(name)

    def __enter__(self: Self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.clean_up()


class LongRunningBackgroundJob(_BackgroundJob):
    """
    This doesn't check for is_active and doesn't obey `pio kill --all-jobs` so should be used for jobs like monitor, etc.
    """

    _IS_LONG_RUNNING = True

    def __init__(self, unit: pt.Unit, experiment: pt.Experiment) -> None:
        super().__init__(unit, experiment, source="app")


class LongRunningBackgroundJobContrib(_BackgroundJob):
    """
    Used for jobs like logs2x, etc.
    """

    _IS_LONG_RUNNING = True

    def __init__(self, unit: pt.Unit, experiment: pt.Experiment, plugin_name: str) -> None:
        super().__init__(unit, experiment, source=plugin_name)


class BackgroundJob(_BackgroundJob):
    """
    Worker jobs should inherit from this class.
    """

    def __init__(self, unit: pt.Unit, experiment: pt.Experiment) -> None:
        # Current invariant: worker jobs cannot start on an inactive unit.
        if not is_active(unit):
            raise NotActiveWorkerError(
                f"{unit} is not active. Make it active from the leader's Inventory page, or run `pio active set 1` on {unit}."
            )
        super().__init__(unit, experiment, source="app")


class BackgroundJobContrib(_BackgroundJob):
    """
    Plugin jobs should inherit from this class.
    """

    def __init_subclass__(cls, **kwargs: t.Any) -> None:
        super().__init_subclass__(**kwargs)
        if cls.job_name == "background_job":
            raise NameError(f"must provide a job_name property to this BackgroundJob class {cls}.")

    def __init__(self, unit: pt.Unit, experiment: pt.Experiment, plugin_name: str) -> None:
        super().__init__(unit, experiment, source=plugin_name)


def compute_od_timing(
    *,
    interval: float,
    first_od_obs_time: float,
    now: float,
    od_duration: float,
    pre_delay: float,
    post_delay: float,
    after_action: float,
) -> dict[str, float]:
    """
    Compute the time budget between OD readings.

    The OD job runs every `interval` seconds, taking `od_duration` seconds of that window. We also
    reserve `pre_delay` seconds before the next OD and `post_delay` seconds after the previous OD.
    The full-cycle budget verifies that the configured delays and action runtime can fit between
    OD readings. The returned "wait window" is additionally capped by the actual next OD boundary,
    so a late timer callback does not sleep past the next pre-read action time.

    time_to_next_od aligns the next timer fire with the OD schedule based on the first observation
    timestamp and the current clock.
    """

    full_cycle_wait_window = interval - od_duration - (pre_delay + post_delay) - after_action

    if full_cycle_wait_window <= 0:
        raise DodgingTimingError(
            f"Insufficient time budget: interval={interval}, od_duration={od_duration}, pre_delay={pre_delay}, post_delay={post_delay}, after_action={after_action}"
        )

    time_to_next_od = interval - ((now - first_od_obs_time) % interval)
    wait_window = min(full_cycle_wait_window, max(0.0, time_to_next_od - pre_delay))

    return {"wait_window": wait_window, "time_to_next_od": time_to_next_od}


class BackgroundJobWithDodging(_BackgroundJob):
    """
    This utility class allows for a change in behaviour when an OD reading is about to taken. Example: shutting
    off a air-bubbler, or shutting off an LED, with appropriate delay between.

    The methods `action_to_do_before_od_reading` and `action_to_do_after_od_reading` need to be overwritten, and
    optional initialize_dodging_operation and initialize_continuous_operation can be overwritten.

    If dodging is enabled, and OD reading is present then:
      1. initialize_dodging_operation runs immediately. Use this to set up important state for dodging
      2. before an OD reading is taken, action_to_do_before_od_reading is run
      3. after an OD reading is taken, action_to_do_after_od_reading is run
    If dodging is enabled, but OD reading is not present OR dodging is NOT enabled:
      1. initialize_continuous_operation runs immediately. Use this to set up important state for continuous operation.

    Config parameters needs to be added:

        [<job_name>.config]
        post_delay_duration=
        pre_delay_duration=
        enable_dodging_od=True
        ...

    Example
    ------------


        class JustPause(BackgroundJobWithDodging):
            job_name="just_pause"

            def __init__(self, unit, experiment) -> None:
                super().__init__(unit=unit, experiment=experiment)

            def action_to_do_before_od_reading(self):
                self.logger.debug("Pausing")

            def action_to_do_after_od_reading(self):
                self.logger.debug("Unpausing")

        start_od_reading({"1": "90", "2": "REF"}, interval=5, fake_data=True)

        job = JustPause("test", "test")
        job.block_until_disconnected()

    """

    OD_READING_DURATION = (
        1.0  # WARNING: this may change slightly in the future, don't depend on this too much.
    )
    sneak_in_timer: RepeatedTimer | None
    currently_dodging_od = False

    def __init__(
        self,
        unit: pt.Unit,
        experiment: pt.Experiment,
        *,
        source: str = "app",
        enable_dodging_od: bool = False,
    ) -> None:
        # Current invariant: OD-dodging worker jobs cannot start on an inactive unit.
        if not is_active(unit):
            raise NotActiveWorkerError(
                f"{unit} is not active. Make it active from the leader's Inventory page, or run `pio active set 1` on {unit}."
            )

        super().__init__(unit, experiment, source=source)

        if not config.has_section(f"{self.job_name}.config"):
            self.logger.error(
                f"Required section '{self.job_name}.config' does not exist in the configuration."
            )
            raise ValueError(
                f"Required section '{self.job_name}.config' does not exist in the configuration."
            )

        self.sneak_in_timer = None
        self.add_to_published_settings("enable_dodging_od", {"datatype": "boolean", "settable": True})
        self.add_to_published_settings("currently_dodging_od", {"datatype": "boolean", "settable": False})
        self._event_is_dodging_od = threading.Event()
        self._dodging_init_called_once = False
        self._dodging_mode_startup_pending = False
        self.enable_dodging_od = enable_dodging_od

    def __post__init__(self) -> None:
        # this method runs after the subclass' init
        self.set_enable_dodging_od(self.enable_dodging_od)
        # now that `enable_dodging_od` is set, we can check for OD changes
        self.subscribe_and_callback(
            self._od_reading_changed_status,
            f"pioreactor/{self.unit}/{self.experiment}/od_reading/$state",
            allow_retained=False,  # only allow future changes
        )
        super().__post__init__()  # set ready

    def _desired_dodging_mode(self, enable_dodging_od: bool, od_state: JobState | None) -> bool:
        """Return True if we should dodge based on enable flag and OD state."""
        return enable_dodging_od and od_state in {JobState.INIT, JobState.READY, JobState.SLEEPING}

    def set_currently_dodging_od(self, value: bool) -> None:
        """
        Recall: currently_dodging_od is read-only. This function is called when other settings & variables are satisfied (it's "computed").
        """
        if self.state in (self.DISCONNECTED, self.LOST):
            return

        if self._dodging_init_called_once and self.currently_dodging_od == value:
            # noop
            return

        self._dodging_init_called_once = True
        self.currently_dodging_od = value

        if value:
            self.logger.debug("Dodging enabled.")
        else:
            self.logger.debug("Dodging disabled; running continuously.")
            self._event_is_dodging_od.set()

            if self.sneak_in_timer is not None:
                self.sneak_in_timer.cancel()
                self.sneak_in_timer = None

        self._start_current_dodging_mode_or_defer_until_ready()

    def _start_current_dodging_mode_or_defer_until_ready(self) -> None:
        if self.state == self.SLEEPING:
            self._event_is_dodging_od.set()
            self._dodging_mode_startup_pending = True
            return

        self._dodging_mode_startup_pending = False
        if self.currently_dodging_od:
            self._event_is_dodging_od.clear()
            self.initialize_dodging_operation()  # user defined
            self._setup_timer()
        else:
            self.initialize_continuous_operation()  # user defined

    def set_enable_dodging_od(self, value: bool) -> None:
        """Turn dodging on/off based on user intent, then align mode with current OD state."""
        self.enable_dodging_od = value
        od_state = JobState.READY if is_pio_job_running("od_reading") else JobState.DISCONNECTED

        desired = self._desired_dodging_mode(self.enable_dodging_od, od_state)
        self.set_currently_dodging_od(desired)

    def _od_reading_changed_status(self, state_msg: pt.MQTTMessage) -> None:
        """React to OD job state changes by flipping dodging mode when needed."""
        if not self.enable_dodging_od:
            return

        if state_msg.payload == b"":
            return

        new_state = JobState(state_msg.payload.decode())
        desired = self._desired_dodging_mode(self.enable_dodging_od, new_state)
        self.set_currently_dodging_od(desired)

    def action_to_do_after_od_reading(self) -> None:
        pass

    def action_to_do_before_od_reading(self) -> None:
        pass

    def initialize_dodging_operation(self) -> None:
        pass

    def initialize_continuous_operation(self) -> None:
        pass

    def _setup_timer(self) -> None:
        if self.sneak_in_timer is not None:
            self.sneak_in_timer.cancel()
            self.sneak_in_timer = None

        post_delay = config.getfloat(f"{self.job_name}.config", "post_delay_duration", fallback=0.5)
        pre_delay = config.getfloat(f"{self.job_name}.config", "pre_delay_duration", fallback=1.5)

        if post_delay < 0.25:
            self.logger.warning("For optimal OD readings, keep `post_delay_duration` more than 0.25 seconds.")

        if pre_delay < 0.25:
            self.logger.warning("For optimal OD readings, keep `pre_delay_duration` more than 0.25 seconds.")

        def sneak_in() -> None:
            if self.state != self.READY or not self.currently_dodging_od:
                return

            if not is_pio_job_running("od_reading"):
                return

            with catchtime() as timer:
                self.action_to_do_after_od_reading()

            action_after_duration = timer()

            try:
                timing = compute_od_timing(
                    interval=ads_interval,
                    first_od_obs_time=ads_start_time,
                    now=time(),
                    od_duration=self.OD_READING_DURATION,
                    pre_delay=pre_delay,
                    post_delay=post_delay,
                    after_action=action_after_duration,
                )
            except DodgingTimingError as e:
                self.logger.error(e)
                self.clean_up()
                return

            if self.state != self.READY or not self.currently_dodging_od:
                return

            if not is_pio_job_running("od_reading"):
                return

            self._event_is_dodging_od.wait(timing["wait_window"])  # allow quick stopping of timer.

            if self.state != self.READY or not self.currently_dodging_od:
                return

            if not is_pio_job_running("od_reading"):
                return

            self.action_to_do_before_od_reading()

        # this could fail in the following way:
        # in the same experiment, the od_reading fails catastrophically so that the settings are never
        # cleared. Later, this job starts, and it will pick up the _old_ settings.
        with JobManager() as jm:
            ads_interval = float(jm.get_setting_from_running_job("od_reading", "interval", timeout=5))
            ads_start_time = float(
                jm.get_setting_from_running_job("od_reading", "first_od_obs_time", timeout=5)
            )  # this is populated later in the OD job...

        # get interval, and confirm that the requirements are possible: post_delay + pre_delay <= ADS interval - (od reading duration)
        if not (ads_interval - self.OD_READING_DURATION > (post_delay + pre_delay)):
            self.logger.error(
                f"Your {pre_delay=} or {post_delay=} is too high for the seconds_between_readings={ads_interval}. Either decrease pre_delay or post_delay, or increase seconds_between_readings"
            )
            self.clean_up()
            return

        time_to_next_ads_reading = ads_interval - ((time() - ads_start_time) % ads_interval)

        self.sneak_in_timer = RepeatedTimer(
            ads_interval,
            sneak_in,
            job_name=self.job_name,
            run_immediately=True,
            run_after=time_to_next_ads_reading + (post_delay + self.OD_READING_DURATION),
            logger=self.logger,
        ).start()

    def on_sleeping(self) -> None:
        if hasattr(self, "_event_is_dodging_od"):
            self._event_is_dodging_od.set()

        if (sneak_in_timer := getattr(self, "sneak_in_timer", None)) is not None:
            sneak_in_timer.pause()

    def on_disconnected(self) -> None:
        if hasattr(self, "_event_is_dodging_od"):
            self._event_is_dodging_od.set()

        if (sneak_in_timer := getattr(self, "sneak_in_timer", None)) is not None:
            sneak_in_timer.cancel()
            self.sneak_in_timer = None

    def on_sleeping_to_ready(self) -> None:
        if self.currently_dodging_od and self.sneak_in_timer is not None:
            self._event_is_dodging_od.clear()
            self.sneak_in_timer.unpause()

    def ready(self) -> None:
        super().ready()

        if not self._dodging_mode_startup_pending:
            return

        self._start_current_dodging_mode_or_defer_until_ready()


class BackgroundJobWithDodgingContrib(BackgroundJobWithDodging):
    """
    Plugin jobs should inherit from this class.
    """

    def __init_subclass__(cls, **kwargs: t.Any) -> None:
        super().__init_subclass__(**kwargs)
        if cls.job_name == "background_job":
            raise NameError(f"must provide a job_name property to this BackgroundJob class {cls}.")

    def __init__(
        self, unit: pt.Unit, experiment: pt.Experiment, plugin_name: str, enable_dodging_od: bool = True
    ) -> None:
        super().__init__(
            unit=unit, experiment=experiment, source=plugin_name, enable_dodging_od=enable_dodging_od
        )
