# -*- coding: utf-8 -*-
import random
import time
from pathlib import Path
from sched import scheduler
from threading import Event
from time import perf_counter
from typing import Any
from typing import Callable

import click
from msgspec.yaml import decode
from pioreactor import types as pt
from pioreactor.cluster_management import get_active_workers_in_experiment
from pioreactor.exc import MQTTValueError
from pioreactor.exc import NotAssignedAnExperimentError
from pioreactor.experiment_profiles import profile_struct as struct
from pioreactor.experiment_profiles.plugin_versions import parse_plugin_version_constraint
from pioreactor.experiment_profiles.validate import (
    check_syntax_of_bool_expression as validate_check_syntax_of_bool_expression,
)
from pioreactor.experiment_profiles.validate import (
    time_to_seconds as validate_time_to_seconds,
)
from pioreactor.experiment_profiles.validate import validate_profile
from pioreactor.http_response import summarize_error_response
from pioreactor.logging import create_logger
from pioreactor.logging import CustomLogger
from pioreactor.mureq import HTTPException
from pioreactor.mureq import RequestNotSent
from pioreactor.pubsub import get_from_unit
from pioreactor.pubsub import patch_into_leader
from pioreactor.pubsub import post_into_leader
from pioreactor.pubsub import post_into_unit
from pioreactor.pubsub import put_into_leader
from pioreactor.utils import long_running_managed_lifecycle
from pioreactor.utils.job_manager import ClusterJobManager
from pioreactor.utils.networking import resolve_to_address
from pioreactor.utils.timing import current_utc_timestamp
from pioreactor.whoami import get_assigned_experiment_name_from_leader
from pioreactor.whoami import get_unit_name
from pioreactor.whoami import is_testing_env

BoolExpression = str | bool
Env = dict[str, Any]

STRICT_EXPRESSION_PATTERN = r"^\${{(.*?)}}$"
FLEXIBLE_EXPRESSION_PATTERN = r"\${{(.*?)}}"
START_JOB_SUBMIT_MAX_ATTEMPTS = 3
START_JOB_SUBMIT_RETRY_SLEEP_SECONDS = 0.5


def coalesce(*args: Any) -> Any:
    for a in args:
        if a is not None:
            return a
    return None


class ActionMetrics:
    def __init__(self) -> None:
        self.count = 0
        self.skipped_after_stop = 0
        self._start = perf_counter()

    def hours_elapsed(self) -> float:
        return seconds_to_hours(perf_counter() - self._start)

    def increment(self) -> int:
        self.count += 1
        return self.count


def wrap_in_try_except(
    func: Callable[..., Any],
    logger: CustomLogger,
    exit_event: Event,
    action_metrics: ActionMetrics,
) -> Callable[..., None]:
    def inner_function(*args: Any, **kwargs: Any) -> None:
        # sched.run drains every due action before the scheduler loop can see a stop request,
        # so each action checks for itself. This also covers each worker in a common action.
        if exit_event.is_set():
            action_metrics.skipped_after_stop += 1
            return

        try:
            func(*args, **kwargs)
        except Exception as e:
            if isinstance(e, KeyError) and e.args:
                error_message = f"Error in action: {e.args[0]}"
            else:
                error_message = f"Error in action: {e}"

            logger.error(error_message)
            logger.debug(error_message, exc_info=True)

    return inner_function


def is_bracketed_expression(value: str) -> bool:
    import re

    return bool(re.search(STRICT_EXPRESSION_PATTERN, str(value)))


def strip_expression_brackets(value: str) -> str:
    import re

    match = re.search(STRICT_EXPRESSION_PATTERN, value)
    assert match is not None
    return match.group(1)


def evaluate_options(options: dict[str, Any], env: Env) -> dict[str, Any]:
    """
    Users can provide options like {'target_rpm': '${{ bioreactor_A:stirring:target_rpm + 10 }}'}, and the latter
    should be evaluated
    """

    from pioreactor.experiment_profiles.parser import parse_profile_expression

    options_expressed = {}
    for key, value in options.items():
        if is_bracketed_expression(value):
            expression = strip_expression_brackets(value)
            options_expressed[key] = parse_profile_expression(expression, env=env)
        else:
            options_expressed[key] = value
    return options_expressed


