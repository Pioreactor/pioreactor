#!.venv/bin/python
# -*- coding: utf-8 -*-
"""Generate the leader and unit API references from source.

Use `make api-docs` for reproducible offline output. The standalone command
can also sample a local development server for example JSON responses.
"""
import argparse
import ast
import json
import re
import sys
import urllib.parse
import urllib.request
from collections.abc import Iterator
from functools import cache
from http import HTTPStatus
from pathlib import Path
from typing import Any
from typing import NamedTuple


REPO_ROOT = Path(__file__).parent.parent
DEFAULT_OUTPUT_DIR = REPO_ROOT / "scratch" / "generated_api_docs"
DEFAULT_BASE_URL = "http://127.0.0.1:4999"
GITHUB_SOURCE_BASE_URL = "https://github.com/Pioreactor/pioreactor/blob/master"
STRUCTS_SOURCE = REPO_ROOT / "core/pioreactor/structs.py"
PATH_PARAM_DESCRIPTIONS = {
    "added_at": "Registration timestamp returned when the worker was added.",
    "automation_type": "Automation type, for example `dosing`, `temperature`, or `led`.",
    "calibration_name": "Calibration name.",
    "column": "Dataset column name.",
    "data_source": "Time-series data source name.",
    "device": "Target device name.",
    "estimator_name": "Estimator name.",
    "experiment": "Experiment identifier.",
    "filename": "Filename.",
    "image_id": "Camera still identifier.",
    "job_name": "Job name.",
    "metric": "One of `ipv4`, `disk_space`, or `memory`.",
    "pioreactor_unit": "Unit name or `$broadcast` where supported.",
    "req_path": "Path under the unit filesystem endpoint.",
    "session_id": "Session identifier.",
    "target": "Software target. Use `app`.",
    "target_dataset": "Exportable dataset name.",
    "task_id": "Task identifier.",
}
PATH_PARAM_EXAMPLES = {
    "automation_type": "temperature",
    "calibration_name": "example_calibration",
    "device": "od",
    "estimator_name": "example_estimator",
    "experiment": "testing_experiment",
    "filename": "example.yaml",
    "job_name": "stirring",
    "session_id": "session-id",
}
QUERY_PARAM_DESCRIPTIONS = {
    "lines": "Number of recent log entries, from `1` to `100`. Defaults to `50`.",
    "min_level": "Minimum log level. Defaults to `INFO`.",
    "q": "Search the log message or task name.",
    "skip": "Number of log entries to skip. Defaults to `0`.",
    "unit": "Unit to include. Repeat this parameter to select several units.",
    "lookback": "Lookback window in hours. Defaults to `4.0`.",
    "n_rows": "Maximum number of preview rows. Defaults to `5`.",
    "target_points": "Approximate maximum points per series. Defaults to `720` and must be greater than `0`.",
}
QUERY_PARAM_TYPES = {
    "lines": "integer",
    "skip": "integer",
    "lookback": "number",
    "n_rows": "integer",
    "target_points": "integer",
}
JSON_BODY_EXAMPLES: dict[str, dict[str, Any]] = {
    "CreateExperimentRequest": {
        "experiment": "testing_experiment",
        "description": "Experiment notes.",
        "tags": ["screening"],
    },
    "ArgsOptionsEnvsConfigOverrides": {"options": {"target_rpm": 200}},
    "PumpChange": {"action": "add", "values": {"name": "Pump A", "port": "1", "tracking": "untracked"}},
    "UsbDeviceRequest": {},
    "UpdateCalibrationMeasurementsRequest": {"included": [True, True, False, True]},
    "StopJobsRequest": {"job_name": "stirring"},
    "CodePatch": {"code": "[section]\nkey=value\n"},
}
COMPATIBILITY_ONLY_BODY_KEYS = {
    "ExportDatasetsRequest": {"partition_by_experiment"},
    "CreateExperimentRequest": {"created_at", "delta_hours", "worker_count"},
}
KNOWN_BODY_KEY_EXAMPLES = {
    "body": 'version: "1.0"\nexperiment_profile_name: Example\n',
    "calibration_data": "<calibration YAML>",
    "created_at": "2026-01-01T00:00:00Z",
    "description": "Experiment notes.",
    "filename": "profile.yaml",
    "is_active": 1,
    "label": "Control",
    "leader": "leader",
    "model_name": "pioreactor_40ml",
    "model_version": "1.5",
    "pioreactor_unit": "pio02",
    "started_at": "2026-01-01T00:00:00Z",
    "settings": {"target_rpm": 200},
    "tags": ["screening"],
    "unit": "pio01",
    "values": {"current_volume_ml": 12.5},
}


