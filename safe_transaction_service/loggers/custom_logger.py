# SPDX-License-Identifier: FSL-1.1-MIT
import json
import logging
import time
import traceback
from dataclasses import asdict, dataclass

from celery._state import get_current_task
from celery.app.log import TaskFormatter

from safe_transaction_service.utils.request_context import get_safe_req_id


@dataclass()
class HttpRequestLog:
    url: str
    urlReplaced: str
    method: str
    timestamp: int
    body: str | None = None


@dataclass
class HttpResponseLog:
    status: int
    endTime: int
    totalTime: int
    errorMessage: str | None = None


@dataclass
class ErrorInfo:
    function: str
    line: int
    exceptionInfo: str | None = None


@dataclass
class TaskInfo:
    name: str
    id: str
    args: tuple | None = None
    kwargs: dict | None = None


@dataclass
class ContextMessageLog:
    session: str | None = None
    httpRequest: HttpRequestLog | None = None
    httpResponse: HttpResponseLog | None = None
    errorInfo: ErrorInfo | None = None
    taskInfo: TaskInfo | None = None
    extraData: dict | None = None
    requestId: str | None = None


@dataclass
class JsonLog:
    level: str
    timestamp: int
    context: str
    message: str
    lineno: int
    contextMessage: ContextMessageLog | None = None
    # Datadog reads dd.trace_id and dd.span_id to link the log to its APM trace
    dd: dict[str, str] | None = None

    def _remove_null_values_from_log(self, json_log: dict):
        """Delete keys with the value ``None`` in a dictionary, recursively."""
        for key, value in list(json_log.items()):
            if value is None:
                del json_log[key]
            elif isinstance(value, dict):
                self._remove_null_values_from_log(value)
        return json_log

    def to_json(self):
        return json.dumps(self._remove_null_values_from_log(asdict(self)))


def get_milliseconds_now():
    return int(time.time() * 1000)


def http_request_log(
    request, timestamp: int | None = None, log_data: bool = False
) -> HttpRequestLog:
    """Generate httpRequestLog from provided request."""
    route = request.resolver_match.route if request.resolver_match else request.path
    return HttpRequestLog(
        url=str(route),
        urlReplaced=request.path,
        method=request.method,
        timestamp=timestamp or get_milliseconds_now(),
        body=request.data if log_data else None,
    )


DATADOG_SERVICE_FIELDS = ("service", "version", "env")
DATADOG_TRACE_FIELDS = ("trace_id", "span_id", *DATADOG_SERVICE_FIELDS)


def get_datadog_trace_fields(record: logging.LogRecord) -> dict[str, str] | None:
    """
    Return the dd.* attributes ddtrace adds to the record, or None without ddtrace.

    Outside a span ddtrace sets trace_id and span_id to "0", so they are left out.
    Empty values are left out too, and None is returned when all are empty.
    ddtrace sets version and env to "" when DD_VERSION and DD_ENV are not set.

    :param record: log record, carrying `dd.*` attributes when ddtrace is running
    :return: the Datadog trace fields, or `None` without ddtrace or when all are empty
    """
    if not hasattr(record, "dd.trace_id"):
        return None
    is_inside_span = getattr(record, "dd.trace_id") != "0"
    fields = DATADOG_TRACE_FIELDS if is_inside_span else DATADOG_SERVICE_FIELDS
    trace_fields = {
        field: value
        for field in fields
        if (value := getattr(record, f"dd.{field}", ""))
    }
    return trace_fields or None


class SafeJsonFormatter(logging.Formatter):
    """
    Json formatter with following schema.

    {
        level: str,
        timestamp: Datetime,
        context: str,
        message: str,
        contextMessage: <contextMessage>
    }
    """

    def format(self, record) -> str:
        """Format logging record as json string."""
        if record.levelno >= logging.ERROR or record.exc_info:
            exception_info: str | None = None
            # Check if the error contains exception data
            if record.exc_info:
                exc_type, exc_value, exc_tb = record.exc_info
                exception_info = "".join(
                    traceback.format_exception(exc_type, exc_value, exc_tb)
                )

            record.error_detail = ErrorInfo(
                function=record.funcName,
                line=record.lineno,
                exceptionInfo=exception_info,
            )

        # Generate context_message
        context_message = ContextMessageLog(
            session=getattr(record, "session", None),
            httpRequest=getattr(record, "http_request", None),
            httpResponse=getattr(record, "http_response", None),
            errorInfo=getattr(record, "error_detail", None),
            taskInfo=getattr(record, "task_detail", None),
            extraData=getattr(record, "extra_data", None),
            requestId=get_safe_req_id(),
        )

        json_log = JsonLog(
            level=record.levelname,
            timestamp=int(record.created * 1000),
            context=f"{record.module}.{record.funcName}",
            message=record.getMessage(),
            contextMessage=context_message,
            lineno=record.lineno,
            dd=get_datadog_trace_fields(record),
        )

        return json_log.to_json()


class PatchedCeleryFormatter(SafeJsonFormatter):  # pragma: no cover
    def format(self, record):
        task = get_current_task()
        if task and task.request:
            # For gevent pool, task_id will be something like `7ab44cb4-aacf-444e-bc20-4cbaa2a7b082`. For logs
            # is better to get it short
            task_id = task.request.id[:8] if task.request.id else task.request.id
            # Task name usually has all the package, better cut the first part for logging
            task_name = task.name.split(".")[-1] if task.name else task.name
            task_detail = TaskInfo(
                id=task_id,
                name=task_name,
                args=task.request.args,
                kwargs=task.request.kwargs,
            )
            record.__dict__.update(task_detail=task_detail)
        return super().format(record)


class IgnoreSucceededNone(logging.Filter):
    """
    Ignore Celery messages for tasks that return ``None``.

    For example:
    ```
        Task safe_transaction_service.history.tasks.index_internal_txs_task[89ad3c46-aeb3-48a1-bd6f-2f3684323ca8]
        succeeded in 1.0970600529108196s: None
    ```
    They are usually emitted when a redis lock is active
    """

    def filter(self, rec: logging.LogRecord):
        message = rec.getMessage()
        return not ("Task" in message and "succeeded" in message and "None" in message)


class PatchedCeleryFormatterOriginal(TaskFormatter):  # pragma: no cover
    """
    Patched to work as an standard logging formatter.

    Basic version
    """

    def __init__(self, fmt=None, datefmt=None, style="%"):
        super().__init__(fmt=fmt, use_color=True)