def evaluate_log_message(message: str, env: Env) -> str:
    import re
    from pioreactor.experiment_profiles.parser import parse_profile_expression

    return re.sub(
        FLEXIBLE_EXPRESSION_PATTERN,
        lambda match: str(parse_profile_expression(match.group(1), env)),
        message,
    )


def evaluate_bool_expression(bool_expression: BoolExpression, env: Env) -> bool:
    from pioreactor.experiment_profiles.parser import parse_profile_expression_to_bool

    if isinstance(bool_expression, bool):
        return bool_expression

    if is_bracketed_expression(bool_expression):
        bool_expression = strip_expression_brackets(bool_expression)

    # bool_expression is a str
    return parse_profile_expression_to_bool(bool_expression, env=env)


def _get_worker_env_for_start(
    unit: pt.Unit, experiment: pt.Experiment, parent_job_key: str
) -> dict[str, str]:
    job_env: dict[str, str] = {
        "JOB_SOURCE": parent_job_key,
        "EXPERIMENT": experiment,
        "HOSTNAME": unit,
        "TESTING": str(int(is_testing_env())),
    }
    return job_env


def _wait_for_unit_task_result(
    unit: pt.Unit,
    response: Any,
    *,
    timeout: float = 5.0,
    max_attempts: int = 60,
    retry_sleep_s: float = 0.1,
) -> dict[str, Any] | None:
    payload = response.json()
    result_url_path = payload.get("result_url_path")
    if not result_url_path:
        result = payload.get("result")
        if isinstance(result, dict):
            return result
        if payload:
            return {"ok": True}
        return None

    for _ in range(max_attempts):
        response = get_from_unit(unit, result_url_path, timeout=timeout)
        if not response.ok:
            raise HTTPException(summarize_error_response(response))

        payload = response.json()
        if payload.get("status") in {"pending", "running"}:
            time.sleep(retry_sleep_s)
            continue

        if payload.get("status") == "succeeded":
            result = payload.get("result")
            return result if isinstance(result, dict) else {"ok": bool(result)}

        if payload.get("status") == "failed":
            return {
                "ok": False,
                "error": payload.get("error") or "Task failed.",
                "cause": payload.get("cause"),
                "remediation": payload.get("remediation"),
            }

        if response.status_code == 202:
            time.sleep(retry_sleep_s)
            continue

        break

    return None


def check_syntax_of_bool_expression(bool_expression: BoolExpression) -> str | None:
    return validate_check_syntax_of_bool_expression(bool_expression)


def _led_intensity_hack(action: struct.Action) -> struct.Action:
    # we do this hack because led_intensity doesn't really behave like a background job, but its useful to
    # treat it as one. Container actions pass through: their nested actions come back through here when they fire.
    match action:
        case struct.Log() | struct.Start() | struct.Repeat() | struct.When():
            return action

        case struct.Pause(hours, t, if_) | struct.Stop(hours, t, if_):
            options = {"A": 0, "B": 0, "C": 0, "D": 0}
            return struct.Start(hours, t, if_, options, [])

        case struct.Update(hours, t, if_, options):
            return struct.Start(hours, t, if_, options, [])

        case _:
            # ex: resume, as there are no prior intensities to restore.
            raise ValueError(f"`{action}` is not supported for led_intensity.")


def get_simple_priority(action: struct.Action) -> int:
    match action:
        case struct.Start():
            return 0
        case struct.Stop():
            return 1
        case struct.Pause():
            return 2
        case struct.Resume():
            return 3
        case struct.Update():
            return 4
        case struct.When():
            return 5
        case struct.Repeat():
            return 6
        case struct.Log():
            return 10
        case _:
            raise ValueError(f"Not a defined action: {action}")


