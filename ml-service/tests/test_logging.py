"""Tests for request correlation IDs and structured JSON request logs."""

import json
import logging

import pytest
from flask import g, jsonify

from app import create_app
from request_logging import (
    JSON_HANDLER_MARKER,
    REQUEST_ID_HEADER,
    REQUEST_LOG_FIELDS,
    JsonFormatter,
    request_logger,
)


class CaptureHandler(logging.Handler):
    """Collect records from the request logger without writing them out."""

    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


@pytest.fixture
def application():
    return create_app({'TESTING': True})


@pytest.fixture
def client(application):
    return application.test_client()


@pytest.fixture
def captured_logs():
    handler = CaptureHandler()
    request_logger.addHandler(handler)
    yield handler
    request_logger.removeHandler(handler)


def json_log_for(record):
    """Serialize a captured record the way the production handler does."""
    return json.loads(JsonFormatter().format(record))


def test_incoming_request_id_is_echoed_and_stored_on_g(application, client):
    @application.route('/api/request-id')
    def request_id_view():
        return jsonify({'request_id': g.request_id})

    response = client.get('/api/request-id', headers={REQUEST_ID_HEADER: 'nginx-trace-42'})

    assert response.status_code == 200
    assert response.headers[REQUEST_ID_HEADER] == 'nginx-trace-42'
    assert response.get_json()['request_id'] == 'nginx-trace-42'


def test_generated_request_id_is_echoed_and_logged(client, caplog):
    with caplog.at_level(logging.INFO, logger=request_logger.name):
        response = client.get('/api/health')

    request_id = response.headers[REQUEST_ID_HEADER]
    assert len(request_id) == 32
    int(request_id, 16)  # a lowercase hex uuid4

    records = [record for record in caplog.records if record.name == request_logger.name]
    assert len(records) == 1
    assert records[0].request_id == request_id


@pytest.mark.parametrize('method,path,expected_status', [
    ('GET', '/api/unknown', 404),
    ('GET', '/api/predict', 405),
    ('GET', '/api/health', 200),
])
def test_request_id_is_on_success_and_error_responses(
    client, captured_logs, method, path, expected_status
):
    response = client.open(path, method=method, headers={REQUEST_ID_HEADER: 'corr-123'})

    assert response.status_code == expected_status
    assert response.headers[REQUEST_ID_HEADER] == 'corr-123'
    assert captured_logs.records[-1].request_id == 'corr-123'
    assert captured_logs.records[-1].status == expected_status


def test_500_error_response_carries_request_id(captured_logs):
    application = create_app({'TESTING': False, 'PROPAGATE_EXCEPTIONS': False})

    @application.route('/api/boom')
    def boom():
        raise RuntimeError('secret failure')

    response = application.test_client().get('/api/boom', headers={REQUEST_ID_HEADER: 'err-500'})

    assert response.status_code == 500
    assert response.headers[REQUEST_ID_HEADER] == 'err-500'
    assert captured_logs.records[-1].status == 500


def test_json_payload_contains_all_required_fields(client, captured_logs):
    response = client.get('/api/predict')  # 405 error
    payload = json_log_for(captured_logs.records[-1])

    assert set(payload) == set(REQUEST_LOG_FIELDS)
    assert payload['request_id'] == response.headers[REQUEST_ID_HEADER]
    assert payload['level'] == 'INFO'
    assert payload['logger'] == request_logger.name
    assert payload['method'] == 'GET'
    assert payload['path'] == '/api/predict'
    assert payload['status'] == 405
    assert payload['remote_addr'] == '127.0.0.1'
    assert isinstance(payload['duration_ms'], (int, float))
    assert isinstance(payload['model_present'], bool)
    assert isinstance(payload['timestamp'], str) and 'T' in payload['timestamp']


def test_exactly_one_json_record_per_request(client, captured_logs):
    client.get('/api/health')
    client.get('/api/unknown')

    assert len(captured_logs.records) == 2


def test_repeated_create_app_does_not_duplicate_handlers_or_hooks(client, captured_logs):
    first = create_app({'TESTING': True})
    second = create_app({'TESTING': True})

    handlers = [h for h in request_logger.handlers if getattr(h, JSON_HANDLER_MARKER, False)]
    assert len(handlers) == 1
    assert len(second.logger.handlers) == len(first.logger.handlers)

    captured_logs.records.clear()
    second.test_client().get('/api/health')
    assert len(captured_logs.records) == 1


def test_json_log_does_not_leak_file_contents_or_api_keys(captured_logs):
    application = create_app({
        'TESTING': False,
        'PROPAGATE_EXCEPTIONS': False,
        'TRANSCRIBE_API_TOKEN': 'provider-api-key-12345',
    })

    @application.route('/api/boom')
    def boom():
        raise RuntimeError('secret /srv/private/weights.h5')

    application.test_client().get('/api/boom')
    line = JsonFormatter().format(captured_logs.records[-1])

    assert 'provider-api-key-12345' not in line
    assert '/srv/private' not in line
    assert 'secret' not in line
    assert set(json.loads(line)) == set(REQUEST_LOG_FIELDS)
