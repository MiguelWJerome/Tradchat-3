# AGENTS.md — Architectural & Security Rules

This codebase powers multiple isolated community instances (e.g., **TradChat** and **Vesper**) from a single shared repository. Every contributor and AI agent must follow these rules strictly.

---

## 1. Zero Hardcoded Branding
- **Never hardcode** `"TradChat"`, `"Tradchat"`, `"Vesper"`, or any instance-specific brand name in Python code, Jinja templates (`templates/*.html`), or JavaScript (`static/javascript/*.js`).
- Always use:
  - **Backend (Python):** `config.APP_NAME` and `config.INSTANCE_ID`
  - **Templates (Jinja2):** `{{ APP_NAME }}` and `{{ INSTANCE_ID }}` (injected via `@app.context_processor`)
  - **Frontend (JS):** `window.APP_CONFIG.appName` and `window.APP_CONFIG.instanceId` (populated in `tradchat.js` from `document.body.dataset`)
- Internal asset filenames (`templates/tradchat.html`, `static/css/tradchat.css`, `static/javascript/tradchat.js`) remain unchanged for compatibility, but user-facing titles, headings, labels, and copy must never be hardcoded to a single brand.

## 2. Environment-Driven Configuration (`config.py` / `.env`)
- All instance-specific settings must be loaded through `config.py` from `.env` (or `ENV_FILE`), never hardcoded in `Server.py`:
  - `INSTANCE_ID` (e.g., `tradchat`, `vesper`)
  - `APP_NAME` (e.g., `TradChat`, `Vesper`)
  - `FLASK_SECRET_KEY` (never generate an ephemeral `secrets.token_hex()` inside `Server.py`)
  - `SESSION_COOKIE_NAME` (must be unique per instance, e.g., `tradchat_session` vs. `vesper_session`)
  - `HOST`, `PORT`, `DEBUG`
  - `UPLOAD_FOLDER`
  - `REDIS_URL`, `SOCKETIO_ASYNC_MODE` (for multi-worker Gunicorn + eventlet/gevent)
- Never commit `.env` files containing real secrets. Update `.env.example` when adding new configuration variables.

## 3. Socket.IO Scalability & Room Isolation
- **No Raw OS Threads per Message:** Never spawn `Thread(target=Recv, ...).start()` in `@Server.on('message')`; use `Server.start_background_task(Recv, ...)` and run production under Gunicorn with `eventlet` or `gevent`.
- **Instance-Prefixed Socket.IO Rooms:** Always wrap chat/DM room names in `sio_room_key(room_id)` (`f"{config.INSTANCE_ID}:room:{room_id}"`) for `enter_room`, `leave_room`, and `Server.send(..., room=...)` so shared Redis message queues never cross-broadcast between instances.
- **Avoid N+1 Queries in Chat Loading:** Use `JOIN`s and batch lookups (`fetch_room_messages`) rather than per-message SQL queries.

## 4. Instance-Isolated Uploads & Avatars
- **Never** write user uploads or profile pictures to shared root paths like `static/uploads/` or `static/profile-pictures/`.
- Always use:
  - `config.UPLOAD_FOLDER` / `config.UPLOAD_URL_PREFIX` (`static/uploads/<INSTANCE_ID>/`)
  - `config.AVATAR_FOLDER` / `config.AVATAR_URL_PREFIX` (`static/uploads/<INSTANCE_ID>/profile-pictures/`)
- In templates and JS, always reference `{{ AVATAR_URL_PREFIX }}` / `window.APP_CONFIG.avatarBaseUrl` and `{{ UPLOAD_URL_PREFIX }}` / `window.APP_CONFIG.uploadBaseUrl`.

## 5. Security Invariants
- **No Unauthenticated Admin/DB Routes:** Never add or re-introduce unauthenticated database inspection or modifier routes (such as `/db/`).
- **Path Traversal Prevention:** Any user-supplied room name or filename must be strictly sanitized (`re.sub(r'[^a-zA-Z0-9_-]', '', name)`) and verified with `os.path.realpath(...).startswith(base_dir + os.sep)` before touching the filesystem.
- **No Plaintext Passwords in Socket.IO or Logs:**
  - Authenticate Socket.IO connections once via Flask's `session` in `@Server.on('connect')` (`sid_to_user` + `session['user_id']`), and clean up in `@Server.on('disconnect')`.
  - Never transmit `password` in chat `Message`, `Image Upload`, or `uploadID` payloads.
  - Always redact `'password'` and `'new_password'` fields before printing or logging incoming Socket.IO payloads.

## 6. Frontend Structure
- **Never embed CSS or JavaScript inside HTML templates.** All styles belong in `static/css/` and all scripts belong in `static/javascript/`.
- Pass server configuration to JS via `data-*` attributes on `<body>` rather than inline `<script>` tags.