def wrapped_execute_action(
    unit: pt.Unit,
    experiment: pt.Experiment,
    global_env: Env,
    job_name: str,
    logger: CustomLogger,
    schedule: scheduler,
    action_metrics: ActionMetrics,
    parent_job: long_running_managed_lifecycle,
    action: struct.Action,
    dry_run: bool = False,
) -> Callable[..., None]:
    # hack...
    if job_name == "led_intensity":
        action = _led_intensity_hack(action)

    env = global_env | {"unit": unit, "experiment": experiment, "job_name": job_name}

    match action:
        case struct.Start(_, _, if_, options, args, config_overrides):
            return start_job(
                unit,
                experiment,
                parent_job,
                job_name,
                dry_run,
                if_,
                env,
                logger,
                action_metrics,
                options,
                args,
                config_overrides,
            )

        case struct.Pause(_, _, if_):
            return pause_job(
                unit,
                experiment,
                parent_job,
                job_name,
                dry_run,
                if_,
                env,
                logger,
                action_metrics,
            )

        case struct.Resume(_, _, if_):
            return resume_job(
                unit,
                experiment,
                parent_job,
                job_name,
                dry_run,
                if_,
                env,
                logger,
                action_metrics,
            )

        case struct.Stop(_, _, if_):
            return stop_job(
                unit,
                experiment,
                parent_job,
                job_name,
                dry_run,
                if_,
                env,
                logger,
                action_metrics,
            )

        case struct.Update(_, _, if_, options):
            return update_job(
                unit,
                experiment,
                parent_job,
                job_name,
                dry_run,
                if_,
                env,
                logger,
                action_metrics,
                options,
            )

        case struct.Log(options, if_, _):
            return log(
                unit,
                experiment,
                parent_job,
                job_name,
                dry_run,
                if_,
                env,
                logger,
                action_metrics,
                options,
            )

        case struct.Repeat(_, _, if_, repeat_every_hours, every, while_, max_hours, max_time, actions):
            every = coalesce(repeat_every_hours, every)
            max_time = coalesce(max_hours, max_time)
            return repeat(
                unit,
                experiment,
                parent_job,
                job_name,
                dry_run,
                if_,
                env,
                logger,
                action_metrics,
                action,
                while_,
                every,
                max_time,
                actions,
                schedule,
            )

        case struct.When(_, _, if_, condition_, wait_until, actions):
            c = wait_until or condition_
            return when(
                unit,
                experiment,
                parent_job,
                job_name,
                dry_run,
                if_,
                env,
                logger,
                action_metrics,
                c,
                action,
                actions,
                schedule,
            )

        case _:
            raise ValueError(f"Not a valid action: {action}")


def chain_functions(*funcs: Callable[[], None]) -> Callable[[], None]:
    def combined_function() -> None:
        for func in funcs:
            time.sleep(0.01)  # add a tiny sleep to avoid overloading webservers
            func()

    return combined_function


def common_wrapped_execute_action(
    experiment: pt.Experiment,
    job_name: str,
    global_env: Env,
    logger: CustomLogger,
    schedule: scheduler,
    action_metrics: ActionMetrics,
    parent_job: long_running_managed_lifecycle,
    action: struct.Action,
    dry_run: bool = False,
) -> Callable[..., None]:
    actions_to_execute = []
    for worker in get_active_workers_in_experiment(experiment):
        actions_to_execute.append(
            wrapped_execute_action(
                worker,
                experiment,
                global_env,
                job_name,
                logger,
                schedule,
                action_metrics,
                parent_job,
                action,
                dry_run,
            )
        )

    return chain_functions(*actions_to_execute)


def _prepare_action_execution(
    unit: pt.Unit,
    experiment: pt.Experiment,
    action_name: str,
    env: Env,
    logger: CustomLogger,
    action_metrics: ActionMetrics,
    parent_job: long_running_managed_lifecycle,
) -> tuple[int, Env] | None:
    action_count = action_metrics.increment()
    parent_job.publish_setting("action_count", action_count)

    if get_assigned_experiment_name_from_leader(unit) != experiment:
        logger.debug(
            f"Skipping {action_name} action on `{unit}` due to not being assigned to experiment `{experiment}`."
        )
        return None

    return action_count, env | {
        "hours_elapsed": action_metrics.hours_elapsed(),
        "action_count": action_metrics.count,
    }


def _should_execute_action(if_: BoolExpression, env: Env, logger: CustomLogger) -> bool:
    if evaluate_bool_expression(if_, env):
        return True

    logger.debug(f"Action's `if` condition, `{if_}`, evaluated False. Skipping action.")
    return False


