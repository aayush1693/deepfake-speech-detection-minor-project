"""Tests for SHA-256 verification of the weights artifact.

The checksum helpers are streaming and dependency-free; model loading is
faked so these tests never import TensorFlow or librosa.
"""

import hashlib
import wave

import pytest

import app as app_module
from app import create_app
from validators import compute_model_checksum, verify_model_checksum


@pytest.fixture(autouse=True)
def reset_model_cache(monkeypatch):
    """Every test starts with an empty lazy singleton."""
    monkeypatch.setattr(app_module, '_model', None)


def write_weights(path, data=b'weights bytes'):
    path.write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def test_compute_model_checksum_reads_in_chunks(tmp_path):
    data = b'a' * 100
    path = tmp_path / 'weights.h5'
    path.write_bytes(data)

    assert compute_model_checksum(path, chunk_size=8) == hashlib.sha256(data).hexdigest()


def test_verify_model_checksum_accepts_matching_digest(tmp_path):
    path = tmp_path / 'weights.h5'
    expected = write_weights(path, b'correct weights')

    assert verify_model_checksum(str(path), expected) is True
    # Digests are compared case-insensitively and tolerate surrounding spaces.
    assert verify_model_checksum(str(path), f'  {expected.upper()}  ') is True


def test_verify_model_checksum_rejects_mismatched_digest(tmp_path):
    path = tmp_path / 'weights.h5'
    write_weights(path, b'correct weights')

    assert verify_model_checksum(str(path), '0' * 64) is False


def test_empty_expected_digest_skips_verification(tmp_path):
    path = tmp_path / 'weights.h5'
    write_weights(path, b'anything')

    assert verify_model_checksum(str(path), '') is True
    assert verify_model_checksum(str(path), None) is True


def test_get_model_verifies_before_loading(tmp_path, monkeypatch):
    path = tmp_path / 'weights.h5'
    expected = write_weights(path)
    monkeypatch.setattr(app_module.config, 'MODEL_PATH', str(path))
    monkeypatch.setattr(app_module.config, 'MODEL_SHA256', expected)
    loaded = []
    monkeypatch.setattr(
        app_module, 'load_model_from_disk', lambda model_path: loaded.append(model_path) or 'model'
    )

    assert app_module.get_model() == 'model'
    assert loaded == [str(path)]


def test_get_model_raises_with_digests_and_does_not_load_on_mismatch(tmp_path, monkeypatch):
    path = tmp_path / 'weights.h5'
    actual = write_weights(path, b'the real weights')
    expected = 'f' * 64
    loaded = []
    monkeypatch.setattr(app_module, 'load_model_from_disk', lambda model_path: loaded.append(model_path))

    application = create_app({
        'TESTING': True,
        'MODEL_PATH': str(path),
        'MODEL_SHA256': expected,
    })

    with application.app_context(), pytest.raises(RuntimeError) as excinfo:
        app_module.get_model()

    message = str(excinfo.value)
    assert 'checksum' in message.lower()
    assert expected in message
    assert actual in message
    assert loaded == []


def test_endpoints_report_null_checksum_when_not_configured(tmp_path):
    path = tmp_path / 'weights.h5'
    write_weights(path)
    client = create_app({'TESTING': True, 'MODEL_PATH': str(path)}).test_client()

    assert client.get('/api/health').get_json()['model_checksum_ok'] is None
    assert client.get('/api/model').get_json()['model_checksum_ok'] is None


def test_endpoints_report_checksum_state(tmp_path):
    path = tmp_path / 'weights.h5'
    expected = write_weights(path)
    client = create_app({
        'TESTING': True,
        'MODEL_PATH': str(path),
        'MODEL_SHA256': expected,
    }).test_client()

    for endpoint in ('/api/health', '/api/model'):
        assert client.get(endpoint).get_json()['model_checksum_ok'] is True

    path.write_bytes(b'corrupted weights')
    for endpoint in ('/api/health', '/api/model'):
        assert client.get(endpoint).get_json()['model_checksum_ok'] is False


def test_endpoints_report_missing_file_as_checksum_failure(tmp_path):
    client = create_app({
        'TESTING': True,
        'MODEL_PATH': str(tmp_path / 'missing.h5'),
        'MODEL_SHA256': 'a' * 64,
    }).test_client()

    assert client.get('/api/health').get_json()['model_checksum_ok'] is False
    assert client.get('/api/model').get_json()['model_checksum_ok'] is False


def test_predict_maps_checksum_mismatch_to_503(tmp_path, monkeypatch):
    path = tmp_path / 'weights.h5'
    write_weights(path)
    expected = 'b' * 64
    application = create_app({
        'TESTING': True,
        'MODEL_PATH': str(path),
        'MODEL_SHA256': expected,
        'UPLOAD_FOLDER': str(tmp_path / 'uploads'),
    })

    wav_path = tmp_path / 'clip.wav'
    with wave.open(str(wav_path), 'wb') as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(b'\x00\x00' * 16000)

    monkeypatch.setattr(app_module, 'validate_audio_signal', lambda *args, **kwargs: None)

    def fake_predict_audio(audio_path):
        app_module.get_model()  # Raises RuntimeError for the bad digest.
        return 'Real', 0.5, 'spectrogram.png'

    monkeypatch.setattr(app_module, 'predict_audio', fake_predict_audio)

    with open(wav_path, 'rb') as handle:
        response = application.test_client().post(
            '/api/predict',
            data={'file': (handle, 'clip.wav')},
            content_type='multipart/form-data',
        )

    assert response.status_code == 503
    payload = response.get_json()
    assert payload['code'] == 'SERVICE_UNAVAILABLE'
    assert 'checksum' in payload['error'].lower()
    assert expected in payload['error']
