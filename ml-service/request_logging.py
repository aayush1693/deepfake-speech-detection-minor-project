"""Request correlation IDs and one structured JSON log line per request.

The Flask/Werkzeug loggers are deliberately left untouched: they keep writing
their usual access and error messages. This module adds a separate logger that
emits a single JSON object containing only request metadata, so logs can be
correlated across nginx, this service and the Spring backend without leaking
uploaded file contents or provider API keys.
"""

import json
import logging
import os
import time
import uuid
from datetime import datetime, timezone

from flask import current_app, g, has_request_context, request

REQUEST_ID_HEADER = 'X-Request-ID'
REQUEST_LOGGER_NAME = 'ml_service.request'

# Keys present in every JSON log line. Kept in a fixed order for readability.
REQUEST_LOG_FIELDS = (
    'timestamp',
    'level',
    'logger',
    'request_id',
    'method',
    'path',
    'status',
    'duration_ms',
    'remote_addr',
    'model_present',
)

# Marker used to recognise our own handler so repeated create_app() calls do
# not install a second copy.
JSON_HANDLER_MARKER = '_ml_service_json_handler'
_EXTENSION_KEY = 'ml_service_request_logging'

request_logger = logging.getLogger(REQUEST_LOGGER_NAME)


class JsonFormatter(logging.Formatter):
    """Render a log record as a single JSON object with request metadata."""

    def format(self, record):
        payload = {
            'timestamp': datetime.fromtimestamp(record.created, tz=timezone.utc)
            .isoformat(timespec='milliseconds').replace('+00:00', 'Z'),
            'level': record.levelname,
            'logger': record.name,
            'request_id': getattr(record, 'request_id', None),
            'method': getattr(record, 'method', None),
            'path': getattr(record, 'path', None),
            'status': getattr(record, 'status', None),
            'duration_ms': getattr(record, 'duration_ms', None),
            'remote_addr': getattr(record, 'remote_addr', None),
            'model_present': getattr(record, 'model_present', None),
        }
        return json.dumps(payload, default=str)


def setup_request_logging(app):
    """Attach request-ID and JSON logging hooks to *app*, exactly once."""
    if app.extensions.get(_EXTENSION_KEY):
        return

    request_logger.setLevel(logging.INFO)
    if not any(getattr(handler, JSON_HANDLER_MARKER, False)
               for handler in request_logger.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(JsonFormatter())
        setattr(handler, JSON_HANDLER_MARKER, True)
        request_logger.addHandler(handler)

    app.before_request(_begin_request)
    app.after_request(_complete_request)
    app.teardown_request(_log_unfinished_request)
    app.extensions[_EXTENSION_KEY] = True


def _begin_request():
    """Create the correlation ID and remember the values needed at log time."""
    incoming_id = request.headers.get(REQUEST_ID_HEADER)
    g.request_id = incoming_id.strip() if incoming_id and incoming_id.strip() else uuid.uuid4().hex
    g.request_started = time.perf_counter()
    g.response_status = None
    g.request_logged = False
    g.model_present = os.path.exists(current_app.config.get('MODEL_PATH', ''))


def _complete_request(response):
    """Echo the correlation ID and emit the single JSON line for the request."""
    response.headers[REQUEST_ID_HEADER] = g.request_id
    g.response_status = response.status_code
    try:
        _emit_request_log()
    except Exception:  # pragma: no cover - logging must never break a response
        current_app.logger.exception('Failed to emit structured request log')
    finally:
        g.request_logged = True
    return response


def _log_unfinished_request(error=None):
    """Fallback for exceptions that never produced a response."""
    if not g.get('request_logged', False):
        _emit_request_log()


def _emit_request_log():
    """Write one JSON record using values collected during the request."""
    started = g.get('request_started')
    duration_ms = None
    if started is not None:
        duration_ms = round((time.perf_counter() - started) * 1000, 3)

    in_context = has_request_context()
    request_id = g.get('request_id')
    status = g.get('response_status') or 500
    request_logger.info(
        'Request completed: %s %s -> %s (request_id=%s)',
        request.method if in_context else None,
        request.path if in_context else None,
        status,
        request_id,
        extra={
            'request_id': request_id,
            'method': request.method if in_context else None,
            'path': request.path if in_context else None,
            'status': status,
            'duration_ms': duration_ms,
            'remote_addr': request.remote_addr if in_context else None,
            'model_present': g.get('model_present'),
        },
    )