def when(
    unit: pt.Unit,
    experiment: pt.Experiment,
    parent_job: long_running_managed_lifecycle,
    job_name: str,
    dry_run: bool,
    if_: BoolExpression,
    env: Env,
    logger: CustomLogger,
    action_metrics: ActionMetrics,
    condition_: BoolExpression,
    when_action: struct.When,
    actions: list[struct.Action],
    schedule: scheduler,
) -> Callable[..., None]:
    def _callable() -> None:
        # first check if the Pioreactor is still part of the experiment.
        if (get_assigned_experiment_name_from_leader(unit) != experiment) and not is_testing_env():
            return

        nonlocal env
        env = env | {
            "hours_elapsed": action_metrics.hours_elapsed(),
            "action_count": action_metrics.count,
        }

        if evaluate_bool_expression(if_, env):
            try:
                condition_met = evaluate_bool_expression(condition_, env)
            except MQTTValueError:
                condition_met = False
                # log randomly.
                if random.random() < 1 / 45.0:  # on average, once every 15min.
                    logger.warning(
                        f"Data not found in MQTT for condition `{condition_}`. Double check the fields and that the required jobs are running"
                    )

            if condition_met:
                for action in actions:
                    schedule.enter(
                        delay=time_to_seconds(coalesce(action.t, action.hours_elapsed)),
                        priority=get_simple_priority(action),
                        action=wrapped_execute_action(
                            unit,
                            experiment,
                            env,
                            job_name,
                            logger,
                            schedule,
                            action_metrics,
                            parent_job,
                            action,
                            dry_run,
                        ),
                    )

            else:
                schedule.enter(
                    # adding a random element eventually smooth out these checks, so that there's not a thundering herd to check, and allows other actions to execute inbetween.
                    delay=15 + 10 * random.random(),
                    priority=get_simple_priority(when_action),
                    action=wrapped_execute_action(
                        unit,
                        experiment,
                        env,
                        job_name,
                        logger,
                        schedule,
                        action_metrics,
                        parent_job,
                        when_action,
                        dry_run,
                    ),
                )

        else:
            logger.debug(f"Action's `if` condition, `{if_}`, evaluated False. Skipping action.")

    return wrap_in_try_except(_callable, logger, parent_job.exit_event, action_metrics)


def repeat(
    unit: pt.Unit,
    experiment: pt.Experiment,
    parent_job: long_running_managed_lifecycle,
    job_name: str,
    dry_run: bool,
    if_: BoolExpression,
    env: Env,
    logger: CustomLogger,
    action_metrics: ActionMetrics,
    repeat_action: struct.Repeat,
    while_: BoolExpression,
    every: str | float,
    max_time: str | float | None,
    actions: list[struct.BasicAction],
    schedule: scheduler,
) -> Callable[..., None]:
    # Current invariant: parsed profile structs are immutable definitions;
    # repeat progress belongs to each unit-specific execution callback.
    completed_loops = 0
    is_first_loop = True

    def _callable() -> None:
        # first check if the Pioreactor is still part of the experiment.
        if get_assigned_experiment_name_from_leader(unit) != experiment:
            logger.debug(
                f"Skipping repeat action on `{unit}` due to not being assigned to experiment `{experiment}`."
            )
            return

        nonlocal completed_loops, env, is_first_loop
        env = env | {
            "hours_elapsed": action_metrics.hours_elapsed(),
            "action_count": action_metrics.count,
        }

        if (not is_first_loop or evaluate_bool_expression(if_, env)) and evaluate_bool_expression(
            while_, env
        ):
            for action in actions:
                if time_to_seconds(coalesce(action.t, action.hours_elapsed)) > time_to_seconds(every):
                    logger.warning(
                        f"Action {action} start time is greater than the Repeat's cycle time, so it can't ever run. Skipping."
                    )
                    # don't allow schedualing events outside the repeat_every_hours, it's meaningless and confusing.
                    continue

                schedule.enter(
                    delay=time_to_seconds(coalesce(action.t, action.hours_elapsed)),
                    priority=get_simple_priority(action),
                    action=wrapped_execute_action(
                        unit,
                        experiment,
                        env,
                        job_name,
                        logger,
                        schedule,
                        action_metrics,
                        parent_job,
                        action,
                        dry_run,
                    ),
                )

            is_first_loop = False
            completed_loops += 1
            if (max_time is None) or (completed_loops * time_to_seconds(every) < time_to_seconds(max_time)):
                schedule.enter(
                    delay=time_to_seconds(every),
                    priority=get_simple_priority(repeat_action),
                    action=repeat_callback,
                )
            else:
                logger.debug(f"Exiting {repeat_action} loop as max time exceeded.")

        else:
            logger.debug(
                f"Action's `if` or `while` condition, `{if_=}` or `{while_=}`, evaluated False. Skipping."
            )

    repeat_callback = wrap_in_try_except(_callable, logger, parent_job.exit_event, action_metrics)
    return repeat_callback


