# API reference

Base URL in development: `http://localhost:5000`

All request bodies are `multipart/form-data`.

Every error response keeps the original HTTP status code and uses the same JSON envelope:

```json
{
  "error": "Human readable description",
  "code": "MACHINE_CODE"
}
```

`code` is stable for clients to branch on. The possible values are `BAD_REQUEST`,
`INVALID_AUDIO_CONTENT`, `AUDIO_TOO_SHORT`, `AUDIO_TOO_LONG`, `AUDIO_SILENT`, `NOT_FOUND`,
`METHOD_NOT_ALLOWED`, `PAYLOAD_TOO_LARGE`, `UNSUPPORTED_MEDIA_TYPE`, `INTERNAL_SERVER_ERROR`, and
`SERVICE_UNAVAILABLE`.

---

## Request correlation (`X-Request-ID`)

Clients may send an `X-Request-ID` request header to correlate a call across nginx, this
service, and the Spring backend:

```
X-Request-ID: 4bf8d4c2e5a14d3b9f0c1a2b3c4d5e6f
```

The value is echoed back unchanged. If the header is absent (or blank), the service generates a
32-character lowercase hex `uuid4()` value instead. Every response carries the `X-Request-ID`
header, including JSON errors (4xx/5xx) and binary spectrogram responses, so callers can always
log the same identifier.

The service emits one structured JSON log line per request containing `timestamp`, `level`,
`logger`, `request_id`, `method`, `path`, `status`, `duration_ms`, `remote_addr`, and
`model_present`. Only request metadata is logged: file contents and provider API keys are never
written to the logs. Existing Flask/Werkzeug access and error logs are unchanged.

---

## GET /api/health

Liveness probe. Does not load the model, so it is cheap to poll.

**200**

```json
{
  "status": "UP",
  "service": "Deepfake Speech Detection ML Service",
  "model_present": true,
  "model_checksum_ok": null
}
```

`model_present` is `false` when `MODEL_PATH` does not exist on disk. This endpoint never loads the
model, so it stays cheap even while weights are missing or being downloaded.

`model_checksum_ok` is `null` when no `MODEL_SHA256` is configured. Otherwise it is `true` when the
file's SHA-256 matches the configured digest, and `false` when the digest differs or the file is
missing. Hashing streams the file in 1 MB chunks; no model load is triggered.

---

## GET /api/model

Report model metadata without loading the weights.

**200**

```json
{
  "model_path": "deepfake_audio_detection_model.h5",
  "model_present": true,
  "model_loaded": false,
  "model_checksum_ok": null
}
```

`model_loaded` becomes `true` only after a successful load (via `/api/warmup` or a prediction).
`model_checksum_ok` follows the same rules as on `/api/health`.

---

## POST /api/warmup

Load the Keras model (if it is not loaded already) and run one prediction on a zeros tensor of shape
`(1, 128, 128, 3)`, so the first real prediction does not pay the model load latency. Repeated calls
reuse the cached model but do run the dummy prediction again.

This endpoint is **currently unauthenticated**. Once the optional API key for `POST /api/predict`
lands, `/api/warmup` will accept the same key; clients should not rely on it remaining open.

**200**

```json
{
  "loaded": true
}
```

**503** — weights missing:

```json
{
  "error": "Model not found at deepfake_audio_detection_model.h5",
  "code": "SERVICE_UNAVAILABLE"
}
```

**503** — `MODEL_SHA256` is configured and the file digest differs:

```json
{
  "error": "Model checksum mismatch for deepfake_audio_detection_model.h5: expected <digest>, got <digest>",
  "code": "SERVICE_UNAVAILABLE"
}
```

The checksum is verified before `load_model()` is called, so a corrupt weights file never reaches
TensorFlow. Configure the digest with `sha256sum deepfake_audio_detection_model.h5` (or
`shasum -a 256` on macOS).

Set `WARMUP_ON_START=true` to perform the same warm-up automatically during startup, before the
service accepts traffic. Warm-up only runs when the weights file exists; if it fails for any other
reason the service logs a warning and keeps running, retrying the load on the first prediction.

---

## POST /api/predict

Classify a single audio clip.

| Field | Type | Required | Notes |
|-------|------|----------|-------|
| `file` | file | yes | `wav`, `mp3`, `flac`, `ogg`, `m4a`, `webm` |

**200**

