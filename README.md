# TradChat

A real-time community chat platform built with Flask, Socket.IO, SQLite, and vanilla JavaScript. It supports public and private chat rooms, direct messaging, moderation tools, parental controls, and customizable themes. Tested with a multi-user community (100 users), with a public launch planned for January 2027 (no live public URL yet).

> This repository is a cleaned portfolio snapshot containing sample data for local evaluation.

## Features

- **Rooms & Direct Messages:** Real-time messaging, media uploads, and unread tracking via Flask-SocketIO.
- **Social Feed & Profiles:** Posts, comments, reactions, member directory, and customizable user profiles.
- **Moderation Tools:** User/post/room reporting, system alerts, cross-room search, a media/link audit queue, and account freeze controls.
- **Parental Controls:** Scheduled overnight curfews, DM locks, and media/game restrictions.
- **Theming:** Selectable color/image themes, gender-defaulted Dark/Light mode, and per-user card opacity.

## Tech Stack

- **Backend:** Python 3, Flask, Flask-SocketIO, SQLite
- **Frontend:** HTML5, CSS3, vanilla JavaScript, Socket.IO client

## Local Setup

```bash
git clone https://github.com/MiguelWJerome/Tradchat-3.git
cd Tradchat-3
python3 -m venv venv
source venv/bin/activate   # Windows: venv\Scripts\activate
pip install flask flask-socketio pillow requests python-dotenv
cp .env.example .env       # set PORT=5000 in .env if not running as root
python3 init_clean_db.py   # optional: initializes clean sample databases & prints demo logins
python3 Server.py
```

## License

All Rights Reserved ([LICENSE](LICENSE)).