def log(
    unit: pt.Unit,
    experiment: pt.Experiment,
    parent_job: long_running_managed_lifecycle,
    job_name: str,
    dry_run: bool,
    if_: BoolExpression,
    env: Env,
    logger: CustomLogger,
    action_metrics: ActionMetrics,
    options: struct._LogOptions,
) -> Callable[..., None]:
    def _callable() -> None:
        nonlocal env
        prepared = _prepare_action_execution(unit, experiment, "log", env, logger, action_metrics, parent_job)
        if prepared is None:
            return

        action_count, env = prepared

        if not _should_execute_action(if_, env, logger):
            return

        body = {
            "message": evaluate_log_message(options.message, env),
            "timestamp": current_utc_timestamp(),
            "level": options.level.upper(),
            "source": parent_job.job_key,
            "task": parent_job.job_key,
            "source_": "app",
        }
        response = post_into_leader(f"/api/workers/{unit}/experiments/{experiment}/logs", json=body)
        if not response.ok:
            raise HTTPException(summarize_error_response(response))

        logger.debug(f"{action_count}. Logging message `{body['message']}`")

    return wrap_in_try_except(_callable, logger, parent_job.exit_event, action_metrics)


def start_job(
    unit: pt.Unit,
    experiment: pt.Experiment,
    parent_job: long_running_managed_lifecycle,
    job_name: str,
    dry_run: bool,
    if_: BoolExpression,
    env: Env,
    logger: CustomLogger,
    action_metrics: ActionMetrics,
    options: dict[str, Any],
    args: list[str],
    config_overrides: dict[str, Any],
) -> Callable[..., None]:
    def _callable() -> None:
        nonlocal env
        prepared = _prepare_action_execution(
            unit, experiment, "start", env, logger, action_metrics, parent_job
        )
        if prepared is None:
            return

        action_count, env = prepared

        if not _should_execute_action(if_, env, logger):
            return

        if dry_run:
            evaluated_config_overrides = evaluate_options(config_overrides, env)
            logger.info(
                f"{action_count}. Dry-run: Starting {job_name} on `{unit}` with options {evaluate_options(options, env)} and args {args}, and overrides {evaluated_config_overrides}."
            )
        else:
            evaluated_options = evaluate_options(options, env)
            evaluated_config_overrides = evaluate_options(config_overrides, env)
            logger.debug(
                f"{action_count}. Starting {job_name} on `{unit}` with options {evaluated_options}, args {args}, and overrides {evaluated_config_overrides}."
            )
            address = resolve_to_address(unit)
            for attempt in range(1, START_JOB_SUBMIT_MAX_ATTEMPTS + 1):
                try:
                    response = post_into_unit(
                        unit,
                        f"/unit_api/jobs/run/job_name/{job_name}",
                        address=address,
                        json={
                            "options": evaluated_options,
                            "env": _get_worker_env_for_start(unit, experiment, parent_job.job_key),
                            "args": args,
                            "config_overrides": [
                                [f"{job_name}.config", key, str(value)]
                                for (key, value) in evaluated_config_overrides.items()
                            ],
                        },
                    )
                    break
                except RequestNotSent as exc:
                    if attempt == START_JOB_SUBMIT_MAX_ATTEMPTS:
                        raise HTTPException(
                            f"Unable to submit start command for `{job_name}` to `{unit}` at {address} after {attempt} attempts. Is it online?"
                        ) from exc
                    logger.debug(
                        f"Unable to submit start command for `{job_name}` to `{unit}` at {address}. Retrying ({attempt + 1}/{START_JOB_SUBMIT_MAX_ATTEMPTS})."
                    )
                    if parent_job.exit_event.wait(START_JOB_SUBMIT_RETRY_SLEEP_SECONDS):
                        logger.debug(
                            f"Not retrying start command for `{job_name}` on `{unit}` because the profile is stopping."
                        )
                        return
                except HTTPException as exc:
                    raise HTTPException(
                        f"Lost confirmation for the start command for `{job_name}` on `{unit}` at {address}. "
                        "The job may have started. The profile will not resubmit it."
                    ) from exc

            if not response.ok:
                raise HTTPException(summarize_error_response(response))

            try:
                task_result = _wait_for_unit_task_result(unit, response)
            except HTTPException as exc:
                raise HTTPException(
                    f"Submitted start command for `{job_name}` to {unit} at {address}, but couldn't read the task result. The job may still have started."
                ) from exc
            if task_result is not None and not task_result["ok"]:
                logger.error(f"Failed to start `{job_name}` on `{unit}`. {task_result.get('error')}")

    return wrap_in_try_except(_callable, logger, parent_job.exit_event, action_metrics)