```json
{
  "classification": "Real",
  "confidence": 0.8732,
  "spectrogram": "uploads/spectrograms/spectrogram_5f1d9c.png",
  "spectrogram_url": "/api/spectrograms/spectrogram_5f1d9c.png"
}
```

`confidence` is the raw model output for the positive (real) class, rounded to four decimals.
`classification` is `Real` when `confidence > 0.5`, otherwise `Fake`.

`spectrogram_url` is the relative URL of the generated image (see
[`GET /api/spectrograms/<filename>`](#get-apispectrogramsfilename)). The `spectrogram` field
still contains the local filesystem path for backwards compatibility, but it is **deprecated**
and will be removed in a future release; new clients should use `spectrogram_url`.

**400** — no file, empty filename, or unsupported extension:

```json
{
  "error": "Unsupported audio format",
  "code": "BAD_REQUEST",
  "allowed": ["flac", "m4a", "mp3", "ogg", "wav", "webm"]
}
```

A missing file returns `{ "error": "No file provided", "code": "BAD_REQUEST" }`, and an empty
filename returns `{ "error": "No file selected", "code": "BAD_REQUEST" }`.

A file whose content is not a supported audio container returns:

```json
{
  "error": "File content is not a supported audio format",
  "code": "INVALID_AUDIO_CONTENT"
}
```

**422** — audio is too short, too long, or silent. The signal is loaded as mono at 16 kHz and
checked before the model runs:

```json
{
  "error": "Audio is too short: minimum duration is 0.5 seconds",
  "code": "AUDIO_TOO_SHORT"
}
```

The possible codes are `AUDIO_TOO_SHORT`, `AUDIO_TOO_LONG`, and `AUDIO_SILENT`.

**413** — payload larger than `MAX_UPLOAD_BYTES` (20 MB default):

```json
{
  "error": "Payload too large: upload exceeds MAX_UPLOAD_BYTES (20971520 bytes)",
  "code": "PAYLOAD_TOO_LARGE"
}
```

**415** — request body is not `multipart/form-data`:

```json
{
  "error": "Unsupported media type: expected multipart/form-data",
  "code": "UNSUPPORTED_MEDIA_TYPE"
}
```

**503** — weights missing, or the configured `MODEL_SHA256` does not match the file digest:

```json
{
  "error": "Model not found at deepfake_audio_detection_model.h5",
  "code": "SERVICE_UNAVAILABLE"
}
```

A checksum failure uses the same envelope and includes both the expected and actual digests in
`error`. The uploaded file is deleted after inference, whether or not prediction succeeds.

---

## GET /api/spectrograms/<filename>

Serve a generated spectrogram PNG from `UPLOAD_FOLDER/spectrograms`. Only plain filenames
matching the generated `spectrogram_<id>.png` pattern are accepted; path separators and
traversal attempts are rejected, and files elsewhere under `UPLOAD_FOLDER` are never exposed.

**200** — the image bytes, with `Content-Type: image/png` and
`Cache-Control: public, max-age=3600, immutable`.

**404** — the file does not exist or the filename is invalid:

```json
{
  "error": "Resource not found",
  "code": "NOT_FOUND"
}
```

---

## POST /transcribe

Optional speech-to-text passthrough. Returns **503** unless both `TRANSCRIBE_API_URL` and
`TRANSCRIBE_API_TOKEN` are set.

**200**

```json
{ "transcription": "..." }
```

---

## Backend (Spring Boot, port 8080)

| Method | Path | Description |
|--------|------|-------------|
| `PUT` | `/manage-account/username` | Change the authenticated user's username |
| `PUT` | `/manage-account/password` | Change the authenticated user's password |
| `POST` | `/manage-account/profile-picture` | Upload a profile picture |

These endpoints require an authenticated session; the username is taken from
`Authentication#getName()` rather than the request body.

## Limits

| Setting | Default | Environment variable |
|---------|---------|----------------------|
| Max upload | 20 MB | `MAX_UPLOAD_BYTES` |
| Minimum duration | 0.5 s | `MIN_AUDIO_SECONDS` |
| Maximum duration | 30 s | `MAX_AUDIO_SECONDS` |
| Minimum RMS | `1e-4` | `MIN_RMS` |
| Sample rate | 16 kHz | — (fixed) |
| Model input | 128 × 128 × 3 | — (fixed) |
| Model warm-up on start | false | `WARMUP_ON_START` |
| Expected model SHA-256 | empty (disabled) | `MODEL_SHA256` |
