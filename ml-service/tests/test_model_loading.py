"""Tests for thread-safe lazy loading and eager warm-up of the Keras model.

The fake loader makes these tests independent of TensorFlow: importing the app
must stay cheap, and only the code under test decides when a load happens.
"""

import logging
import threading
import time

import pytest

import app as app_module
from app import create_app


@pytest.fixture(autouse=True)
def reset_model_cache(monkeypatch):
    """Every test starts with an empty lazy singleton."""
    monkeypatch.setattr(app_module, '_model', None)


@pytest.fixture
def weights_path(tmp_path, monkeypatch):
    path = tmp_path / 'weights.h5'
    path.touch()
    monkeypatch.setattr(app_module.config, 'MODEL_PATH', str(path))
    return str(path)


class FakeModel:
    """Minimal stand-in for a loaded Keras model."""

    def __init__(self):
        self.predictions = []

    def predict(self, tensor):
        self.predictions.append(tensor)
        return [[0.5]]


class CountingLoader:
    """Fake loader that counts calls and overlaps concurrent callers."""

    def __init__(self, model):
        self.model = model
        self.calls = 0
        self._lock = threading.Lock()

    def __call__(self, model_path):
        with self._lock:
            self.calls += 1
        time.sleep(0.02)  # widen the race window for double-checked locking
        return self.model


def test_concurrent_get_model_loads_once(weights_path, monkeypatch):
    model = FakeModel()
    loader = CountingLoader(model)
    monkeypatch.setattr(app_module, 'load_model_from_disk', loader)

    barrier = threading.Barrier(2)
    results = [None, None]
    errors = []

    def load(index):
        try:
            barrier.wait()
            results[index] = app_module.get_model()
        except Exception as exc:  # pragma: no cover - surfaced by the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=load, args=(index,)) for index in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors
    assert loader.calls == 1
    assert results[0] is model
    assert results[1] is model
    assert app_module.get_model() is model


def test_warmup_input_is_zeros_with_expected_shape():
    tensor = app_module.warmup_input()

    assert tuple(tensor.shape) == (1, 128, 128, 3)
    assert not tensor.any()


def test_warmup_on_start_runs_one_prediction(weights_path, monkeypatch):
    model = FakeModel()
    monkeypatch.setattr(app_module, 'load_model_from_disk', lambda path: model)
    sentinel = object()
    monkeypatch.setattr(app_module, 'warmup_input', lambda: sentinel)

    application = create_app({'WARMUP_ON_START': True, 'MODEL_PATH': weights_path})

    assert model.predictions == [sentinel]
    assert app_module.get_model() is model
    assert application.test_client().get('/api/health').status_code == 200


def test_loader_failure_during_startup_warmup_does_not_raise(weights_path, monkeypatch, caplog):
    def fail(path):
        raise RuntimeError('corrupted weights')

    monkeypatch.setattr(app_module, 'load_model_from_disk', fail)

    with caplog.at_level(logging.WARNING):
        application = create_app({'WARMUP_ON_START': True, 'MODEL_PATH': weights_path})

    assert app_module._model is None
    assert 'warm-up failed' in caplog.text.lower()
    assert application.test_client().get('/api/health').get_json()['status'] == 'UP'


def test_prediction_failure_during_startup_warmup_does_not_raise(
    weights_path, monkeypatch, caplog
):
    class BrokenModel:
        def predict(self, tensor):
            raise ValueError('cannot run dummy prediction')

    monkeypatch.setattr(app_module, 'load_model_from_disk', lambda path: BrokenModel())
    monkeypatch.setattr(app_module, 'warmup_input', lambda: object())

    with caplog.at_level(logging.WARNING):
        application = create_app({'WARMUP_ON_START': True, 'MODEL_PATH': weights_path})

    assert 'warm-up failed' in caplog.text.lower()
    assert application.test_client().get('/api/health').status_code == 200


def test_warmup_endpoint_returns_503_when_weights_are_missing(tmp_path):
    application = create_app({
        'TESTING': True,
        'MODEL_PATH': str(tmp_path / 'missing.h5'),
    })

    response = application.test_client().post('/api/warmup')

    assert response.status_code == 503
    payload = response.get_json()
    assert payload['code'] == 'SERVICE_UNAVAILABLE'
    assert 'Model not found' in payload['error']


def test_warmup_endpoint_loads_once_and_reports_loaded(weights_path, monkeypatch):
    model = FakeModel()
    loader = CountingLoader(model)
    monkeypatch.setattr(app_module, 'load_model_from_disk', loader)
    monkeypatch.setattr(app_module, 'warmup_input', lambda: 'zeros')

    client = create_app({'TESTING': True, 'MODEL_PATH': weights_path}).test_client()

    first = client.post('/api/warmup')
    second = client.post('/api/warmup')

    assert first.status_code == 200
    assert first.get_json() == {'loaded': True}
    assert second.status_code == 200
    assert second.get_json() == {'loaded': True}
    assert loader.calls == 1
    assert model.predictions == ['zeros', 'zeros']


def test_health_never_loads_the_model(weights_path, monkeypatch):
    def fail(path):
        raise AssertionError('health check must not trigger a model load')

    monkeypatch.setattr(app_module, 'load_model_from_disk', fail)
    client = create_app({'TESTING': True, 'MODEL_PATH': weights_path}).test_client()

    response = client.get('/api/health')

    assert response.get_json()['model_present'] is True
    assert app_module._model is None
