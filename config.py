import os
import secrets
from dotenv import load_dotenv

# Allow overriding the .env path via ENV_FILE (e.g., ENV_FILE=.env.vesper python3 Server.py)
_env_file = os.environ.get("ENV_FILE", ".env")
load_dotenv(dotenv_path=_env_file)

INSTANCE_ID = os.environ.get("INSTANCE_ID", "tradchat").strip().lower() or "tradchat"
APP_NAME = os.environ.get("APP_NAME", "TradChat")
CONTACT_EMAIL = os.environ.get("CONTACT_EMAIL", "tradchatforkids@gmail.com")
FLASK_SECRET_KEY = os.environ.get("FLASK_SECRET_KEY") or secrets.token_hex(64)
SESSION_COOKIE_NAME = os.environ.get("SESSION_COOKIE_NAME", f"{INSTANCE_ID}_session")

HOST = os.environ.get("HOST", "localhost")
PORT = int(os.environ.get("PORT", "80"))
DEBUG = os.environ.get("DEBUG", "True").strip().lower() in ("1", "true", "yes")

REDIS_URL = os.environ.get("REDIS_URL", "").strip() or None
SOCKETIO_ASYNC_MODE = os.environ.get("SOCKETIO_ASYNC_MODE", "").strip() or None

# Partition local uploads and avatars by instance
UPLOAD_FOLDER = os.environ.get("UPLOAD_FOLDER", f"static/uploads/{INSTANCE_ID}").strip().rstrip("/")
AVATAR_FOLDER = f"{UPLOAD_FOLDER}/profile-pictures"

UPLOAD_URL_PREFIX = f"/{UPLOAD_FOLDER}"
AVATAR_URL_PREFIX = f"/{AVATAR_FOLDER}"

os.makedirs(UPLOAD_FOLDER, exist_ok=True)
os.makedirs(AVATAR_FOLDER, exist_ok=True)
