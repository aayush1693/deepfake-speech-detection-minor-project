"""Tests for serving generated spectrogram images over HTTP."""

import base64
import io
import wave

import pytest

import app as app_module
from app import create_app

PNG_BYTES = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='
)
VALID_FILENAME = 'spectrogram_0123456789abcdef0123456789abcdef.png'


def make_wav_bytes(sample_rate=8000, duration=0.05):
    """Return a small, valid mono 16-bit PCM WAV file as bytes."""
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(b'\x00\x00' * int(sample_rate * duration))
    return buffer.getvalue()


@pytest.fixture
def client(tmp_path):
    return create_app({
        'TESTING': True,
        'UPLOAD_FOLDER': str(tmp_path),
    }).test_client()


@pytest.fixture
def spectrogram_file(tmp_path):
    directory = tmp_path / 'spectrograms'
    directory.mkdir()
    path = directory / VALID_FILENAME
    path.write_bytes(PNG_BYTES)
    return path


def test_serves_generated_spectrogram(client, spectrogram_file):
    response = client.get(f'/api/spectrograms/{spectrogram_file.name}')

    assert response.status_code == 200
    assert response.mimetype == 'image/png'
    assert response.headers['Content-Type'] == 'image/png'
    assert response.headers['Cache-Control'] == 'public, max-age=3600, immutable'
    assert response.data == PNG_BYTES


@pytest.mark.parametrize(
    'filename',
    [
        '../secret.png',
        '..%2Fsecret.png',
        '%2e%2e%2fsecret.png',
        '..%5Csecret.png',
        'subdir/secret.png',
        'subdir%2Fsecret.png',
        '..%252Fsecret.png',
        '%2Fetc%2Fpasswd',
        'spectrogram.png/../../secret.png',
    ],
)
def test_traversal_attempts_return_json_404(client, tmp_path, filename):
    (tmp_path / 'secret.png').write_bytes(PNG_BYTES)

    response = client.get(f'/api/spectrograms/{filename}')

    assert response.status_code == 404
    assert response.is_json
    assert response.get_json()['code'] == 'NOT_FOUND'


def test_files_outside_spectrogram_directory_are_not_served(client, tmp_path):
    (tmp_path / 'secret.png').write_bytes(PNG_BYTES)

    response = client.get('/api/spectrograms/secret.png')

    assert response.status_code == 404
    assert response.is_json
    assert response.get_json()['code'] == 'NOT_FOUND'


def test_missing_spectrogram_returns_json_404(client):
    response = client.get(f'/api/spectrograms/{VALID_FILENAME}')

    assert response.status_code == 404
    assert response.is_json
    assert response.get_json()['code'] == 'NOT_FOUND'


@pytest.mark.parametrize('path', ['/api/spectrograms', '/api/spectrograms/'])
def test_missing_filename_returns_json_404(client, path):
    response = client.get(path)

    assert response.status_code == 404
    assert response.is_json
    assert response.get_json()['code'] == 'NOT_FOUND'


def test_predict_returns_url_and_keeps_legacy_spectrogram_path(tmp_path, monkeypatch):
    spectrogram_dir = tmp_path / 'spectrograms'
    spectrogram_dir.mkdir()
    image_path = spectrogram_dir / VALID_FILENAME
    image_path.write_bytes(PNG_BYTES)

    monkeypatch.setattr(
        app_module,
        'predict_audio',
        lambda path: ('Real', 0.91, str(image_path)),
    )
    monkeypatch.setattr(app_module, 'validate_audio_signal', lambda *args, **kwargs: None)
    monkeypatch.setattr(app_module, 'allowed_audio_content', lambda *args, **kwargs: True)

    application = create_app({'TESTING': True, 'UPLOAD_FOLDER': str(tmp_path)})
    client = application.test_client()

    response = client.post(
        '/api/predict',
        data={'file': (io.BytesIO(make_wav_bytes()), 'clip.wav')},
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload['spectrogram'] == str(image_path)
    assert payload['spectrogram_url'] == f'/api/spectrograms/{VALID_FILENAME}'
    assert client.get(payload['spectrogram_url']).status_code == 200
