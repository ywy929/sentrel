"""Logging for every sentrel process: one stderr handler on the ``sentrel`` logger tree.

``log_format`` picks the formatter: ``json`` (the default outside ``local`` and ``test``)
writes each record as one JSON object, ``text`` the familiar one-line form. The request id
and the caller of the HTTP request being served live in a context variable, set by the
API's outermost middleware and the auth dependencies, so every line of a request carries it.
"""

import json
import logging
import math
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, TextIO

from sentrel.settings import Settings

TEXT_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"
HANDLER_NAME = "sentrel.stderr"
_ENVELOPE = (
    "timestamp",
    "severity",
    "logger",
    "message",
    "request_id",
    "exception",
    "stack_info",
)
# Attributes every LogRecord has; anything else on a record came from ``extra``. uvicorn adds
# ``color_message``, the message again with terminal colour codes.
_STANDARD = frozenset(vars(logging.LogRecord("", 0, "", 0, "", None, None))) | {
    "message",
    "asctime",
    "color_message",
}


@dataclass
class RequestContext:
    request_id: str
    principal: str | None = None


_request: ContextVar[RequestContext | None] = ContextVar("sentrel_request", default=None)


@contextmanager
def request_context(request_id: str) -> Iterator[RequestContext]:
    """Bind ``request_id`` for the lines logged inside the block.

    The context is one mutable object, so a principal noted in a copied context (a dependency
    run in a worker thread) is still seen by the access line.
    """
    context = RequestContext(request_id)
    token = _request.set(context)
    try:
        yield context
    finally:
        _request.reset(token)


def note_principal(kind: str, principal_id: object) -> None:
    """Record the caller of the request being served, for its access line."""
    context = _request.get()
    if context is not None:
        context.principal = f"{kind}:{principal_id}"


def _safe_str(value: object) -> str:
    try:
        return str(value)
    except Exception:
        return f"<unprintable {type(value).__name__}>"


def _finite(value: Any) -> Any:
    """``value`` with every NaN and infinity, however deep in lists and dicts, made null."""
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {k: _finite(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_finite(v) for v in value]
    return value


def _free_name(key: str, taken: set[str]) -> str:
    """``extra_<key>``, or ``extra_<key>_2``, ``_3``... when that is taken too."""
    name, n = f"extra_{key}", 2
    while name in taken:
        name, n = f"extra_{key}_{n}", n + 1
    return name


def _message(record: logging.LogRecord) -> str:
    try:
        return record.getMessage()
    except Exception:  # bad %-args: keep the template rather than lose the line
        return _safe_str(record.msg)


class JsonFormatter(logging.Formatter):
    """One JSON object per record: ``timestamp``, ``severity``, ``logger``, ``message``, the
    ``request_id`` when a request is being served, every extra field, ``exception`` and
    ``stack_info``.

    An extra that would overwrite one of those keys is written as ``extra_<key>`` (``_2``,
    ``_3``... if that is taken); a value JSON cannot hold is written as its ``str()``, and NaN
    or infinity as null, so every line is valid JSON. ``format`` never raises.
    """

    def format(self, record: logging.LogRecord) -> str:
        try:
            return self._format(record)
        except Exception as exc:
            return self._fallback(record, exc)

    def _format(self, record: logging.LogRecord) -> str:
        message = _message(record)
        line: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(
                timespec="milliseconds"
            ),
            "severity": record.levelname,
            "logger": record.name,
            "message": message,
        }
        context = _request.get()
        if context is not None:
            line["request_id"] = context.request_id
        if record.exc_info:
            line["exception"] = self.formatException(record.exc_info)
        if record.stack_info:
            line["stack_info"] = self.formatStack(record.stack_info)
        extras = {k: v for k, v in vars(record).items() if k not in _STANDARD}
        if "message" in vars(record) and record.message != message:  # set by hand
            extras = {"message": record.message, **extras}
        taken = set(line) | set(extras)
        for key, value in extras.items():
            if key in _ENVELOPE:
                key = _free_name(key, taken)
                taken.add(key)
            line[key] = _finite(value)
        return json.dumps(line, default=_safe_str, ensure_ascii=False, allow_nan=False)

    def _fallback(self, record: logging.LogRecord, exc: Exception) -> str:
        """The envelope alone, every value a plain string; as a last resort, a text line."""
        try:
            return json.dumps(
                {
                    "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(
                        timespec="milliseconds"
                    ),
                    "severity": _safe_str(record.levelname),
                    "logger": _safe_str(record.name),
                    "message": _message(record),
                    "format_error": type(exc).__name__,
                },
                ensure_ascii=False,
            )
        except Exception:
            return f"{record.levelname} {record.name} <unformattable log record>"


class _Stderr(logging.StreamHandler[TextIO]):
    """Writes to whatever ``sys.stderr`` is at emit time, never to stdout."""

    @property
    def stream(self) -> TextIO:
        return sys.stderr

    @stream.setter
    def stream(self, _: TextIO) -> None:
        pass


def log_format(settings: Settings) -> str:
    if settings.log_format is not None:
        return settings.log_format
    return "text" if settings.env in ("local", "test") else "json"


def configure_logging(settings: Settings) -> None:
    """Give the ``sentrel`` logger tree its one stderr handler, at INFO, with the formatter
    ``settings`` asks for. Safe to call again: the handler is reused and its formatter reset.

    The tree does not propagate, so a handler someone puts on the root logger never repeats
    sentrel's lines in another shape. uvicorn's loggers, aiomqtt's ``mqtt`` logger and
    alembic's get the same handler in place of their own, so their lines take the same format.
    Call this after uvicorn has configured its logging (the API's factory runs after), or run
    uvicorn with ``log_config=None``.
    """
    log = logging.getLogger("sentrel")
    handler = next((h for h in log.handlers if h.get_name() == HANDLER_NAME), None)
    if handler is None:
        handler = _Stderr()
        handler.set_name(HANDLER_NAME)
        log.addHandler(handler)
    handler.setFormatter(
        JsonFormatter() if log_format(settings) == "json" else logging.Formatter(TEXT_FORMAT)
    )
    log.setLevel(logging.INFO)
    log.propagate = False
    # uvicorn.error propagates to uvicorn. uvicorn writes access lines only while its access
    # logger has a handler (hasHandlers), so that one is swapped only if it has its own: with
    # --no-access-log it has none and stays silent; with log_config=None it propagates here.
    uvicorn = logging.getLogger("uvicorn")
    uvicorn.handlers = [handler]
    uvicorn.propagate = False
    if uvicorn.level == logging.NOTSET:  # uvicorn did not configure it (log_config=None)
        uvicorn.setLevel(logging.INFO)
    access = logging.getLogger("uvicorn.access")
    if access.handlers:
        access.handlers = [handler]
    # aiomqtt logs to "mqtt" and sets no handler: its warnings would reach stderr as bare
    # text. Its level is left alone (WARNING through the root), so paho's debug lines stay off.
    mqtt = logging.getLogger("mqtt")
    mqtt.handlers = [handler]
    mqtt.propagate = False
    # alembic logs its progress ("Running upgrade ...") at INFO with no handler of its own; the
    # migrations' env.py loads no logging config, so without this those lines never appear.
    alembic = logging.getLogger("alembic")
    alembic.handlers = [handler]
    alembic.propagate = False
    alembic.setLevel(logging.INFO)