def pause_job(
    unit: pt.Unit,
    experiment: pt.Experiment,
    parent_job: long_running_managed_lifecycle,
    job_name: str,
    dry_run: bool,
    if_: BoolExpression,
    env: Env,
    logger: CustomLogger,
    action_metrics: ActionMetrics,
) -> Callable[..., None]:
    def _callable() -> None:
        nonlocal env
        prepared = _prepare_action_execution(
            unit, experiment, "pause", env, logger, action_metrics, parent_job
        )
        if prepared is None:
            return

        action_count, env = prepared

        if not _should_execute_action(if_, env, logger):
            return

        if dry_run:
            logger.info(f"{action_count}. Dry-run: Pausing {job_name} on `{unit}`.")
        else:
            logger.debug(f"{action_count}. Pausing {job_name} on `{unit}`.")
            response = patch_into_leader(
                f"/api/workers/{unit}/jobs/update/job_name/{job_name}/experiments/{experiment}",
                json={"settings": {"$state": "sleeping"}},
            )
            if not response.ok:
                raise HTTPException(summarize_error_response(response))

    return wrap_in_try_except(_callable, logger, parent_job.exit_event, action_metrics)


def resume_job(
    unit: pt.Unit,
    experiment: pt.Experiment,
    parent_job: long_running_managed_lifecycle,
    job_name: str,
    dry_run: bool,
    if_: BoolExpression,
    env: Env,
    logger: CustomLogger,
    action_metrics: ActionMetrics,
) -> Callable[..., None]:
    def _callable() -> None:
        nonlocal env
        prepared = _prepare_action_execution(
            unit, experiment, "resume", env, logger, action_metrics, parent_job
        )
        if prepared is None:
            return

        action_count, env = prepared

        if not _should_execute_action(if_, env, logger):
            return

        if dry_run:
            logger.info(f"{action_count}. Dry-run: Resuming {job_name} on `{unit}`.")
        else:
            logger.debug(f"{action_count}. Resuming {job_name} on `{unit}`.")
            response = patch_into_leader(
                f"/api/workers/{unit}/jobs/update/job_name/{job_name}/experiments/{experiment}",
                json={"settings": {"$state": "ready"}},
            )
            if not response.ok:
                raise HTTPException(summarize_error_response(response))

    return wrap_in_try_except(_callable, logger, parent_job.exit_event, action_metrics)


def stop_job(
    unit: pt.Unit,
    experiment: pt.Experiment,
    parent_job: long_running_managed_lifecycle,
    job_name: str,
    dry_run: bool,
    if_: BoolExpression,
    env: Env,
    logger: CustomLogger,
    action_metrics: ActionMetrics,
) -> Callable[..., None]:
    def _callable() -> None:
        nonlocal env
        prepared = _prepare_action_execution(
            unit, experiment, "stop", env, logger, action_metrics, parent_job
        )
        if prepared is None:
            return

        action_count, env = prepared

        if not _should_execute_action(if_, env, logger):
            return

        if dry_run:
            logger.info(f"{action_count}. Dry-run: Stopping {job_name} on `{unit}`.")
        else:
            logger.debug(f"{action_count}. Stopping {job_name} on `{unit}`.")
            response = post_into_unit(
                unit,
                "/unit_api/jobs/stop",
                json={"job_name": job_name, "experiment": experiment},
            )
            if not response.ok:
                raise HTTPException(summarize_error_response(response))

    return wrap_in_try_except(_callable, logger, parent_job.exit_event, action_metrics)


