"""Flow Agent — Configuration.

Use the project selected when starting Flow Agent.
"""

import os
import shutil
import sys

# ─── Paths ───────────────────────────────────────────────────

if getattr(sys, 'frozen', False):
    ROOT_DIR = os.path.dirname(sys.executable)
else:
    ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Load user settings from .env. Legacy config.env remains supported so older
# installations continue to work after upgrading.
# Uses setdefault so a real environment variable (shell / launchd) wins over
# the file — matching the MCP server's loader.
def _load_env_file(path):
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" in line:
                key, val = line.split("=", 1)
                os.environ.setdefault(key.strip(), val.strip().strip("'\""))

_load_env_file(os.path.join(ROOT_DIR, ".env"))
_load_env_file(os.path.join(ROOT_DIR, "config.env"))


def _flow_binary_dir() -> str:
    """Locate the directory containing the user-facing ``flow`` executable."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))

    argv0 = sys.argv[0] if sys.argv else ""
    executable_name = os.path.splitext(os.path.basename(argv0))[0].lower()
    if executable_name == "flow":
        resolved = shutil.which(argv0) if not os.path.dirname(argv0) else argv0
        if resolved:
            return os.path.dirname(os.path.abspath(resolved))
    # Source/module execution: main.py is the development equivalent of the
    # installed binary, so outputs remain beside the checkout instead of cwd.
    return ROOT_DIR


BINARY_DIR = _flow_binary_dir()
_output_override = os.environ.get("FLOW_OUTPUT_DIR") or os.environ.get("OUTPUT_DIR")
OUTPUT_DIR = os.path.abspath(os.path.expanduser(
    _output_override or os.path.join(BINARY_DIR, "output")
))
os.makedirs(OUTPUT_DIR, exist_ok=True)

# Generated history and uploaded media-ID cache share one durable registry.
# ``MEDIA_ID_FILE`` remains an alias for compatibility; it can never point at
# a separate media-ids.json file.
HISTORY_FILE = os.path.abspath(os.path.expanduser(
    os.environ.get("FLOW_HISTORY_FILE", os.path.join(OUTPUT_DIR, "history.json"))
))
MEDIA_ID_FILE = HISTORY_FILE
# This path is read-only and used solely for one-time migration.  New code
# never creates or appends to media-id.js.
LEGACY_MEDIA_ID_FILE = os.path.join(ROOT_DIR, "media-id.js")
LEGACY_MEDIA_STORE_FILE = os.path.join(OUTPUT_DIR, "media-ids.json")

# ─── Project ─────────────────────────────────────────────────

DEFAULT_PROJECT = os.environ.get("DEFAULT_PROJECT", "")

# Available image models (Flow API imageModelName values):
# - harbor_seal (Nano Banana 2 Lite)
# - narwhal (Nano Banana 2)
# - gem_pix_2 (Nano Banana Pro; replaced by Nano Banana 3, AI Ultra only until 2026-12-22)
# - beluga (Nano Banana 3) and its thinking-level variants
IMAGE_MODELS = {
    "harbor_seal": "HARBOR_SEAL",
    "lite": "HARBOR_SEAL",
    "narwhal": "NARWHAL",
    "nano_banana_2": "NARWHAL",
    "standard": "NARWHAL",
    "gem_pix_2": "GEM_PIX_2",
    "nano_banana_pro": "GEM_PIX_2",
    "beluga": "BELUGA",
    "nano_banana_3": "BELUGA",
    "nb3": "BELUGA",
    "pro": "BELUGA",
    "beluga_low": "BELUGA_THINKING_LOW",
    "beluga_medium": "BELUGA_THINKING_MED",
    "beluga_high": "BELUGA_THINKING_HIGH",
}

DEFAULT_IMAGE_MODEL = os.environ.get("IMAGE_MODEL", "BELUGA")
if DEFAULT_IMAGE_MODEL not in IMAGE_MODELS.values():
    # If the env var is one of the keys, resolve it
    DEFAULT_IMAGE_MODEL = IMAGE_MODELS.get(DEFAULT_IMAGE_MODEL.lower(), "BELUGA")


def resolve_image_model(model: str | None) -> str:
    """Map a model alias to its Flow imageModelName; reject unknown names.

    Unknown names used to fall back silently to another model, so a typo
    generated with a different model than requested.
    """
    if not model:
        return DEFAULT_IMAGE_MODEL
    key = str(model).strip()
    if key.upper() in IMAGE_MODELS.values():
        return key.upper()
    try:
        return IMAGE_MODELS[key.lower()]
    except KeyError:
        choices = ", ".join(sorted(IMAGE_MODELS))
        raise ValueError(f"Unknown image model '{model}'. Choose one of: {choices}") from None


# ─── Hardcoded constants (never change) ──────────────────────

API_BASE = "https://aisandbox-pa.googleapis.com"

CLIENT_CTX = {
    "tool": "PINHOLE",
    "tier": "PAYGATE_TIER_ONE",
    "origin": "https://flow.google.com",
    "recaptcha_app_type": "RECAPTCHA_APPLICATION_TYPE_WEB",
}

ASPECTS = {
    "portrait": "VIDEO_ASPECT_RATIO_PORTRAIT",
    "landscape": "VIDEO_ASPECT_RATIO_LANDSCAPE",
}

ENDPOINTS = {
    "generate_t2v": "/v1/video:batchAsyncGenerateVideoText",
    "generate_i2v": "/v1/video:batchAsyncGenerateVideoStartImage",
    "generate_fl": "/v1/video:batchAsyncGenerateVideoStartAndEndImage",
    "generate_r2v": "/v1/video:batchAsyncGenerateVideoReferenceImages",
    "generate_edit": "/v1/video:batchAsyncGenerateVideoEditVideo",
    "flowmusic_conversation": "https://www.flowmusic.app/__api/conversation",
    "flowmusic_stream": "https://www.flowmusic.app/__api/messages/{job_id}/stream?last_id=0",
    "flowmusic_clips": "https://www.flowmusic.app/__api/clips",
    "generate_music": "/v1:runMusicFx",
    "generate_music_demo": "/v1:runSoundDemo",
    "generate_music_sound": "/v1/sound:generate",
    "generate_music_batch": "/v1/music:batchGenerateMusic",
    "upload_image": "/v1/flow/uploadImage",
    "poll_status": "/v1/video:batchCheckAsyncVideoGenerationStatus",
    "get_media": "/v1/media/{media_id}",
    "get_credits": "/v1/credits",
}

# Omni 1.2 Flash ("macaron_cookie" in Flow's model catalogue, RPC HTrJv).
# The Omni 1.1 keys (abra_*) now answer 404 "Requested entity was not found".
VIDEO_MODEL_FAMILY = os.environ.get("VIDEO_MODEL_FAMILY", "macaron_cookie")
DURATIONS = list(range(3, 16))           # t2v / i2v / r2v: 3-15 s
FRAME_DURATIONS = list(range(3, 11))     # first+last frame and extend: 3-10 s
DEFAULT_DURATION = 10


def video_model_key(kind: str, duration: int) -> str:
    """Flow videoModelKey for an Omni 1.2 Flash job.

    kind: t2v | i2v | i2v_fl | r2v | extend | edit
    """
    if kind == "edit":
        return f"{VIDEO_MODEL_FAMILY}_edit"
    allowed = FRAME_DURATIONS if kind in ("i2v_fl", "extend") else DURATIONS
    if duration not in allowed:
        raise ValueError(f"{kind} videos support {allowed[0]}-{allowed[-1]} s, not {duration} s")
    return f"{VIDEO_MODEL_FAMILY}_{kind}_{duration}s"
MAX_COUNT = 4

DEFAULT_MUSIC_DURATION = 30
MUSIC_DURATIONS = [10, 30, 50, 70]

# Credits per Omni 1.2 Flash video, from Flow's model catalogue (2026-12-09).
CREDITS_PER_VIDEO = {
    3: 9, 4: 12, 5: 15, 6: 18, 7: 21, 8: 24, 9: 27, 10: 30,
    11: 36, 12: 42, 13: 48, 14: 54, 15: 60,
}

# ─── Runtime constants ───────────────────────────────────────

WS_PORT = int(os.environ.get("WS_PORT", "9227"))
HTTP_PORT = int(os.environ.get("HTTP_PORT", "8100"))

# Extension transport: auto (HTTP first, WS fallback) | http | ws
EXT_TRANSPORT = os.environ.get("EXT_TRANSPORT", "auto").strip().lower()
EXT_SESSION_TTL_SEC = float(os.environ.get("EXT_SESSION_TTL_SEC", "20"))
EXT_POLL_INTERVAL_MS = int(os.environ.get("EXT_POLL_INTERVAL_MS", "1000"))
ENABLE_EXTENSION_WS = os.environ.get("ENABLE_EXTENSION_WS", "1").strip().lower() in {
    "1", "true", "yes", "on",
}

POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL", "10"))
POLL_TIMEOUT = int(os.environ.get("POLL_TIMEOUT", "420"))

# Max seconds to wait for a single extension roundtrip (fail fast to allow auto-retry).
API_REQUEST_TIMEOUT = int(os.environ.get("API_REQUEST_TIMEOUT", "60"))

# ─── Rate limiting (protects against Google's UNUSUAL_ACTIVITY throttle) ──────
# Optimal concurrent requests in flight per worker (4 parallel slots).
MAX_CONCURRENT_REQUESTS = int(os.environ.get("MAX_CONCURRENT_REQUESTS", "4"))
# Minimum spacing between the start of consecutive generation requests (2.0s stagger).
REQUEST_MIN_INTERVAL = float(os.environ.get("REQUEST_MIN_INTERVAL", "2.0"))

SEGMENT_DURATION = 10
FPS = 24

USER_AGENTS = [
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36",
]