class RouteInfo(NamedTuple):
    method: str
    alias_for: str | None
    route: str
    source_path: Path
    function_name: str
    lineno: int
    docstring: str
    required_body_keys: tuple[str, ...]
    optional_body_keys: tuple[str, ...]
    required_query_keys: tuple[str, ...]
    optional_query_keys: tuple[str, ...]
    body_type_names: tuple[str, ...]
    body_key_types: tuple[tuple[str, str], ...]
    response: dict[str, Any]


class LiveSampler:
    def __init__(self, base_url: str, timeout_seconds: float = 1.5) -> None:
        self.base_url = base_url
        self.timeout_seconds = timeout_seconds
        self.experiments: list[str] = []


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate markdown docs for core/pioreactor/web/api.py and unit_api.py."
    )
    parser.add_argument("--api-source", type=Path, default=REPO_ROOT / "core/pioreactor/web/api.py")
    parser.add_argument("--unit-api-source", type=Path, default=REPO_ROOT / "core/pioreactor/web/unit_api.py")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--api-output", type=Path)
    parser.add_argument("--unit-api-output", type=Path)
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument(
        "--live-timeout-seconds",
        type=float,
        default=5.0,
        help="Timeout for each live GET sample request.",
    )
    parser.add_argument(
        "--no-live", action="store_true", help="Generate from source without contacting a server."
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    api_output = args.api_output or args.output_dir / "api.md"
    unit_api_output = args.unit_api_output or args.output_dir / "unit_api.md"

    sampler = None if args.no_live else build_live_sampler(args.base_url, args.live_timeout_seconds)

    for name, title, source, output in (
        ("unit_api", "Pioreactor Unit API", args.unit_api_source, unit_api_output),
        ("api", "Pioreactor Leader API", args.api_source, api_output),
    ):
        routes = parse_routes(source, f"{name}_bp", f"/{name}")
        markdown = render_markdown(title, source, routes, sampler, f"/{name}")
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(markdown, encoding="utf-8")
        print(f"Wrote {len(routes)} endpoints to {output}")
    return 0


def read_module(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def functions_in(module: ast.Module) -> dict[str, ast.FunctionDef]:
    return {node.name: node for node in module.body if isinstance(node, ast.FunctionDef)}


def dotted_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{dotted_name(node.value)}.{node.attr}"
    return ""


def keyword_value(call: ast.Call, key: str) -> ast.expr | None:
    return next((kw.value for kw in call.keywords if kw.arg == key), None)


def string_value(node: ast.AST | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def route_definitions(
    source_path: Path, module: ast.Module, blueprint: str
) -> Iterator[tuple[Path, ast.FunctionDef, ast.Call]]:
    """Read built-in registrations without importing the app, plugins or device config."""
    functions = functions_in(module)
    for handler in functions.values():
        for decorator in handler.decorator_list:
            if isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Attribute):
                if dotted_name(decorator.func.value) == blueprint and decorator.func.attr in (
                    "route",
                    "get",
                    "post",
                    "put",
                    "patch",
                    "delete",
                ):
                    yield source_path, handler, decorator

    # Calibration sessions register their handlers from a sibling module. Only
    # follow registration functions actually called with this blueprint.
    imports = {
        name.asname or name.name: (source_path.with_name(node.module.split(".")[-1] + ".py"), name.name)
        for node in module.body
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("pioreactor.web.")
        for name in node.names
    }
    for statement in module.body:
        if not isinstance(statement, ast.Expr) or not isinstance(statement.value, ast.Call):
            continue
        call = statement.value
        name = dotted_name(call.func)
        if name == f"{blueprint}.add_url_rule":
            yield source_path, registered_handler(call, functions), call
        elif name in imports and call.args and dotted_name(call.args[0]) == blueprint:
            path, register = imports[name]
            siblings = functions_in(read_module(path))
            registration = siblings[register]
            parameter = registration.args.args[0].arg
            for rule in ast.walk(registration):
                if isinstance(rule, ast.Call) and dotted_name(rule.func) == f"{parameter}.add_url_rule":
                    yield path, registered_handler(rule, siblings), rule


def registered_handler(call: ast.Call, functions: dict[str, ast.FunctionDef]) -> ast.FunctionDef:
    view = keyword_value(call, "view_func")
    if view is None:
        view = call.args[2]
    return functions[dotted_name(view)]


def parse_routes(source_path: Path, blueprint_name: str, url_prefix: str) -> list[RouteInfo]:
    module = read_module(source_path)
    functions = functions_in(module)
    routes: list[RouteInfo] = []
    for path, node, call in route_definitions(source_path, module, blueprint_name):
        rule = string_value(call.args[0] if call.args else keyword_value(call, "rule"))
        if rule is None:
            raise ValueError(f"Expected a literal route at {path}:{call.lineno}")
        verb = dotted_name(call.func).split(".")[-1]
        methods_node = keyword_value(call, "methods")
        if methods_node is not None:
            methods = [method.upper() for method in ast.literal_eval(methods_node)]
        else:
            methods = ["GET" if verb in ("route", "add_url_rule") else verb.upper()]

        # Command and replacement decorators list their canonical method first.
        # A GET/POST pair on the same URL represents two distinct operations.
        aliases = (
            methods[1:] if methods in (["POST", "PATCH"], ["PUT", "PATCH"], ["PUT", "POST", "PATCH"]) else []
        )
        body_types, fields = request_fields(node)
        required_query, optional_query = query_parameters(node, functions)
        response = success_response(node)
        for method in methods:
            body = {} if method == "GET" else fields
            routes.append(
                RouteInfo(
                    method=method,
                    alias_for=methods[0] if method in aliases else None,
                    route=url_prefix + rule,
                    source_path=path,
                    function_name=node.name,
                    lineno=node.lineno,
                    docstring=ast.get_docstring(node) or "",
                    required_body_keys=tuple(sorted(key for key, field in body.items() if field.required)),
                    optional_body_keys=tuple(
                        sorted(key for key, field in body.items() if not field.required)
                    ),
                    required_query_keys=tuple(sorted(required_query)),
                    optional_query_keys=tuple(sorted(optional_query)),
                    body_type_names=body_types if method != "GET" else (),
                    body_key_types=tuple(sorted((key, field.type) for key, field in body.items())),
                    response=response,
                )
            )
    return sorted(routes, key=lambda route: (route.route, route.alias_for is not None, route.method))


class Field(NamedTuple):
    type: str
    required: bool


@cache
def struct_classes() -> dict[str, ast.ClassDef]:
    return {node.name: node for node in read_module(STRUCTS_SOURCE).body if isinstance(node, ast.ClassDef)}


def struct_fields(name: str) -> dict[str, Field]:
    cls = struct_classes()[name]
    fields: dict[str, Field] = {}
    for base in cls.bases:
        base_name = dotted_name(base).split(".")[-1]
        if base_name in struct_classes():
            fields.update(struct_fields(base_name))
    for member in cls.body:
        if isinstance(member, ast.AnnAssign) and isinstance(member.target, ast.Name):
            fields[member.target.id] = Field(json_type(member.annotation), member.value is None)
    return fields


def json_type(node: ast.AST) -> str:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        # Null and UNSET affect presence, not the example value's JSON type.
        return json_type(node.right if ast.unparse(node.left) in {"None", "UnsetType"} else node.left)
    if isinstance(node, ast.Subscript):
        name = dotted_name(node.value).split(".")[-1]
        if name == "Annotated" and isinstance(node.slice, ast.Tuple):
            return json_type(node.slice.elts[0])
        if name == "Literal":
            return "string"
        return "array" if name in ("list", "List", "tuple") else "object"
    return {
        "bool": "boolean",
        "float": "number",
        "int": "integer",
        "str": "string",
        "datetime": "string",
    }.get(dotted_name(node), "object")


def request_fields(node: ast.FunctionDef) -> tuple[tuple[str, ...], dict[str, Field]]:
    types: set[str] = set()
    for call in ast.walk(node):
        if not isinstance(call, ast.Call):
            continue
        name = dotted_name(call.func)
        if name == "decode_request_body":
            types.add(dotted_name(call.args[0]))
        elif name == "read_requested_clock_time":
            types.add("structs.SetClockTimeRequest")
        elif name == "current_app.json.loads" and call.args and dotted_name(call.args[0]) == "request.data":
            if kind := keyword_value(call, "type"):
                types.add(dotted_name(kind))

    fields: dict[str, Field] = {}
    for type_name in sorted(types):
        fields.update(struct_fields(type_name.split(".")[-1]))
    if not types:
        # A few handlers still unpack request.get_json() directly.
        required, optional = mapping_keys(node, "request.json")
        fields.update({key: Field("string", key in required) for key in required | optional})
    return tuple(sorted(types)), fields


def mapping_keys(node: ast.FunctionDef, mapping: str) -> tuple[set[str], set[str]]:
    """Keep query and JSON aliases separate, even if a handler reads both."""
    aliases = {mapping}
    required: set[str] = set()
    optional: set[str] = set()
    checked: set[str] = set()
    assignments: dict[ast.Call, str] = {}

    def matches(expr: ast.AST) -> bool:
        if isinstance(expr, ast.Call):
            return mapping == "request.json" and dotted_name(expr.func) == "request.get_json"
        return dotted_name(expr) in aliases

    for child in ast.walk(node):
        if isinstance(child, ast.Assign):
            value = child.value
            if isinstance(value, ast.BoolOp) and isinstance(value.op, ast.Or):
                value = value.values[0]
            for target in child.targets:
                if matches(value):
                    aliases.add(dotted_name(target))
                elif isinstance(value, ast.Call):
                    assignments[value] = dotted_name(target)
        elif isinstance(child, ast.If):
            for test in ast.walk(child.test):
                if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
                    checked.add(dotted_name(test.operand))

    for child in ast.walk(node):
        if isinstance(child, ast.Subscript) and matches(child.value):
            if key := string_value(child.slice):
                required.add(key)
        elif isinstance(child, ast.Call) and child.args:
            func = child.func
            if isinstance(func, ast.Attribute) and func.attr in ("get", "getlist") and matches(func.value):
                if key := string_value(child.args[0]):
                    if assignments.get(child) in checked:
                        required.add(key)
                    else:
                        optional.add(key)
            elif mapping == "request.args" and dotted_name(func) == "parse_integer_query_parameter":
                if key := string_value(child.args[0]):
                    optional.add(key)
    return required, optional - required


def query_parameters(
    node: ast.FunctionDef, functions: dict[str, ast.FunctionDef]
) -> tuple[set[str], set[str]]:
    required, optional = mapping_keys(node, "request.args")
    for call in ast.walk(node):
        if isinstance(call, ast.Call) and dotted_name(call.func) in {
            "get_logs_page",
            "parse_time_series_query_parameters",
        }:
            helper = functions[dotted_name(call.func)]
            more_required, more_optional = mapping_keys(helper, "request.args")
            required.update(more_required)
            optional.update(more_optional)
    return required, optional - required


TASK_RESPONSE = {
    "status": 202,
    "body": {
        "unit": "pio01",
        "task_id": "abcd1234",
        "result_url_path": "/unit_api/task_results/abcd1234",
        "status": "accepted",
    },
}


def success_status(node: ast.AST | None) -> int | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, int) and 200 <= node.value < 300:
        return node.value
    return None


def success_response(node: ast.FunctionDef) -> dict[str, Any]:
    """A task envelope takes precedence over any same-named unit handler's sample."""
    # These leader proxies pass through the unit response unchanged.
    if node.name in {"advance_calibration_session", "import_dot_pioreactor_archive"}:
        return TASK_RESPONSE
    if node.name == "start_calibration_session":
        return {"status": 201}

    response: dict[str, Any] = {"status": 200}
    for child in ast.walk(node):
        if isinstance(child, ast.Assign) and any(
            isinstance(target, ast.Attribute) and target.attr == "status_code" for target in child.targets
        ):
            if status := success_status(child.value):
                response["status"] = status
        if not isinstance(child, ast.Return) or child.value is None:
            continue
        value = child.value
        if isinstance(value, ast.Tuple):
            status = success_status(value.elts[1])
            if status is None:
                continue
            response = {"status": status}
            value = value.elts[0]
        if isinstance(value, ast.Call) and dotted_name(value.func) == "attach_cache_control":
            value = value.args[0]
        if isinstance(value, ast.Call):
            name = dotted_name(value.func)
            if name in {"create_task_response", "_broadcast_or_multicast"}:
                return TASK_RESPONSE
            if name == "Response" and (status := success_status(keyword_value(value, "status"))):
                response["status"] = status
            if name == "jsonify":
                if value.args:
                    value = value.args[0]
                else:
                    response["keys"] = [kw.arg for kw in value.keywords if kw.arg]
        if isinstance(value, (ast.Dict, ast.List)):
            try:
                response["body"] = ast.literal_eval(value)
            except ValueError:
                # Expose known keys without inventing values for runtime expressions.
                if isinstance(value, ast.Dict):
                    response["keys"] = [key for item in value.keys if (key := string_value(item))]
    return response


def route_anchor(route: RouteInfo, method: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", f"{method}-{route.route}".lower()).strip("-")
    return "endpoint-" + slug


def source_name(path: Path) -> str:
    path = path.absolute()
    return path.relative_to(REPO_ROOT).as_posix() if path.is_relative_to(REPO_ROOT) else path.name


def render_markdown(
    title: str,
    source_path: Path,
    routes: list[RouteInfo],
    sampler: LiveSampler | None,
    url_prefix: str,
) -> str:
    sources = dict.fromkeys([source_name(source_path), *(source_name(route.source_path) for route in routes)])
    lines = frontmatter_and_conventions(title, url_prefix)
    lines.extend(
        [
            "## Endpoint Index",
            "",
            "Generated from " + " and ".join(f"`{name}`" for name in sources) + ".",
            "",
            f"{len(routes)} endpoints. Select a path for details or a handler for its source.",
            "",
            "| Method | Path | Handler |",
            "| ------ | ---- | ------- |",
        ]
    )
    for route in routes:
        source = source_name(route.source_path)
        handler = f"`{route.function_name}`"
        if source.startswith("core/"):
            handler = f"[{handler}]({GITHUB_SOURCE_BASE_URL}/{source}#L{route.lineno})"
        method = f"`{route.method}`" + (" (alias)" if route.alias_for else "")
        anchor = route_anchor(route, route.method)
        lines.append(f"| {method} | [`{flask_route_to_docs_route(route.route)}`](#{anchor}) | {handler} |")

    for route in routes:
        lines.extend(["", *render_route(route, sampler)])
    return "\n".join(lines).rstrip() + "\n"


def frontmatter_and_conventions(title: str, url_prefix: str) -> list[str]:
    leader = url_prefix == "/api"
    scope = "Leader" if leader else "Unit"
    slug = "/api-reference" if leader else "/unit-api-reference"
    example = "/api/experiments" if leader else "/unit_api/versions/app"
    return [
        "---",
        f"title: API Reference ({scope} {url_prefix})",
        f"slug: {slug}",
        "toc_max_heading_level: 2",
        "sidebar_class_name: sidebar-item--updated",
        "---",
        "",
        f"# {title}",
        "",
        (
            "Send `/api` requests to the leader. Use `/api/workers/...` for workers and "
            "`/api/units/...` when the leader is also a valid target. Some routes accept `$broadcast`."
            if leader
            else "Every Pioreactor serves `/unit_api`. For writes, you can include the unit hostname in "
            "`X-Pioreactor-Target`. A mismatch returns `409 Conflict` before the operation runs."
        ),
        "",
        "Replace `pioreactor.local` with the hostname of your " + ("leader." if leader else "unit."),
        "",
        "```sh",
        f"curl 'http://pioreactor.local{example}'",
        "```",
        "",
        "## Conventions",
        "",
        "- Replace path parameters such as `{experiment}` with URL-encoded values.",
        "- Send JSON with `Content-Type: application/json` unless the endpoint specifies a file upload.",
        "- Methods marked as aliases are supported for older clients. Use the linked method for new clients.",
        "- Examples illustrate common requests and responses. File downloads use the response content type.",
        "",
        "### Asynchronous tasks",
        "",
        "When a `202 Accepted` response includes a `task_id`, poll `result_url_path` with `GET` on the "
        "returned `unit`. For a registered worker, you can also poll "
        "`GET /api/workers/{pioreactor_unit}/task_results/{task_id}` on the leader.",
        "",
        "Keep polling while the response is `202`. On `200`, check `status` for `succeeded` or `failed` "
        "before reading `result`.",
        "",
        "```json",
        json_dumps(TASK_RESPONSE["body"]),
        "```",
        "",
        "### Errors",
        "",
        "JSON errors include the HTTP status and a message. This example shows a missing required field.",
        "",
        "```json",
        json_dumps(
            {
                "error": "Invalid request body.",
                "cause": "Object missing required field `experiment`",
                "remediation": "Send a JSON object with the required fields: experiment.",
                "status": 400,
            }
        ),
        "```",
        "",
    ]


def render_route(route: RouteInfo, sampler: LiveSampler | None) -> list[str]:
    title = humanize_function_name(route.function_name)
    path = flask_route_to_docs_route(route.route)
    anchor = route_anchor(route, route.method)
    if route.alias_for:
        target = route_anchor(route, route.alias_for)
        return [
            f"### {title} ({route.method} alias) {{#{anchor}}}",
            "",
            f"`{route.method} {path}` is a compatibility alias for [`{route.alias_for} {path}`](#{target}).",
        ]

    lines = [f"## {title} {{#{anchor}}}", "", f"`{route.method} {path}`"]
    if description := route_description(route):
        lines.extend(["", description])
    if request_lines := render_request(route):
        lines.extend(["", *request_lines])

    response = live_response_example(route, sampler) or best_static_response_example(route)
    status = response["status"]
    lines.extend(["", f"**Success** `{status} {HTTPStatus(status).phrase}`"])
    if is_time_series_route(route):
        lines.extend(
            [
                "",
                "Each `series[i]` labels the points in `data[i]`. Each point has a UTC timestamp `x` and a numeric value `y`.",
            ]
        )
    if response == TASK_RESPONSE:
        lines.extend(["", "Returns a [task ID and polling URL](#asynchronous-tasks)."])
        return lines
    if note := response_body_note(route):
        lines.extend(["", note])
    if "body" in response and status != 204:
        lines.extend(["", "```json", json_dumps(response["body"]), "```"])
    elif response.get("keys"):
        lines.extend(["", "JSON fields include " + ", ".join(f"`{key}`" for key in response["keys"]) + "."])
    return lines


def route_description(route: RouteInfo) -> str:
    # Render prose, never JSON, curl examples or unescaped MDX expressions.
    for paragraph in route.docstring.split("\n\n"):
        text = " ".join(paragraph.split())
        if not text or text.endswith(":") or any(char in text for char in "{}<>"):
            continue
        if text.startswith(("```", "[", "$ ", "curl ", "http://", "https://")):
            continue
        return text
    return ""


BODY_DESCRIPTIONS = {
    "datasets": "Names from `GET /api/datasets/exportable`.",
    "partition_by_unit": "Write a separate file for each unit.",
    "experiment": "Experiment name.",
    "included": "One boolean per measurement, in recorded order.",
    "tags": "List of strings.",
    "job_name": "Job to stop, such as `stirring`.",
    "is_active": "`1` for active or `0` for inactive.",
    "code": "Complete INI configuration text.",
    "body": "Experiment profile in YAML.",
    "calibration_data": "Contents of the calibration YAML file.",
    "inputs": "Field names and values for the current step.",
    "target_device": "Device to calibrate.",
    "protocol_name": "Protocol registered for the target device.",
    "args": "Positional command arguments.",
    "options": "Named command options.",
    "env": "Environment variables for the command.",
    "utc_clock_time": "ISO 8601 timestamp in UTC.",
    "started_at": "Experiment time zero as an RFC 3339 timestamp with a time zone.",
    "start_time": "Inclusive start time with a UTC offset or `Z`.",
    "end_time": "Inclusive end time with a UTC offset or `Z`.",
    "timestamp": "Timestamp with a UTC offset or `Z`.",
    "action": "One of `add`, `edit`, `confirm`, or `remove`.",
    "pump_id": "Existing pump ID. Omit when adding a pump.",
    "expected_step_id": "ID of the step these inputs apply to.",
}


def render_request(route: RouteInfo) -> list[str]:
    rows: list[str] = []
    for key in path_parameters(route.route):
        rows.append(f"| `{key}` | path | string | Yes | {PATH_PARAM_DESCRIPTIONS.get(key, '')} |")
    for key in route.required_query_keys + route.optional_query_keys:
        required = "Yes" if key in route.required_query_keys else "No"
        rows.append(
            f"| `{key}` | query | {QUERY_PARAM_TYPES.get(key, 'string')} | {required} | {QUERY_PARAM_DESCRIPTIONS.get(key, '')} |"
        )

    body = request_body_example(route)
    types = dict(route.body_key_types)
    for key in documented_body_keys(route, route.required_body_keys + route.optional_body_keys):
        required = "Yes" if key in route.required_body_keys else "No"
        if key == "utc_clock_time" and route.function_name == "set_clock_time":
            required = "Leader only"
        rows.append(f"| `{key}` | JSON | {types[key]} | {required} | {BODY_DESCRIPTIONS.get(key, '')} |")

    lines: list[str] = []
    if rows:
        lines.extend(
            [
                "| Parameter | In | Type | Required | Description |",
                "| --------- | -- | ---- | -------- | ----------- |",
                *rows,
            ]
        )
    if body is not None:
        if route.function_name == "set_clock_time":
            lines.extend(
                ["", "Send the timestamp on the leader. Workers sync from the leader without a body."]
            )
        if route.function_name == "update_experiment":
            lines.extend(["", "Include at least one of the listed JSON fields."])
        lines.extend(["", "**Example request body**", "", "```json", json_dumps(body), "```"])
    elif route.function_name == "upload_system_file":
        lines.extend(
            [
                "",
                "Send the file as the `file` field in `multipart/form-data`. The entire request must be under 60 MB.",
            ]
        )
    elif route.function_name in {"import_dot_pioreactor_archive", "import_dot_pioreactor_from_zip"}:
        lines.extend(["", "Send the ZIP file as the `archive` field in `multipart/form-data`."])
    return lines


def request_body_example(route: RouteInfo) -> dict[str, Any] | None:
    if route.method == "GET":
        return None

    for body_type_name in route.body_type_names:
        short_name = body_type_name.rsplit(".", maxsplit=1)[-1]
        if short_name in JSON_BODY_EXAMPLES:
            return JSON_BODY_EXAMPLES[short_name]

    keys = documented_body_keys(route, route.required_body_keys + route.optional_body_keys)
    example = json_example_from_docstring(route.docstring)
    if example is not None and (not keys or set(route.required_body_keys) <= example.keys() <= set(keys)):
        return example
    if not keys:
        return None
    types = dict(route.body_key_types)
    defaults = {"boolean": True, "integer": 1, "number": 1.0, "array": [], "object": {}}
    return {key: KNOWN_BODY_KEY_EXAMPLES.get(key, defaults.get(types[key], f"example_{key}")) for key in keys}


def documented_body_keys(route: RouteInfo, keys: tuple[str, ...]) -> tuple[str, ...]:
    compatibility_only = set()
    for body_type_name in route.body_type_names:
        compatibility_only.update(
            COMPATIBILITY_ONLY_BODY_KEYS.get(body_type_name.rsplit(".", maxsplit=1)[-1], set())
        )
    return tuple(key for key in keys if key not in compatibility_only)


def json_example_from_docstring(docstring: str) -> dict[str, Any] | None:
    # A later paragraph may contain response JSON. Read only the request object.
    marker = re.search(r"(?:JSON (?:request )?body:|```json)\s*(?=\{)", docstring, re.IGNORECASE)
    if not marker:
        return None
    try:
        example, _ = json.JSONDecoder().raw_decode(docstring[marker.end() :])
    except json.JSONDecodeError:
        return None
    if not isinstance(example, dict) or "<" in str(example):
        return None
    return example


def best_static_response_example(route: RouteInfo) -> dict[str, Any]:
    if "body" in route.response or route.response["status"] == 204:
        return route.response
    body = sample_body(route)
    return {**route.response, "body": body} if body is not None else route.response


def sample_body(route: RouteInfo) -> dict[str, Any] | list[dict[str, Any]] | None:
    name = route.function_name
    if is_time_series_route(route):
        return time_series_response_shape_example()
    if name == "get_installed_plugins":
        return [
            {
                "name": "my-example-plugin",
                "version": "0.2.0",
                "description": "Plugin description.",
                "homepage": "https://docs.pioreactor.com",
                "source": "plugins/example_plugin.py",
                "author": "Pioreactor",
            }
        ]
    if name == "get_experiment_job":
        return {
            "job_name": "stirring",
            "job_id": "e12d9312-515f-461b-8fc5-22e336b05cf8",
            "state": "disconnected",
            "settings": {},
        }
    if name in {"get_unit_active", "set_unit_active"}:
        return {"is_active": 1}
    if name in {"list_system_path", "get_unit_system_path"}:
        return {
            "current": "/home/pioreactor/.pioreactor",
            "dirs": ["experiment_profiles", "plugins", "storage"],
            "files": ["config.ini", "unit_config.ini"],
        }
    if route.method == "GET" and "logs" in name:
        return [
            {
                "timestamp": "2026-01-01T00:00:00Z",
                "level": "INFO",
                "message": "Log message.",
                "task": "stirring",
                "pioreactor_unit": "pio01",
                "experiment": "testing_experiment",
            }
        ]
    if name in {
        "create_experiment",
        "update_experiment",
        "get_experiment",
        "get_experiments",
        "get_latest_experiment",
    }:
        experiment = {
            **JSON_BODY_EXAMPLES["CreateExperimentRequest"],
            "created_at": "2026-01-01T00:00:00Z",
            "started_at": "2026-01-01T00:00:00Z",
            "delta_hours": 0,
            "worker_count": 0,
        }
        return [experiment] if name == "get_experiments" else experiment
    if name in {"get_calibrations_by_device", "get_calibration"}:
        calibration = {
            "pioreactor_unit": "pio01",
            "calibration_name": "example_calibration",
            "is_active": True,
        }
        return [calibration] if name == "get_calibrations_by_device" else calibration
    if name == "get_estimator":
        return {"estimator_name": "example_estimator", "is_active": True}
    if name == "upload_system_file":
        return {"message": "File successfully uploaded", "save_path": "/tmp/file.zip"}
    if name == "preview_exportable_dataset":
        return [
            {
                "timestamp": "2026-01-01T00:00:00Z",
                "pioreactor_unit": "pio01",
                "experiment": "testing_experiment",
            }
        ]
    return None


def response_body_note(route: RouteInfo) -> str | None:
    if route.function_name in {"get_task_status", "get_task_result_for_worker"}:
        return "While the task is pending, polling returns `202 Accepted`. A `200 OK` response reports `succeeded` or `failed`."
    if route.function_name in {
        "start_calibration_session",
        "get_calibration_session",
        "abort_calibration_session",
        "abort_calibration_session_route",
    }:
        return "Returns the calibration `session` and its current `step`."
    if route.function_name in {"get_unit_system_path", "list_system_path"}:
        return "Directories return a JSON listing. A file path returns the file contents."
    if route.function_name == "add_worker":
        return "A new worker returns `201 Created` with `added_at`. An existing worker returns `200 OK`."
    if route.function_name in {
        "get_shared_config",
        "get_specific_config_for_pioreactor_unit",
        "get_specific_config",
        "get_experiment_profile",
    }:
        return "_Response body is plain text._"
    if route.function_name == "get_installed_plugin":
        return "_Response body is the plugin Python source as plain text._"
    if "zipped" in route.function_name or (route.method == "GET" and route.route.endswith(".jpg")):
        return "The response contains binary file data."
    return None


def is_time_series_route(route: RouteInfo) -> bool:
    return route.method == "GET" and "/time_series/" in route.route


def time_series_response_shape_example() -> dict[str, Any]:
    return {
        "series": ["pio01", "pio02"],
        "data": [
            [
                {"x": "2026-01-01T00:00:00.000Z", "y": 0.01234},
                {"x": "2026-01-01T00:01:00.000Z", "y": 0.0125},
            ],
            [
                {"x": "2026-01-01T00:00:00.000Z", "y": 0.00987},
                {"x": "2026-01-01T00:01:00.000Z", "y": 0.01001},
            ],
        ],
    }


def build_live_sampler(base_url: str, timeout_seconds: float) -> LiveSampler | None:
    sampler = LiveSampler(base_url=base_url.rstrip("/"), timeout_seconds=timeout_seconds)
    if fetch_json(sampler, "/unit_api/health") is None:
        return None

    latest_experiment = fetch_json(sampler, "/api/experiments/latest")
    if isinstance(latest_experiment, dict) and isinstance(latest_experiment.get("experiment"), str):
        sampler.experiments = [latest_experiment["experiment"]]
    else:
        experiments = fetch_json(sampler, "/api/experiments")
        if isinstance(experiments, list):
            sampler.experiments = [
                row["experiment"]
                for row in experiments
                if isinstance(row, dict) and isinstance(row.get("experiment"), str)
            ]
    return sampler


def live_response_example(route: RouteInfo, sampler: LiveSampler | None) -> dict[str, Any] | None:
    # Some GET handlers start fanout tasks. Generating docs must not queue work.
    if (
        sampler is None
        or route.method != "GET"
        or route.response["status"] == 202
        or should_skip_live_get(route.route)
    ):
        return None
    body = fetch_json(sampler, route_with_examples(route.route, sampler))
    return {"status": 200, "body": shrink_json(body)} if body is not None else None


def fetch_json(sampler: LiveSampler, path: str) -> Any | None:
    try:
        request = urllib.request.Request(sampler.base_url + path, method="GET")
        with urllib.request.urlopen(request, timeout=sampler.timeout_seconds) as response:
            if response.status != 200 or "application/json" not in response.headers.get("Content-Type", ""):
                return None
            return json.loads(response.read().decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def should_skip_live_get(route: str) -> bool:
    skipped_fragments = (
        "zipped",
        "/config/",
        "/camera",
        "/plugins/installed",
        "/workers/discover",
        "/task_results/",
        "/system/path",
        "/system_logs",
        "/logs",
        "/recent_logs",
        "/time_series/",
        "/preview",
    )
    return any(fragment in route for fragment in skipped_fragments)


def route_with_examples(route: str, sampler: LiveSampler) -> str:
    def replace(match: re.Match[str]) -> str:
        name = match.group(1).split(":", maxsplit=1)[-1]
        value = path_param_example(name, sampler)
        return urllib.parse.quote(value, safe="")

    return re.sub(r"<([^>]+)>", replace, route)


def path_param_example(name: str, sampler: LiveSampler) -> str:
    if name == "pioreactor_unit":
        return "localhost"
    if name == "experiment" and sampler.experiments:
        return sampler.experiments[0]
    return PATH_PARAM_EXAMPLES.get(name, f"example_{name}")


def shrink_json(value: Any, depth: int = 0) -> Any:
    if depth >= 6:
        return "<truncated>"
    if isinstance(value, list):
        return [shrink_json(item, depth + 1) for item in value[:3]]
    if isinstance(value, dict):
        items = list(value.items())[:20]
        return {key: shrink_json(item, depth + 1) for key, item in items}
    if isinstance(value, str) and len(value) > 500:
        return value[:500] + "...<truncated>"
    return value


def path_parameters(route: str) -> list[str]:
    params: list[str] = []
    for match in re.finditer(r"<([^>]+)>", route):
        param = match.group(1).split(":", maxsplit=1)[-1]
        params.append(param)
    return params


def flask_route_to_docs_route(route: str) -> str:
    return re.sub(r"<(?:[^:>]+:)?([^>]+)>", r"{\1}", route)


def humanize_function_name(name: str) -> str:
    acronyms = {"led": "LED", "pwm": "PWM", "usb": "USB", "utc": "UTC", "ipv4": "IPv4"}
    name = name.replace("export_exportable_datasets", "export_datasets")
    return " ".join(acronyms.get(word, word.capitalize()) for word in name.removesuffix("_route").split("_"))


def json_dumps(value: Any) -> str:
    return json.dumps(value, indent=2, sort_keys=False)


if __name__ == "__main__":
    sys.exit(main())