def update_job(
    unit: pt.Unit,
    experiment: pt.Experiment,
    parent_job: long_running_managed_lifecycle,
    job_name: str,
    dry_run: bool,
    if_: BoolExpression,
    env: Env,
    logger: CustomLogger,
    action_metrics: ActionMetrics,
    options: dict[str, Any],
) -> Callable[..., None]:
    def _callable() -> None:
        nonlocal env
        prepared = _prepare_action_execution(
            unit, experiment, "update", env, logger, action_metrics, parent_job
        )
        if prepared is None:
            return

        action_count, env = prepared

        if not _should_execute_action(if_, env, logger):
            return

        evaluated_options = evaluate_options(options, env)

        if dry_run:
            for setting, value in evaluated_options.items():
                logger.info(
                    f"{action_count}. Dry-run: Updating {setting} to {value} in {job_name} on `{unit}`."
                )
            return

        if not evaluated_options:
            return

        for setting, value in evaluated_options.items():
            logger.debug(f"{action_count}. Updating {setting} to {value} in {job_name} on `{unit}`.")

        response = patch_into_leader(
            f"/api/workers/{unit}/jobs/update/job_name/{job_name}/experiments/{experiment}",
            json={"settings": evaluated_options},
        )
        if not response.ok:
            raise HTTPException(summarize_error_response(response))

    return wrap_in_try_except(_callable, logger, parent_job.exit_event, action_metrics)


def time_to_seconds(value: float | int | str) -> float:
    return validate_time_to_seconds(value)


def hours_to_seconds(hours: float) -> float:
    return hours * 60 * 60


def seconds_to_hours(seconds: float) -> float:
    return seconds / 60.0 / 60.0


def _verify_experiment_profile(profile: struct.Profile) -> bool:
    validation = validate_profile(profile)
    for diagnostic in validation.diagnostics:
        if diagnostic.severity == "error":
            raise SyntaxError(f"{diagnostic.message} In {diagnostic.path}")
    return True


def _load_experiment_profile(profile_filename: str) -> struct.Profile:
    with open(profile_filename) as f:
        return decode(f.read(), type=struct.Profile)


def load_and_verify_profile(profile_filename: str) -> struct.Profile:
    profile = _load_experiment_profile(profile_filename)
    assert _verify_experiment_profile(profile), "profile is incorrect"
    return profile


def push_labels_to_ui(experiment: pt.Experiment, labels_map: dict[str, str], logger: CustomLogger) -> None:
    # labels are cosmetic, so a failure shouldn't stop the profile, or the remaining labels.
    for unit_name, label in labels_map.items():
        try:
            response = put_into_leader(
                f"/api/experiments/{experiment}/unit_labels",
                json={"unit": unit_name, "label": label},
            )
            if not response.ok:
                raise HTTPException(summarize_error_response(response))
        except HTTPException as e:
            logger.warning(f"Unable to set label `{label}` for `{unit_name}`: {e}")


def get_installed_plugins_and_versions() -> dict[str, str]:
    from pioreactor.plugin_management import get_plugins

    local_plugins = {name: metadata.version for name, metadata in get_plugins().items()}
    return local_plugins


def check_plugins(required_plugins: list[struct.Plugin]) -> None:
    """Check if the specified plugins with versions are installed"""

    if not required_plugins:
        # this can be slow, so skip it if no plugins are needed
        return

    installed_plugins = get_installed_plugins_and_versions()
    not_installed = []

    for required_plugin in required_plugins:
        required_name = required_plugin.name
        if required_name in installed_plugins:
            required_versions = parse_plugin_version_constraint(required_plugin.version)
            if installed_plugins[required_name] not in required_versions:
                not_installed.append(required_plugin)
        else:
            not_installed.append(required_plugin)

    if not_installed:
        raise ImportError(f"Missing plugins: {not_installed}")


