"""Logging for every sentrel process: one stderr handler on the ``sentrel`` logger tree.

``log_format`` picks the formatter: ``json`` (the default outside ``local`` and ``test``)
writes each record as one JSON object, ``text`` the familiar one-line form. The request id
and the caller of the HTTP request being served live in a context variable, set by the
API's outermost middleware and the auth dependencies, so every line of a request carries it.
"""

import json
import logging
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
_ENVELOPE = ("timestamp", "severity", "logger", "message", "request_id", "exception")
# Attributes every LogRecord has; anything else on a record came from ``extra``.
_STANDARD = frozenset(vars(logging.LogRecord("", 0, "", 0, "", None, None))) | {
    "message",
    "asctime",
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


def _message(record: logging.LogRecord) -> str:
    try:
        return record.getMessage()
    except Exception:  # bad %-args: keep the template rather than lose the line
        return _safe_str(record.msg)


class JsonFormatter(logging.Formatter):
    """One JSON object per record: ``timestamp``, ``severity``, ``logger``, ``message``, the
    ``request_id`` when a request is being served, every extra field, and ``exception``.

    An extra that would overwrite one of those keys is written as ``extra_<key>``; a value JSON
    cannot hold is written as its ``str()``. ``format`` never raises.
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
        for key, value in vars(record).items():
            if key == "message" and value != message:  # set by hand, not by a formatter
                line["extra_message"] = value
            elif key not in _STANDARD:
                line[f"extra_{key}" if key in _ENVELOPE else key] = value
        if record.exc_info:
            line["exception"] = self.formatException(record.exc_info)
        return json.dumps(line, default=_safe_str, ensure_ascii=False)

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
    sentrel's lines in another shape.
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