def execute_experiment_profile(
    profile_filename: str, experiment: pt.Experiment, dry_run: bool = False
) -> None:
    unit = get_unit_name()
    action_name = "experiment_profile"
    with long_running_managed_lifecycle(unit, experiment, action_name) as mananged_job:
        logger = create_logger(
            mananged_job.job_key,
            unit=unit,
            experiment=experiment,
            pub_client=mananged_job.mqtt_client,
        )

        try:
            profile = load_and_verify_profile(profile_filename)
        except Exception as e:
            logger.error(e)
            raise e

        mananged_job.publish_setting(
            "experiment_profile_name",
            profile.experiment_profile_name,
        )
        mananged_job.publish_setting(
            "start_time_utc",
            current_utc_timestamp(),
        )
        mananged_job.publish_setting(
            "profile_filename",
            Path(profile_filename).name,
        )

        if dry_run:
            logger.notice(
                f"Executing DRY-RUN of profile {profile.experiment_profile_name}, sourced from {Path(profile_filename).name}."
            )
        else:
            logger.notice(
                f"Executing profile {profile.experiment_profile_name}, sourced from {Path(profile_filename).name}."
            )

        try:
            check_plugins(profile.plugins)
        except Exception as e:
            logger.debug(e, exc_info=True)
            logger.error(e)
            raise e

        global_env = profile.inputs

        sched = scheduler()

        action_metrics = ActionMetrics()

        for job_name, job in profile.common.jobs.items():
            for action in job.actions:
                sched.enter(
                    delay=time_to_seconds(coalesce(action.t, action.hours_elapsed)),
                    priority=get_simple_priority(action),
                    action=common_wrapped_execute_action(
                        experiment,
                        job_name,
                        global_env,
                        logger,
                        sched,
                        action_metrics,
                        mananged_job,
                        action,
                        dry_run,
                    ),
                )

        # process specific pioreactors
        for unit_ in profile.pioreactors:
            try:
                assigned_experiment = get_assigned_experiment_name_from_leader(unit_)
            except NotAssignedAnExperimentError:
                assigned_experiment = None

            if (assigned_experiment != experiment) and not is_testing_env():
                logger.warning(
                    f"There exists profile actions for `{unit_}`, but it's not assigned to experiment `{experiment}`. Skipping scheduling actions."
                )
                continue

            pioreactor_specific_block = profile.pioreactors[unit_]
            if pioreactor_specific_block.label is not None:
                label = pioreactor_specific_block.label
                push_labels_to_ui(experiment, {unit_: label}, logger)

            for job_name, job in pioreactor_specific_block.jobs.items():
                for action in job.actions:
                    sched.enter(
                        delay=time_to_seconds(coalesce(action.t, action.hours_elapsed)),
                        priority=get_simple_priority(action),
                        action=wrapped_execute_action(
                            unit_,
                            experiment,
                            global_env,
                            job_name,
                            logger,
                            sched,
                            action_metrics,
                            mananged_job,
                            action,
                            dry_run,
                        ),
                    )

        logger.debug("Starting execution of actions.")

        try:
            # try / finally to handle keyboard interrupts

            # the below is so the schedule can be canceled by setting the event.
            while not mananged_job.exit_event.wait(timeout=0):
                next_event_in = sched.run(blocking=False)
                if next_event_in is not None:
                    time.sleep(min(0.25, next_event_in))
                else:
                    break
        finally:
            if mananged_job.exit_event.is_set():
                # ended early

                logger.notice(
                    f"Stopping profile `{profile.experiment_profile_name}` early: {action_metrics.count} actions(s) completed, {len(sched.queue) + action_metrics.skipped_after_stop} action(s) not started. Stopping all started jobs."
                )
                # stop all jobs started
                # we can use active workers in experiment, since if a worker leaves an experiment or goes inactive, it's jobs are stopped
                workers = get_active_workers_in_experiment(experiment)
                with ClusterJobManager() as cjm:
                    cjm.kill_jobs(workers, experiment=experiment, job_source=mananged_job.job_key)

            else:
                time.sleep(
                    0.5
                )  # wait N second for last commands to finish being sent and processed, else the user sees out of order events.
                if dry_run:
                    logger.info(f"Finished executing DRY-RUN of profile {profile.experiment_profile_name}.")

                else:
                    logger.info(f"Finished executing profile {profile.experiment_profile_name}.")

            mananged_job.publish_setting("experiment_profile_name", None)
            mananged_job.publish_setting("start_time_utc", None)

            logger.clean_up()


@click.group(name="experiment_profile")
def click_experiment_profile() -> None:
    """
    (leader only) Run and manage experiment profiles
    """
    pass


@click_experiment_profile.command(name="execute")
@click.argument("filename", type=click.Path(), help="Path to the experiment profile YAML file.")
@click.argument("experiment", type=str, help="Name of the experiment to run the profile in.")
@click.option("--dry-run", is_flag=True, help="Don't actually execute, just print to screen")
def click_execute_experiment_profile(filename: str, experiment: pt.Experiment, dry_run: bool) -> None:
    """
    (leader only) Run an experiment profile.
    """
    execute_experiment_profile(filename, experiment, dry_run)


@click_experiment_profile.command(name="verify")
@click.argument("filename", type=click.Path())
def click_verify_experiment_profile(filename: str) -> None:
    """
    (leader only) Verify an experiment profile for correctness.
    """
    load_and_verify_profile(filename)
