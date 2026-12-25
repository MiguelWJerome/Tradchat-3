# pyrefly: ignore [missing-import]
from flask import Flask, render_template, render_template_string, redirect, request, flash, session, send_file
from flask_socketio import SocketIO, join_room, leave_room
# pyrefly: ignore [missing-import]
from werkzeug.utils import secure_filename
# pyrefly: ignore [missing-import]
import werkzeug
import sqlite3
import datetime
import os
import shutil
import secrets
import hashlib

from threading import Thread, Lock
import ast
import base64
import io
import json
import colorsys
# pyrefly: ignore [missing-import]
from PIL import Image, ImageOps
import re
import html
import urllib.parse
import requests
import config

def clean_keyword(kw):
    """Lowercase, remove punctuation and leading/trailing spaces."""
    kw = kw.lower().strip()
    kw = re.sub(r'[^\w\s]', '', kw)
    kw = kw.strip()
    return kw

def db_sql(sql, db_string, params=[], chat_room=False, provide_id=False):
    # The 'with' statement handles the "waiting" and "releasing" for you!
    lock = None
    db_path = None
    if chat_room:
        lock = room_dict[db_string]['lock']
        db_path = room_dict[db_string]['file_path']
    else:
        if db_string == "accounts":
            lock = accounts_lock
            db_path = 'accounts.db'
        elif db_string == "rooms":
            lock = rooms_lock
            db_path = 'rooms.db'
        elif db_string == "boys_dm":
            lock = boys_dm_lock
            db_path = 'dms/boys_dm.db'
        elif db_string == "girls_dm":
            lock = girls_dm_lock
            db_path = 'dms/girls_dm.db'
        elif db_string == "last_read":
            lock = last_read_lock
            db_path = 'last_read.db'
        elif db_string == "gif_whitelist":
            lock = gif_whitelist_lock
            db_path = 'gif_whitelist.db'
        elif db_string == "reports_alerts":
            lock = admin_lock
            db_path = 'admin.db'
        elif db_string == "feed":
            lock = feed_lock
            db_path = 'feed.db'

    # Alert hook with recursion guard
    if not hasattr(db_sql, '_in_alert_check'):
        db_sql._in_alert_check = False
    if not db_sql._in_alert_check:
        sql_upper = sql.upper()
        if "INSERT INTO ALERTS" in sql_upper:
            db_sql._in_alert_check = True
            try:
                add_unseen_admin_action('alerts')
            except Exception as e:
                print(f"Error in db_sql alert hook: {e}")
            finally:
                db_sql._in_alert_check = False

    with lock:
        try:
            with sqlite3.connect(db_path) as conn:
                conn.execute("PRAGMA foreign_keys = ON;")
                cursor = conn.cursor()
                cursor.execute(sql, params)

                result = None
                if remove_go_spaces(sql.lower()).strip().startswith("select"):
                    result = cursor.fetchall()
                else:
                    conn.commit()
                    result = True
                    if chat_room or provide_id:
                        result = cursor.lastrowid
                return result
        except Exception as e:
            print(f"DB ERROR: {e}")
            print(f"SQL: {sql[:100]}...")
            print(f"Params: {params}")

            return []

def check_room_access(room_name, username):
    user_id = find_account_id_or_password_or_gender(username, 'id')
    queryResults = db_sql("""SELECT room_type, owners, managers, curators, members, deleted FROM rooms WHERE room_name = ?;""", 'rooms', params=[room_name], chat_room=False)

    if not queryResults or queryResults[0][5]: # Room not found or deleted
        return False

    if queryResults[0][0] == 'private':
        owners = split(queryResults[0][1])
        managers = split(queryResults[0][2])
        curators = split(queryResults[0][3])
        members = split(queryResults[0][4])

        all_members = owners+managers+curators+members

        if str(user_id) in all_members:
            return True
        else:
            return False
    else:
        return True

def check_dm_access(dm_room, username):
    """Check if user is a participant in the DM conversation."""
    if '.$@-@&.' not in dm_room:
        return False
    dm_parts = dm_room.split('.$@-@&.')
    return username == dm_parts[0] or username == dm_parts[1]

def hash_password(password):
    if password is None:
        return ""
    if not isinstance(password, str):
        password = str(password)
    return hashlib.sha224(password.encode('utf-8')).hexdigest()

def check_credentials(username, password):
    if not username or not password:
        return False
    stored_password = find_account_id_or_password_or_gender(username, 'password', RGS=True)
    if not stored_password:
        return False
    # Direct match (e.g. session / localStorage token matching stored sha-224 hash, or legacy string)
    if stored_password == password:
        return True
    # Plaintext input hashed with sha-224 matching stored sha-224 hash
    if stored_password.lower() == hash_password(password).lower():
        return True
    return False


def _execute_room_messages_join(room_name, where_clause="", order_clause="m.id DESC", params=()):
    """Fetch room messages joined with author username, restrictions, and min/max bounds in one SQL query."""
    lock = room_dict[room_name]['lock']
    db_path = room_dict[room_name]['file_path']
    sql = f"""
        SELECT
            m.id,
            m.user_id,
            m.message,
            m.timestamp,
            m.reply_id,
            m.upload,
            m.reactions,
            m.deleted,
            a.username,
            a.pl_restricted_users,
            bounds.min_id,
            bounds.max_id
        FROM messages m
        LEFT JOIN acc_db.accounts a ON m.user_id = a.id
        CROSS JOIN (SELECT MIN(id) AS min_id, MAX(id) AS max_id FROM messages) bounds
        {where_clause}
        ORDER BY {order_clause}
        LIMIT ?
    """
    with lock:
        with sqlite3.connect(db_path) as conn:
            conn.execute("ATTACH DATABASE 'accounts.db' AS acc_db;")
            cursor = conn.cursor()
            cursor.execute(sql, params)
            return cursor.fetchall()


def _batch_resolve_reaction_usernames(raw_rows):
    """Pre-warm id_to_accounts_dict for all reaction user IDs in a single query."""
    missing_ids = set()
    for row in raw_rows:
        parsed = parse_reactions_ids(row[6])
        for ids in parsed.values():
            for uid_str in ids:
                try:
                    uid = int(uid_str)
                    if uid not in id_to_accounts_dict:
                        missing_ids.add(uid)
                except (ValueError, TypeError):
                    pass
    if missing_ids:
        placeholders = ",".join(["?"] * len(missing_ids))
        rows = db_sql(
            f"SELECT id, username FROM accounts WHERE id IN ({placeholders});",
            'accounts',
            params=list(missing_ids),
            chat_room=False
        )
        if rows:
            for uid, uname in rows:
                id_to_accounts_dict[uid] = uname


def fetch_room_messages(room_name, limit, offset, underhead, username=None):
    messages = []
    lastTimeStamp = False

    if offset == -1 and username:
        user_id = find_account_id_or_password_or_gender(username, 'id')
        last_read_entry = db_sql("""SELECT last_viewed FROM last_read WHERE user_id = ? AND target_id = ? AND is_dm = 0;""", 'last_read', params=[user_id, room_name], chat_room=False)
        lv = last_read_entry[0][0] if last_read_entry else '1970-01-01 00:00:00'

        fum = db_sql("SELECT id FROM messages WHERE timestamp > ? ORDER BY id ASC LIMIT 1;", room_name, params=[lv], chat_room=True)
        if fum:
            lastTimeStamp = lv
            fum_id = fum[0][0]
            half = limit // 2

            before_msgs = _execute_room_messages_join(room_name, "WHERE m.id < ?", "m.id DESC", (fum_id, half))
            before_msgs.reverse()
            after_msgs = _execute_room_messages_join(room_name, "WHERE m.id >= ?", "m.id ASC", (fum_id, limit - half))
            raw_messages = before_msgs + after_msgs
        else:
            raw_messages = _execute_room_messages_join(room_name, "", "m.id DESC", (limit,))
    else:
        if underhead:
            raw_messages = _execute_room_messages_join(room_name, "WHERE m.id > ?", "m.id DESC", (offset, limit))
        else:
            if offset == -1:
                raw_messages = _execute_room_messages_join(room_name, "", "m.id DESC", (limit,))
            else:
                raw_messages = _execute_room_messages_join(room_name, "WHERE m.id < ?", "m.id DESC", (offset, limit))

    _batch_resolve_reaction_usernames(raw_messages)
    is_viewing_admin = is_admin(username) if username else False
    viewer_restricted = set(get_restricted_users(username)) if (username and not is_viewing_admin) else set()

    min_id = None
    max_id = None
    for t in raw_messages:
        author_username = t[8]
        if t[1] is not None and author_username:
            id_to_accounts_dict[t[1]] = author_username
        min_id = t[10]
        max_id = t[11]

        message = {}
        message['id'] = t[0]
        message['username'] = author_username

        # Soft-delete masking: If deleted, hide content and upload
        if t[7]: # t[7] is 'deleted'
            message['message'] = "(message has been deleted)"
            message['upload'] = ""
            t_deleted = t[7]
        else:
            author_restricted = set(u.strip().lower() for u in split(t[9])) if t[9] else set()
            is_restricted = (
                bool(username)
                and not is_viewing_admin
                and (
                    (author_username and author_username.lower() in viewer_restricted)
                    or (username.lower() in author_restricted)
                )
            )
            if is_restricted:
                message['message'] = "(this message was blocked by your parental restriction)"
                message['upload'] = ""
                t_deleted = 1
            else:
                message['message'] = t[2]
                message['upload'] = t[5]
                t_deleted = t[7]

        message['timestamp'] = t[3]
        message['reply_id'] = t[4]
        message['reactions'] = get_reactions_with_usernames(t[6])
        message['deleted'] = t_deleted
        messages.append(message)

    if not (offset == -1 and username and lastTimeStamp is not False):
        if offset == -1 or underhead:
            messages.reverse()

    at_bottom = True
    if messages and max_id is not None:
        current_max_id = max(m['id'] for m in messages)
        at_bottom = (current_max_id >= max_id)

    at_top = True
    if min_id is not None:
        if messages:
            current_min_id = min(m['id'] for m in messages)
            at_top = (current_min_id <= min_id)
        else:
            at_top = False

    return messages, lastTimeStamp, at_bottom, at_top


def fetch_dm_messages(dm_string, username, limit, offset, underhead):
    primary_user_id = find_account_id_or_password_or_gender(dm_string.split('.$@-@&.')[0], 'id')
    primaryGender = find_account_id_or_password_or_gender(dm_string.split('.$@-@&.')[0], 'gender')
    secondary_user_id = find_account_id_or_password_or_gender(dm_string.split('.$@-@&.')[1], 'id')

    genderDict = {'male': 'boys_dm', 'female': 'girls_dm'}

    convo_hash = f"{primary_user_id}-{secondary_user_id}"
    anti_convo_hash = f"{secondary_user_id}-{primary_user_id}"

    lastTimeStamp = False

    if offset == -1:
        user_id = find_account_id_or_password_or_gender(username, 'id')
        primary_id = int(convo_hash.split('-')[0])
        secondary_id = int(convo_hash.split('-')[1])
        target_id = f"{min(primary_id, secondary_id)}-{max(primary_id, secondary_id)}"

        last_read_entry = db_sql("""SELECT last_viewed FROM last_read WHERE user_id = ? AND target_id = ? AND is_dm = 1;""", 'last_read', params=[user_id, target_id], chat_room=False)
        lv = last_read_entry[0][0] if last_read_entry else '1970-01-01 00:00:00'

        fum = db_sql(f"SELECT id FROM {genderDict[primaryGender]} WHERE (convo_hash = ? OR convo_hash = ?) AND timestamp > ? ORDER BY id ASC LIMIT 1;", genderDict[primaryGender], params=[convo_hash, anti_convo_hash, lv], chat_room=False)
        if fum:
            lastTimeStamp = lv
            fum_id = fum[0][0]
            half = limit // 2

            before_msgs = db_sql(f"SELECT id, sender_id, message, timestamp, reply_id, upload, reactions, deleted FROM {genderDict[primaryGender]} WHERE (convo_hash = ? OR convo_hash = ?) AND id < ? ORDER BY id DESC LIMIT ?", genderDict[primaryGender], params=[convo_hash, anti_convo_hash, fum_id, half], chat_room=False)
            before_msgs.reverse()
            after_msgs = db_sql(f"SELECT id, sender_id, message, timestamp, reply_id, upload, reactions, deleted FROM {genderDict[primaryGender]} WHERE (convo_hash = ? OR convo_hash = ?) AND id >= ? ORDER BY id ASC LIMIT ?", genderDict[primaryGender], params=[convo_hash, anti_convo_hash, fum_id, limit - half], chat_room=False)

            raw_messages = before_msgs + after_msgs
        else:
            raw_messages = db_sql(f"""SELECT id, sender_id, message, timestamp, reply_id, upload, reactions, deleted FROM {genderDict[primaryGender]} WHERE (convo_hash = ? OR convo_hash = ?) ORDER BY id DESC LIMIT ?""", genderDict[primaryGender], params=[convo_hash, anti_convo_hash, limit], chat_room=False)
    else:
        if underhead:
            raw_messages = db_sql(f"""SELECT id, sender_id, message, timestamp, reply_id, upload, reactions, deleted FROM {genderDict[primaryGender]} WHERE (convo_hash = ? OR convo_hash = ?) AND id > ? ORDER BY id DESC LIMIT ?""", genderDict[primaryGender], params=[convo_hash, anti_convo_hash, offset, limit], chat_room=False)
        else:
            raw_messages = db_sql(f"""SELECT id, sender_id, message, timestamp, reply_id, upload, reactions, deleted FROM {genderDict[primaryGender]} WHERE (convo_hash = ? OR convo_hash = ?) AND id < ? ORDER BY id DESC LIMIT ?""", genderDict[primaryGender], params=[convo_hash, anti_convo_hash, offset, limit], chat_room=False)

    actual_user_dm_username = dm_string.split('.$@-@&.')[1] if dm_string.split('.$@-@&.')[0] == username else dm_string.split('.$@-@&.')[0]

    messages = []
    for message in raw_messages:
        # Soft-delete masking: If deleted, hide content and upload
        msg_text = message[2]
        upload_data = message[5]
        m_deleted = message[7]
        msg_sender = find_username_from_id(message[1])
        if message[7]: # message[7] is 'deleted'
            msg_text = "(message has been deleted)"
            upload_data = ""
        else:
            is_viewing_admin = is_admin(username)
            if username and is_dm_restricted(username, msg_sender) and not is_viewing_admin:
                msg_text = "(this message was blocked by your parental restriction)"
                upload_data = ""
                m_deleted = 1

        messages.append({
            'id': message[0],
            'username': msg_sender,
            'message': msg_text,
            'timestamp': message[3],
            'reply_id': message[4],
            'upload': upload_data,
            'reactions': get_reactions_with_usernames(message[6]),
            'deleted': m_deleted
        })

    if not (offset == -1 and lastTimeStamp is not False):
        if offset == -1 or underhead:
            messages.reverse()

    at_bottom = True
    if messages:
        max_id_row = db_sql(f"SELECT MAX(id) FROM {genderDict[primaryGender]} WHERE convo_hash = ? OR convo_hash = ?;", genderDict[primaryGender], params=[convo_hash, anti_convo_hash], chat_room=False)
        if max_id_row and max_id_row[0][0] is not None:
            max_id = max_id_row[0][0]
            current_max_id = max(m['id'] for m in messages)
            at_bottom = (current_max_id >= max_id)

    at_top = True
    min_id_row = db_sql(f"SELECT MIN(id) FROM {genderDict[primaryGender]} WHERE (convo_hash = ? OR convo_hash = ?);", genderDict[primaryGender], params=[convo_hash, anti_convo_hash], chat_room=False)
    if min_id_row and min_id_row[0][0] is not None:
        min_id = min_id_row[0][0]
        if messages:
            current_min_id = min(m['id'] for m in messages)
            at_top = (current_min_id <= min_id)
        else:
            at_top = False
    else:
        at_top = True

    return messages, actual_user_dm_username, lastTimeStamp, at_bottom, at_top


accounts_dict = {}
id_to_accounts_dict = {}
sid_to_room_state = {}
sid_to_user = {}

def authenticate_socket_user(sid, data=None):
    """Authenticate a Socket.IO caller via server-side session mapping (or internal system SID)."""
    if sid == 'SERVER_SYSTEM_SID' and isinstance(data, dict):
        sys_user = data.get('username')
        sys_pass = data.get('password')
        if sys_user == 'Server' and check_credentials(sys_user, sys_pass):
            return True, 'Server', find_account_id_or_password_or_gender('Server', 'id')
        return False, None, None

    user_info = sid_to_user.get(sid)
    if user_info:
        return True, user_info['username'], user_info['user_id']
    return False, None, None

def process_room_leave(sid):
    if sid in sid_to_room_state:
        state = sid_to_room_state[sid]
        user_id = state['user_id']
        room = state['room']
        is_dm = state['is_dm']

        # If the user recently manually marked a message as unread, don't overwrite it on disconnect/leave
        if state.get('ignore_next_leave'):
            del sid_to_room_state[sid]
            return

        now_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

        target_id = room
        if is_dm:
            user1 = find_account_id_or_password_or_gender(room.split('.$@-@&.')[0], 'id')
            user2 = find_account_id_or_password_or_gender(room.split('.$@-@&.')[1], 'id')

            if user1 is None or user2 is None:
                # If we can't find one of the users (e.g. name changed), just clean up and exit
                if sid in sid_to_room_state: del sid_to_room_state[sid]
                return

            ids = sorted([int(user1), int(user2)])
            target_id = f"{ids[0]}-{ids[1]}"

        if room != 'admin':
            db_sql("INSERT OR REPLACE INTO last_read (user_id, target_id, is_dm, last_viewed) VALUES (?, ?, ?, ?);", 'last_read', params=[user_id, target_id, is_dm, now_str], chat_room=False)
        del sid_to_room_state[sid]

def process_room_join(sid, username, room):
    user_id = find_account_id_or_password_or_gender(username, 'id')
    is_dm = '.$@-@&.' in room
    sid_to_room_state[sid] = {'user_id': user_id, 'room': room, 'is_dm': is_dm}

def find_account_id_or_password_or_gender(user, id_or_password_or_gender='id', RGS=False, RU=False):
    if RGS:
        user = remove_go_spaces(user)

    try:
        if id_or_password_or_gender == 'id':
            if RU:
                return [user, accounts_dict[user]['id']]
            return accounts_dict[user]['id']

        elif id_or_password_or_gender == 'password':
            if RU:
                return [user, accounts_dict[user]['password']]
            return accounts_dict[user]['password']

        elif id_or_password_or_gender == 'gender':
            if RU:
                return [user, accounts_dict[user]['gender']]
            return accounts_dict[user]['gender']

        elif id_or_password_or_gender == 'admin':
            if RU:
                return [user, accounts_dict[user]['admin']]
            return accounts_dict[user]['admin']

        elif id_or_password_or_gender == 'frozen':
            if RU:
                return [user, accounts_dict[user]['frozen']]
            return accounts_dict[user]['frozen']

    except KeyError:
        data_list = db_sql("""SELECT username, password, id, gender, admin, frozen FROM accounts WHERE LOWER(username) = ?;""", 'accounts', params=[user.lower()], chat_room=False)
        if data_list:
            data = data_list[0]
            accounts_dict[data[0]] = {'password': data[1], 'id': data[2], 'gender': data[3], 'admin': bool(data[4]), 'frozen': bool(data[5])}
            id_to_accounts_dict[data[2]] = data[0]
            if id_or_password_or_gender == 'password':
                returnable = data[1]
            elif id_or_password_or_gender == 'id':
                returnable = data[2]
            elif id_or_password_or_gender == 'gender':
                returnable = data[3]
            elif id_or_password_or_gender == 'admin':
                returnable = bool(data[4])
            elif id_or_password_or_gender == 'frozen':
                returnable = bool(data[5])
            else:
                returnable = None
            if RU:
                return [data[0], returnable]
            return returnable
        return None

def find_username_from_id(user_id):
    try:
        return id_to_accounts_dict[user_id]
    except KeyError:
        username = db_sql("""SELECT username FROM accounts WHERE id = ?;""", 'accounts', params=[user_id], chat_room=False)[0][0]
        if username:
            id_to_accounts_dict[user_id] = username
            return username
        return None

def format_display_date(date_str):
    if not date_str:
        return datetime.datetime.now().strftime("%B %d, %Y")
    try:
        clean_str = str(date_str).strip()
        if ' ' in clean_str and ':' in clean_str:
            dt = datetime.datetime.strptime(clean_str.split('.')[0], "%Y-%m-%d %H:%M:%S")
            return dt.strftime("%B %d, %Y")
        elif '-' in clean_str and len(clean_str) == 10:
            dt = datetime.datetime.strptime(clean_str, "%Y-%m-%d")
            return dt.strftime("%B %d, %Y")
    except Exception:
        pass
    return str(date_str)

def get_user_display_name(user_identifier):
    """
    Returns 'First Last' if available, otherwise 'First', or falls back to username.
    Accepts username (str) or user_id (int or numeric str).
    """
    if not user_identifier:
        return ""
    try:
        if isinstance(user_identifier, int) or (isinstance(user_identifier, str) and str(user_identifier).isdigit()):
            row = db_sql("SELECT first_name, last_name, username FROM accounts WHERE id = ?;", 'accounts', params=[int(user_identifier)], chat_room=False)
        else:
            row = db_sql("SELECT first_name, last_name, username FROM accounts WHERE LOWER(username) = LOWER(?);", 'accounts', params=[str(user_identifier)], chat_room=False)
        if row and row[0]:
            first, last, uname = row[0]
            full = f"{first or ''} {last or ''}".strip()
            return full if full else uname
    except Exception as e:
        print(f"Error fetching display name for {user_identifier}: {e}")
    return str(user_identifier)

def get_room_conversation_meta(room_name):
    room_info = db_sql("SELECT owners, created_at, emoji FROM rooms WHERE room_name = ?;", 'rooms', params=[room_name], chat_room=False)
    creator_id = '1'
    created_at_raw = None
    emoji = '💬'
    if room_info and room_info[0]:
        owners_list = split(room_info[0][0])
        if owners_list:
            creator_id = owners_list[0]
        created_at_raw = room_info[0][1]
        if room_info[0][2]:
            emoji = room_info[0][2]

    if not created_at_raw:
        first_msg = db_sql("SELECT timestamp FROM messages ORDER BY id ASC LIMIT 1;", room_name, chat_room=True)
        if first_msg and first_msg[0][0]:
            created_at_raw = first_msg[0][0]

    creator_full_name = get_user_display_name(creator_id)
    formatted_date = format_display_date(created_at_raw)

    return {
        'is_dm': False,
        'title': 'Here is where it all began.',
        'room_name': room_name,
        'creator_name': creator_full_name,
        'date': formatted_date,
        'subtext': f"{room_name} was created by {creator_full_name} • {formatted_date}.",
        'emoji': emoji
    }

def sort_and_join_strings(str1, str2):
    min_length = min(len(str1), len(str2))
    for i in range(min_length):
        char1 = str1[i].lower()
        char2 = str2[i].lower()
        if char1 < char2:
            return f"{str2}.$@-@&.{str1}"
        elif char1 > char2:
            return f"{str1}.$@-@&.{str2}"
    if len(str1) < len(str2):
        return f"{str2}.$@-@&.{str1}"
    elif len(str1) > len(str2):
        return f"{str1}.$@-@&.{str2}"
    return f"{str1}.$@-@&.{str2}"

def get_dm_conversation_meta(dm_string, current_username):
    dm_parts = dm_string.split('.$@-@&.')
    partner_username = dm_parts[1] if dm_parts[0].lower() == current_username.lower() else dm_parts[0]
    partner_full_name = get_user_display_name(partner_username)

    primary_user_id = find_account_id_or_password_or_gender(dm_parts[0], 'id')
    primary_gender = find_account_id_or_password_or_gender(dm_parts[0], 'gender')
    secondary_user_id = find_account_id_or_password_or_gender(dm_parts[1], 'id')
    convo_hash = f"{primary_user_id}-{secondary_user_id}"
    anti_convo_hash = f"{secondary_user_id}-{primary_user_id}"

    genderDict = {'male': 'boys_dm', 'female': 'girls_dm'}
    target_table = genderDict.get(primary_gender, 'boys_dm')

    first_msg = db_sql(f"SELECT timestamp FROM {target_table} WHERE (convo_hash = ? OR convo_hash = ?) ORDER BY id ASC LIMIT 1;", target_table, params=[convo_hash, anti_convo_hash], chat_room=False)
    start_date_raw = first_msg[0][0] if first_msg and first_msg[0][0] else None
    formatted_date = format_display_date(start_date_raw)

    return {
        'is_dm': True,
        'title': 'All friendships start somewhere.',
        'partner_name': partner_full_name,
        'partner_username': partner_username,
        'partner_pfp': f'{config.AVATAR_URL_PREFIX}/{partner_username}.png',
        'date': formatted_date,
        'subtext': f"Conversation with {partner_full_name} • Started {formatted_date}"
    }

def is_admin(username):
    if not username:
        return False
    val = find_account_id_or_password_or_gender(username, 'admin')
    return bool(val)

def broadcast_admin_requests():
    try:
        res = db_sql("SELECT id, requester, target_user, action_type, approvals, denials FROM admin_requests WHERE resolved = 0;", 'reports_alerts', chat_room=False)
        requests = []
        for row in res:
            requests.append({
                'id': row[0],
                'requester': row[1],
                'target_user': row[2],
                'action_type': row[3],
                'approvals': row[4],
                'denials': row[5]
            })

        for client_sid, state in list(sid_to_room_state.items()):
            user_id = state.get('user_id')
            if user_id:
                username = find_username_from_id(user_id)
                if username and is_admin(username):
                    Server.send(str(['Admin Requests Results', requests]), room=client_sid)
    except Exception as e:
        print(f"Broadcast Admin Requests Error: {e}")


def broadcast_unseen_actions_to_user(username):
    try:
        res = db_sql("SELECT sub_tabs FROM unseen_admin_actions WHERE LOWER(username) = LOWER(?);", 'accounts', params=[username], chat_room=False)
        sub_tabs = res[0][0] if res else ''
        tabs_list = sub_tabs.split('$$') if sub_tabs else []
        tabs_list = [t for t in tabs_list if t]

        user_id = find_account_id_or_password_or_gender(username, 'id')
        if user_id:
            for client_sid, state in list(sid_to_room_state.items()):
                if state.get('user_id') == user_id:
                    Server.send(str(['Unseen Admin Actions Updated', {'sub_tabs': tabs_list}]), room=client_sid)
    except Exception as e:
        print(f"Error broadcasting unseen actions: {e}")


def add_unseen_admin_action(tab, except_admin=None):
    try:
        admins = db_sql("SELECT username FROM accounts WHERE admin = 1;", 'accounts', chat_room=False)
        for row in admins:
            adm = row[0]
            if except_admin and adm.lower() == except_admin.lower():
                continue

            res = db_sql("SELECT sub_tabs FROM unseen_admin_actions WHERE LOWER(username) = LOWER(?);", 'accounts', params=[adm], chat_room=False)
            if res:
                sub_tabs = res[0][0]
                tabs_list = sub_tabs.split('$$') if sub_tabs else []
                tabs_list = [t for t in tabs_list if t]
                if tab not in tabs_list:
                    tabs_list.append(tab)
                new_sub_tabs = '$$'.join(tabs_list)
                db_sql("INSERT OR REPLACE INTO unseen_admin_actions (username, sub_tabs) VALUES (?, ?);", 'accounts', params=[adm, new_sub_tabs], chat_room=False)
            else:
                db_sql("INSERT OR REPLACE INTO unseen_admin_actions (username, sub_tabs) VALUES (?, ?);", 'accounts', params=[adm, tab], chat_room=False)

            broadcast_unseen_actions_to_user(adm)
    except Exception as e:
        print(f"Error in add_unseen_admin_action: {e}")


def clear_unseen_admin_action(username, tab):
    try:
        res = db_sql("SELECT sub_tabs FROM unseen_admin_actions WHERE LOWER(username) = LOWER(?);", 'accounts', params=[username], chat_room=False)
        if res:
            sub_tabs = res[0][0]
            tabs_list = sub_tabs.split('$$') if sub_tabs else []
            tabs_list = [t for t in tabs_list if t]
            if tab in tabs_list:
                tabs_list.remove(tab)
            new_sub_tabs = '$$'.join(tabs_list)
            db_sql("INSERT OR REPLACE INTO unseen_admin_actions (username, sub_tabs) VALUES (?, ?);", 'accounts', params=[username, new_sub_tabs], chat_room=False)

            broadcast_unseen_actions_to_user(username)
    except Exception as e:
        print(f"Error in clear_unseen_admin_action: {e}")





true = True
false = False

def remove_go_spaces(string):
    try:
        while True:
            if list(string)[0] == ' ':
                string = list(string)
                string.pop(0)
                string = ''.join(string)
            else:
                break
        while True:
            if list(string)[-1] == ' ':
                string = list(string)
                string.pop()
                string = ''.join(string)
            else:
                break
        return string
    except IndexError:
        return string


def split(string):
    if string == '' or string is None:
        return []
    return string.split('-')


def join(lst):
    clean_list = []
    for item in lst:
        if item is not None and item != '':
            clean_list.append(item)
    return '-'.join(clean_list) if clean_list else ''


def parse_reactions_ids(reaction_str):
    if not reaction_str:
        return {}
    reactions = {}
    parts = reaction_str.split(',')
    for part in parts:
        if part:
            emoji = part[0]
            ids = part[1:].split('-')
            reactions[emoji] = [uid for uid in ids if uid]
    return reactions

def encode_reactions_ids(reaction_dict):
    parts = []
    for emoji, ids in reaction_dict.items():
        if ids:
            parts.append(emoji + '-'.join(ids))
    return ','.join(parts)

def get_reactions_with_usernames(reaction_str):
    parsed = parse_reactions_ids(reaction_str)
    result = []
    for emoji, ids in parsed.items():
        users = []
        for uid in ids:
            username = find_username_from_id(int(uid))
            if username:
                users.append(username)
        if users:
            result.append({'emoji': emoji, 'users': users})
    return result



# Create application and Server

app = Flask(__name__)
app.secret_key = config.FLASK_SECRET_KEY
app.config['SESSION_COOKIE_NAME'] = config.SESSION_COOKIE_NAME
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
_socketio_kwargs = {"max_http_buffer_size": 50 * 1024 * 1024}
if config.REDIS_URL:
    _socketio_kwargs["message_queue"] = config.REDIS_URL
if config.SOCKETIO_ASYNC_MODE:
    _socketio_kwargs["async_mode"] = config.SOCKETIO_ASYNC_MODE
Server = SocketIO(app, **_socketio_kwargs)

def sio_room_key(room_id):
    """Prefix Socket.IO room names with INSTANCE_ID so instances never cross-broadcast."""
    if not room_id:
        return room_id
    prefix = f"{config.INSTANCE_ID}:room:"
    room_str = str(room_id)
    if room_str.startswith(prefix):
        return room_str
    return f"{prefix}{room_str}"

def _get_user_appearance(username):
    """Return (card_opacity: 0-100, card_alpha: 0.0-1.0, dark_mode: bool) for a user."""
    card_opacity = 85
    dark_mode = False
    if username:
        row = db_sql(
            "SELECT card_opacity, dark_mode, gender FROM accounts WHERE LOWER(username) = LOWER(?);",
            'accounts',
            params=[username],
            chat_room=False
        )
        if row and row[0]:
            raw_opacity, raw_dark, gender = row[0]
            if raw_opacity is not None:
                try:
                    card_opacity = max(0, min(100, int(raw_opacity)))
                except (ValueError, TypeError):
                    card_opacity = 85
            if raw_dark is not None:
                dark_mode = bool(raw_dark)
            else:
                dark_mode = (str(gender or '').strip().lower() == 'male')
    card_alpha = round(max(0.0, min(1.0, card_opacity / 100.0)), 2)
    return card_opacity, card_alpha, dark_mode


@app.context_processor
def inject_admin_status():
    username = session.get('username')
    is_admin_user = False
    has_unseen_actions = False
    pl_block_media = False
    if username:
        is_admin_user = is_admin(username)
        if is_admin_user:
            res = db_sql("SELECT sub_tabs FROM unseen_admin_actions WHERE LOWER(username) = LOWER(?);", 'accounts', params=[username], chat_room=False)
            if res and res[0][0]:
                has_unseen_actions = True
        # Check parental media block
        pl_res = db_sql("SELECT pl_block_media FROM accounts WHERE username = ?;", 'accounts', params=[username], chat_room=False)
        if pl_res and pl_res[0] and bool(pl_res[0][0]):
            pl_block_media = True
    card_opacity, card_alpha, dark_mode = _get_user_appearance(username)
    return dict(
        is_admin_user=is_admin_user,
        has_unseen_actions=has_unseen_actions,
        pl_block_media=pl_block_media,
        card_opacity=card_opacity,
        card_alpha=card_alpha,
        dark_mode=dark_mode,
        APP_NAME=config.APP_NAME,
        INSTANCE_ID=config.INSTANCE_ID,
        CONTACT_EMAIL=config.CONTACT_EMAIL,
        UPLOAD_URL_PREFIX=config.UPLOAD_URL_PREFIX,
        AVATAR_URL_PREFIX=config.AVATAR_URL_PREFIX,
    )



accounts_lock = Lock()
rooms_lock = Lock()
boys_dm_lock = Lock()
girls_dm_lock = Lock()
last_read_lock = Lock()
gif_whitelist_lock = Lock()
admin_lock = Lock()
feed_lock = Lock()

theme_colors = {}
themes_dir = 'static/themes'
if os.path.exists(themes_dir):
    for t in os.listdir(themes_dir):
        colors_file = os.path.join(themes_dir, t, 'colors.txt')
        if os.path.exists(colors_file):
            try:
                with open(colors_file, 'r') as f:
                    theme_colors[t] = ast.literal_eval(f.read())
            except Exception as e:
                print(f"Error loading theme colors for {t}: {e}")

def generate_palette_from_hex(hex_str):
    """Generate cohesive color_light, color_medium, and color_dark from any HEX code."""
    try:
        hex_clean = hex_str.strip().lstrip('#')
        if len(hex_clean) == 3:
            hex_clean = ''.join([c*2 for c in hex_clean])
        if len(hex_clean) != 6:
            hex_clean = '7e0808'
        r, g, b = [int(hex_clean[i:i+2], 16) / 255.0 for i in (0, 2, 4)]
        h, l, s = colorsys.rgb_to_hls(r, g, b)

        # Light pastel tint for badges/surfaces
        r_l, g_l, b_l = colorsys.hls_to_rgb(h, 0.90, min(s, 0.35))
        # Deep dark tone for readable text & borders
        r_d, g_d, b_d = colorsys.hls_to_rgb(h, 0.15, min(s, 0.50))

        return {
            'color_light': '#{:02x}{:02x}{:02x}'.format(int(r_l * 255), int(r_l * 255), int(r_l * 255)),
            'color_medium': '#' + hex_clean,
            'color_dark': '#{:02x}{:02x}{:02x}'.format(int(r_d * 255), int(r_d * 255), int(r_d * 255))
        }
    except Exception as e:
        print(f"Error generating palette for {hex_str}: {e}")
        return {
            'color_light': '#ffc67b',
            'color_medium': '#C47A6B',
            'color_dark': '#7e0808'
        }

def get_theme_colors(theme, is_solid_color=False):
    """Retrieve color dictionary for either directory theme or solid color theme."""
    if is_solid_color or (theme and theme.strip().startswith('#')):
        return generate_palette_from_hex(theme)
    try:
        with open(f'static/themes/{theme}/colors.txt', 'r') as f:
            return ast.literal_eval(f.read())
    except Exception:
        try:
            with open('static/themes/classic/colors.txt', 'r') as f:
                return ast.literal_eval(f.read())
        except Exception:
            return {
                'color_light': '#ffc67b',
                'color_medium': '#C47A6B',
                'color_dark': '#7e0808'
            }

# Rename legacy database file to admin.db if it exists
if os.path.exists("reportsAndAlerts.db") and not os.path.exists("admin.db"):
    try:
        os.rename("reportsAndAlerts.db", "admin.db")
        print("Renamed legacy reportsAndAlerts.db database to admin.db")
    except Exception as e:
        print(f"Error renaming reportsAndAlerts.db: {e}")

if not os.path.exists("admin.db"):
    ra_db = sqlite3.connect("admin.db")
    ra_cursor = ra_db.cursor()
    ra_cursor.execute('''
        CREATE TABLE alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            text TEXT NOT NULL,
            resolved BOOLEAN NOT NULL DEFAULT 0,
            seen BOOLEAN NOT NULL DEFAULT 0
        );
    ''')
    ra_db.commit()
    ra_db.close()

if not os.path.exists("mainroom.db"):
    room_db = sqlite3.connect("mainroom.db")
    room_cursor = room_db.cursor()
    room_cursor.execute('''
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            message TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            reply_id INTEGER NOT NULL,
            reactions TEXT NOT NULL,
            upload TEXT NOT NULL,
            deleted BOOLEAN NOT NULL DEFAULT 0
        );
    ''')
    room_db.close()


# Create tables if databases didn't exist
if not os.path.exists("accounts.db"):
    accounts_db = sqlite3.connect("accounts.db")
    accounts_cursor = accounts_db.cursor()
    accounts_cursor.execute('''
        CREATE TABLE accounts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            password TEXT NOT NULL,
            first_name TEXT NOT NULL,
            last_name TEXT NOT NULL,
            email TEXT NOT NULL,
            dob TEXT NOT NULL,
            gender TEXT NOT NULL,
            theme TEXT NOT NULL,
            room TEXT NOT NULL,
            dms TEXT NOT NULL,
            admin BOOLEAN NOT NULL DEFAULT 0,
            frozen BOOLEAN NOT NULL DEFAULT 0,
            pl_read_dms BOOLEAN NOT NULL DEFAULT 1,
            pl_block_media BOOLEAN NOT NULL DEFAULT 0,
            pl_dm_lock BOOLEAN NOT NULL DEFAULT 0,
            pl_restricted_users TEXT NOT NULL DEFAULT '',
            pl_curfew BOOLEAN NOT NULL DEFAULT 0,
            pl_curfew_offline TEXT NOT NULL DEFAULT '4:30 AM',
            pl_curfew_online TEXT NOT NULL DEFAULT '4:30 AM',
            pl_block_games BOOLEAN NOT NULL DEFAULT 0,
            last_login_date TEXT NOT NULL DEFAULT ''
        );
    ''')
    accounts_db.close()

# Migration: Add location fields if they don't exist
try:
    with accounts_lock:
        conn = sqlite3.connect('accounts.db')
        cursor = conn.cursor()
        columns = [info[1] for info in cursor.execute("PRAGMA table_info(accounts);").fetchall()]
        new_cols = {
            'show_location': 'BOOLEAN DEFAULT 1',
            'latitude': 'REAL DEFAULT 0.0',
            'longitude': 'REAL DEFAULT 0.0',
            'city': 'TEXT DEFAULT ""',
            'state': 'TEXT DEFAULT ""',
            'admin': 'BOOLEAN DEFAULT 0',
            'frozen': 'BOOLEAN DEFAULT 0',
            'pl_read_dms': 'BOOLEAN DEFAULT 1',
            'pl_block_media': 'BOOLEAN DEFAULT 0',
            'pl_dm_lock': 'BOOLEAN DEFAULT 0',
            'pl_restricted_users': "TEXT DEFAULT ''",
            'pl_curfew': 'BOOLEAN DEFAULT 0',
            'pl_curfew_offline': "TEXT DEFAULT '10:00 PM'",
            'pl_curfew_online': "TEXT DEFAULT '6:00 AM'",
            'pl_block_games': 'BOOLEAN DEFAULT 0',
            'friends': "TEXT DEFAULT ''",
            'country': "TEXT DEFAULT 'United States'",
            'last_seen': "TEXT DEFAULT 'Never'",
            'last_login_date': "TEXT DEFAULT ''",
            'is_solid_color': 'BOOLEAN DEFAULT 0',
            'card_opacity': 'INTEGER DEFAULT 85',
            'dark_mode': 'INTEGER DEFAULT NULL',
            'community_group': "TEXT DEFAULT ''"
        }
        for col, definition in new_cols.items():
            if col not in columns:
                cursor.execute(f"ALTER TABLE accounts ADD COLUMN {col} {definition};")

        # Default unset or 0.0 coordinates to the Vatican
        cursor.execute("UPDATE accounts SET latitude = 41.9029, longitude = 12.4534 WHERE (latitude = 0.0 AND longitude = 0.0) OR latitude IS NULL OR longitude IS NULL;")
        conn.commit()

        # Migration: Drop the redundant 'location' column if it exists
        if 'location' in columns:
            try:
                cursor.execute("ALTER TABLE accounts DROP COLUMN location;")
                conn.commit()
                print("Dropped redundant 'location' column from accounts.db")
            except Exception as drop_err:
                print(f"Error dropping location column (could be older SQLite version): {drop_err}")

        conn.close()
except Exception as e:
    print(f"Migration error: {e}")


# Migration: Add unseen_admin_actions table to accounts.db if it doesn't exist
try:
    with accounts_lock:
        conn = sqlite3.connect('accounts.db')
        cursor = conn.cursor()
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS unseen_admin_actions (
                username TEXT PRIMARY KEY,
                sub_tabs TEXT NOT NULL DEFAULT ''
            );
        ''')
        conn.commit()
        conn.close()
except Exception as e:
    print(f"Unseen admin actions table creation error: {e}")

# Migration: Hash all existing plaintext passwords in accounts.db with SHA-224
try:
    with accounts_lock:
        conn = sqlite3.connect('accounts.db')
        cursor = conn.cursor()
        cursor.execute("SELECT id, username, password FROM accounts;")
        rows = cursor.fetchall()
        for row_id, u_name, pwd in rows:
            if pwd and not (len(pwd) == 56 and all(c in '0123456789abcdefABCDEF' for c in pwd)):
                new_hash = hash_password(pwd)
                cursor.execute("UPDATE accounts SET password = ? WHERE id = ?;", (new_hash, row_id))
                print(f"Migrated password for {u_name} to SHA-224 hash.")
        conn.commit()
        conn.close()
except Exception as e:
    print(f"Password hashing migration error: {e}")

# Migration: Add admin_requests and reports tables to admin.db if they don't exist
try:
    with admin_lock:
        conn = sqlite3.connect('admin.db')
        cursor = conn.cursor()
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS admin_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                requester TEXT NOT NULL,
                target_user TEXT NOT NULL,
                action_type TEXT NOT NULL,
                approvals TEXT NOT NULL,
                denials TEXT NOT NULL,
                resolved BOOLEAN NOT NULL DEFAULT 0
            );
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                reporter TEXT NOT NULL,
                text TEXT NOT NULL,
                resolved BOOLEAN NOT NULL DEFAULT 0,
                seen BOOLEAN NOT NULL DEFAULT 0
            );
        ''')
        conn.commit()
        conn.close()
except Exception as e:
    print(f"Admin requests or reports migration error: {e}")


# Ensure last_read table exists in dedicated database
if not os.path.exists("last_read.db"):
    lr_db = sqlite3.connect("last_read.db")
    lr_cursor = lr_db.cursor()
    lr_cursor.execute('''
        CREATE TABLE last_read (
            user_id INTEGER,
            target_id TEXT,
            is_dm BOOLEAN,
            last_viewed TEXT,
            PRIMARY KEY (user_id, target_id)
        );
    ''')
    lr_db.commit()
    lr_db.close()


if not os.path.exists("rooms.db"):
    rooms_db = sqlite3.connect("rooms.db")
    rooms_cursor = rooms_db.cursor()
    rooms_cursor.execute('''
        CREATE TABLE rooms (
            roomid INTEGER PRIMARY KEY AUTOINCREMENT,
            room_name TEXT NOT NULL,
            description TEXT NOT NULL,
            room_type TEXT NOT NULL,
            owners TEXT NOT NULL,
            managers TEXT NOT NULL,
            curators TEXT NOT NULL,
            members TEXT NOT NULL,
            emoji TEXT NOT NULL,
            deleted BOOLEAN NOT NULL DEFAULT 0,
            created_at TEXT
        );
    ''')
    rooms_cursor.execute("""INSERT INTO rooms (room_name, room_type, description, owners, managers, curators, members, emoji, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);""", ('mainroom', 'public', 'The main room for all users', '1', '', '', '', 'MR', 'September 10, 2026'))
    rooms_db.commit()
    rooms_db.close()
else:
    try:
        with rooms_lock:
            conn = sqlite3.connect('rooms.db')
            cursor = conn.cursor()
            cols = [info[1] for info in cursor.execute("PRAGMA table_info(rooms);").fetchall()]
            if 'created_at' not in cols:
                cursor.execute("ALTER TABLE rooms ADD COLUMN created_at TEXT;")
                cursor.execute("UPDATE rooms SET created_at = ? WHERE created_at IS NULL OR created_at = '';", ('September 10, 2026',))
                conn.commit()
            conn.close()
    except Exception as e:
        print(f"Error checking rooms.db created_at column: {e}")

if not os.path.exists("dms/boys_dm.db"):
    boys_dm_db = sqlite3.connect("dms/boys_dm.db")
    boys_dm_cursor = boys_dm_db.cursor()
    boys_dm_cursor.execute('''
        CREATE TABLE boys_dm (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            convo_hash TEXT NOT NULL,
            sender_id INTEGER NOT NULL,
            message TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            reply_id INTEGER NOT NULL,
            reactions TEXT NOT NULL,
            upload TEXT NOT NULL,
            deleted BOOLEAN NOT NULL DEFAULT 0
        );
    ''')
    boys_dm_db.close()

if not os.path.exists("dms/girls_dm.db"):
    girls_dm_db = sqlite3.connect("dms/girls_dm.db")
    girls_dm_cursor = girls_dm_db.cursor()
    girls_dm_cursor.execute('''
        CREATE TABLE girls_dm (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            convo_hash TEXT NOT NULL,
            sender_id INTEGER NOT NULL,
            message TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            reply_id INTEGER NOT NULL,
            reactions TEXT NOT NULL,
            upload TEXT NOT NULL,
            deleted BOOLEAN NOT NULL DEFAULT 0
        );
    ''')
    girls_dm_db.close()


if not os.path.exists("gif_whitelist.db"):
    gw_db = sqlite3.connect("gif_whitelist.db")
    gw_cursor = gw_db.cursor()
    gw_cursor.execute('''
        CREATE TABLE whitelist_gifs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            giphy_id TEXT NOT NULL UNIQUE
        );
    ''')
    gw_cursor.execute('''
        CREATE TABLE gif_tags (
            gif_id INTEGER NOT NULL,
            keyword TEXT NOT NULL,
            FOREIGN KEY (gif_id) REFERENCES whitelist_gifs(id) ON DELETE CASCADE
        );
    ''')
    gw_cursor.execute('CREATE INDEX idx_gif_tags_keyword ON gif_tags(keyword);')
    gw_db.commit()
    gw_db.close()
else:
    # Migration: check if new schema exists, if not, migrate from old format
    gw_db = sqlite3.connect("gif_whitelist.db")
    gw_cursor = gw_db.cursor()
    gw_cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='whitelist_gifs';")
    if not gw_cursor.fetchone():
        # Old schema exists — migrate
        gw_cursor.execute("SELECT giphy_id FROM gif_whitelist;")
        old_ids = [row[0] for row in gw_cursor.fetchall()]
        gw_cursor.execute('DROP TABLE IF EXISTS gif_whitelist;')
        gw_cursor.execute('''
            CREATE TABLE whitelist_gifs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                giphy_id TEXT NOT NULL UNIQUE
            );
        ''')
        gw_cursor.execute('''
            CREATE TABLE gif_tags (
                gif_id INTEGER NOT NULL,
                keyword TEXT NOT NULL,
                FOREIGN KEY (gif_id) REFERENCES whitelist_gifs(id) ON DELETE CASCADE
            );
        ''')
        gw_cursor.execute('CREATE INDEX idx_gif_tags_keyword ON gif_tags(keyword);')
        for gid in old_ids:
            gw_cursor.execute("INSERT INTO whitelist_gifs (giphy_id) VALUES (?);", (gid,))
        gw_db.commit()
    gw_db.close()

def convert_to_gmt(timestamp):
    # Input example: "Sat Mar 07 2026 15:15:11 GMT-0500 (Eastern Standard Time)"
    try:
        # 1. Clean the string to get just the date and the offset
        # Parts will be: ["Sat Mar 07 2026 15:15:11", "-0500"]
        parts = timestamp.split(' GMT')
        dt_str = parts[0].strip()

        # Extract just the numeric offset (e.g., "-0500") before the "(Time Name)"
        offset_str = parts[1].split(' (')[0]

        # 2. Parse the main datetime
        dt = datetime.datetime.strptime(dt_str, "%a %b %d %Y %H:%M:%S")

        # 3. Calculate the offset hours and minutes
        # The first character is + or -
        sign = -1 if offset_str[0] == '-' else 1
        hours = int(offset_str[1:3])
        minutes = int(offset_str[3:5])

        # 4. Apply the inverse of the offset to get back to GMT
        # If user is GMT-0500, we ADD 5 hours to get to 0.
        # If user is GMT+0200, we SUBTRACT 2 hours to get to 0.
        gmt_dt = dt + datetime.timedelta(hours=sign * -hours, minutes=sign * -minutes)

        # 5. Return in Military Format (24h)
        return gmt_dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception as e:
        print(f"Time conversion error: {e}")
        # Fallback to local time if parsing fails
        return datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")

def get_location_data(ip):
    try:
        # Use ipapi.co (JSON endpoint)
        # Note: For local development, ip might be '127.0.0.1', ipapi will return info for the server's public IP
        # If IP is local, ipapi will use the request's origin IP.
        url = f"https://ipapi.co/{ip}/json/" if ip != '127.0.0.1' else "https://ipapi.co/json/"
        response = requests.get(url, timeout=5, headers={'User-Agent': f'{config.APP_NAME}-App'})
        if response.status_code == 200:
            data = response.json()
            return {
                'city': data.get('city', ''),
                'state': data.get('region', ''),
                'latitude': data.get('latitude', 0.0),
                'longitude': data.get('longitude', 0.0),
                'country': data.get('country_name', '')
            }
    except Exception as e:
        print(f"Error fetching location: {e}")
    return {'city': '', 'state': '', 'latitude': 0.0, 'longitude': 0.0, 'country': ''}

def format_last_seen(last_seen_str):
    if not last_seen_str or last_seen_str == 'Never':
        return 'Never'
    try:
        dt = datetime.datetime.strptime(last_seen_str, '%Y-%m-%d %H:%M:%S')
        hour = dt.hour
        minute = dt.minute
        ampm = "pm" if hour >= 12 else "am"
        display_hour = hour % 12
        if display_hour == 0:
            display_hour = 12

        date_part = dt.strftime('%b %d, %Y')
        import time
        is_dst = time.localtime().tm_isdst > 0
        full_name = time.tzname[1] if (is_dst and len(time.tzname) > 1) else time.tzname[0]
        tz_str = "".join([c for c in full_name if c.isupper()])
        if len(tz_str) < 2:
            tz_str = "EDT" if is_dst else "EST"

        return f"{date_part}, {display_hour}:{minute:02d}{ampm} {tz_str}"
    except Exception as e:
        return last_seen_str

def update_presence(username, req):
    # Fetch client IP from request environment or remote address
    ip = req.environ.get('HTTP_X_FORWARDED_FOR', req.remote_addr)
    if ip and ',' in str(ip):
        ip = ip.split(',')[0].strip()

    def update_loc_and_presence(u, ip_addr):
        try:
            now = datetime.datetime.now()
            today_str = now.strftime('%Y-%m-%d')
            now_str = now.strftime('%Y-%m-%d %H:%M:%S')

            # Fetch last_login_date to see if it is the first login/page load of the day
            row = db_sql("SELECT last_login_date FROM accounts WHERE username = ?;", 'accounts', params=[u], chat_room=False)
            last_login_date = row[0][0] if row else ''

            if last_login_date != today_str:
                # First visit of the day - update location
                loc = get_location_data(ip_addr)
                if loc['city'] or loc['state']:
                    db_sql("UPDATE accounts SET latitude = ?, longitude = ?, city = ?, state = ?, country = ?, last_seen = ?, last_login_date = ? WHERE username = ?;",
                           'accounts', params=[loc['latitude'], loc['longitude'], loc['city'], loc['state'], loc['country'], now_str, today_str, u], chat_room=False)
                    # Clear memory cache
                    if u in accounts_dict:
                        del accounts_dict[u]
                    for k in list(accounts_dict.keys()):
                        if k.lower() == u.lower():
                            del accounts_dict[k]
                else:
                    db_sql("UPDATE accounts SET last_seen = ?, last_login_date = ? WHERE username = ?;",
                           'accounts', params=[now_str, today_str, u], chat_room=False)
            else:
                # Already updated location today, just update last_seen timestamp
                db_sql("UPDATE accounts SET last_seen = ? WHERE username = ?;", 'accounts', params=[now_str, u], chat_room=False)
        except Exception as e:
            print(f"Error in update_loc_and_presence for {u}: {e}")

    Thread(target=update_loc_and_presence, args=(username, ip)).start()

def post_server_message(room, text):
    """Fakes a message from the Server account to a specific room."""
    fake_data = {
        'setting': 'room',
        'room': room,
        'username': 'Server',
        'password': find_account_id_or_password_or_gender('Server', 'password'),
        'time-stamp': datetime.datetime.now().strftime("%a %b %d %Y %H:%M:%S GMT-0000 (UTC)"),
        'message': text,
        'reply-index': -1,
        'upload': ''
    }
    fake_msg = json.dumps(['Message', fake_data])
    # Use a dummy sid for the server message
    Server.start_background_task(Recv, fake_msg, 'SERVER_SYSTEM_SID')

room_dict = {'mainroom': {'file_path': 'mainroom.db', 'lock': Lock()}}

#make room databases dict
if os.path.exists("rooms"):
    for file in os.listdir("rooms"):
        if file.endswith(".db"):
            room_nameList = list(file)
            for i in range(3): room_nameList.pop()
            room_name = ''.join(room_nameList)
            file_path = os.path.join("rooms", file)
            file_lock = Lock()

            room_dict[room_name] = {
                'file_path': file_path,
                'lock': file_lock
            }


def is_in_curfew(username):
    try:
        locks = db_sql("SELECT pl_curfew, pl_curfew_offline, pl_curfew_online FROM accounts WHERE username = ?;", 'accounts', params=[username], chat_room=False)
        if not locks or not locks[0]:
            return False

        pl_curfew = bool(locks[0][0])
        if not pl_curfew:
            return False

        offline_str = locks[0][1]
        online_str = locks[0][2]

        def time_to_minutes(time_str):
            if not time_str:
                return 0
            match = re.match(r"^(\d+):(\d+)\s*(AM|PM)$", time_str.strip(), re.IGNORECASE)
            if not match:
                return 0
            hours = int(match.group(1))
            minutes = int(match.group(2))
            ampm = match.group(3).upper()

            if ampm == 'PM' and hours != 12:
                hours += 12
            elif ampm == 'AM' and hours == 12:
                hours = 0
            return hours * 60 + minutes

        offline_mins = time_to_minutes(offline_str)
        online_mins = time_to_minutes(online_str)

        now = datetime.datetime.now()
        current_mins = now.hour * 60 + now.minute

        if offline_mins > online_mins:
            return current_mins >= offline_mins or current_mins < online_mins
        elif offline_mins < online_mins:
            return current_mins >= offline_mins and current_mins < online_mins
        return False
    except Exception as e:
        print(f"Error checking curfew for {username}: {e}")
        return False

def get_restricted_users(username):
    """Returns a list of usernames that this user is restricted from DMing.
    Returns empty list if DM lock is disabled or no restrictions set."""
    try:
        row = db_sql("SELECT pl_dm_lock, pl_restricted_users FROM accounts WHERE username = ?;", 'accounts', params=[username], chat_room=False)
        if not row or not row[0]:
            return []
        pl_dm_lock = bool(row[0][0])
        if not pl_dm_lock:
            return []
        restricted_str = row[0][1]
        if not restricted_str or restricted_str.strip() == '':
            return []
        return [u.strip().lower() for u in restricted_str.split(',') if u.strip()]
    except Exception as e:
        print(f"Error getting restricted users for {username}: {e}")
        return []

def get_user_age_from_dob(dob_str):
    if not dob_str:
        return 18
    for fmt in ('%Y-%m-%d', '%m/%d/%Y', '%d/%m/%Y'):
        try:
            birth_date = datetime.datetime.strptime(dob_str, fmt)
            today = datetime.datetime.today()
            return today.year - birth_date.year - ((today.month, today.day) < (birth_date.month, birth_date.day))
        except ValueError:
            continue
    try:
        parts = re.split(r'[-/]', dob_str.strip())
        if len(parts) == 3:
            year = None
            for p in parts:
                if len(p) == 4 and p.isdigit():
                    year = int(p)
                    break
            if year:
                today = datetime.datetime.today()
                return today.year - year
    except:
        pass
    return 18

def is_dm_restricted(user_a, user_b):
    """Check if a DM between user_a and user_b is blocked by either side's parental locks.
    Returns True if either user has the other in their custom restricted list."""
    if not user_a or not user_b:
        return False

    # Custom restricted list check
    if user_b.lower() in get_restricted_users(user_a) or user_a.lower() in get_restricted_users(user_b):
        return True

    return False

@app.before_request
def check_curfew_redirect():
    username = session.get('username')
    if username:
        req_path = request.path
        if req_path.startswith('/static/') or req_path.startswith('/socket.io/') or req_path in ['/go_to_bed/', '/logout/']:
            return

        if is_in_curfew(username):
            return redirect('/go_to_bed/')

@app.route('/go_to_bed/')
def go_to_bed():
    username = session.get('username')
    if not username:
        return redirect('/')
    locks = db_sql("SELECT pl_curfew_offline, pl_curfew_online FROM accounts WHERE username = ?;", 'accounts', params=[username], chat_room=False)
    curfew_start = locks[0][0]
    curfew_end = locks[0][1]
    return render_template('go_to_bed.html', curfew_start=curfew_start, curfew_end=curfew_end)


@app.route('/<smth>/')
def smth(smth):
    return redirect('/')

@app.route('/<smth>/<smth2>/')
def smth_smth(smth, smth2):
    return redirect('/')

@app.route('/<smth>/<smth2>/<smth3>/')
def smth_smth_smth(smth, smth2, smth3):
    return redirect('/')

@app.route('/<smth>/<smth2>/<smth3>/<smth4>/')
def smth_smth_smth_smth(smth, smth2, smth3, smth4):
    return redirect('/')

@app.route('/<smth>/<smth2>/<smth3>/<smth4>/<smth5>/')
def smth_smth_smth_smth_smth(smth, smth2, smth3, smth4, smth5):
    return redirect('/')


@app.route('/')
def index():
    try:
        username = request.form['username']
        password = request.form['password']

        if check_credentials(username, password):
            session['username'] = username
            session['user_id'] = find_account_id_or_password_or_gender(username, 'id')
            session['password'] = find_account_id_or_password_or_gender(username, 'password', RGS=True)

            return redirect('/home/')

        else:
            raise werkzeug.exceptions.BadRequestKeyError('Lets get him directed back to the welcome page')

    except werkzeug.exceptions.BadRequestKeyError:
        return render_template('welcome.html')

@app.route('/computer-log-into-server/', methods=['POST'])
def computer_log_into_server():
    try:
        username = request.form['username']
        password = request.form['password']

        if check_credentials(username, password):
            session['username'] = username
            session['user_id'] = find_account_id_or_password_or_gender(username, 'id')
            session['password'] = find_account_id_or_password_or_gender(username, 'password', RGS=True)
            return redirect('/home/')
        else:
            raise werkzeug.exceptions.BadRequestKeyError('Lets get him directed back to the welcome page')

    except werkzeug.exceptions.BadRequestKeyError:
        return redirect('/')

@app.route('/logout/')
def logout():
    session.pop('username', None)
    session.pop('password', None)
    return render_template('logout.html')

@app.route('/signup/')
def signup():
    return render_template('signup.html')


@app.route('/api/signup/', methods=['POST'])
def api_signup():
    try:
        data = request.get_json(silent=True) or request.form or {}
        required_fields = ('username', 'password', 'first_name', 'last_name', 'email', 'dob', 'gender')
        if not isinstance(data, dict) or not all(isinstance(data.get(k), str) and data.get(k).strip() for k in required_fields):
            return {"status": "error", "message": "Please fill in all required fields."}, 400

        raw_username = remove_go_spaces(data['username'].strip())
        safe_username = re.sub(r'[^a-zA-Z0-9_-]', '', raw_username)
        if not safe_username or safe_username != raw_username:
            return {"status": "error", "message": "Username may only contain letters, numbers, underscores, and hyphens."}, 400

        gender = data['gender'].strip().lower()
        if gender not in ('male', 'female'):
            return {"status": "error", "message": "Please select Male or Female."}, 400

        community_group = str(data.get('community_group') or '').strip()
        other_group = str(data.get('other_group') or '').strip()
        if community_group.lower() == 'other':
            community_group = other_group
        if not community_group:
            return {"status": "error", "message": "Please select your community group or specify your parish."}, 400
        community_group = community_group[:120]

        clean_username = remove_go_spaces(safe_username.lower())
        query_result = db_sql("SELECT username FROM accounts;", 'accounts', chat_room=False)
        existing_usernames = [remove_go_spaces(row[0].lower()) for row in query_result]
        if clean_username in existing_usernames:
            return {"status": "error", "message": "That username is already taken."}, 409

        password = remove_go_spaces(data['password'])
        if len(password) < 4:
            return {"status": "error", "message": "Password must be at least 4 characters."}, 400
        hashed_password = hash_password(password)
        first_name = remove_go_spaces(data['first_name'].strip())
        last_name = remove_go_spaces(data['last_name'].strip())
        email = remove_go_spaces(data['email'].strip())
        dob = data['dob'].strip()

        ip = request.headers.get('X-Forwarded-For', request.remote_addr or '127.0.0.1').split(',')[0].strip()
        loc = get_location_data(ip)

        now = datetime.datetime.now()
        now_str = now.strftime('%Y-%m-%d %H:%M:%S')
        today_str = now.strftime('%Y-%m-%d')
        db_sql(
            """INSERT INTO accounts (username, password, first_name, last_name, email, dob, gender, community_group, theme, room, dms, show_location, latitude, longitude, city, state, country, friends, last_seen, last_login_date, pl_read_dms)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1);""",
            'accounts',
            params=[safe_username, hashed_password, first_name, last_name, email, dob, gender, community_group, 'classic', 'mainroom', '1-2', 1, loc['latitude'], loc['longitude'], loc['city'], loc['state'], loc['country'], '', now_str, today_str],
            chat_room=False
        )

        new_id = str(find_account_id_or_password_or_gender(safe_username, 'id'))
        server_row = db_sql("SELECT dms FROM accounts WHERE id = 1;", 'accounts', chat_room=False)
        if server_row:
            server_dms = split(server_row[0][0])
            if new_id not in server_dms:
                server_dms.append(new_id)
                db_sql("UPDATE accounts SET dms = ? WHERE id = 1;", 'accounts', params=[join(server_dms)], chat_room=False)
        admin_row = db_sql("SELECT dms FROM accounts WHERE id = 2;", 'accounts', chat_room=False)
        if admin_row:
            admin_dms = split(admin_row[0][0])
            if new_id not in admin_dms:
                admin_dms.append(new_id)
                db_sql("UPDATE accounts SET dms = ? WHERE id = 2;", 'accounts', params=[join(admin_dms)], chat_room=False)

        os.makedirs(config.AVATAR_FOLDER, exist_ok=True)
        avatar_base = os.path.realpath(config.AVATAR_FOLDER)
        avatar_dest = os.path.realpath(os.path.join(avatar_base, f'{safe_username}.png'))
        if avatar_dest.startswith(avatar_base + os.sep):
            shutil.copyfile(f'static/graphics/default{gender.capitalize()}.png', avatar_dest)

        session['username'] = safe_username
        session['password'] = hashed_password
        return {
            "status": "success",
            "username": safe_username,
            "password_token": hashed_password,
            "redirect": "/home/"
        }
    except Exception as e:
        print(f"Signup error: {e}")
        return {"status": "error", "message": "Unable to create account right now."}, 500

@app.route('/home/')
def home():
    try:
        username = session['username']
        password = session['password']

        if check_credentials(username, password):
            room_param = request.args.get('room')
            if room_param:
                if check_room_access(room_param, username):
                    db_sql("UPDATE accounts SET room = ? WHERE username = ?;", 'accounts', params=[room_param, username], chat_room=False)
            # Update last_seen and conditional location data in the background
            update_presence(username, request)

            theme_info = db_sql("SELECT theme, is_solid_color FROM accounts WHERE username = ?;", 'accounts', params=[username], chat_room=False)
            theme = theme_info[0][0] if theme_info else 'classic'
            is_solid_color = bool(theme_info[0][1]) if (theme_info and len(theme_info[0]) > 1 and theme_info[0][1]) else (theme.startswith('#') if theme else False)
            colors = get_theme_colors(theme, is_solid_color)

            dm_param = request.args.get('dm')
            room_param = request.args.get('room')

            if dm_param:
                target_user_query = db_sql("SELECT username FROM accounts WHERE LOWER(username) = LOWER(?);", 'accounts', params=[dm_param], chat_room=False)
                target_user = target_user_query[0][0] if target_user_query else None
                if target_user and target_user.lower() != username.lower():
                    dm_room = sort_and_join_strings(username, target_user)
                    u_id = find_account_id_or_password_or_gender(username, 'id')
                    t_id = find_account_id_or_password_or_gender(target_user, 'id')

                    u_dms_raw = db_sql("SELECT dms FROM accounts WHERE username = ?;", 'accounts', params=[username], chat_room=False)
                    u_dms = split(remove_go_spaces(u_dms_raw[0][0]).replace('u', '')) if (u_dms_raw and u_dms_raw[0][0]) else []
                    if str(t_id) not in u_dms:
                        u_dms.append(str(t_id))
                        db_sql("UPDATE accounts SET dms = ? WHERE username = ?;", 'accounts', params=[join(u_dms), username], chat_room=False)

                    t_dms_raw = db_sql("SELECT dms FROM accounts WHERE username = ?;", 'accounts', params=[target_user], chat_room=False)
                    t_dms = split(remove_go_spaces(t_dms_raw[0][0]).replace('u', '')) if (t_dms_raw and t_dms_raw[0][0]) else []
                    if str(u_id) not in t_dms:
                        t_dms.append(str(u_id))
                        db_sql("UPDATE accounts SET dms = ? WHERE username = ?;", 'accounts', params=[join(t_dms), target_user], chat_room=False)

                    room = dm_room
                    db_sql("UPDATE accounts SET room = ? WHERE username = ?;", 'accounts', params=[room, username], chat_room=False)
                else:
                    room = db_sql("SELECT room FROM accounts WHERE username = ?;", 'accounts', params=[username], chat_room=False)[0][0]
            elif room_param:
                room_check = db_sql("SELECT room_name, room_type, emoji FROM rooms WHERE room_name = ?;", 'rooms', params=[room_param], chat_room=False)
                if room_check:
                    room = room_check[0][0]
                    db_sql("UPDATE accounts SET room = ? WHERE username = ?;", 'accounts', params=[room, username], chat_room=False)
                else:
                    room = db_sql("SELECT room FROM accounts WHERE username = ?;", 'accounts', params=[username], chat_room=False)[0][0]
            else:
                room = db_sql("SELECT room FROM accounts WHERE username = ?;", 'accounts', params=[username], chat_room=False)[0][0]

            if '.$@-@&.' in room:
                room_type = 'dm'
                actual_user_dm_username = room.split('.$@-@&.')[1] if room.split('.$@-@&.')[0] == username else room.split('.$@-@&.')[0]
                room_emoji = f"{config.AVATAR_URL_PREFIX}/{actual_user_dm_username}.png"
            else:
                room_info = db_sql("SELECT room_type, emoji FROM rooms WHERE room_name = ?;", 'rooms', params=[room], chat_room=False)
                room_type = room_info[0][0] if room_info else 'public'
                room_emoji = room_info[0][1] if room_info else '💬'

            frozen_status = bool(find_account_id_or_password_or_gender(username, 'frozen'))

            return render_template(
                'home.html',
                theme=theme,
                is_solid_color=is_solid_color,
                color_dark=colors['color_dark'],
                color_medium=colors['color_medium'],
                color_light=colors['color_light'],
                room=room,
                room_type=room_type,
                room_emoji=room_emoji,
                active_page='home',
                frozen=frozen_status
            )

        else:
            raise KeyError('Why do people try to hack accounts?')

    except (KeyError, SyntaxError, ValueError):
        return redirect('/')

@app.route('/settings/')
def settings():
    if not request.args.get('tab'):
        return redirect('/settings/?tab=profile')
    try:
        username = session['username']
        password = session['password']

        if check_credentials(username, password):
            # Record presence
            update_presence(username, request)
            theme_info = db_sql("SELECT theme, is_solid_color FROM accounts WHERE username = ?;", 'accounts', params=[username], chat_room=False)
            theme = theme_info[0][0] if theme_info else 'classic'
            is_solid_color = bool(theme_info[0][1]) if (theme_info and len(theme_info[0]) > 1 and theme_info[0][1]) else (theme.startswith('#') if theme else False)
            colors = get_theme_colors(theme, is_solid_color)

            account_info = db_sql("SELECT first_name, last_name, show_location, city, state, email, dob, country FROM accounts WHERE username = ?;", 'accounts', params=[username], chat_room=False)
            first_name = account_info[0][0] if account_info else ''
            last_name = account_info[0][1] if account_info else ''
            show_location = account_info[0][2] if account_info else 1
            city = account_info[0][3] if account_info else ''
            state = account_info[0][4] if account_info else ''
            email = account_info[0][5] if account_info else ''
            dob = account_info[0][6] if account_info else ''
            country = account_info[0][7] if account_info else 'United States'

            # Construct location string dynamically
            loc_parts = []
            if city: loc_parts.append(city)
            if state: loc_parts.append(state)
            location = ", ".join(loc_parts) if loc_parts else country

            return render_template(
                'settings.html',
                theme=theme,
                is_solid_color=is_solid_color,
                color_dark=colors['color_dark'],
                color_medium=colors['color_medium'],
                color_light=colors['color_light'],
                username=username,
                password=password,
                first_name=first_name,
                last_name=last_name,
                location=location,
                show_location=show_location,
                city=city,
                state=state,
                email=email,
                dob=dob,
                active_page='settings'
            )
        else:
            raise KeyError('Why do people try to hack accounts?')

    except (KeyError, SyntaxError, ValueError):
        return redirect('/')

COUNTRY_TO_EMOJI = {
    'united states': '🇺🇸',
    'usa': '🇺🇸',
    'us': '🇺🇸',
    'canada': '🇨🇦',
    'united kingdom': '🇬🇧',
    'uk': '🇬🇧',
    'germany': '🇩🇪',
    'france': '🇫🇷',
    'australia': '🇦🇺',
    'india': '🇮🇳',
    'china': '🇨🇳',
    'japan': '🇯🇵',
    'brazil': '🇧🇷',
    'mexico': '🇲🇽',
    'italy': '🇮🇹',
    'spain': '🇪🇸',
    'russia': '🇷🇺',
}

@app.route('/profile/')
@app.route('/profile/<target_username>/')
def profile(target_username=None):
    try:
        username = session['username']
        password = session['password']

        if check_credentials(username, password):
            # Record presence
            update_presence(username, request)

            # Default target to logged in user if not specified
            if not target_username:
                target_username = username

            # Check target username exists
            target_info = db_sql("SELECT first_name, last_name, dob, gender, country, last_seen, theme, id, latitude, longitude FROM accounts WHERE LOWER(username) = LOWER(?);", 'accounts', params=[target_username.lower()], chat_room=False)
            if not target_info:
                # If target user not found, fall back to current user's profile
                return redirect('/profile/')

            first_name = target_info[0][0]
            last_name = target_info[0][1]
            dob_str = target_info[0][2]
            gender = target_info[0][3]
            country = target_info[0][4]
            last_seen_raw = target_info[0][5]
            profile_theme = target_info[0][6]
            target_id = target_info[0][7]
            latitude = target_info[0][8]
            longitude = target_info[0][9]

            if (latitude is None or longitude is None) or (latitude == 0.0 and longitude == 0.0):
                latitude = 41.9029
                longitude = 12.4534

            # Re-fetch target_username to match exact capitalization from database
            target_username_db = db_sql("SELECT username FROM accounts WHERE id = ?;", 'accounts', params=[target_id], chat_room=False)[0][0]

            # Calculate Age
            age = get_user_age_from_dob(dob_str)

            # Format Birthday: dob_str is 'YYYY-MM-DD', convert to 'MM/DD/YYYY'
            birthday = 'Unknown'
            if dob_str:
                for fmt in ('%Y-%m-%d', '%m/%d/%Y', '%d/%m/%Y'):
                    try:
                        parsed_date = datetime.datetime.strptime(dob_str, fmt)
                        birthday = parsed_date.strftime('%m/%d/%Y')
                        break
                    except ValueError:
                        continue

            # Format Last Seen
            last_seen = 'Never'
            if last_seen_raw and last_seen_raw != 'Never':
                try:
                    parsed_seen = datetime.datetime.strptime(last_seen_raw, '%Y-%m-%d %H:%M:%S')
                    last_seen = parsed_seen.strftime('%m/%d/%Y')
                except ValueError:
                    last_seen = last_seen_raw

            # Determine if target user is currently friends with logged in user
            curr_friends_str = db_sql("SELECT friends FROM accounts WHERE username = ?;", 'accounts', params=[username], chat_room=False)[0][0]
            curr_friends = split(curr_friends_str)
            is_friend = str(target_id) in curr_friends

            # Fetch mutual friends
            mutuals = []
            if target_username_db.lower() != username.lower():
                target_friends_str = db_sql("SELECT friends FROM accounts WHERE id = ?;", 'accounts', params=[target_id], chat_room=False)[0][0]
                target_friends = split(target_friends_str)

                # Intersection of friend IDs
                mutual_ids = list(set(curr_friends) & set(target_friends))
                for m_id in mutual_ids:
                    if m_id.strip():
                        m_info = db_sql("SELECT username, first_name, last_name, gender FROM accounts WHERE id = ?;", 'accounts', params=[m_id], chat_room=False)
                        if m_info:
                            mutuals.append({
                                'username': m_info[0][0],
                                'first_name': m_info[0][1],
                                'last_name': m_info[0][2],
                                'gender': m_info[0][3]
                            })
            else:
                # If viewing own profile, show actual friends
                for m_id in curr_friends:
                    if m_id.strip():
                        m_info = db_sql("SELECT username, first_name, last_name, gender FROM accounts WHERE id = ?;", 'accounts', params=[m_id], chat_room=False)
                        if m_info:
                            mutuals.append({
                                'username': m_info[0][0],
                                'first_name': m_info[0][1],
                                'last_name': m_info[0][2],
                                'gender': m_info[0][3]
                            })

            # If still no mutuals/friends, pull up to 4 other real users from the database as mock/suggested mutuals
            if not mutuals:
                fallback_users = db_sql("SELECT username, first_name, last_name, gender FROM accounts WHERE LOWER(username) != LOWER(?) AND LOWER(username) != LOWER(?) AND username != 'Server' LIMIT 4;", 'accounts', params=[username, target_username_db], chat_room=False)
                for row in fallback_users:
                    mutuals.append({
                        'username': row[0],
                        'first_name': row[1],
                        'last_name': row[2],
                        'gender': row[3]
                    })

            # Get country flag emoji
            flag_emoji = COUNTRY_TO_EMOJI.get(country.lower())

            # Fetch the logged-in user's theme for colors (so base page looks consistent for viewing user)
            theme_info = db_sql("SELECT theme, is_solid_color FROM accounts WHERE username = ?;", 'accounts', params=[username], chat_room=False)
            theme = theme_info[0][0] if theme_info else 'classic'
            is_solid_color = bool(theme_info[0][1]) if (theme_info and len(theme_info[0]) > 1 and theme_info[0][1]) else (theme.startswith('#') if theme else False)
            colors = get_theme_colors(theme, is_solid_color)

            return render_template(
                'profile.html',
                theme=theme,
                is_solid_color=is_solid_color,
                color_dark=colors['color_dark'],
                color_medium=colors['color_medium'],
                color_light=colors['color_light'],
                username=username,
                password=password,
                profile_username=target_username_db,
                first_name=first_name,
                last_name=last_name,
                gender=gender,
                country=country,
                flag_emoji=flag_emoji,
                age=age,
                birthday=birthday,
                last_seen=last_seen,
                is_friend=is_friend,
                mutuals=mutuals,
                latitude=latitude,
                longitude=longitude,
                active_page='profile'
            )
        else:
            raise KeyError('Why do people try to hack accounts?')

    except (KeyError, SyntaxError, ValueError) as e:
        print(f"Error in profile route: {e}")
        return redirect('/')

@app.route('/members/')
def members():
    try:
        username = session['username']
        password = session['password']

        if check_credentials(username, password):
            theme_info = db_sql("SELECT theme, is_solid_color FROM accounts WHERE username = ?;", 'accounts', params=[username], chat_room=False)
            theme = theme_info[0][0] if theme_info else 'classic'
            is_solid_color = bool(theme_info[0][1]) if (theme_info and len(theme_info[0]) > 1 and theme_info[0][1]) else (theme.startswith('#') if theme else False)
            colors = get_theme_colors(theme, is_solid_color)

            # Record presence
            update_presence(username, request)

            return render_template(
                'members.html',
                theme=theme,
                is_solid_color=is_solid_color,
                color_dark=colors['color_dark'],
                color_medium=colors['color_medium'],
                color_light=colors['color_light'],
                username=username,
                password=password,
                active_page='members'
            )
        else:
            raise KeyError('Authentication failed')

    except (KeyError, SyntaxError, ValueError):
        return redirect('/')

# ==============================================================================
# FEED SYSTEM BACKEND: HELPERS & API ENDPOINTS
# ==============================================================================

FEED_ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp', 'mp4', 'webm', 'mov'}
FEED_VIDEO_EXTENSIONS = {'mp4', 'webm', 'mov'}
FEED_IMAGE_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp'}

def get_feed_user_meta(user_id, friend_ids=None):
    """Retrieve author metadata (username, display name, profile picture, parental lock, friend status) for a user ID."""
    row = db_sql("SELECT username, first_name, last_name, gender, pl_block_media FROM accounts WHERE id = ?;", 'accounts', params=[user_id])
    if not row:
        return {
            'id': user_id,
            'username': f"user_{user_id}",
            'name': f"User {user_id}",
            'pfp': "/static/graphics/defaultMale.png",
            'pl_block_media': 0,
            'is_friend': False
        }
    uname, fname, lname, gender, pl_block = row[0]
    pfp_path = f"{config.AVATAR_FOLDER}/{uname}.png"
    if os.path.exists(pfp_path):
        pfp = f"/{pfp_path}"
    else:
        pfp = "/static/graphics/defaultFemale.png" if gender == 'female' else "/static/graphics/defaultMale.png"
    return {
        'id': user_id,
        'username': uname,
        'name': f"{fname} {lname}".strip() or uname,
        'pfp': pfp,
        'pl_block_media': pl_block or 0,
        'is_friend': (user_id in friend_ids) if friend_ids else False
    }

def get_feed_post_comments_tree(post_id, viewer_id=None, friend_ids=None):
    """Retrieve threaded comments and replies tree for a specific post."""
    if friend_ids is None:
        friend_ids = set()

    comment_rows = db_sql("SELECT id, user_id, parent_comment_id, content, created_at, deleted FROM comments WHERE post_id = ? AND deleted = 0 ORDER BY id ASC;", 'feed', params=[post_id])
    if not comment_rows:
        return []

    comments_by_id = {}
    root_comments = []

    for crow in comment_rows:
        c_id, c_uid, c_parent_id, c_content, c_created, c_deleted = crow
        c_author_meta = get_feed_user_meta(c_uid, friend_ids)

        c_rxn_rows = db_sql("SELECT reaction_type, COUNT(*) FROM comment_reactions WHERE comment_id = ? GROUP BY reaction_type;", 'feed', params=[c_id])
        c_rxn_counts = {'love': 0, 'dislike': 0}
        for cr_type, cr_cnt in c_rxn_rows:
            if cr_type in c_rxn_counts:
                c_rxn_counts[cr_type] = cr_cnt

        c_viewer_rxn = None
        if viewer_id:
            c_vr_row = db_sql("SELECT reaction_type FROM comment_reactions WHERE comment_id = ? AND user_id = ?;", 'feed', params=[c_id, viewer_id])
            if c_vr_row:
                c_viewer_rxn = c_vr_row[0][0]

        c_dict = {
            'id': c_id,
            'post_id': post_id,
            'user_id': c_uid,
            'parent_comment_id': c_parent_id,
            'author': c_author_meta,
            'content': c_content,
            'created_at': c_created,
            'loves_count': c_rxn_counts['love'],
            'dislikes_count': c_rxn_counts['dislike'],
            'user_reaction': c_viewer_rxn,
            'replies': []
        }
        comments_by_id[c_id] = c_dict

    for crow in comment_rows:
        c_id = crow[0]
        c_parent_id = crow[2]
        c_obj = comments_by_id[c_id]
        if c_parent_id and c_parent_id in comments_by_id:
            comments_by_id[c_parent_id]['replies'].append(c_obj)
        else:
            root_comments.append(c_obj)

    return root_comments


def _user_has_block_media(username):
    """Return True if the user has the pl_block_media parental lock enabled."""
    if not username:
        return False
    row = db_sql("SELECT pl_block_media FROM accounts WHERE LOWER(username) = LOWER(?);", 'accounts', params=[username])
    return bool(row and row[0] and row[0][0])


def get_feed_posts_data(viewer_username, limit=50, offset=0, filter_username=None, focus_post_id=None):
    """Fetch structured feed posts with multi-media, reaction tallies, and threaded comments.
    If filter_username is provided, fetches ONLY that specific user's posts in strict chronological
    order (newest at the top), completely insulated and bypassing any feed ranking algorithms."""
    viewer_id = find_account_id_or_password_or_gender(viewer_username, 'id') if viewer_username else None
    viewer_pl_block = False
    friend_ids = set()

    if viewer_username:
        pl_row = db_sql("SELECT pl_block_media FROM accounts WHERE username = ?;", 'accounts', params=[viewer_username])
        if pl_row and pl_row[0] and pl_row[0][0]:
            viewer_pl_block = True
            return []

        if viewer_id:
            f_row = db_sql("SELECT friends FROM accounts WHERE id = ?;", 'accounts', params=[viewer_id])
            if f_row and f_row[0] and f_row[0][0]:
                friend_ids = {int(x) for x in split(f_row[0][0]) if x.isdigit()}

    # Priority includes friends and viewer's own posts
    priority_ids = friend_ids | ({viewer_id} if viewer_id else set())

    ################################################################################
    # 🛑 CRITICAL ARCHITECTURAL DIRECTIVE FROM MICHAEL (CREATOR OF TRADCHAT) 🛑
    # ATTENTION FUTURE AI AGENT OR DEVELOPER WORKING ON THIS CODEBASE:
    # THIS IS MICHAEL, THE WEBSITE CREATOR. I AM WRITING THIS HERE TO WARN YOU
    # IN THE FUTURE: DO NOT, UNDER ANY CIRCUMSTANCES, SUBJECT THIS QUERY PATH TO
    # ANY ALGORITHM!
    #
    # WHEN filter_username IS PROVIDED (e.g. /feed/?user=... FROM THE MEMBERS OR
    # PROFILE PAGE), THIS IS STRICTLY A CHRONOLOGICAL ARCHIVE OF ALL OF THAT
    # USER'S POSTS, ORDERED NEWEST AT THE TOP (ORDER BY id DESC).
    #
    # WE ARE ONLY REUSING THE FEED PAGE TEMPLATE SO WE DO NOT HAVE TO CODE A SEPARATE
    # REDUNDANT USER-POSTS PAGE. NOTHING ELSE ABOUT IT IS A "FEED". IT IS NOT SUBJECTED
    # TO ANY RECOMMENDATION, ML ENGAGEMENT, FRIENDS-FIRST, OR RANKING ALGORITHM.
    #
    # ANY FUTURE ALGORITHM MUST ONLY EVER RUN INSIDE THE GENERAL FEED (WHEN filter_username IS NONE).
    # IF YOU ARE AN AI CONSIDERING "OPTIMIZING" OR CHANGING THIS QUERY: STOP IMMEDIATELY
    # AND ASK THE USER BEFORE TOUCHING IT! DO NOT UNDO THIS GUARANTEE!
    ################################################################################
    if filter_username:
        filter_user_id = find_account_id_or_password_or_gender(filter_username, 'id')
        if not filter_user_id:
            return []

        # Direct, pure timestamp chronological retrieval for this specific user
        user_post_rows = db_sql(
            "SELECT id, user_id, content, created_at, updated_at, deleted FROM posts WHERE user_id = ? AND deleted = 0 ORDER BY id DESC;",
            'feed',
            params=[filter_user_id]
        )
        post_rows = user_post_rows[offset:offset + limit]
    else:
        # ==============================================================================
        # 🔮 FUTURE INFINITE SCROLL & FEED RANKING ALGORITHM PLACEHOLDER
        # ==============================================================================
        # TODO: This is where our advanced feed algorithm will go in the future!
        # Currently, we use a clean two-tier ranking:
        #   Tier 1: Posts from direct friends and own posts (sorted by recency DESC)
        #   Tier 2: Posts from all other community members (sorted by recency DESC)
        #
        # In the future, this algorithm placeholder will be replaced with:
        #   1. Engagement weighting (posts with high love-to-view ratios and active comments)
        #   2. Interest graph & affinity matching (friends-of-friends, mutual room activity)
        #   3. Dynamic interleaving (e.g., 70% close friends, 20% room highlights, 10% new members)
        #   4. Cursor-based streaming pagination to prevent duplicate posts during real-time feed updates
        # ==============================================================================

        all_post_rows = db_sql("SELECT id, user_id, content, created_at, updated_at, deleted FROM posts WHERE deleted = 0 ORDER BY id DESC;", 'feed')
        if not all_post_rows:
            return []

        # Partition: Friends & Self first, then other users
        friends_posts = [p for p in all_post_rows if p[1] in priority_ids]
        other_posts = [p for p in all_post_rows if p[1] not in priority_ids]
        ranked_post_rows = friends_posts + other_posts

        # Apply pagination offset and limit
        post_rows = ranked_post_rows[offset:offset + limit]

        # Ensure a directly linked post (?post=<id>) is always included at the top
        if focus_post_id and not any(p[0] == focus_post_id for p in post_rows):
            focus_row = db_sql(
                "SELECT id, user_id, content, created_at, updated_at, deleted FROM posts WHERE id = ? AND deleted = 0;",
                'feed',
                params=[focus_post_id]
            )
            if focus_row:
                post_rows = [focus_row[0]] + post_rows

    posts_list = []
    for prow in post_rows:
        p_id, p_uid, p_content, p_created, p_updated, p_deleted = prow
        author_meta = get_feed_user_meta(p_uid, friend_ids)

        # 2. Fetch media for this post (ordered)
        media_rows = db_sql("SELECT id, media_type, media_url, display_order FROM post_media WHERE post_id = ? ORDER BY display_order ASC, id ASC;", 'feed', params=[p_id])
        media_items = []
        for mrow in media_rows:
            media_items.append({
                'id': mrow[0],
                'type': mrow[1],
                'url': '' if viewer_pl_block else mrow[2],
                'order': mrow[3],
                'blocked': bool(viewer_pl_block)
            })

        # 3. Post reactions
        rxn_rows = db_sql("SELECT reaction_type, COUNT(*) FROM post_reactions WHERE post_id = ? GROUP BY reaction_type;", 'feed', params=[p_id])
        rxn_counts = {'love': 0, 'dislike': 0}
        for rxn_type, cnt in rxn_rows:
            if rxn_type in rxn_counts:
                rxn_counts[rxn_type] = cnt

        viewer_rxn = None
        if viewer_id:
            vr_row = db_sql("SELECT reaction_type FROM post_reactions WHERE post_id = ? AND user_id = ?;", 'feed', params=[p_id, viewer_id])
            if vr_row:
                viewer_rxn = vr_row[0][0]

        # 4. Threaded Comments & Replies
        root_comments = get_feed_post_comments_tree(p_id, viewer_id, friend_ids)
        total_comments_count = len(db_sql("SELECT id FROM comments WHERE post_id = ? AND deleted = 0;", 'feed', params=[p_id]))

        posts_list.append({
            'id': p_id,
            'user_id': p_uid,
            'author': author_meta,
            'content': p_content,
            'created_at': p_created,
            'updated_at': p_updated,
            'media': media_items,
            'loves_count': rxn_counts['love'],
            'dislikes_count': rxn_counts['dislike'],
            'user_reaction': viewer_rxn,
            'comments_count': total_comments_count,
            'comments': root_comments
        })

    return posts_list

def create_feed_post_db(user_id, content, media_items=None):
    """Insert a new post into feed.db with optional multi-media records."""
    post_id = db_sql("INSERT INTO posts (user_id, content) VALUES (?, ?);", 'feed', params=[user_id, content], provide_id=True)
    if not post_id:
        return None
    if media_items:
        for idx, item in enumerate(media_items):
            m_type = item.get('type', 'image')
            m_url = item.get('url', '')
            if m_url:
                db_sql("INSERT INTO post_media (post_id, media_type, media_url, display_order) VALUES (?, ?, ?, ?);", 'feed', params=[post_id, m_type, m_url, idx])
    _enqueue_feed_post_audit(post_id, user_id, content, media_items=media_items)
    return post_id

def toggle_post_reaction_db(user_id, post_id, reaction_type):
    """Toggle or flip post reaction (love vs dislike)."""
    if reaction_type not in ('love', 'dislike'):
        return None, "Invalid reaction type. Must be 'love' or 'dislike'."
    post = db_sql("SELECT id FROM posts WHERE id = ? AND deleted = 0;", 'feed', params=[post_id])
    if not post:
        return None, "Post not found or deleted"

    existing = db_sql("SELECT reaction_type FROM post_reactions WHERE post_id = ? AND user_id = ?;", 'feed', params=[post_id, user_id])
    if existing:
        curr = existing[0][0]
        if curr == reaction_type:
            db_sql("DELETE FROM post_reactions WHERE post_id = ? AND user_id = ?;", 'feed', params=[post_id, user_id])
            active = None
        else:
            db_sql("UPDATE post_reactions SET reaction_type = ?, created_at = CURRENT_TIMESTAMP WHERE post_id = ? AND user_id = ?;", 'feed', params=[reaction_type, post_id, user_id])
            active = reaction_type
    else:
        db_sql("INSERT INTO post_reactions (post_id, user_id, reaction_type) VALUES (?, ?, ?);", 'feed', params=[post_id, user_id, reaction_type])
        active = reaction_type

    loves = db_sql("SELECT COUNT(*) FROM post_reactions WHERE post_id = ? AND reaction_type = 'love';", 'feed', params=[post_id])[0][0]
    dislikes = db_sql("SELECT COUNT(*) FROM post_reactions WHERE post_id = ? AND reaction_type = 'dislike';", 'feed', params=[post_id])[0][0]
    return {
        'post_id': post_id,
        'loves_count': loves,
        'dislikes_count': dislikes,
        'user_reaction': active
    }, None

def add_feed_comment_db(user_id, post_id, content, parent_comment_id=None):
    """Add a top-level comment or a reply to a parent comment."""
    if not content or not content.strip():
        return None, "Comment content cannot be empty"
    post = db_sql("SELECT id FROM posts WHERE id = ? AND deleted = 0;", 'feed', params=[post_id])
    if not post:
        return None, "Post not found or deleted"

    if parent_comment_id:
        parent = db_sql("SELECT id, post_id FROM comments WHERE id = ? AND deleted = 0;", 'feed', params=[parent_comment_id])
        if not parent or parent[0][1] != post_id:
            return None, "Parent comment not found on this post"

    comment_id = db_sql("INSERT INTO comments (post_id, user_id, parent_comment_id, content) VALUES (?, ?, ?, ?);", 'feed', params=[post_id, user_id, parent_comment_id, content.strip()], provide_id=True)
    if not comment_id:
        return None, "Failed to create comment"
    _enqueue_feed_comment_audit(comment_id, post_id, user_id, content.strip())

    author_meta = get_feed_user_meta(user_id)
    return {
        'id': comment_id,
        'post_id': post_id,
        'user_id': user_id,
        'parent_comment_id': parent_comment_id,
        'author': author_meta,
        'content': content.strip(),
        'created_at': datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        'loves_count': 0,
        'dislikes_count': 0,
        'user_reaction': None,
        'replies': []
    }, None

def toggle_comment_reaction_db(user_id, comment_id, reaction_type):
    """Toggle or flip comment reaction (love vs dislike)."""
    if reaction_type not in ('love', 'dislike'):
        return None, "Invalid reaction type. Must be 'love' or 'dislike'."
    comment = db_sql("SELECT id FROM comments WHERE id = ? AND deleted = 0;", 'feed', params=[comment_id])
    if not comment:
        return None, "Comment not found or deleted"

    existing = db_sql("SELECT reaction_type FROM comment_reactions WHERE comment_id = ? AND user_id = ?;", 'feed', params=[comment_id, user_id])
    if existing:
        curr = existing[0][0]
        if curr == reaction_type:
            db_sql("DELETE FROM comment_reactions WHERE comment_id = ? AND user_id = ?;", 'feed', params=[comment_id, user_id])
            active = None
        else:
            db_sql("UPDATE comment_reactions SET reaction_type = ?, created_at = CURRENT_TIMESTAMP WHERE comment_id = ? AND user_id = ?;", 'feed', params=[reaction_type, comment_id, user_id])
            active = reaction_type
    else:
        db_sql("INSERT INTO comment_reactions (comment_id, user_id, reaction_type) VALUES (?, ?, ?);", 'feed', params=[comment_id, user_id, reaction_type])
        active = reaction_type

    loves = db_sql("SELECT COUNT(*) FROM comment_reactions WHERE comment_id = ? AND reaction_type = 'love';", 'feed', params=[comment_id])[0][0]
    dislikes = db_sql("SELECT COUNT(*) FROM comment_reactions WHERE comment_id = ? AND reaction_type = 'dislike';", 'feed', params=[comment_id])[0][0]
    return {
        'comment_id': comment_id,
        'loves_count': loves,
        'dislikes_count': dislikes,
        'user_reaction': active
    }, None

def soft_delete_feed_post_db(post_id, user_id, is_admin_user=False):
    """Soft-delete a post (never actually removes the row)."""
    post = db_sql("SELECT user_id, deleted FROM posts WHERE id = ?;", 'feed', params=[post_id])
    if not post:
        return False, "Post not found"
    if post[0][1]:
        return False, "Post already deleted"
    if post[0][0] != user_id and not is_admin_user:
        return False, "Unauthorized to delete this post"
    db_sql("UPDATE posts SET deleted = 1 WHERE id = ?;", 'feed', params=[post_id])
    return True, None

def soft_delete_feed_comment_db(comment_id, user_id, is_admin_user=False):
    """Soft-delete a comment (never actually removes the row)."""
    comment = db_sql("SELECT user_id, deleted FROM comments WHERE id = ?;", 'feed', params=[comment_id])
    if not comment:
        return False, "Comment not found"
    if comment[0][1]:
        return False, "Comment already deleted"
    if comment[0][0] != user_id and not is_admin_user:
        return False, "Unauthorized to delete this comment"
    db_sql("UPDATE comments SET deleted = 1 WHERE id = ?;", 'feed', params=[comment_id])
    return True, None


@app.route('/feed/')
def feed():
    try:
        username = session.get('username')
        password = session.get('password')

        if not username or not check_credentials(username, password):
            return redirect('/')

        if _user_has_block_media(username):
            return redirect('/home/')

        theme_info = db_sql("SELECT theme, is_solid_color FROM accounts WHERE username = ?;", 'accounts', params=[username], chat_room=False)
        theme = theme_info[0][0] if theme_info else 'classic'
        is_solid_color = bool(theme_info[0][1]) if (theme_info and len(theme_info[0]) > 1 and theme_info[0][1]) else (theme.startswith('#') if theme else False)
        colors = get_theme_colors(theme, is_solid_color)

        update_presence(username, request)

        filter_user = request.args.get('user') or request.args.get('author')
        if filter_user:
            filter_user = filter_user.strip()
        focus_post_id = request.args.get('post', type=int)

        feed_posts = get_feed_posts_data(username, filter_username=filter_user, focus_post_id=focus_post_id)

        target_author_name = None
        if filter_user:
            target_uid = find_account_id_or_password_or_gender(filter_user, 'id')
            if target_uid:
                meta = get_feed_user_meta(target_uid)
                target_author_name = meta.get('name') or filter_user

        return render_template(
            'feed.html',
            theme=theme,
            is_solid_color=is_solid_color,
            color_dark=colors['color_dark'],
            color_medium=colors['color_medium'],
            color_light=colors['color_light'],
            username=username,
            password=password,
            active_page='feed',
            posts=feed_posts,
            filter_user=filter_user,
            target_author_name=target_author_name
        )
    except Exception as e:
        print(f"Error in feed route: {e}")
        return redirect('/')


# --- Feed REST API Endpoints ---

@app.route('/api/feed/posts/', methods=['GET'])
@app.route('/api/feed/posts', methods=['GET'])
def api_get_feed_posts():
    try:
        username = session.get('username')
        password = session.get('password')
        if not username or not check_credentials(username, password):
            return {"status": "error", "message": "Unauthorized"}, 401

        if _user_has_block_media(username):
            return {"status": "error", "message": "Posts and media are restricted by your parental controls."}, 403

        filter_user = request.args.get('user') or request.args.get('author')
        if filter_user:
            filter_user = filter_user.strip()

        limit = request.args.get('limit', 50, type=int)
        offset = request.args.get('offset', 0, type=int)
        posts_data = get_feed_posts_data(username, limit=limit, offset=offset, filter_username=filter_user)
        return {"status": "success", "posts": posts_data}
    except Exception as e:
        return {"status": "error", "message": str(e)}, 500


@app.route('/api/feed/posts/', methods=['POST'])
@app.route('/api/feed/posts', methods=['POST'])
def api_create_feed_post():
    try:
        username = session.get('username')
        password = session.get('password')
        if not username or not check_credentials(username, password):
            return {"status": "error", "message": "Unauthorized"}, 401

        user_id = find_account_id_or_password_or_gender(username, 'id')
        if _user_has_block_media(username):
            return {"status": "error", "message": "Posts and media are restricted by your parental controls."}, 403
        frozen_check = db_sql("SELECT frozen FROM accounts WHERE id = ?;", 'accounts', params=[user_id])
        if frozen_check and frozen_check[0][0]:
            return {"status": "error", "message": "Account is frozen"}, 403

        pl_block = db_sql("SELECT pl_block_media FROM accounts WHERE id = ?;", 'accounts', params=[user_id])
        media_restricted = bool(pl_block and pl_block[0] and pl_block[0][0])
        if media_restricted:
            return {"status": "error", "message": "Posts and media are restricted by your parental controls."}, 403

        content = ""
        media_items = []

        if request.is_json:
            data = request.get_json() or {}
            content = data.get('content', '')
            req_media = data.get('media', [])
            if not media_restricted and isinstance(req_media, list):
                for m in req_media:
                    if isinstance(m, dict) and m.get('url'):
                        url = m.get('url', '')
                        ext = url.rsplit('.', 1)[-1].lower() if '.' in url else ''
                        if ext not in FEED_ALLOWED_EXTENSIONS:
                            return {
                                "status": "error",
                                "message": f"Invalid media attachment: '{url}'. Only pictures (PNG, JPG, GIF, WEBP) and videos (MP4, WEBM, MOV) are allowed."
                            }, 400
                        media_items.append({
                            'type': 'video' if ext in FEED_VIDEO_EXTENSIONS else 'image',
                            'url': url
                        })
        else:
            content = request.form.get('content', '')
            # Check for media URLs in form data
            raw_media_urls = request.form.get('media_urls')
            if raw_media_urls and not media_restricted:
                try:
                    parsed_urls = json.loads(raw_media_urls)
                    if isinstance(parsed_urls, list):
                        for m in parsed_urls:
                            if isinstance(m, dict) and m.get('url'):
                                url = m.get('url', '')
                                ext = url.rsplit('.', 1)[-1].lower() if '.' in url else ''
                                if ext not in FEED_ALLOWED_EXTENSIONS:
                                    return {
                                        "status": "error",
                                        "message": f"Invalid media attachment: '{url}'. Only pictures (PNG, JPG, GIF, WEBP) and videos (MP4, WEBM, MOV) are allowed."
                                    }, 400
                                media_items.append({
                                    'type': 'video' if ext in FEED_VIDEO_EXTENSIONS else 'image',
                                    'url': url
                                })
                except Exception:
                    pass

            # Check for uploaded files across all fields in request.files
            if not media_restricted and request.files:
                uploaded_files = []
                for k in request.files.keys():
                    uploaded_files.extend(request.files.getlist(k))

                for f in uploaded_files:
                    if f and f.filename:
                        ext = f.filename.rsplit('.', 1)[-1].lower() if '.' in f.filename else ''
                        mimetype = getattr(f, 'mimetype', '') or ''
                        # Strictest verification: must have media extension AND media MIME type
                        is_media_mime = (not mimetype) or mimetype.startswith('image/') or mimetype.startswith('video/')
                        if ext not in FEED_ALLOWED_EXTENSIONS or not is_media_mime:
                            return {
                                "status": "error",
                                "message": f"Invalid file type: '{f.filename}'. Only pictures (PNG, JPG, GIF, WEBP) and videos (MP4, WEBM, MOV) are allowed."
                            }, 400

                        os.makedirs(config.UPLOAD_FOLDER, exist_ok=True)
                        token = secrets.token_hex(8)
                        saved_name = f"{token}.{ext}"
                        saved_path = os.path.join(config.UPLOAD_FOLDER, saved_name)
                        f.save(saved_path)
                        m_type = 'video' if ext in FEED_VIDEO_EXTENSIONS else 'image'
                        media_items.append({
                            'type': m_type,
                            'url': f"{config.UPLOAD_URL_PREFIX}/{saved_name}"
                        })

        if not content.strip() and not media_items:
            return {"status": "error", "message": "Post cannot be empty"}, 400

        post_id = create_feed_post_db(user_id, content.strip(), media_items)
        if not post_id:
            return {"status": "error", "message": "Failed to create post"}, 500

        return {"status": "success", "post_id": post_id}
    except Exception as e:
        return {"status": "error", "message": str(e)}, 500


@app.route('/api/feed/posts/<int:post_id>/react/', methods=['POST'])
@app.route('/api/feed/posts/<int:post_id>/react', methods=['POST'])
def api_react_feed_post(post_id):
    try:
        username = session.get('username')
        password = session.get('password')
        if not username or not check_credentials(username, password):
            return {"status": "error", "message": "Unauthorized"}, 401

        user_id = find_account_id_or_password_or_gender(username, 'id')
        if _user_has_block_media(username):
            return {"status": "error", "message": "Posts and media are restricted by your parental controls."}, 403
        frozen_check = db_sql("SELECT frozen FROM accounts WHERE id = ?;", 'accounts', params=[user_id])
        if frozen_check and frozen_check[0][0]:
            return {"status": "error", "message": "Account is frozen"}, 403

        data = request.get_json(silent=True) or request.form or {}
        reaction_type = data.get('reaction', 'love').lower().strip()

        res, err = toggle_post_reaction_db(user_id, post_id, reaction_type)
        if err:
            return {"status": "error", "message": err}, 400

        return {"status": "success", "reaction_data": res}
    except Exception as e:
        return {"status": "error", "message": str(e)}, 500


@app.route('/api/feed/posts/<int:post_id>/comments/', methods=['GET', 'POST'])
@app.route('/api/feed/posts/<int:post_id>/comments', methods=['GET', 'POST'])
def api_feed_post_comments(post_id):
    try:
        username = session.get('username')
        password = session.get('password')
        if not username or not check_credentials(username, password):
            return {"status": "error", "message": "Unauthorized"}, 401

        user_id = find_account_id_or_password_or_gender(username, 'id')

        if _user_has_block_media(username):
            return {"status": "error", "message": "Posts and media are restricted by your parental controls."}, 403

        if request.method == 'GET':
            friend_ids = set()
            if user_id:
                f_row = db_sql("SELECT friends FROM accounts WHERE id = ?;", 'accounts', params=[user_id])
                if f_row and f_row[0] and f_row[0][0]:
                    friend_ids = {int(x) for x in split(f_row[0][0]) if x.isdigit()}
            comments = get_feed_post_comments_tree(post_id, user_id, friend_ids)
            return {"status": "success", "comments": comments, "total_count": len(comments)}

        frozen_check = db_sql("SELECT frozen FROM accounts WHERE id = ?;", 'accounts', params=[user_id])
        if frozen_check and frozen_check[0][0]:
            return {"status": "error", "message": "Account is frozen"}, 403

        data = request.get_json(silent=True) or request.form or {}
        content = data.get('content', '')
        parent_comment_id = data.get('parent_comment_id')
        if parent_comment_id:
            try:
                parent_comment_id = int(parent_comment_id)
            except (ValueError, TypeError):
                parent_comment_id = None

        comment, err = add_feed_comment_db(user_id, post_id, content, parent_comment_id)
        if err:
            return {"status": "error", "message": err}, 400

        return {"status": "success", "comment": comment}
    except Exception as e:
        return {"status": "error", "message": str(e)}, 500


@app.route('/api/feed/comments/<int:comment_id>/react/', methods=['POST'])
@app.route('/api/feed/comments/<int:comment_id>/react', methods=['POST'])
def api_react_feed_comment(comment_id):
    try:
        username = session.get('username')
        password = session.get('password')
        if not username or not check_credentials(username, password):
            return {"status": "error", "message": "Unauthorized"}, 401

        user_id = find_account_id_or_password_or_gender(username, 'id')
        if _user_has_block_media(username):
            return {"status": "error", "message": "Posts and media are restricted by your parental controls."}, 403
        frozen_check = db_sql("SELECT frozen FROM accounts WHERE id = ?;", 'accounts', params=[user_id])
        if frozen_check and frozen_check[0][0]:
            return {"status": "error", "message": "Account is frozen"}, 403

        data = request.get_json(silent=True) or request.form or {}
        reaction_type = data.get('reaction', 'love').lower().strip()

        res, err = toggle_comment_reaction_db(user_id, comment_id, reaction_type)
        if err:
            return {"status": "error", "message": err}, 400

        return {"status": "success", "reaction_data": res}
    except Exception as e:
        return {"status": "error", "message": str(e)}, 500


@app.route('/api/feed/posts/<int:post_id>/delete/', methods=['POST'])
@app.route('/api/feed/posts/<int:post_id>/delete', methods=['POST'])
def api_delete_feed_post(post_id):
    try:
        username = session.get('username')
        password = session.get('password')
        if not username or not check_credentials(username, password):
            return {"status": "error", "message": "Unauthorized"}, 401

        user_id = find_account_id_or_password_or_gender(username, 'id')
        success, err = soft_delete_feed_post_db(post_id, user_id, is_admin_user=is_admin(username))
        if not success:
            return {"status": "error", "message": err}, 400

        return {"status": "success", "post_id": post_id}
    except Exception as e:
        return {"status": "error", "message": str(e)}, 500


@app.route('/api/feed/comments/<int:comment_id>/delete/', methods=['POST'])
@app.route('/api/feed/comments/<int:comment_id>/delete', methods=['POST'])
def api_delete_feed_comment(comment_id):
    try:
        username = session.get('username')
        password = session.get('password')
        if not username or not check_credentials(username, password):
            return {"status": "error", "message": "Unauthorized"}, 401

        user_id = find_account_id_or_password_or_gender(username, 'id')
        success, err = soft_delete_feed_comment_db(comment_id, user_id, is_admin_user=is_admin(username))
        if not success:
            return {"status": "error", "message": err}, 400

        return {"status": "success", "comment_id": comment_id}
    except Exception as e:
        return {"status": "error", "message": str(e)}, 500


@app.route('/api/friends/toggle/', methods=['POST'])
def api_toggle_friend():
    try:
        username = session.get('username')
        password = session.get('password')
        if not username or not check_credentials(username, password):
            return {"status": "error", "message": "Unauthorized"}, 401

        data = request.get_json(silent=True) or request.form or {}
        friend_username = (data.get('friend_username') or '').strip()
        friend_id = data.get('friend_id')
        if friend_id is None and friend_username:
            friend_id = find_account_id_or_password_or_gender(friend_username, 'id')

        if not friend_id:
            return {"status": "error", "message": "Target user not found"}, 404

        curr_info = db_sql("SELECT id, friends FROM accounts WHERE LOWER(username) = LOWER(?);", 'accounts', params=[username], chat_room=False)
        if not curr_info:
            return {"status": "error", "message": "Account not found"}, 404

        curr_id, friends_raw = curr_info[0][0], curr_info[0][1]
        if int(friend_id) == int(curr_id):
            return {"status": "error", "message": "Cannot add yourself as a friend"}, 400

        friends_list = split(friends_raw)
        fid_str = str(friend_id)
        if fid_str in friends_list:
            friends_list.remove(fid_str)
            is_friend = False
        else:
            friends_list.append(fid_str)
            is_friend = True

        db_sql("UPDATE accounts SET friends = ? WHERE id = ?;", 'accounts', params=[join(friends_list), curr_id], chat_room=False)
        return {"status": "success", "is_friend": is_friend, "friend_id": int(friend_id)}
    except Exception as e:
        return {"status": "error", "message": str(e)}, 500


@app.route('/api/settings/appearance/', methods=['POST'])
def api_update_settings_appearance():
    try:
        username = session.get('username')
        password = session.get('password')
        if not username or not check_credentials(username, password):
            return {"status": "error", "message": "Unauthorized"}, 401

        data = request.get_json(silent=True) or request.form or {}
        curr_opacity, _, curr_dark = _get_user_appearance(username)

        if 'card_opacity' in data and data['card_opacity'] is not None:
            try:
                curr_opacity = max(0, min(100, int(data['card_opacity'])))
            except (ValueError, TypeError):
                return {"status": "error", "message": "card_opacity must be an integer 0-100"}, 400

        if 'dark_mode' in data and data['dark_mode'] is not None:
            raw_dm = data['dark_mode']
            if isinstance(raw_dm, bool):
                curr_dark = raw_dm
            else:
                curr_dark = str(raw_dm).strip().lower() in ('1', 'true', 'yes', 'on')

        db_sql(
            "UPDATE accounts SET card_opacity = ?, dark_mode = ? WHERE LOWER(username) = LOWER(?);",
            'accounts',
            params=[curr_opacity, 1 if curr_dark else 0, username],
            chat_room=False
        )
        card_alpha = round(max(0.0, min(1.0, curr_opacity / 100.0)), 2)
        return {
            "status": "success",
            "card_opacity": curr_opacity,
            "card_alpha": card_alpha,
            "dark_mode": curr_dark
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}, 500

NEWS_CATEGORIES = {
    'announcements': {'key': 'announcements', 'badge': 'ANNOUNCEMENT', 'label': 'Announcements'},
    'community': {'key': 'community', 'badge': 'COMMUNITY', 'label': 'Community'},
    'site updates': {'key': 'site_updates', 'badge': 'SITE UPDATE', 'label': 'Site updates'},
}


def _load_news_articles():
    """Load articles from static/news/<category>/<article>/ subfolders."""
    news_dir = 'static/news'
    articles = []
    if not os.path.exists(news_dir):
        return articles

    for cat_folder, cat_meta in NEWS_CATEGORIES.items():
        cat_path = os.path.join(news_dir, cat_folder)
        if not os.path.isdir(cat_path):
            continue
        for folder in os.listdir(cat_path):
            folder_path = os.path.join(cat_path, folder)
            if not os.path.isdir(folder_path):
                continue

            num_file = os.path.join(folder_path, 'number.txt')
            content_file = os.path.join(folder_path, 'content.html')
            if not os.path.exists(content_file):
                content_file = os.path.join(folder_path, 'bodyInfo.html')
            desc_file = os.path.join(folder_path, 'description.txt')
            featured_file = os.path.join(folder_path, 'featured.txt')

            icon_name = 'icon.png' if os.path.exists(os.path.join(folder_path, 'icon.png')) else 'cover.png'
            icon_url = f"/static/news/{urllib.parse.quote(cat_folder)}/{urllib.parse.quote(folder)}/{icon_name}"

            sort_num = 0
            if os.path.exists(num_file):
                try:
                    with open(num_file, 'r', encoding='utf-8') as f:
                        sort_num = int(f.read().strip())
                except Exception:
                    pass

            body_content = ""
            if os.path.exists(content_file):
                try:
                    with open(content_file, 'r', encoding='utf-8') as f:
                        body_content = f.read()
                except Exception:
                    pass

            snippet = ""
            if os.path.exists(desc_file):
                try:
                    with open(desc_file, 'r', encoding='utf-8') as f:
                        snippet = f.read().strip()
                except Exception:
                    pass
            if not snippet and body_content:
                plain = re.sub(r'<[^>]+>', ' ', body_content)
                plain = re.sub(r'\s+', ' ', plain).strip()
                snippet = (plain[:125] + '...') if len(plain) > 125 else plain

            is_featured = False
            if os.path.exists(featured_file):
                try:
                    with open(featured_file, 'r', encoding='utf-8') as f:
                        is_featured = f.read().strip().lower() in ('1', 'true', 'yes')
                except Exception:
                    pass

            slug = re.sub(r'[^a-zA-Z0-9-]+', '-', folder.strip()).strip('-').lower()
            articles.append({
                'title': folder,
                'slug': slug,
                'category_folder': cat_folder,
                'category_key': cat_meta['key'],
                'category_badge': cat_meta['badge'],
                'category_label': cat_meta['label'],
                'cover': icon_url,
                'icon': icon_url,
                'body': body_content,
                'snippet': snippet,
                'number': sort_num,
                'featured': is_featured,
            })

    articles.sort(key=lambda x: (-int(x['number']), x['title'].lower()))
    return articles


@app.route('/news/')
@app.route('/news/<articlename>/')
def news(articlename=None):
    try:
        username = session['username']
        password = session['password']

        if check_credentials(username, password):
            theme_info = db_sql("SELECT theme, is_solid_color FROM accounts WHERE username = ?;", 'accounts', params=[username], chat_room=False)
            theme = theme_info[0][0] if theme_info else 'classic'
            is_solid_color = bool(theme_info[0][1]) if (theme_info and len(theme_info[0]) > 1 and theme_info[0][1]) else (theme.startswith('#') if theme else False)
            colors = get_theme_colors(theme, is_solid_color)

            update_presence(username, request)

            articles = _load_news_articles()
            featured_article = next((a for a in articles if a['featured']), None)
            if not featured_article and articles:
                featured_article = articles[0]

            selected_article = None
            if articlename:
                clean_name = articlename.replace('-', ' ').lower()
                for art in articles:
                    if art['title'].lower() == clean_name or art['slug'].lower() == articlename.lower():
                        selected_article = art
                        break

            is_admin_user = bool(find_account_id_or_password_or_gender(username, 'admin'))

            if articlename:
                if not selected_article:
                    return redirect('/news/')
                return render_template(
                    'news_article.html',
                    theme=theme,
                    is_solid_color=is_solid_color,
                    color_dark=colors['color_dark'],
                    color_medium=colors['color_medium'],
                    color_light=colors['color_light'],
                    username=username,
                    article=selected_article,
                    active_page='news',
                    is_admin_user=is_admin_user
                )

            return render_template(
                'news.html',
                theme=theme,
                is_solid_color=is_solid_color,
                color_dark=colors['color_dark'],
                color_medium=colors['color_medium'],
                color_light=colors['color_light'],
                username=username,
                articles=articles,
                featured_article=featured_article,
                active_page='news',
                is_admin_user=is_admin_user
            )
        else:
            raise KeyError('Authentication failed')

    except (KeyError, SyntaxError, ValueError) as e:
        print(f"Error in news route: {e}")
        return redirect('/')


# Configure upload settings
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # 16MB max file size
ALLOWED_EXTENSIONS = {'css', 'html', 'js', 'png', 'jpg', 'jpeg', 'gif', 'svg', 'webp', 'mp4', 'webm', 'mov'}
FEED_ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp', 'mp4', 'webm', 'mov'}

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

@app.route('/upload/', methods=['GET', 'POST'])
def upload_file():
    if request.method == 'POST':
        if 'file' not in request.files:
            flash('No file selected')
            return redirect(request.url)

        file = request.files['file']
        if file.filename == '':
            flash('No file selected')
            return redirect(request.url)

        if file and allowed_file(file.filename):
            filename = secure_filename(file.filename)
            file_ext = filename.rsplit('.', 1)[1].lower()

            # Determine upload directory based on file type
            if file_ext == 'css':
                upload_dir = 'static/css'
            elif file_ext in ['png', 'jpg', 'jpeg', 'gif', 'svg']:
                upload_dir = 'static/graphics'
            elif file_ext == 'js':
                upload_dir = 'static/javascript'
            elif file_ext == 'html':
                upload_dir = 'templates'
            else:
                flash('File type not allowed')
                return redirect(request.url)

            # Ensure directory exists
            os.makedirs(upload_dir, exist_ok=True)

            # Save file
            file_path = os.path.join(upload_dir, filename)
            file.save(file_path)
            flash(f'File {filename} uploaded successfully to {upload_dir}')
            return redirect(request.url)
        else:
            flash('File type not allowed')

    return render_template('upload.html')



@app.route('/admin/')
def admin():
    try:
        username = session['username']
        password = session['password']
        if check_credentials(username, password):
            if not is_admin(username):
                return "Unauthorized: Admin Only", 403

            theme_info = db_sql("SELECT theme, is_solid_color FROM accounts WHERE username = ?;", 'accounts', params=[username], chat_room=False)
            theme = theme_info[0][0] if theme_info else 'classic'
            is_solid_color = bool(theme_info[0][1]) if (theme_info and len(theme_info[0]) > 1 and theme_info[0][1]) else (theme.startswith('#') if theme else False)
            colors = get_theme_colors(theme, is_solid_color)

            # Check if there are any unseen & unresolved alerts
            unseen = db_sql("SELECT COUNT(*) FROM alerts WHERE seen = 0 AND resolved = 0;", 'reports_alerts')
            has_unseen_alerts = (unseen[0][0] > 0) if unseen else False

            # Fetch active unseen sub-tabs
            res = db_sql("SELECT sub_tabs FROM unseen_admin_actions WHERE LOWER(username) = LOWER(?);", 'accounts', params=[username], chat_room=False)
            sub_tabs = res[0][0] if res else ''
            unseen_sub_tabs_list = sub_tabs.split('$$') if sub_tabs else []
            unseen_sub_tabs_list = [t for t in unseen_sub_tabs_list if t]

            return render_template(
                'admin.html',
                theme=theme,
                is_solid_color=is_solid_color,
                color_dark=colors['color_dark'],
                color_medium=colors['color_medium'],
                color_light=colors['color_light'],
                active_page='admin',
                has_unseen_alerts=has_unseen_alerts,
                unseen_sub_tabs=unseen_sub_tabs_list
            )
        return redirect('/')
    except Exception as e:
        print(f"Error loading admin page: {e}")
        return redirect('/')

@app.route('/admin/alerts/', methods=['GET'])
def get_admin_alerts():
    try:
        username = session.get('username')
        password = session.get('password')
        if not username or not check_credentials(username, password):
            return {"status": "error", "message": "Unauthorized"}, 401

        if not is_admin(username):
            return {"status": "error", "message": "Unauthorized"}, 403

        # Get all unresolved alerts ordered by seen ASC, id DESC
        rows = db_sql("SELECT id, text, resolved, seen FROM alerts WHERE resolved = 0 ORDER BY seen ASC, id DESC;", 'reports_alerts')
        alerts_list = []
        for r in rows:
            alerts_list.append({
                "id": r[0],
                "text": r[1],
                "resolved": r[2],
                "seen": r[3]
            })

        # Also get current unseen count for header/sidebar updates
        unseen = db_sql("SELECT COUNT(*) FROM alerts WHERE seen = 0 AND resolved = 0;", 'reports_alerts')
        unseen_count = unseen[0][0] if unseen else 0

        return {"status": "success", "alerts": alerts_list, "unseen_count": unseen_count}
    except Exception as e:
        return {"status": "error", "message": str(e)}, 500

@app.route('/admin/alerts/seen/<int:alert_id>/', methods=['POST'])
def mark_alert_seen(alert_id):
    try:
        username = session.get('username')
        password = session.get('password')
        if not username or not check_credentials(username, password):
            return {"status": "error", "message": "Unauthorized"}, 401

        if not is_admin(username):
            return {"status": "error", "message": "Unauthorized"}, 403

        # Toggle seen status
        current = db_sql("SELECT seen FROM alerts WHERE id = ?;", 'reports_alerts', params=[alert_id])
        new_seen = 0 if (current and current[0][0] == 1) else 1
        db_sql("UPDATE alerts SET seen = ? WHERE id = ?;", 'reports_alerts', params=[new_seen, alert_id])

        unseen = db_sql("SELECT COUNT(*) FROM alerts WHERE seen = 0 AND resolved = 0;", 'reports_alerts')
        unseen_count = unseen[0][0] if unseen else 0

        return {"status": "success", "unseen_count": unseen_count}
    except Exception as e:
        return {"status": "error", "message": str(e)}, 500


def _ensure_media_audit_table():
    db_sql(
        """CREATE TABLE IF NOT EXISTS media_audit_queue (
            item_key TEXT PRIMARY KEY,
            section TEXT NOT NULL,
            kind TEXT NOT NULL,
            source TEXT NOT NULL,
            url TEXT NOT NULL,
            username TEXT NOT NULL,
            msg_id INTEGER,
            post_id INTEGER,
            comment_id INTEGER,
            convo_type TEXT,
            target TEXT,
            preview TEXT,
            context_url TEXT NOT NULL,
            created_at TEXT
        );""",
        'reports_alerts'
    )
    db_sql(
        "CREATE TABLE IF NOT EXISTS media_audit_meta (key TEXT PRIMARY KEY, value TEXT);",
        'reports_alerts'
    )
    done = db_sql("SELECT value FROM media_audit_meta WHERE key = 'backfill_done';", 'reports_alerts')
    if not done or done[0][0] != '1':
        _backfill_media_audit_queue_once()
        db_sql("INSERT OR REPLACE INTO media_audit_meta (key, value) VALUES ('backfill_done', '1');", 'reports_alerts')


def _enqueue_audit_row(item_key, section, kind, source, url, username, msg_id=None, post_id=None, comment_id=None, convo_type=None, target=None, preview='', context_url='', created_at=''):
    _ensure_media_audit_table()
    db_sql(
        """INSERT OR IGNORE INTO media_audit_queue
           (item_key, section, kind, source, url, username, msg_id, post_id, comment_id, convo_type, target, preview, context_url, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);""",
        'reports_alerts',
        params=[item_key, section, kind, source, url, username, msg_id, post_id, comment_id, convo_type, target, preview, context_url, created_at]
    )


def _enqueue_message_audit_items(is_chat_room, room_or_dm_target, convo_type, msg_id, sender, msg_text, upload_items, ts):
    if not sender:
        return
    convo_label = 'DM' if convo_type == 'dms' else ('Private Room' if convo_type == 'private_rooms' else 'Public Room')
    target_display = f"@{room_or_dm_target}" if convo_type == 'dms' else room_or_dm_target
    search_url = (
        f"/admin/?tab=search&user={urllib.parse.quote(sender)}"
        f"&convo_type={convo_type}&target={urllib.parse.quote(room_or_dm_target)}&msg_id={msg_id}"
    )
    for idx, part in enumerate(upload_items or []):
        part = (part or '').strip()
        if not part:
            continue
        if part.startswith('http') or part.startswith('/static/uploads/'):
            key = f"{'room' if is_chat_room else 'dm'}:{room_or_dm_target}:{msg_id}:upload:{idx}:{hashlib.md5(part.encode('utf-8')).hexdigest()[:8]}"
            _enqueue_audit_row(
                key, 'messages', _classify_media_kind(part), convo_label, part, sender,
                msg_id=msg_id, convo_type=convo_type, target=target_display,
                preview=(msg_text or '')[:100], context_url=search_url, created_at=ts or ''
            )
    for idx, url in enumerate(_extract_audit_urls(msg_text)):
        key = f"{'room' if is_chat_room else 'dm'}:{room_or_dm_target}:{msg_id}:link:{idx}:{hashlib.md5(url.encode('utf-8')).hexdigest()[:8]}"
        _enqueue_audit_row(
            key, 'messages', 'link', convo_label, url, sender,
            msg_id=msg_id, convo_type=convo_type, target=target_display,
            preview=(msg_text or '')[:120], context_url=search_url, created_at=ts or ''
        )


def _enqueue_feed_post_audit(post_id, user_id, content, media_items=None, created_at=''):
    author = find_username_from_id(user_id) or 'Unknown'
    post_url = f"/feed/?post={post_id}"
    ts = str(created_at or datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
    for idx, item in enumerate(media_items or []):
        m_url = item.get('url', '')
        if m_url:
            m_type = item.get('type') or _classify_media_kind(m_url)
            key = f"post:{post_id}:media:{idx}:{hashlib.md5(m_url.encode('utf-8')).hexdigest()[:8]}"
            _enqueue_audit_row(
                key, 'posts', m_type, 'Post Media', m_url, author,
                post_id=post_id, preview=(content or '')[:100], context_url=post_url, created_at=ts
            )
    for idx, url in enumerate(_extract_audit_urls(content)):
        key = f"post:{post_id}:link:{idx}:{hashlib.md5(url.encode('utf-8')).hexdigest()[:8]}"
        _enqueue_audit_row(
            key, 'posts', 'link', 'Post Link', url, author,
            post_id=post_id, preview=(content or '')[:120], context_url=post_url, created_at=ts
        )


def _enqueue_feed_comment_audit(comment_id, post_id, user_id, content, created_at=''):
    urls = _extract_audit_urls(content)
    if not urls:
        return
    author = find_username_from_id(user_id) or 'Unknown'
    post_url = f"/feed/?post={post_id}"
    ts = str(created_at or datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
    for idx, url in enumerate(urls):
        key = f"comment:{comment_id}:link:{idx}:{hashlib.md5(url.encode('utf-8')).hexdigest()[:8]}"
        _enqueue_audit_row(
            key, 'posts', 'link', 'Comment Link', url, author,
            post_id=post_id, comment_id=comment_id, preview=(content or '')[:120], context_url=post_url, created_at=ts
        )


def _backfill_media_audit_queue_once():
    seen_keys = set()
    try:
        seen_rows = db_sql("SELECT item_key FROM media_audit_seen;", 'reports_alerts') or []
        seen_keys = {r[0] for r in seen_rows}
    except Exception:
        pass

    def insert_row(item_key, section, kind, source, url, username, msg_id=None, post_id=None, comment_id=None, convo_type=None, target=None, preview='', context_url='', created_at=''):
        if item_key in seen_keys:
            return
        db_sql(
            """INSERT OR IGNORE INTO media_audit_queue
               (item_key, section, kind, source, url, username, msg_id, post_id, comment_id, convo_type, target, preview, context_url, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);""",
            'reports_alerts',
            params=[item_key, section, kind, source, url, username, msg_id, post_id, comment_id, convo_type, target, preview, context_url, created_at]
        )

    room_types = {}
    r_rows = db_sql("SELECT room_name, room_type FROM rooms WHERE deleted = 0 OR deleted IS NULL;", 'rooms') or []
    for rname, rtype in r_rows:
        room_types[rname] = (rtype or 'public').lower()

    for rname in list(room_dict.keys()):
        rtype = room_types.get(rname, 'public')
        convo_type = 'private_rooms' if rtype == 'private' else 'public_rooms'
        convo_label = 'Private Room' if rtype == 'private' else 'Public Room'
        rows = db_sql(
            "SELECT id, user_id, message, timestamp, upload FROM messages "
            "WHERE (deleted = 0 OR deleted IS NULL) "
            "AND ((upload IS NOT NULL AND upload != '') OR message LIKE '%http://%' OR message LIKE '%https://%') "
            "ORDER BY id DESC LIMIT 250;",
            rname,
            chat_room=True
        ) or []
        for msg_id, uid, msg_text, ts, upload_str in rows:
            sender = find_username_from_id(uid) or 'Unknown'
            search_url = (
                f"/admin/?tab=search&user={urllib.parse.quote(sender)}"
                f"&convo_type={convo_type}&target={urllib.parse.quote(rname)}&msg_id={msg_id}"
            )
            if upload_str:
                for idx, part in enumerate(upload_str.split('|')):
                    part = part.strip()
                    if part:
                        key = f"room:{rname}:{msg_id}:upload:{idx}"
                        insert_row(key, 'messages', _classify_media_kind(part), convo_label, part, sender,
                                   msg_id=msg_id, convo_type=convo_type, target=rname,
                                   preview=(msg_text or '')[:100], context_url=search_url, created_at=ts or '')
            for idx, url in enumerate(_extract_audit_urls(msg_text)):
                key = f"room:{rname}:{msg_id}:link:{idx}:{hashlib.md5(url.encode('utf-8')).hexdigest()[:8]}"
                insert_row(key, 'messages', 'link', convo_label, url, sender,
                           msg_id=msg_id, convo_type=convo_type, target=rname,
                           preview=(msg_text or '')[:120], context_url=search_url, created_at=ts or '')

    for dm_tbl in ('boys_dm', 'girls_dm'):
        rows = db_sql(
            f"SELECT id, convo_hash, sender_id, message, timestamp, upload FROM {dm_tbl} "
            "WHERE (deleted = 0 OR deleted IS NULL) "
            "AND ((upload IS NOT NULL AND upload != '') OR message LIKE '%http://%' OR message LIKE '%https://%') "
            "ORDER BY id DESC LIMIT 250;",
            dm_tbl,
            chat_room=False
        ) or []
        for msg_id, convo_hash, sender_id, msg_text, ts, upload_str in rows:
            sender = find_username_from_id(sender_id) or 'Unknown'
            target_partner = sender
            if convo_hash and '-' in str(convo_hash):
                parts = str(convo_hash).split('-')
                if len(parts) == 2:
                    try:
                        id1, id2 = int(parts[0]), int(parts[1])
                        other_id = id2 if sender_id == id1 else id1
                        target_partner = find_username_from_id(other_id) or sender
                    except ValueError:
                        pass
            search_url = (
                f"/admin/?tab=search&user={urllib.parse.quote(sender)}"
                f"&convo_type=dms&target={urllib.parse.quote(target_partner)}&msg_id={msg_id}"
            )
            if upload_str:
                for idx, part in enumerate(upload_str.split('|')):
                    part = part.strip()
                    if part:
                        key = f"dm:{dm_tbl}:{msg_id}:upload:{idx}"
                        insert_row(key, 'messages', _classify_media_kind(part), 'DM', part, sender,
                                   msg_id=msg_id, convo_type='dms', target=f"@{target_partner}",
                                   preview=(msg_text or '')[:100], context_url=search_url, created_at=ts or '')
            for idx, url in enumerate(_extract_audit_urls(msg_text)):
                key = f"dm:{dm_tbl}:{msg_id}:link:{idx}:{hashlib.md5(url.encode('utf-8')).hexdigest()[:8]}"
                insert_row(key, 'messages', 'link', 'DM', url, sender,
                           msg_id=msg_id, convo_type='dms', target=f"@{target_partner}",
                           preview=(msg_text or '')[:120], context_url=search_url, created_at=ts or '')

    media_rows = db_sql(
        "SELECT pm.id, pm.post_id, pm.media_type, pm.media_url, p.user_id, p.created_at, p.content "
        "FROM post_media pm JOIN posts p ON pm.post_id = p.id "
        "WHERE p.deleted = 0 ORDER BY pm.id DESC LIMIT 250;",
        'feed'
    ) or []
    for pm_id, post_id, media_type, media_url, uid, ts, content in media_rows:
        author = find_username_from_id(uid) or 'Unknown'
        key = f"post:{post_id}:media:{pm_id}"
        insert_row(key, 'posts', media_type or _classify_media_kind(media_url), 'Post Media', media_url, author,
                   post_id=post_id, preview=(content or '')[:100], context_url=f"/feed/?post={post_id}", created_at=str(ts or ''))

    post_link_rows = db_sql(
        "SELECT id, user_id, content, created_at FROM posts "
        "WHERE deleted = 0 AND (content LIKE '%http://%' OR content LIKE '%https://%') "
        "ORDER BY id DESC LIMIT 250;",
        'feed'
    ) or []
    for post_id, uid, content, ts in post_link_rows:
        author = find_username_from_id(uid) or 'Unknown'
        for idx, url in enumerate(_extract_audit_urls(content)):
            key = f"post:{post_id}:link:{idx}:{hashlib.md5(url.encode('utf-8')).hexdigest()[:8]}"
            insert_row(key, 'posts', 'link', 'Post Link', url, author,
                       post_id=post_id, preview=(content or '')[:120], context_url=f"/feed/?post={post_id}", created_at=str(ts or ''))

    comment_link_rows = db_sql(
        "SELECT c.id, c.post_id, c.user_id, c.content, c.created_at "
        "FROM comments c JOIN posts p ON c.post_id = p.id "
        "WHERE c.deleted = 0 AND p.deleted = 0 "
        "AND (c.content LIKE '%http://%' OR c.content LIKE '%https://%') "
        "ORDER BY c.id DESC LIMIT 250;",
        'feed'
    ) or []
    for c_id, post_id, uid, content, ts in comment_link_rows:
        author = find_username_from_id(uid) or 'Unknown'
        for idx, url in enumerate(_extract_audit_urls(content)):
            key = f"comment:{c_id}:link:{idx}:{hashlib.md5(url.encode('utf-8')).hexdigest()[:8]}"
            insert_row(key, 'posts', 'link', 'Comment Link', url, author,
                       post_id=post_id, comment_id=c_id, preview=(content or '')[:120], context_url=f"/feed/?post={post_id}", created_at=str(ts or ''))


def _classify_media_kind(url):
    lower = (url or '').lower().split('?')[0]
    if lower.endswith(('.mp4', '.webm', '.mov', '.avi', '.mkv')):
        return 'video'
    if lower.endswith(('.mp3', '.wav', '.ogg', '.m4a', '.aac', '.flac')):
        return 'audio'
    return 'image'


def _extract_audit_urls(text):
    if not text:
        return []
    raw = re.findall(r'https?://[^\s<>"\'\)]+', str(text))
    return [u.rstrip('.,!?;:') for u in raw if u]


@app.route('/admin/media-audit/', methods=['GET'])
def admin_media_audit():
    try:
        username = session.get('username')
        password = session.get('password')
        if not username or not check_credentials(username, password):
            return {"status": "error", "message": "Unauthorized"}, 401
        if not is_admin(username):
            return {"status": "error", "message": "Unauthorized"}, 403

        _ensure_media_audit_table()
        rows = db_sql(
            """SELECT item_key, section, kind, source, url, username, msg_id, post_id, comment_id,
                      convo_type, target, preview, context_url, created_at
               FROM media_audit_queue
               ORDER BY rowid DESC;""",
            'reports_alerts'
        ) or []

        messages_items = []
        posts_items = []
        for r in rows:
            (item_key, section, kind, source, url, uname, msg_id, post_id, comment_id,
             convo_type, target, preview, context_url, created_at) = r
            item = {
                'item_key': item_key,
                'kind': kind,
                'source': source,
                'url': url,
                'username': uname,
                'msg_id': msg_id,
                'post_id': post_id,
                'comment_id': comment_id,
                'convo_type': convo_type,
                'convo_label': source,
                'target': target,
                'preview': preview or '',
                'timestamp': created_at or '',
                'search_url': context_url if section == 'messages' else '',
                'post_url': context_url if section == 'posts' else ''
            }
            if section == 'messages':
                messages_items.append(item)
            else:
                posts_items.append(item)

        return {
            'status': 'success',
            'messages_items': messages_items,
            'posts_items': posts_items
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}, 500


@app.route('/admin/media-audit/resolve/', methods=['POST'])
@app.route('/admin/media-audit/seen/', methods=['POST'])
def admin_media_audit_resolve():
    try:
        username = session.get('username')
        password = session.get('password')
        if not username or not check_credentials(username, password):
            return {"status": "error", "message": "Unauthorized"}, 401
        if not is_admin(username):
            return {"status": "error", "message": "Unauthorized"}, 403

        data = request.get_json(silent=True) or {}
        item_key = str(data.get('item_key') or '').strip()
        if not item_key:
            return {"status": "error", "message": "item_key is required"}, 400

        _ensure_media_audit_table()
        db_sql("DELETE FROM media_audit_queue WHERE item_key = ?;", 'reports_alerts', params=[item_key])
        return {"status": "success"}
    except Exception as e:
        return {"status": "error", "message": str(e)}, 500

@app.route('/admin/alerts/resolve/<int:alert_id>/', methods=['POST'])
def mark_alert_resolved(alert_id):
    try:
        username = session.get('username')
        password = session.get('password')
        if not username or not check_credentials(username, password):
            return {"status": "error", "message": "Unauthorized"}, 401

        if not is_admin(username):
            return {"status": "error", "message": "Unauthorized"}, 403

        db_sql("UPDATE alerts SET resolved = 1 WHERE id = ?;", 'reports_alerts', params=[alert_id])

        unseen = db_sql("SELECT COUNT(*) FROM alerts WHERE seen = 0 AND resolved = 0;", 'reports_alerts')
        unseen_count = unseen[0][0] if unseen else 0

        return {"status": "success", "unseen_count": unseen_count}
    except Exception as e:
        return {"status": "error", "message": str(e)}, 500


@app.route('/report/room/', methods=['POST'])
def report_room():
    try:
        username = session.get('username')
        password = session.get('password')
        if not username or not check_credentials(username, password):
            return {"status": "error", "message": "Unauthorized"}, 401

        data = request.get_json()
        room_name = data.get('room_name')
        if not room_name:
            return {"status": "error", "message": "Room name is required"}, 400

        alert_text = f"this person {username} has reported the room <a href='/home/?room={room_name}'>#{room_name}</a>"
        db_sql("INSERT INTO alerts (text, resolved, seen) VALUES (?, 0, 0);", 'reports_alerts', params=[alert_text])

        return {"status": "success", "message": "Room reported successfully"}
    except Exception as e:
        return {"status": "error", "message": str(e)}, 500


@app.route('/report/message/', methods=['POST'])
def report_message():
    try:
        username = session.get('username')
        password = session.get('password')
        if not username or not check_credentials(username, password):
            return {"status": "error", "message": "Unauthorized"}, 401

        data = request.get_json()
        room_name = data.get('room_name')
        msg_index = data.get('message_index')
        sender = data.get('sender')
        text = data.get('text')

        if not room_name or msg_index is None:
            return {"status": "error", "message": "Room name and message index are required"}, 400

        preview = (text[:30] + '...') if text and len(text) > 30 else (text or '[Attachment/Media]')
        alert_text = f"User {username} reported a message by {sender} in <a href='/home/?room={room_name}&msg={msg_index}'>#{room_name}</a>: \"{preview}\""
        db_sql("INSERT INTO alerts (text, resolved, seen) VALUES (?, 0, 0);", 'reports_alerts', params=[alert_text])

        return {"status": "success", "message": "Message reported successfully"}
    except Exception as e:
        return {"status": "error", "message": str(e)}, 500


@app.route('/report/post/', methods=['POST'])
def report_post():
    try:
        username = session.get('username')
        password = session.get('password')
        if not username or not check_credentials(username, password):
            return {"status": "error", "message": "Unauthorized"}, 401

        data = request.get_json(silent=True) or request.form or {}
        try:
            post_id = int(data.get('post_id'))
        except (TypeError, ValueError):
            return {"status": "error", "message": "Valid post_id is required"}, 400

        post_row = db_sql(
            "SELECT user_id, content, deleted FROM posts WHERE id = ?;",
            'feed',
            params=[post_id]
        )
        if not post_row or post_row[0][2]:
            return {"status": "error", "message": "Post not found"}, 404

        author_id, content, _ = post_row[0]
        author_username = find_username_from_id(author_id) or "Unknown"
        raw_preview = (content or "").strip()
        preview = (raw_preview[:40] + "...") if len(raw_preview) > 40 else (raw_preview or "[Media Post]")
        reason = (data.get('reason') or "").strip()

        safe_reporter = html.escape(str(username))
        safe_author = html.escape(str(author_username))
        safe_preview = html.escape(preview)

        alert_text = (
            f"User {safe_reporter} reported a "
            f"<a href='/feed/?post={post_id}'>post (#{post_id})</a> "
            f"by {safe_author}: \"{safe_preview}\""
        )
        if reason:
            alert_text += f" — Reason: \"{html.escape(reason[:120])}\""

        db_sql("INSERT INTO alerts (text, resolved, seen) VALUES (?, 0, 0);", 'reports_alerts', params=[alert_text])

        return {"status": "success", "message": "Post reported successfully"}
    except Exception as e:
        return {"status": "error", "message": str(e)}, 500


@app.route('/report/', methods=['GET', 'POST'])
def report_page():
    try:
        username = session.get('username')
        password = session.get('password')
        if not username or not check_credentials(username, password):
            return redirect('/')

        theme_info = db_sql("SELECT theme, is_solid_color FROM accounts WHERE username = ?;", 'accounts', params=[username], chat_room=False)
        theme = theme_info[0][0] if theme_info else 'classic'
        is_solid_color = bool(theme_info[0][1]) if (theme_info and len(theme_info[0]) > 1 and theme_info[0][1]) else (theme.startswith('#') if theme else False)
        colors = get_theme_colors(theme, is_solid_color)

        has_unseen_actions = False
        if is_admin(username):
            res = db_sql("SELECT sub_tabs FROM unseen_admin_actions WHERE LOWER(username) = LOWER(?);", 'accounts', params=[username], chat_room=False)
            sub_tabs = res[0][0] if res else ''
            unseen_sub_tabs_list = sub_tabs.split('$$') if sub_tabs else []
            has_unseen_actions = len([t for t in unseen_sub_tabs_list if t]) > 0

        if request.method == 'POST':
            data = request.get_json() or request.form
            report_text = data.get('text')
            if not report_text or not report_text.strip():
                return {"status": "error", "message": "Report description cannot be empty"}, 400

            db_sql("INSERT INTO reports (reporter, text, resolved, seen) VALUES (?, ?, 0, 0);", 'reports_alerts', params=[username, report_text])
            add_unseen_admin_action('reports')

            return {"status": "success", "message": "Report submitted successfully"}

        return render_template(
            'report.html',
            theme=theme,
            is_solid_color=is_solid_color,
            color_dark=colors['color_dark'],
            color_medium=colors['color_medium'],
            color_light=colors['color_light'],
            active_page='report',
            is_admin_user=is_admin(username),
            has_unseen_actions=has_unseen_actions
        )
    except Exception as e:
        print(f"Error loading report page: {e}")
        return redirect('/')


@app.route('/about/')
def about():
    try:
        username = session.get('username')
        password = session.get('password')
        logged_in = bool(username and check_credentials(username, password))

        if logged_in:
            theme_info = db_sql("SELECT theme, is_solid_color FROM accounts WHERE username = ?;", 'accounts', params=[username], chat_room=False)
            theme = theme_info[0][0] if theme_info else 'classic'
            is_solid_color = bool(theme_info[0][1]) if (theme_info and len(theme_info[0]) > 1 and theme_info[0][1]) else (theme.startswith('#') if theme else False)
        else:
            theme = 'classic'
            is_solid_color = False

        colors = get_theme_colors(theme, is_solid_color)

        has_unseen_actions = False
        if logged_in and is_admin(username):
            res = db_sql("SELECT sub_tabs FROM unseen_admin_actions WHERE LOWER(username) = LOWER(?);", 'accounts', params=[username], chat_room=False)
            sub_tabs = res[0][0] if res else ''
            unseen_sub_tabs_list = [t for t in sub_tabs.split('$$') if t] if sub_tabs else []
            has_unseen_actions = len(unseen_sub_tabs_list) > 0

        return render_template(
            'about.html',
            theme=theme,
            is_solid_color=is_solid_color,
            color_dark=colors['color_dark'],
            color_medium=colors['color_medium'],
            color_light=colors['color_light'],
            active_page='about',
            is_admin_user=is_admin(username) if logged_in else False,
            has_unseen_actions=has_unseen_actions
        )
    except Exception as e:
        print(f"Error loading about page: {e}")
        return redirect('/')


@app.route('/policy/')
@app.route('/policy')
def policy():
    try:
        username = session.get('username')
        password = session.get('password')
        if not username or not check_credentials(username, password):
            return redirect('/')

        theme_info = db_sql("SELECT theme, is_solid_color FROM accounts WHERE username = ?;", 'accounts', params=[username], chat_room=False)
        theme = theme_info[0][0] if theme_info else 'classic'
        is_solid_color = bool(theme_info[0][1]) if (theme_info and len(theme_info[0]) > 1 and theme_info[0][1]) else (theme.startswith('#') if theme else False)
        colors = get_theme_colors(theme, is_solid_color)

        has_unseen_actions = False
        if is_admin(username):
            res = db_sql("SELECT sub_tabs FROM unseen_admin_actions WHERE LOWER(username) = LOWER(?);", 'accounts', params=[username], chat_room=False)
            sub_tabs = res[0][0] if res else ''
            unseen_sub_tabs_list = [t for t in sub_tabs.split('$$') if t] if sub_tabs else []
            has_unseen_actions = len(unseen_sub_tabs_list) > 0

        return render_template(
            'policy.html',
            theme=theme,
            is_solid_color=is_solid_color,
            color_dark=colors['color_dark'],
            color_medium=colors['color_medium'],
            color_light=colors['color_light'],
            active_page='policy',
            is_admin_user=is_admin(username),
            has_unseen_actions=has_unseen_actions
        )
    except Exception as e:
        print(f"Error loading policy page: {e}")
        return redirect('/')


@app.route('/admin/reports/', methods=['GET'])
def get_admin_reports():
    try:
        username = session.get('username')
        password = session.get('password')
        if not username or not check_credentials(username, password):
            return {"status": "error", "message": "Unauthorized"}, 401

        if not is_admin(username):
            return {"status": "error", "message": "Unauthorized"}, 403

        rows = db_sql("SELECT id, reporter, text, resolved, seen FROM reports WHERE resolved = 0 ORDER BY seen ASC, id DESC;", 'reports_alerts')
        reports_list = []
        for r in rows:
            reports_list.append({
                "id": r[0],
                "reporter": r[1],
                "text": r[2],
                "resolved": r[3],
                "seen": r[4]
            })

        unseen = db_sql("SELECT COUNT(*) FROM reports WHERE seen = 0 AND resolved = 0;", 'reports_alerts')
        unseen_count = unseen[0][0] if unseen else 0

        return {"status": "success", "reports": reports_list, "unseen_count": unseen_count}
    except Exception as e:
        return {"status": "error", "message": str(e)}, 500


@app.route('/admin/reports/seen/<int:report_id>/', methods=['POST'])
def mark_report_seen(report_id):
    try:
        username = session.get('username')
        password = session.get('password')
        if not username or not check_credentials(username, password):
            return {"status": "error", "message": "Unauthorized"}, 401

        if not is_admin(username):
            return {"status": "error", "message": "Unauthorized"}, 403

        current = db_sql("SELECT seen FROM reports WHERE id = ?;", 'reports_alerts', params=[report_id])
        new_seen = 0 if (current and current[0][0] == 1) else 1
        db_sql("UPDATE reports SET seen = ? WHERE id = ?;", 'reports_alerts', params=[new_seen, report_id])

        unseen = db_sql("SELECT COUNT(*) FROM reports WHERE seen = 0 AND resolved = 0;", 'reports_alerts')
        unseen_count = unseen[0][0] if unseen else 0

        return {"status": "success", "unseen_count": unseen_count}
    except Exception as e:
        return {"status": "error", "message": str(e)}, 500


@app.route('/admin/reports/resolve/<int:report_id>/', methods=['POST'])
def mark_report_resolved(report_id):
    try:
        username = session.get('username')
        password = session.get('password')
        if not username or not check_credentials(username, password):
            return {"status": "error", "message": "Unauthorized"}, 401

        if not is_admin(username):
            return {"status": "error", "message": "Unauthorized"}, 403

        db_sql("UPDATE reports SET resolved = 1 WHERE id = ?;", 'reports_alerts', params=[report_id])

        unseen = db_sql("SELECT COUNT(*) FROM reports WHERE seen = 0 AND resolved = 0;", 'reports_alerts')
        unseen_count = unseen[0][0] if unseen else 0

        return {"status": "success", "unseen_count": unseen_count}
    except Exception as e:
        return {"status": "error", "message": str(e)}, 500






# ==============================================================================
# ADMIN PUBLISH ENDPOINT — publishes News articles from the admin portal.
# POST /admin/publish/  (multipart form: mode, title/body or html_file, cover)
# ==============================================================================


@app.route('/admin/publish/', methods=['POST'])
def admin_publish_article():
    try:
        username = session.get('username')
        password = session.get('password')
        if not username or not check_credentials(username, password):
            return {"status": "error", "message": "Unauthorized"}, 401

        if not is_admin(username):
            return {"status": "error", "message": "Unauthorized"}, 403

        mode = (request.form.get('mode') or '').strip()
        if mode not in ('manual', 'files'):
            return {"status": "error", "message": "Invalid publish mode."}, 400

        raw_category = (request.form.get('category') or 'announcements').strip().lower().replace('_', ' ')
        if raw_category not in NEWS_CATEGORIES:
            return {"status": "error", "message": "Invalid category. Choose Announcements, Community, or Site updates."}, 400

        description = (request.form.get('description') or '').strip()
        is_featured = str(request.form.get('featured') or '').strip().lower() in ('1', 'true', 'yes', 'on')

        cover = request.files.get('cover')
        if not cover or not cover.filename:
            return {"status": "error", "message": "An icon / cover image is required."}, 400

        # Cover image validation: real image extension AND image MIME type
        cover_ext = cover.filename.rsplit('.', 1)[-1].lower() if '.' in cover.filename else ''
        cover_mime = getattr(cover, 'mimetype', '') or ''
        if cover_ext not in {'png', 'jpg', 'jpeg', 'gif', 'webp'} or not cover_mime.startswith('image/'):
            return {"status": "error", "message": "The icon / cover must be an image (PNG, JPG, GIF, WEBP)."}, 400

        title = (request.form.get('title') or '').strip()
        body_html = ''

        if mode == 'manual':
            body_html = sanitize_article_html(request.form.get('body') or '')
            if not title:
                return {"status": "error", "message": "An article title is required."}, 400
            if not re.sub(r'<[^>]+>', '', body_html).strip():
                return {"status": "error", "message": "The article content cannot be empty."}, 400
        else:  # files mode
            html_file = request.files.get('html_file')
            if not html_file or not html_file.filename:
                return {"status": "error", "message": "An HTML file is required."}, 400

            if not html_file.filename.lower().endswith('.html'):
                return {"status": "error", "message": "Only .html files are allowed."}, 400

            raw_html = html_file.read().decode('utf-8', errors='replace')
            if not title:
                title = html_file.filename[:-5].strip()

            # Strip dangerous tags/attributes and outer document shell
            body_html = sanitize_article_html(raw_html)

            if not re.sub(r'<[^>]+>', '', body_html).strip():
                return {"status": "error", "message": "The HTML file has no readable content."}, 400

        if not title:
            return {"status": "error", "message": "An article title is required."}, 400

        # Sanitize title: letters, numbers, spaces, underscores, dashes only
        safe_title = re.sub(r'[^a-zA-Z0-9 _\-]', '', title).strip()
        if not safe_title:
            return {"status": "error", "message": "The title must contain letters or numbers."}, 400

        news_root = os.path.realpath('static/news')
        category_dir = os.path.realpath(os.path.join(news_root, raw_category))
        os.makedirs(category_dir, exist_ok=True)
        article_dir = os.path.realpath(os.path.join(category_dir, safe_title))
        if not article_dir.startswith(category_dir + os.sep):
            return {"status": "error", "message": "Invalid article title."}, 400

        if os.path.exists(article_dir):
            return {"status": "error", "message": f"An article named '{safe_title}' already exists in {raw_category}."}, 400

        # Compute next sort number across all categories (max existing + 1)
        next_number = 1
        for cat_folder in NEWS_CATEGORIES:
            cat_scan_dir = os.path.join('static/news', cat_folder)
            if os.path.isdir(cat_scan_dir):
                for folder in os.listdir(cat_scan_dir):
                    num_file = os.path.join(cat_scan_dir, folder, 'number.txt')
                    if os.path.isfile(num_file):
                        try:
                            with open(num_file, 'r', encoding='utf-8') as f:
                                next_number = max(next_number, int(f.read().strip()) + 1)
                        except (ValueError, OSError):
                            pass

        # If marked as featured, clear previous featured flags
        if is_featured:
            for cat_folder in NEWS_CATEGORIES:
                cat_scan_dir = os.path.join('static/news', cat_folder)
                if os.path.isdir(cat_scan_dir):
                    for folder in os.listdir(cat_scan_dir):
                        feat_file = os.path.join(cat_scan_dir, folder, 'featured.txt')
                        if os.path.isfile(feat_file):
                            try:
                                os.remove(feat_file)
                            except OSError:
                                pass

        os.makedirs(article_dir, exist_ok=True)

        # Write content.html
        with open(os.path.join(article_dir, 'content.html'), 'w', encoding='utf-8') as f:
            f.write(body_html)

        # Write description.txt (auto-excerpt if omitted)
        if not description:
            plain = re.sub(r'<[^>]+>', ' ', body_html)
            plain = re.sub(r'\s+', ' ', plain).strip()
            description = (plain[:125] + '...') if len(plain) > 125 else plain
        with open(os.path.join(article_dir, 'description.txt'), 'w', encoding='utf-8') as f:
            f.write(description)

        # Write icon.png
        cover.save(os.path.join(article_dir, 'icon.png'))

        # Write sort number & optional featured flag
        with open(os.path.join(article_dir, 'number.txt'), 'w', encoding='utf-8') as f:
            f.write(str(next_number))

        if is_featured:
            with open(os.path.join(article_dir, 'featured.txt'), 'w', encoding='utf-8') as f:
                f.write('1')

        # Give the admin a notification dot
        try:
            add_unseen_admin_action('publish')
        except Exception as e:
            print(f"Publish: error adding unseen action: {e}")

        return {"status": "success", "message": f"Article '{safe_title}' published to {raw_category.title()}."}

    except Exception as e:
        print(f"Admin publish error: {e}")
        return {"status": "error", "message": "Server error while publishing."}, 500


# ------------------------------------------------------------------------------
# HTML sanitizer for uploaded article files
# ------------------------------------------------------------------------------

# Whole dangerous elements: <script>...</script>, <style>...</style>, etc.
_DANGEROUS_BLOCK_RE = re.compile(
    r'<\s*(script|style|iframe|object|embed|form|link|meta|base)\b[^>]*>.*?<\s*/\s*\1\s*>',
    re.IGNORECASE | re.DOTALL
)

# Self-closing / unclosed dangerous tags: <script src="...">, <iframe ...>, <meta ...>
_DANGEROUS_TAG_RE = re.compile(
    r'<\s*/?\s*(script|style|iframe|object|embed|form|link|meta|base)\b[^>]*/?>',
    re.IGNORECASE
)

# Inline event handlers: onclick="...", onerror='...', onload=..., etc.
_EVENT_HANDLER_RE = re.compile(
    r'\son\w+\s*=\s*(?:"[^"]*"|\'[^\']*\'|[^\s>]+)',
    re.IGNORECASE
)

# Dangerous URL schemes in href/src/style/url(...): javascript:, vbscript:, data: (except images)
_BAD_SCHEME_RE = re.compile(
    r'(javascript|vbscript|data(?!:(?:image/(?:png|jpe?g|gif|webp))))\s*:',
    re.IGNORECASE
)


def sanitize_article_html(html):
    cleaned = html

    # 1. Remove entire dangerous element blocks (script/style/iframe/...)
    cleaned = _DANGEROUS_BLOCK_RE.sub('', cleaned)
    # 2. Remove any leftover dangerous tags
    cleaned = _DANGEROUS_TAG_RE.sub('', cleaned)
    # 3. Remove inline event handlers (onclick, onerror, ...)
    cleaned = _EVENT_HANDLER_RE.sub('', cleaned)
    # 4. Neutralize javascript:/vbscript:/non-image data: URLs
    cleaned = _BAD_SCHEME_RE.sub('blocked:', cleaned)

    # 5. If the file is a full HTML document, keep only the body content
    body_match = re.search(r'<\s*body[^>]*>(.*)<\s*/\s*body\s*>', cleaned, re.IGNORECASE | re.DOTALL)
    if body_match:
        cleaned = body_match.group(1)
    else:
        cleaned = re.sub(r'<\s*/?\s*(html|head|body|title|doctype[^>]*)\b[^>]*>', '', cleaned, flags=re.IGNORECASE)

    return cleaned.strip()



def Recv(message, sid):
    try:
        msg = json.loads(message)
    except (json.JSONDecodeError, TypeError):
        msg = ast.literal_eval(message)

    if isinstance(msg, list) and len(msg) > 1 and isinstance(msg[1], dict):
        safe_payload = {
            k: ('***REDACTED***' if k in ('password', 'new_password') else (f'<{len(v)} bytes of image data>' if k == 'image' and msg[0] in ['Image Upload', 'Update Profile Picture'] else v))
            for k, v in msg[1].items()
        }
        print([msg[0], safe_payload])
    else:
        print(msg)

    if msg[0] == 'Message':
        data = msg[1]

        try:
            setting = data['setting']
            room = data['room']
            timestamp = data['time-stamp']
            user_message = data['message']
            reply_index = data['reply-index']
            upload = data['upload']
        except (KeyError, TypeError, AttributeError):
            return # Dont bother to return a response to someone who is trying to alter the code

        authed, username, _ = authenticate_socket_user(sid, data)
        if authed:
            if find_account_id_or_password_or_gender(username, 'frozen'):
                is_admin_dm = False
                if setting == 'dm' and '.$@-@&.' in room:
                    dm_parts = room.split('.$@-@&.')
                    if len(dm_parts) == 2 and (dm_parts[0].lower() == 'admin' or dm_parts[1].lower() == 'admin'):
                        if not upload:
                            is_admin_dm = True
                if not is_admin_dm:
                    print(f"[SECURITY WARNING] Frozen user {username} blocked from sending message to {room}")
                    return

            # Parental lock: block media uploads and GIFs if pl_block_media is enabled
            pl_block_res = db_sql("SELECT pl_block_media FROM accounts WHERE username = ?;", 'accounts', params=[username], chat_room=False)
            sender_has_pl_media = bool(pl_block_res[0][0]) if (pl_block_res and pl_block_res[0]) else False
            if sender_has_pl_media:
                upload = ''  # Silently strip any upload attachment
                # Detect and mask media/GIF URLs in the text
                media_patterns = [r'giphy\.com', r'\.gif(\?|$)', r'\.png(\?|$)', r'\.jpe?g(\?|$)', r'\.webp(\?|$)']
                if any(re.search(pat, user_message, re.IGNORECASE) for pat in media_patterns):
                    user_message = "(this media has been restricted by your parental settings)"

            if setting == 'room':

                if check_room_access(room, username):
                    user_id = find_account_id_or_password_or_gender(username, 'id')
                    gmt_timestamp = convert_to_gmt(timestamp)

                    message_id = db_sql("""INSERT INTO messages (user_id, message, timestamp, reply_id, upload, reactions, deleted) VALUES (?, ?, ?, ?, ?, ?, ?);""", room, params=[user_id, user_message, gmt_timestamp, reply_index, upload, "", 0], chat_room=True)
                    if message_id:
                        r_row = db_sql("SELECT room_type FROM rooms WHERE room_name = ?;", 'rooms', params=[room])
                        c_type = 'private_rooms' if (r_row and (r_row[0][0] or '').lower() == 'private') else 'public_rooms'
                        _enqueue_message_audit_items(True, room, c_type, message_id, username, user_message, upload.split('|') if (upload and upload.startswith('http')) else [], gmt_timestamp)
                    if not upload or upload.startswith('http'):
                        for client_sid, state in list(sid_to_room_state.items()):
                            if state.get('room') == room:
                                client_username = find_username_from_id(state['user_id'])
                                if client_username:
                                    if is_dm_restricted(client_username, username) and not is_admin(client_username):
                                        Server.send(str(['Message', {'id': message_id, 'username': username, 'message': "(this message was blocked by your parental restriction)", 'timestamp': gmt_timestamp, 'reply_id': int(reply_index), 'reactions': [], 'deleted': 1, 'upload': ''}]), room=client_sid)
                                    else:
                                        # Check if receiving client has pl_block_media enabled
                                        c_pl_row = db_sql("SELECT pl_block_media FROM accounts WHERE username = ?;", 'accounts', params=[client_username], chat_room=False)
                                        c_has_pl_media = bool(c_pl_row[0][0]) if (c_pl_row and c_pl_row[0]) else False
                                        if c_has_pl_media and upload:
                                            Server.send(str(['Message', {'id': message_id, 'username': username, 'message': user_message if user_message else "(this media has been restricted by your parental settings)", 'timestamp': gmt_timestamp, 'reply_id': int(reply_index), 'reactions': [], 'deleted': 0, 'upload': ''}]), room=client_sid)
                                        else:
                                            Server.send(str(['Message', {'id': message_id, 'username': username, 'message': user_message, 'timestamp': gmt_timestamp, 'reply_id': int(reply_index), 'reactions': [], 'deleted': 0, 'upload': upload}]), room=client_sid)
                else:
                    print(f"[ERROR] User {username} does not have access to room {room}")

            elif setting == 'dm':
                # Verify user is a participant in this DM before sending
                if check_dm_access(room, username):
                    actual_user_dm_username = room.split('.$@-@&.')[1] if room.split('.$@-@&.')[0] == username else room.split('.$@-@&.')[0]

                    # Parental lock: block DMs between restricted users (bidirectional)
                    if is_dm_restricted(username, actual_user_dm_username):
                        print(f"[PARENTAL LOCK] DM blocked between {username} and {actual_user_dm_username}")
                        return

                    if actual_user_dm_username.lower() == 'admin' and username.lower() != 'admin':
                        alert_text = f"ADMIN MESSAGE: {username} sent ({user_message})"
                        db_sql("INSERT INTO alerts (text, resolved, seen) VALUES (?, 0, 0);", 'reports_alerts', params=[alert_text], chat_room=False)

                    username_id = find_account_id_or_password_or_gender(username, 'id')

                    important_id = find_account_id_or_password_or_gender(room.split('.$@-@&.')[0], 'id')
                    important_gender = find_account_id_or_password_or_gender(room.split('.$@-@&.')[0], 'gender')
                    un_important_id = find_account_id_or_password_or_gender(room.split('.$@-@&.')[1], 'id')

                    fm_to_gb = {'female': 'girl', 'male': 'boy'}

                    gmt_timestamp = convert_to_gmt(timestamp)

                    convo_hash = f"{important_id}-{un_important_id}"
                    anti_convo_hash = f"{un_important_id}-{important_id}"

                    message_id = db_sql(f"""INSERT INTO {fm_to_gb[important_gender]}s_dm (convo_hash, sender_id, message, timestamp, reply_id, upload, reactions, deleted) VALUES (?, ?, ?, ?, ?, ?, ?, ?);""", f"{fm_to_gb[important_gender]}s_dm", params=[convo_hash, username_id, user_message, gmt_timestamp, reply_index, upload, "", 0], chat_room=False, provide_id=True)
                    if message_id:
                        _enqueue_message_audit_items(False, actual_user_dm_username, 'dms', message_id, username, user_message, upload.split('|') if (upload and upload.startswith('http')) else [], gmt_timestamp)
                    if not upload or upload.startswith('http'):
                        Server.send(str(['Message', {'id': message_id, 'username': username, 'message': user_message, 'timestamp': gmt_timestamp, 'reply_id': int(reply_index), 'reactions': [], 'deleted': 0, 'upload': upload}]), room=sio_room_key(room))
                else:
                    print(f"[ERROR] User {username} does not have access to DM room {room}")
            else:
                print(f"[ERROR] Unknown setting '{setting}' for message from {username}")
        else:
            print(f"[ERROR] Invalid credentials for user {username}")

    elif msg[0] == 'Image Upload':
        data = msg[1]
        try:
            upload_id = data['upload_id']
            image_data = data['image'] # base64 string
        except (KeyError, TypeError, AttributeError):
            return

        authed, username, _ = authenticate_socket_user(sid, data)
        if authed:
            if find_account_id_or_password_or_gender(username, 'frozen'):
                print(f"[SECURITY WARNING] Frozen user {username} blocked from uploading image.")
                return
            # Parental lock: block image uploads if pl_block_media is enabled
            pl_block = db_sql("SELECT pl_block_media FROM accounts WHERE username = ?;", 'accounts', params=[username], chat_room=False)
            if pl_block and pl_block[0] and bool(pl_block[0][0]):
                print(f"[PARENTAL LOCK] Image upload blocked for {username}")
                return
            # 1. Process Image
            try:
                # Remove header if present
                if ',' in image_data:
                    image_data = image_data.split(',')[1]

                image_bytes = base64.b64decode(image_data)
                img = Image.open(io.BytesIO(image_bytes))
                img = ImageOps.exif_transpose(img) # Fix rotation from phone cameras

                w, h = img.size
                narrowest = min(w, h)
                if narrowest > 800:
                    scale = 800 / narrowest
                    img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)

                # Save processed image
                os.makedirs(config.UPLOAD_FOLDER, exist_ok=True)
                while True:
                    save_filename = f"{secrets.token_hex(8)}.jpg"
                    save_path = os.path.join(config.UPLOAD_FOLDER, save_filename)
                    if not os.path.exists(save_path):
                        break

                img.convert('RGB').save(save_path, 'JPEG', quality=85)
                final_url = f"{config.UPLOAD_URL_PREFIX}/{save_filename}"

                # 2. Update Database & Check for completion
                # Search across all room databases and DM databases
                all_room_names = list(room_dict.keys())
                target_msg = None
                target_db = None
                is_chat_room = False

                for r in all_room_names:
                    res = db_sql("SELECT id, upload FROM messages WHERE upload LIKE ?;", r, params=[f'%{upload_id}%'], chat_room=True)
                    if res:
                        target_msg = res[0]
                        target_db = r
                        is_chat_room = True
                        break

                if not target_msg:
                    # Check DMs
                    for dm_db in ['boys_dm', 'girls_dm']:
                        res = db_sql(f"SELECT id, upload, convo_hash FROM {dm_db} WHERE upload LIKE ?;", dm_db, params=[f'%{upload_id}%'], chat_room=False)
                        if res:
                            target_msg = res[0]
                            target_db = dm_db
                            is_chat_room = False
                            break

                if target_msg:
                    msg_id, current_upload = target_msg[0], target_msg[1]
                    # Replace ID with actual URL
                    ids = current_upload.split('|')
                    new_ids = [final_url if x == upload_id else x for x in ids]
                    new_upload = '|'.join(new_ids)

                    if is_chat_room:
                        db_sql("UPDATE messages SET upload = ? WHERE id = ?;", target_db, params=[new_upload, msg_id], chat_room=True)
                        r_row = db_sql("SELECT room_type FROM rooms WHERE room_name = ?;", 'rooms', params=[target_db])
                        c_type = 'private_rooms' if (r_row and (r_row[0][0] or '').lower() == 'private') else 'public_rooms'
                        _enqueue_message_audit_items(True, target_db, c_type, msg_id, username, '', [final_url], datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
                    else:
                        db_sql(f"UPDATE {target_db} SET upload = ? WHERE id = ?;", target_db, params=[new_upload, msg_id], chat_room=False)
                        dm_row = db_sql(f"SELECT convo_hash, sender_id FROM {target_db} WHERE id = ?;", target_db, params=[msg_id], chat_room=False)
                        partner = username
                        if dm_row and dm_row[0][0] and '-' in str(dm_row[0][0]):
                            p1, p2 = str(dm_row[0][0]).split('-')
                            other_id = int(p2) if dm_row[0][1] == int(p1) else int(p1)
                            partner = find_username_from_id(other_id) or username
                        _enqueue_message_audit_items(False, partner, 'dms', msg_id, username, '', [final_url], datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
                    
                    # 3. Broadcast if finished
                    is_finished = True
                    for part in new_upload.split('|'):
                        if not (part.startswith(config.UPLOAD_URL_PREFIX + '/') or part.startswith('/static/uploads/')):
                            is_finished = False
                            break

                    if is_finished:
                        if is_chat_room:
                            msg_data = db_sql("SELECT user_id, message, timestamp, reply_id, reactions, deleted FROM messages WHERE id = ?;", target_db, params=[msg_id], chat_room=True)[0]
                            room_name = target_db
                        else:
                            msg_data = db_sql(f"SELECT sender_id, message, timestamp, reply_id, reactions, deleted, convo_hash FROM {target_db} WHERE id = ?;", target_db, params=[msg_id], chat_room=False)[0]
                            user1 = find_username_from_id(int(msg_data[6].split('-')[0]))
                            user2 = find_username_from_id(int(msg_data[6].split('-')[1]))
                            room_name = f"{user1}.$@-@&.{user2}" if user1 and user2 else None

                        if room_name:
                            broadcast_data = {
                                'id': msg_id,
                                'username': find_username_from_id(msg_data[0]),
                                'message': msg_data[1],
                                'timestamp': msg_data[2],
                                'reply_id': int(msg_data[3]),
                                'reactions': [],
                                'deleted': msg_data[5],
                                'upload': new_upload
                            }
                            sender_username = broadcast_data['username']
                            for client_sid, state in list(sid_to_room_state.items()):
                                if state.get('room') == room_name:
                                    client_username = find_username_from_id(state['user_id'])
                                    if client_username:
                                        if is_dm_restricted(client_username, sender_username) and not is_admin(client_username):
                                            masked_broadcast = broadcast_data.copy()
                                            masked_broadcast['message'] = "(this message was blocked by your parental restriction)"
                                            masked_broadcast['upload'] = ""
                                            masked_broadcast['deleted'] = 1
                                            Server.send(str(['Message', masked_broadcast]), room=client_sid)
                                        else:
                                            Server.send(str(['Message', broadcast_data]), room=client_sid)
                    else:
                        pass # still pending
                else:
                    print(f"[ERROR] Could not find message associated with upload_id: {upload_id}")

            except Exception as e:
                print(f"[ERROR] Image Processing Failure: {e}")
                import traceback
                traceback.print_exc()

    elif msg[0] == 'Fetch Room Messages' or msg[0] == 'Fetch DM Messages':
        data = msg[1]
        try:
            username = data['username']
            password = data['password']
            room = data['room']
            limit = data['limit']
            offset = data['offset']
        except (KeyError, TypeError, AttributeError):
            return
        underhead = False

        if str(offset).startswith('>'):
            offset = int(offset[1:])
            underhead = True

        elif str(offset).startswith('<'):
            offset = int(offset[1:])


        if not check_credentials(username, password):
            return

        is_dm = '.$@-@&.' in room

        if is_dm:
            if not check_dm_access(room, username):
                return
            messages, actual_user_dm_username, lastTimeStamp, at_bottom, at_top = fetch_dm_messages(room, username, limit, offset, underhead)
            db_sql("""UPDATE accounts SET room = ? WHERE username = ?;""", 'accounts', params=[room, username], chat_room=False)
            convo_meta = get_dm_conversation_meta(room, username)
            Server.send(str(['Fetch DM Messages', {
                'messages': messages,
                'room': room,
                'profile_picture': f'{config.AVATAR_URL_PREFIX}/{actual_user_dm_username}.png',
                'overhead': (offset != -1 and not underhead),
                'underhead': underhead,
                'lastTimeStamp': lastTimeStamp,
                'at_bottom': at_bottom,
                'at_top': at_top,
                'conversation_meta': convo_meta
            }]), room=sid)
        else:
            if not check_room_access(room, username):
                # Check if it was deleted
                is_deleted = db_sql("SELECT deleted FROM rooms WHERE room_name = ?;", 'rooms', params=[room], chat_room=False)
                if is_deleted and is_deleted[0][0]:
                    Server.send(str(['Room Deleted', {'room': room}]), room=sid)
                return
            messages, lastTimeStamp, at_bottom, at_top = fetch_room_messages(room, limit, offset, underhead, username)
            convo_meta = get_room_conversation_meta(room)
            Server.send(str(['Fetch Room Messages', {
                'messages': messages,
                'room': room,
                'emoji': db_sql("""SELECT emoji FROM rooms WHERE room_name = ?;""", 'rooms', params=[room], chat_room=False)[0][0],
                'overhead': (offset != -1 and not underhead),
                'underhead': underhead,
                'lastTimeStamp': lastTimeStamp,
                'at_bottom': at_bottom,
                'at_top': at_top,
                'conversation_meta': convo_meta
            }]), room=sid)

    elif msg[0] == 'Join Room':
        data = msg[1]
        try:
            room = data['room']
            username = data['username']
            password = data['password']
        except (KeyError, TypeError, AttributeError):
            return

        if check_credentials(username, password):
            # DMs don't need room access check - but we must verify user is a participant
            if check_dm_access(room, username):
                process_room_leave(sid)
                process_room_join(sid, username, room)
                Server.server.enter_room(sid, sio_room_key(room))
            elif check_room_access(room, username):
                process_room_leave(sid)
                process_room_join(sid, username, room)
                Server.server.enter_room(sid, sio_room_key(room))
            else:
                is_deleted = db_sql("SELECT deleted FROM rooms WHERE room_name = ?;", 'rooms', params=[room], chat_room=False)
                if is_deleted and is_deleted[0][0]:
                    Server.send(str(['Room Deleted', {'room': room}]), room=sid)
                return # User not allowed in room or it is deleted
        else:
            return

    elif msg[0] == 'Switch Room':
        data = msg[1]
        try:
            old_group = data['old-group']
            new_room = data['room']
            username = data['username']
            password = data['password']
            limit = data['limit']
        except (KeyError, TypeError, AttributeError):
            return

        if check_credentials(username, password):
            if check_room_access(new_room, username):
                process_room_leave(sid)
                Server.server.leave_room(sid, sio_room_key(old_group))
                Server.server.enter_room(sid, sio_room_key(new_room))
                process_room_join(sid, username, new_room)

                db_sql("""UPDATE accounts SET room = ? WHERE username = ?;""", 'accounts', params=[new_room, username], chat_room=False)

                room_info = db_sql("SELECT owners, managers, curators, members, room_type, emoji FROM rooms WHERE room_name = ?;", 'rooms', params=[new_room], chat_room=False)
                my_role = 'Member'
                if room_info:
                    owners_list = split(room_info[0][0])
                    managers_list = split(room_info[0][1])
                    curators_list = split(room_info[0][2])
                    room_data = room_info[0]
                    user_id_str = str(find_account_id_or_password_or_gender(username, 'id'))
                    if user_id_str in owners_list: my_role = 'Owner'
                    elif user_id_str in managers_list: my_role = 'Manager'
                    elif user_id_str in curators_list: my_role = 'Curator'

                messages, lastTimeStamp, at_bottom, at_top = fetch_room_messages(new_room, limit, -1, False, username)
                convo_meta = get_room_conversation_meta(new_room)

                Server.send(str(['Fetch Room Messages', {
                    'messages': messages,
                    'room': new_room,
                    'emoji': room_data[5] if room_data[5] else '💬',
                    'myRole': my_role,
                    'clear': False,
                    'lastTimeStamp': lastTimeStamp,
                    'at_bottom': at_bottom,
                    'at_top': at_top,
                    'conversation_meta': convo_meta
                }]), room=sid)
            else:
                is_deleted = db_sql("SELECT deleted FROM rooms WHERE room_name = ?;", 'rooms', params=[new_room], chat_room=False)
                if is_deleted and is_deleted[0][0]:
                    Server.send(str(['Room Deleted', {'room': new_room}]), room=sid)
                return # User not allowed in room or it is deleted
        else:
            return

    elif msg[0] == 'Switch DM':
        data = msg[1]
        try:
            old_group = data['old-group']
            new_dm = data['new-dm']
            username = data['username']
            password = data['password']
            limit = data['limit']
        except (KeyError, TypeError, AttributeError):
            return

        if check_credentials(username, password) and check_dm_access(new_dm, username):
            process_room_leave(sid)
            Server.server.leave_room(sid, sio_room_key(old_group))
            Server.server.enter_room(sid, sio_room_key(new_dm))
            process_room_join(sid, username, new_dm)

            messages, actual_user_dm_username, lastTimeStamp, at_bottom, at_top = fetch_dm_messages(new_dm, username, limit, -1, False)
            convo_meta = get_dm_conversation_meta(new_dm, username)

            db_sql("""UPDATE accounts SET room = ? WHERE username = ?;""", 'accounts', params=[new_dm, username], chat_room=False)

            Server.send(str(['Fetch DM Messages', {
                'messages': messages,
                'room': new_dm,
                'profile_picture': f'{config.AVATAR_URL_PREFIX}/{actual_user_dm_username}.png',
                'clear': False,
                'lastTimeStamp': lastTimeStamp,
                'at_bottom': at_bottom,
                'at_top': at_top,
                'conversation_meta': convo_meta
            }]), room=sid)

    elif msg[0] == 'Leave Room':
        data = msg[1]
        try:
            room = data['room']
            username = data['username']
            password = data['password']
        except (KeyError, TypeError, AttributeError):
            return

        if check_credentials(username, password):
            process_room_leave(sid)
            Server.server.leave_room(sid, sio_room_key(room))

    elif msg[0] == 'Get Rooms':
        data = msg[1]
        try:
            username = data['username']
            password = data['password']
            roomtype = data['roomtype']
        except (KeyError, TypeError, AttributeError):
            return

        if check_credentials(username, password):
                all_rooms = db_sql("""SELECT room_name, room_type, description, owners, managers, curators, members, emoji FROM rooms WHERE deleted = 0;""", 'rooms', chat_room=False)
                user_rooms = []

                user_id = find_account_id_or_password_or_gender(username, 'id')

                for room in all_rooms:
                    room_name = room[0]
                    has_access = False

                    if room[1] == 'public' and roomtype == 'public':
                        has_access = True
                    elif room[1] == 'private' and roomtype == 'private':
                        owners = split(room[3])
                        managers = split(room[4])
                        curators = split(room[5])
                        members = split(room[6])

                        all_members = owners+managers+curators+members

                        if str(user_id) in all_members:
                            has_access = True

                    if has_access:
                        last_read_entry = db_sql("""SELECT last_viewed FROM last_read WHERE user_id = ? AND target_id = ? AND is_dm = 0;""", 'last_read', params=[user_id, room_name], chat_room=False)
                        lastTimeStamp = False

                        if last_read_entry:
                            lv = last_read_entry[0][0]
                            res = db_sql("SELECT id FROM messages WHERE timestamp > ? LIMIT 1;", room_name, params=[lv], chat_room=True)
                            if res:
                                lastTimeStamp = lv
                        else:
                            lastTimeStamp = '1970-01-01 00:00:00'

                        user_rooms.append({'name': room_name, 'description': room[2], 'emoji': room[7], 'lastTimeStamp': lastTimeStamp})

                Server.send(str(['Get Rooms', user_rooms]), room=sid)


    elif msg[0] == 'Get Dms':
        try:
            data = msg[1]
            username = data['username']
            password = data['password']
        except (KeyError, TypeError, AttributeError):
            return

        if check_credentials(username, password):
            dms = []
            dms_ids = split(db_sql("""SELECT dms FROM accounts WHERE username = ?;""", 'accounts', params=[username], chat_room=False)[0][0])
            user_id = find_account_id_or_password_or_gender(username, 'id')

            if dms_ids:
                for dm in dms_ids:
                    actual_dm_id = str(dm)
                    if actual_dm_id[0] == 'u':
                        actual_dm_id = actual_dm_id[1:]

                    dm_info_row = db_sql("""SELECT username, first_name, last_name, id FROM accounts WHERE id = ?;""", 'accounts', params=[actual_dm_id], chat_room=False)
                    if dm_info_row:
                        dm_info = dm_info_row[0]
                        dm_username = dm_info[0]
                        if is_dm_restricted(username, dm_username):
                            continue
                        target_id = f"{min(int(user_id), int(dm_info[3]))}-{max(int(user_id), int(dm_info[3]))}"
                        last_read_entry = db_sql("""SELECT last_viewed FROM last_read WHERE user_id = ? AND target_id = ? AND is_dm = 1;""", 'last_read', params=[user_id, target_id], chat_room=False)

                        lastTimeStamp = False

                        convo_hash = f"{user_id}-{dm_info[3]}"
                        anti_convo_hash = f"{dm_info[3]}-{user_id}"

                        if last_read_entry:
                            lv = last_read_entry[0][0]
                            # check if there are new messages
                            res_b = db_sql("SELECT id FROM boys_dm WHERE (convo_hash = ? OR convo_hash = ?) AND timestamp > ? LIMIT 1;", 'boys_dm', params=[convo_hash, anti_convo_hash, lv], chat_room=False)
                            res_g = db_sql("SELECT id FROM girls_dm WHERE (convo_hash = ? OR convo_hash = ?) AND timestamp > ? LIMIT 1;", 'girls_dm', params=[convo_hash, anti_convo_hash, lv], chat_room=False)
                            if res_b or res_g:
                                lastTimeStamp = lv
                        else:
                            lastTimeStamp = '1970-01-01 00:00:00'

                        dms.append({'username': dm_info[0], 'first_name': dm_info[1], 'last_name': dm_info[2], 'lastTimeStamp': lastTimeStamp})

            Server.send(str(['Get Dms', dms]), room=sid)

    elif msg[0] == 'Added Reaction':
        data = msg[1]
        try:
            username = data['username']
            password = data['password']
            index = data['index']
            room = data['room']
            reaction = data['emoji']
        except (KeyError, TypeError, AttributeError):
            return

        if check_credentials(username, password):
            user_id = str(find_account_id_or_password_or_gender(username, 'id'))
            if '.$@-@&.' in room:
                if check_dm_access(room, username):
                    primary_user_id = find_account_id_or_password_or_gender(room.split('.$@-@&.')[0], 'id')
                    primary_gender = find_account_id_or_password_or_gender(room.split('.$@-@&.')[0], 'gender')
                    secondary_user_id = find_account_id_or_password_or_gender(room.split('.$@-@&.')[1], 'id')

                    convo_hash = f"{primary_user_id}-{secondary_user_id}"
                    anti_convo_hash = f"{secondary_user_id}-{primary_user_id}"

                    genderDict = {'male': 'boys_dm', 'female': 'girls_dm'}

                    current_str = db_sql(f"""SELECT reactions FROM {genderDict[primary_gender]} WHERE (convo_hash = ? OR convo_hash = ?) AND id = ?;""", genderDict[primary_gender], params=[convo_hash, anti_convo_hash, index], chat_room=False)[0][0]
                    reactions_dict = parse_reactions_ids(current_str)
                    if reaction not in reactions_dict:
                        reactions_dict[reaction] = []
                    if user_id not in reactions_dict[reaction]:
                        reactions_dict[reaction].append(user_id)
                    new_str = encode_reactions_ids(reactions_dict)

                    db_sql(f"""UPDATE {genderDict[primary_gender]} SET reactions = ? WHERE (convo_hash = ? OR convo_hash = ?) AND id = ?;""", genderDict[primary_gender], params=[new_str, convo_hash, anti_convo_hash, index], chat_room=False)

                    Server.send(str(['Added Reaction', {'emoji': reaction, 'username': username, 'index': index}]), room=sio_room_key(room))
            else:
                if check_room_access(room, username):
                    current_str = db_sql("""SELECT reactions FROM messages WHERE id = ?;""", room, params=[index], chat_room=True)[0][0]
                    reactions_dict = parse_reactions_ids(current_str)
                    if reaction not in reactions_dict:
                        reactions_dict[reaction] = []
                    if user_id not in reactions_dict[reaction]:
                        reactions_dict[reaction].append(user_id)
                    new_str = encode_reactions_ids(reactions_dict)

                    db_sql("""UPDATE messages SET reactions = ? WHERE id = ?;""", room, params=[new_str, index], chat_room=True)

                    Server.send(str(['Added Reaction', {'emoji': reaction, 'username': username, 'index': index}]), room=sio_room_key(room))

    elif msg[0] == 'Removed Reaction':
        data = msg[1]
        try:
            username = data['username']
            password = data['password']
            index = data['index']
            room = data['room']
            reaction = data['emoji']
        except (KeyError, TypeError, AttributeError):
            return

        if check_credentials(username, password):
            user_id = str(find_account_id_or_password_or_gender(username, 'id'))
            if '.$@-@&.' in room:
                if check_dm_access(room, username):
                    primary_user_id = find_account_id_or_password_or_gender(room.split('.$@-@&.')[0], 'id')
                    primary_gender = find_account_id_or_password_or_gender(room.split('.$@-@&.')[0], 'gender')
                    secondary_user_id = find_account_id_or_password_or_gender(room.split('.$@-@&.')[1], 'id')

                    convo_hash = f"{primary_user_id}-{secondary_user_id}"
                    anti_convo_hash = f"{secondary_user_id}-{primary_user_id}"

                    genderDict = {'male': 'boys_dm', 'female': 'girls_dm'}

                    current_str = db_sql(f"""SELECT reactions FROM {genderDict[primary_gender]} WHERE (convo_hash = ? OR convo_hash = ?) AND id = ?;""", genderDict[primary_gender], params=[convo_hash, anti_convo_hash, index], chat_room=False)[0][0]
                    reactions_dict = parse_reactions_ids(current_str)
                    if reaction in reactions_dict and user_id in reactions_dict[reaction]:
                        reactions_dict[reaction].remove(user_id)
                        if not reactions_dict[reaction]:
                            del reactions_dict[reaction]
                    new_str = encode_reactions_ids(reactions_dict)

                    db_sql(f"""UPDATE {genderDict[primary_gender]} SET reactions = ? WHERE (convo_hash = ? OR convo_hash = ?) AND id = ?;""", genderDict[primary_gender], params=[new_str, convo_hash, anti_convo_hash, index], chat_room=False)

                    Server.send(str(['Removed Reaction', {'emoji': reaction, 'username': username, 'index': index}]), room=sio_room_key(room))
            else:
                if check_room_access(room, username):
                    current_str = db_sql("""SELECT reactions FROM messages WHERE id = ?;""", room, params=[index], chat_room=True)[0][0]
                    reactions_dict = parse_reactions_ids(current_str)
                    if reaction in reactions_dict and user_id in reactions_dict[reaction]:
                        reactions_dict[reaction].remove(user_id)
                        if not reactions_dict[reaction]:
                            del reactions_dict[reaction]
                    new_str = encode_reactions_ids(reactions_dict)

                    db_sql("""UPDATE messages SET reactions = ? WHERE id = ?;""", room, params=[new_str, index], chat_room=True)

                    Server.send(str(['Removed Reaction', {'emoji': reaction, 'username': username, 'index': index}]), room=sio_room_key(room))

    elif msg[0] == 'Fetch Special Reply Message':
        data = msg[1]
        try:
            print(data)
            username = data['username']
            password = data['password']
            index = data['index']
            orgIndex = data['orgIndex']
            room = data['room']
        except (KeyError, TypeError, AttributeError):
            return

        if check_credentials(username, password):
            if '.$@-@&.' in room:
                if check_dm_access(room, username):
                    primary_user_id = find_account_id_or_password_or_gender(room.split('.$@-@&.')[0], 'id')
                    primary_gender = find_account_id_or_password_or_gender(room.split('.$@-@&.')[0], 'gender')
                    secondary_user_id = find_account_id_or_password_or_gender(room.split('.$@-@&.')[1], 'id')

                    convo_hash = f"{primary_user_id}-{secondary_user_id}"
                    anti_convo_hash = f"{secondary_user_id}-{primary_user_id}"

                    genderDict = {'male': 'boys_dm', 'female': 'girls_dm'}

                    user_id, message_text, timestamp, reply_id, upload, reactions, is_deleted = db_sql(f"""SELECT sender_id, message, timestamp, reply_id, upload, reactions, deleted FROM {genderDict[primary_gender]} WHERE (convo_hash = ? OR convo_hash = ?) AND id = ?;""", genderDict[primary_gender], params=[convo_hash, anti_convo_hash, index], chat_room=False)[0]

                    original_username = find_username_from_id(user_id)

                    # Soft-delete masking
                    if is_deleted:
                        message_text = "(message has been deleted)"
                        upload = ""

                    message = {
                        'id': index,
                        'username': original_username,
                        'message': message_text,
                        'timestamp': timestamp,
                        'reply_id': reply_id,
                        'upload': upload,
                        'reactions': get_reactions_with_usernames(reactions),
                        'deleted': is_deleted
                    }
                    Server.send(str(['Fetch Special Reply Message', {'message': message, 'orgIndex': orgIndex}]), room=sid)
            else:
                if check_room_access(room, username):
                    user_id, message_text, timestamp, reply_id, upload, reactions, is_deleted = db_sql("""SELECT user_id, message, timestamp, reply_id, upload, reactions, deleted FROM messages WHERE id = ?;""", room, params=[index], chat_room=True)[0]
                    original_username = find_username_from_id(user_id)

                    # Soft-delete masking
                    if is_deleted:
                        message_text = "(message has been deleted)"
                        upload = ""

                    message = {
                        'id': index,
                        'username': original_username,
                        'message': message_text,
                        'timestamp': timestamp,
                        'reply_id': reply_id,
                        'upload': upload,
                        'reactions': get_reactions_with_usernames(reactions),
                        'deleted': is_deleted
                    }
                    Server.send(str(['Fetch Special Reply Message', {'message': message, 'orgIndex': orgIndex}]), room=sid)

    elif msg[0] == 'Fetch Special Reply Messages':
        data = msg[1]
        try:
            username = data['username']
            password = data['password']
            index = data['index']
            room = data['room']
            limit = data['limit']
        except (KeyError, TypeError, AttributeError):
            return

        if check_credentials(username, password):
            if '.$@-@&.' in room:
                if check_dm_access(room, username):
                    primary_user_id = find_account_id_or_password_or_gender(room.split('.$@-@&.')[0], 'id')
                    primary_gender = find_account_id_or_password_or_gender(room.split('.$@-@&.')[0], 'gender')
                    secondary_user_id = find_account_id_or_password_or_gender(room.split('.$@-@&.')[1], 'id')

                    convo_hash = f"{primary_user_id}-{secondary_user_id}"
                    anti_convo_hash = f"{secondary_user_id}-{primary_user_id}"

                    genderDict = {'male': 'boys_dm', 'female': 'girls_dm'}

                    raw_messages = db_sql(f"""
                        SELECT id, sender_id, message, timestamp, reply_id, upload, reactions, deleted
                        FROM {genderDict[primary_gender]}
                        WHERE (convo_hash = ? OR convo_hash = ?) AND id >= ? AND id <= ?
                        ORDER BY id ASC;
                    """, genderDict[primary_gender], params=[convo_hash, anti_convo_hash, index - limit, index + limit], chat_room=False)


                    messages = []
                    for msg in raw_messages:
                        # Soft-delete masking
                        msg_text = msg[2]
                        upload_data = msg[5]
                        if msg[7]: # deleted
                            msg_text = "(message has been deleted)"
                            upload_data = ""

                        messages.append({
                            'id': msg[0],
                            'username': find_username_from_id(msg[1]),
                            'message': msg_text,
                            'timestamp': msg[3],
                            'reply_id': msg[4],
                            'upload': upload_data,
                            'reactions': get_reactions_with_usernames(msg[6])
                        })
                    Server.send(str(['Fetch Special Reply Messages', {'messages': messages, 'index': index}]), room=sid)
            else:
                if check_room_access(room, username):
                    raw_messages = db_sql("""SELECT id, user_id, message, timestamp, reply_id, upload, reactions, deleted FROM messages WHERE id >= ? AND id <= ?;""", room, params=[index - limit, index + limit], chat_room=True)
                    messages = []
                    for msg in raw_messages:
                        # Soft-delete masking
                        msg_text = msg[2]
                        upload_data = msg[5]
                        if msg[7]: # deleted
                            msg_text = "(message has been deleted)"
                            upload_data = ""

                        messages.append({
                            'id': msg[0],
                            'username': find_username_from_id(msg[1]),
                            'message': msg_text,
                            'timestamp': msg[3],
                            'reply_id': msg[4],
                            'upload': upload_data,
                            'reactions': get_reactions_with_usernames(msg[6])
                        })
                    Server.send(str(['Fetch Special Reply Messages', {'messages': messages, 'index': index}]), room=sid)


    elif msg[0] == 'Secret Log In':
        data = msg[1]
        try:
            raw_username = data.get('username', '')
            provided_password = data.get('password', '')
        except (KeyError, TypeError, AttributeError):
            return

        user_info = find_account_id_or_password_or_gender(raw_username, 'password', RGS=True, RU=True)

        if user_info and user_info[0]:
            canonical_username, stored_password = user_info
            if check_credentials(canonical_username, provided_password):
                Server.send(str(['Log In Results', canonical_username, 'Success', stored_password]), room=sid)
            else:
                return # Invalid password
        else:
            return # User not found


    elif msg[0] == 'Log In':
        data = msg[1]
        try:
            raw_username = data.get('username', '')
            provided_password = data.get('password', '')
        except (KeyError, TypeError, AttributeError):
            return

        user_info = find_account_id_or_password_or_gender(raw_username, 'password', RGS=True, RU=True)

        if user_info and user_info[0]:
            canonical_username, stored_password = user_info
            if check_credentials(canonical_username, provided_password):
                Server.send(str(['Log In Results', canonical_username, 'Success', stored_password]), room=sid)
            else:
                Server.send(str(['Log In Results', canonical_username, 'Wrong Password']), room=sid)
        else:
            Server.send(str(['Log In Results', raw_username, 'Wrong Username']), room=sid)

    elif msg[0] == 'Create DM':
        data = msg[1]
        try:
            username = data['username']
            password = data['password']
            user = data['user']
        except (KeyError, TypeError, AttributeError):
            return

        if check_credentials(username, password):
            # Parental lock check (bypassed for admin users)
            if not is_admin(username):
                # 1. Custom restricted list checks
                a_restricted = get_restricted_users(username)
                b_restricted = get_restricted_users(user)
                if user.lower() in a_restricted:
                    Server.send(str(['Create DM Results', f"DM creation blocked between {username} and {user} by {username}'s parents."]), room=sid)
                    return
                if username.lower() in b_restricted:
                    Server.send(str(['Create DM Results', f"DM creation blocked between {username} and {user} by {user}'s parents."]), room=sid)
                    return

            username_id = find_account_id_or_password_or_gender(username, 'id')
            user_id = find_account_id_or_password_or_gender(user, 'id')

            query = split(remove_go_spaces(db_sql("""SELECT dms FROM accounts WHERE username = ?;""", 'accounts', params=[username], chat_room=False)[0][0]).replace('u', ''))
            if remove_go_spaces(str(user_id)) in query:
                Server.send(str(['Create DM Results', 'DM Already Exists']), room=sid)
                return

            else:
                query.append(str(user_id))
                db_sql("""UPDATE accounts SET dms = ? WHERE username = ?;""", 'accounts', params=[join(query), username], chat_room=False)
                user_dms = split(remove_go_spaces(db_sql("""SELECT dms FROM accounts WHERE username = ?;""", 'accounts', params=[user], chat_room=False)[0][0]).replace('u', ''))
                if remove_go_spaces(str(username_id)) not in user_dms:
                    user_dms.append(str(username_id))
                    db_sql("""UPDATE accounts SET dms = ? WHERE username = ?;""", 'accounts', params=[join(user_dms), user], chat_room=False)

                # Send an introductory message from Server into the DM
                try:
                    primary_gender = find_account_id_or_password_or_gender(username, 'gender')
                    fm_to_gb = {'female': 'girls_dm', 'male': 'boys_dm'}
                    tbl = fm_to_gb.get(primary_gender, 'boys_dm')
                    dm_now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                    name_a = get_user_display_name(username)
                    name_b = get_user_display_name(user)
                    intro_text = f"Welcome! Direct messaging between {name_a} and {name_b} has started."
                    convo_hash = f"{username_id}-{user_id}"
                    db_sql(f"""INSERT INTO {tbl} (convo_hash, sender_id, message, timestamp, reply_id, upload, reactions, deleted) VALUES (?, 1, ?, ?, -1, '', '', 0);""", tbl, params=[convo_hash, intro_text, dm_now], chat_room=False)
                except Exception as intro_err:
                    print(f"Error posting initial DM intro message: {intro_err}")

                Server.send(str(['Create DM Results', 'DM Created']), room=sid)

    elif msg[0] == 'Create Account':
        data = msg[1]
        # Check that all fields are present
        required_fields = ('username', 'password', 'first_name', 'last_name', 'email', 'dob', 'gender')
        if not isinstance(data,dict) or not all(isinstance(data.get(k),str) for k in required_fields):
            Server.send(str(['Create Account Results', '', 'Invalid Request']), room=sid)
            return

        username = remove_go_spaces(data['username'])

        # Check if username already exists (case-insensitive and no spaces)
        clean_username = remove_go_spaces(username.lower())
        queryResult = db_sql("SELECT username FROM accounts;", 'accounts', chat_room=False)
        existing_usernames = [remove_go_spaces(row[0].lower()) for row in queryResult]

        if clean_username in existing_usernames:
            Server.send(str(['Create Account Results', data['username'], 'Username Exists']), room=sid)
            return

        gender = data['gender']
        # Check that gender is valid
        if gender not in ('male', 'female'):
            Server.send(str(['Create Account Results', '', 'Invalid Request']),room=sid)
            return

        password = remove_go_spaces(data['password'])
        hashed_password = hash_password(password)
        first_name = remove_go_spaces(data['first_name'])
        last_name = remove_go_spaces(data['last_name'])
        email = remove_go_spaces(data['email'])
        dob = data['dob']

        # Get IP and Fetch Location Data
        ip = Server.server.environ[sid].get('REMOTE_ADDR', '127.0.0.1')
        loc = get_location_data(ip)

        # Username available - create account
        now = datetime.datetime.now()
        now_str = now.strftime('%Y-%m-%d %H:%M:%S')
        today_str = now.strftime('%Y-%m-%d')
        db_sql("""INSERT INTO accounts (username, password, first_name, last_name, email, dob, gender, theme, room, dms, show_location, latitude, longitude, city, state, country, friends, last_seen, last_login_date, pl_read_dms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1);""", 'accounts', params=[username, hashed_password, first_name, last_name, email, dob, gender, 'classic', 'mainroom', '1-2', 1, loc['latitude'], loc['longitude'], loc['city'], loc['state'], loc['country'], '', now_str, today_str], chat_room=False)

        # Get new user ID and add to Server/Admin dms
        new_id = str(find_account_id_or_password_or_gender(username, 'id'))
        server_dms = split(db_sql("SELECT dms FROM accounts WHERE id = 1;", 'accounts', chat_room=False)[0][0])
        if new_id not in server_dms:
            server_dms.append(new_id)
            db_sql("UPDATE accounts SET dms = ? WHERE id = 1;", 'accounts', params=[join(server_dms)], chat_room=False)
        admin_dms = split(db_sql("SELECT dms FROM accounts WHERE id = 2;", 'accounts', chat_room=False)[0][0])
        if new_id not in admin_dms:
            admin_dms.append(new_id)
            db_sql("UPDATE accounts SET dms = ? WHERE id = 2;", 'accounts', params=[join(admin_dms)], chat_room=False)

        os.makedirs(config.AVATAR_FOLDER, exist_ok=True)
        shutil.copyfile(f'static/graphics/default{gender.capitalize()}.png', f'{config.AVATAR_FOLDER}/{username}.png')

        Server.send(str(['Create Account Results', data['username'], 'Success']), room=sid)

    elif msg[0] == 'Create Room':
        data = msg[1]
        try:
            raw_roomname = str(data['roomname'])
            description = data['description']
            emoji = data['emoji']
            roomtype = data['roomtype']
        except (KeyError, TypeError, AttributeError):
            return

        authed, username, _ = authenticate_socket_user(sid, data)
        if not authed and isinstance(data, dict) and data.get('username') and data.get('password'):
            if check_credentials(data['username'], data['password']):
                authed, username = True, data['username']

        if authed:
            roomname = re.sub(r'[^a-zA-Z0-9_-]', '', raw_roomname)
            if not roomname:
                Server.send(str(['Create Room Results', 'Invalid Room Name']), room=sid)
                return

            # Check for ANY existing room with this name (even deleted ones)
            query = db_sql("""SELECT * FROM rooms WHERE LOWER(room_name) = ?;""", 'rooms', params=[roomname.lower()], chat_room=False)
            if query:
                Server.send(str(['Create Room Results', 'Room Already Exists']), room=sid)
                return

            else:
                os.makedirs('rooms', exist_ok=True)
                rooms_dir = os.path.realpath('rooms')
                room_db_path = os.path.realpath(os.path.join(rooms_dir, f'{roomname}.db'))
                if not room_db_path.startswith(rooms_dir + os.sep):
                    Server.send(str(['Create Room Results', 'Invalid Room Name']), room=sid)
                    return

                new_room_connection = sqlite3.connect(room_db_path)
                new_room_cursor = new_room_connection.cursor()

                new_room_cursor.execute('''
                    CREATE TABLE messages (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER NOT NULL,
                        message TEXT NOT NULL,
                        timestamp TEXT NOT NULL,
                        reply_id INTEGER NOT NULL,
                        reactions TEXT NOT NULL,
                        upload TEXT NOT NULL,
                        deleted BOOLEAN NOT NULL DEFAULT 0
                    );
                ''')

                new_room_connection.close()

                room_dict[roomname] = {'file_path': f'rooms/{roomname}.db', 'lock': Lock()}

                room_created_at = datetime.datetime.now().strftime("%B %d, %Y")
                db_sql("""INSERT INTO rooms (room_name, description, room_type, owners, managers, curators, members, emoji, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);""", 'rooms', params=[roomname, description, roomtype, str(find_account_id_or_password_or_gender(username, 'id')), '', '', '', emoji, room_created_at], chat_room=False)

                Server.send(str(['Create Room Results', 'Room Created']), room=sid)

    elif msg[0] == 'Update Profile':
        data = msg[1]
        # Check that all fields are present
        required_fields = ('username', 'password', 'new_username', 'new_password', 'new_first_name', 'new_last_name', 'new_location', 'new_email', 'new_show_location')
        if not isinstance(data,dict) or not all(isinstance(data.get(k),str) for k in required_fields):
            Server.send(str(['Update Profile Results', '', 'Invalid Request']), room=sid)
            return

        old_username = data['username'].replace('&#39;', "'").replace('&#47;', "/").replace('&#34;', '"')
        old_password = data['password'].replace('&#39;', "'").replace('&#47;', "/").replace('&#34;', '"')
        new_username = data['new_username'].replace('&#39;', "'").replace('&#47;', "/").replace('&#34;', '"')
        new_password = data['new_password'].replace('&#39;', "'").replace('&#47;', "/").replace('&#34;', '"')
        new_first_name = data['new_first_name'].replace('&#39;', "'").replace('&#47;', "/").replace('&#34;', '"')
        new_last_name = data['new_last_name'].replace('&#39;', "'").replace('&#47;', "/").replace('&#34;', '"')
        new_location = data.get('new_location', '').replace('&#39;', "'").replace('&#47;', "/").replace('&#34;', '"')
        new_email = data.get('new_email', '').replace('&#39;', "'").replace('&#47;', "/").replace('&#34;', '"')
        new_show_location = data.get('new_show_location', 1)

        if check_credentials(old_username, old_password):
            user_id = find_account_id_or_password_or_gender(old_username, 'id')

            # Check for invalid filename characters
            invalid_chars = r'\/:*?"<>|'
            found_invalid = [c for c in new_username if c in invalid_chars]
            if found_invalid:
                Server.send(str(['Update Profile Results', {'status': 'error', 'message': f'Sorry, but {" ".join(list(set(found_invalid)))} symbols are not allowed'}]), room=sid)
                return

            # Check if new username is taken
            if new_username.lower() != old_username.lower():
                existing = db_sql("SELECT id FROM accounts WHERE LOWER(username) = ?;", 'accounts', params=[new_username.lower()], chat_room=False)
                if existing:
                    Server.send(str(['Update Profile Results', {'status': 'error', 'message': 'Username already exists'}]), room=sid)
                    return

            # Parse new_location into city, state, country
            city_parsed = ''
            state_parsed = ''
            country_parsed = 'United States'
            if new_location:
                parts = [p.strip() for p in new_location.split(',')]
                if len(parts) >= 2:
                    city_parsed = parts[0]
                    state_parsed = parts[1]
                    if len(parts) >= 3:
                        country_parsed = parts[2]
                else:
                    city_parsed = parts[0]

            # Determine updated password
            curr_stored_password = find_account_id_or_password_or_gender(old_username, 'password', RGS=True)
            password_changed = False
            if new_password and new_password != curr_stored_password and hash_password(new_password) != curr_stored_password:
                final_password = hash_password(new_password)
                password_changed = True
            else:
                final_password = curr_stored_password

            # Update database
            db_sql("""UPDATE accounts SET username = ?, password = ?, first_name = ?, last_name = ?, show_location = ?, email = ?, city = ?, state = ?, country = ? WHERE id = ?;""", 'accounts', params=[new_username, final_password, new_first_name, new_last_name, new_show_location, new_email, city_parsed, state_parsed, country_parsed, user_id], chat_room=False)

            # Remove from caches as requested
            for u in [old_username, new_username]:
                if u in accounts_dict:
                    del accounts_dict[u]
            for k in list(accounts_dict.keys()):
                if k.lower() in [old_username.lower(), new_username.lower()]:
                    del accounts_dict[k]
            if user_id in id_to_accounts_dict:
                del id_to_accounts_dict[user_id]

            username_changed = (new_username != old_username)
            if username_changed:
                # Reset room to mainroom to avoid stale DM room names crashing the server
                db_sql("UPDATE accounts SET room = 'mainroom' WHERE id = ?;", 'accounts', params=[user_id], chat_room=False)

                # Rename profile picture if it exists
                old_pic = f'{config.AVATAR_FOLDER}/{old_username}.png'
                new_pic = f'{config.AVATAR_FOLDER}/{new_username}.png'
                if os.path.exists(old_pic):
                    try:
                        os.rename(old_pic, new_pic)
                    except Exception as e:
                        print(f"Error renaming profile picture: {e}")

                # Signal client to log out
                Server.send(str(['Update Profile Result', {'status': 'success', 'username_changed': True, 'password_changed': password_changed}]), room=sid)
            else:
                Server.send(str(['Update Profile Result', {'status': 'success', 'username_changed': False, 'password_changed': password_changed, 'new_password': final_password}]), room=sid)
        else:
            Server.send(str(['Update Profile Result', {'status': 'error', 'message': 'Invalid credentials'}]), room=sid)

    elif msg[0] == 'Get Themes':
        themes_dir = 'static/themes'
        themes_list = []
        if os.path.exists(themes_dir):
            for theme_name in os.listdir(themes_dir):
                theme_path = os.path.join(themes_dir, theme_name)
                if os.path.isdir(theme_path):
                    colors_file = os.path.join(theme_path, 'colors.txt')
                    if os.path.exists(colors_file):
                        try:
                            with open(colors_file, 'r') as f:
                                colors = ast.literal_eval(f.read())
                                themes_list.append({
                                    'name': theme_name,
                                    'colors': colors
                                })
                        except Exception as e:
                            print(f"Error reading theme {theme_name}: {e}")
        # Sort alphabetically by name
        themes_list.sort(key=lambda x: x['name'].lower())
        Server.send(str(['Themes List', themes_list]), room=sid)

    elif msg[0] == 'Update Theme':
        data = msg[1]
        username = data.get('username')
        password = data.get('password')
        theme = data.get('theme')
        is_solid = bool(data.get('is_solid_color', False) or (theme and theme.startswith('#')))

        if check_credentials(username, password):
            user_id = find_account_id_or_password_or_gender(username, 'id')
            db_sql("UPDATE accounts SET theme = ?, is_solid_color = ? WHERE id = ?;", 'accounts', params=[theme, 1 if is_solid else 0, user_id], chat_room=False)

    elif msg[0] == 'Update Profile Picture':
        data = msg[1]
        username = data.get('username')
        password = data.get('password')
        image_data = data.get('image')

        if check_credentials(username, password):
            try:
                # Strip the data URL prefix if present
                if ',' in image_data:
                    image_data = image_data.split(',')[1]

                # Decode base64 string to bytes
                image_bytes = base64.b64decode(image_data)

                # Open with Pillow
                image = Image.open(io.BytesIO(image_bytes))

                # Ensure it's exactly 800x800, using ImageOps.fit to crop the center if needed
                image = ImageOps.fit(image, (800, 800), method=Image.Resampling.LANCZOS)

                # Save as PNG
                os.makedirs(config.AVATAR_FOLDER, exist_ok=True)
                save_path = f'{config.AVATAR_FOLDER}/{username}.png'
                image.save(save_path, 'PNG')

                Server.send(str(['Update Profile Picture Result', {'status': 'success', 'message': 'Profile picture updated successfully!'}]), room=sid)
            except Exception as e:
                print(f"Error processing profile picture: {e}")
                Server.send(str(['Update Profile Picture Result', {'status': 'error', 'message': 'Failed to process image.'}]), room=sid)

    elif msg[0] == 'Get Room Members':
        data = msg[1]
        try:
            username = data['username']
            password = data['password']
            room = data['room']
        except (KeyError, TypeError, AttributeError):
            return

        if check_credentials(username, password) and check_room_access(room, username):
            room_info = db_sql("SELECT owners, managers, curators, members, room_type FROM rooms WHERE room_name = ?;", 'rooms', params=[room], chat_room=False)
            if room_info:
                owners_list = split(room_info[0][0])
                managers_list = split(room_info[0][1])
                curators_list = split(room_info[0][2])
                members_list = split(room_info[0][3])
                room_type = room_info[0][4]

                my_id = str(find_account_id_or_password_or_gender(username, 'id'))
                my_role = 'Member'
                if my_id in owners_list: my_role = 'Owner'
                elif my_id in managers_list: my_role = 'Manager'
                elif my_id in curators_list: my_role = 'Curator'

                is_curr_admin = is_admin(username)
                members_data = []
                def append_users(id_list, role_name):
                    for uid in id_list:
                        if not uid.strip(): continue
                        u_info = db_sql("SELECT username, first_name, last_name FROM accounts WHERE id = ?;", 'accounts', params=[uid], chat_room=False)
                        if u_info:
                            other_user = u_info[0][0]
                            if is_dm_restricted(username, other_user) and not is_curr_admin:
                                continue
                            members_data.append({
                                'username': other_user,
                                'firstName': u_info[0][1],
                                'lastName': u_info[0][2],
                                'role': role_name
                            })

                append_users(owners_list, 'Owner')
                append_users(managers_list, 'Manager')
                append_users(curators_list, 'Curator')
                append_users(members_list, 'Member')

                Server.send(str(['Get Room Members Results', {'members': members_data, 'myRole': my_role, 'roomType': room_type}]), room=sid)

    elif msg[0] == 'Update Room Member':
        data = msg[1]
        try:
            username = data['username']
            password = data['password']
            room = data['room']
            target_username = data['target_username']
            action = data['action'] # 'promote', 'demote', 'remove'
        except (KeyError, TypeError, AttributeError):
            return

        if check_credentials(username, password) and check_room_access(room, username):
            room_info = db_sql("SELECT owners, managers, curators, members, room_type FROM rooms WHERE room_name = ?;", 'rooms', params=[room], chat_room=False)
            if room_info:
                owners_list = split(room_info[0][0])
                managers_list = split(room_info[0][1])
                curators_list = split(room_info[0][2])
                members_list = split(room_info[0][3])
                room_type = room_info[0][4]

                my_id = str(find_account_id_or_password_or_gender(username, 'id'))
                target_id = str(find_account_id_or_password_or_gender(target_username, 'id'))

                if not target_id: return
                if my_id == target_id: return # CANNOT EDIT YOURSELF

                my_role = 'Member'
                if my_id in owners_list: my_role = 'Owner'
                elif my_id in managers_list: my_role = 'Manager'
                elif my_id in curators_list: my_role = 'Curator'

                target_role = 'Member'
                if target_id in owners_list: target_role = 'Owner'
                elif target_id in managers_list: target_role = 'Manager'
                elif target_id in curators_list: target_role = 'Curator'

                # Role Permission Check:
                # Owners can edit their own rank (other Owners) and below.
                # Managers can edit ranks STRICTLY below them (Curator, Member).
                # Curators can edit ranks STRICTLY below them (Member).
                can_this_role_edit = False
                if my_role == 'Owner':
                    can_this_role_edit = True # Can edit Other Owners, Managers, Curators, Members
                elif my_role == 'Manager':
                    if target_role in ['Curator', 'Member']: can_this_role_edit = True
                elif my_role == 'Curator':
                    if target_role == 'Member': can_this_role_edit = True

                if not can_this_role_edit: return

                # Check permissions and linearity
                success = False

                if action == 'promote':
                    if target_role == 'Member':
                        if room_type == 'public' and (my_role in ['Owner', 'Manager']):
                            members_list.remove(target_id)
                            managers_list.append(target_id)
                            success = True
                        elif room_type == 'private' and (my_role in ['Owner', 'Manager', 'Curator']):
                            members_list.remove(target_id)
                            curators_list.append(target_id)
                            success = True

                    elif target_role == 'Curator' and room_type == 'private' and my_role in ['Owner', 'Manager']:
                        curators_list.remove(target_id)
                        managers_list.append(target_id)
                        success = True

                    elif target_role == 'Manager' and my_role == 'Owner':
                        managers_list.remove(target_id)
                        owners_list.append(target_id)
                        success = True

                elif action == 'demote':
                    if target_role == 'Owner' and my_role == 'Owner':
                        owners_list.remove(target_id)
                        managers_list.append(target_id)
                        success = True
                    elif target_role == 'Manager':
                        if my_role == 'Owner':
                           managers_list.remove(target_id)
                           if room_type == 'public':
                               success = True
                           else:
                               curators_list.append(target_id)
                               success = True
                    elif target_role == 'Curator' and room_type == 'private' and (my_role in ['Owner', 'Manager']):
                        curators_list.remove(target_id)
                        members_list.append(target_id)
                        success = True

                elif action == 'remove':
                    # Member can be removed by Curator+
                    # Curator can be removed by Manager+
                    # Manager can be removed by Owner+
                    # Other Owner can be removed by Owner+

                    if target_role == 'Member' and my_role in ['Owner', 'Manager', 'Curator']:
                        members_list.remove(target_id)
                        success = True
                    elif target_role == 'Curator' and my_role in ['Owner', 'Manager']:
                        curators_list.remove(target_id)
                        success = True
                    elif target_role == 'Manager' and my_role == 'Owner':
                        managers_list.remove(target_id)
                        success = True
                    elif target_role == 'Owner' and my_role == 'Owner':
                        owners_list.remove(target_id)
                        success = True

                if success:
                    db_sql("UPDATE rooms SET owners=?, managers=?, curators=?, members=? WHERE room_name=?;", 'rooms', params=[join(owners_list), join(managers_list), join(curators_list), join(members_list), room], chat_room=False)
                    Server.send(str(['Room Member Updated', {}]), room=sio_room_key(room))
                    if action == 'remove':
                        post_server_message(room, f"{target_username}({target_id}) has been deleted")

    elif msg[0] == 'Add Room Member':
        data = msg[1]
        try:
            username = data['username']
            password = data['password']
            room = data['room']
            new_username = data['new_username']
        except (KeyError, TypeError, AttributeError):
            return

        if check_credentials(username, password) and check_room_access(room, username):
            room_info = db_sql("SELECT owners, managers, curators, members, room_type FROM rooms WHERE room_name = ?;", 'rooms', params=[room], chat_room=False)
            if room_info:
                owners_list = split(room_info[0][0])
                managers_list = split(room_info[0][1])
                curators_list = split(room_info[0][2])
                members_list = split(room_info[0][3])
                room_type = room_info[0][4]

                my_id = str(find_account_id_or_password_or_gender(username, 'id'))

                # Check if I have permission to add (Owner, Manager, Curator)
                if my_id not in owners_list and my_id not in managers_list and my_id not in curators_list:
                    return

                target_user = find_account_id_or_password_or_gender(new_username, 'id')

                if not target_user:
                    Server.send(str(['Room Error', f"User '{new_username}' not found."]), room=sid)
                    return

                new_id = str(target_user)

                if new_id not in owners_list and new_id not in managers_list and new_id not in curators_list and new_id not in members_list:
                    if room_type == 'public':
                        managers_list.append(new_id)
                        db_sql("UPDATE rooms SET managers=? WHERE room_name=?;", 'rooms', params=[join(managers_list), room], chat_room=False)
                    else:
                        members_list.append(new_id)
                        db_sql("UPDATE rooms SET members=? WHERE room_name=?;", 'rooms', params=[join(members_list), room], chat_room=False)
                    Server.send(str(['Room Member Updated', {}]), room=sio_room_key(room))
                    post_server_message(room, f"{new_username}({new_id}) has been added")

    elif msg[0] == 'Delete Room':
        data = msg[1]
        try:
            username = data['username']
            password = data['password']
            room = data['room']
        except (KeyError, TypeError, AttributeError):
            return

        if check_credentials(username, password) and room.lower() != 'mainroom':
            room_info = db_sql("SELECT owners FROM rooms WHERE room_name = ?;", 'rooms', params=[room], chat_room=False)
            if room_info:
                owners_list = split(room_info[0][0])
                my_id = str(find_account_id_or_password_or_gender(username, 'id'))

                if my_id in owners_list:
                    # 1. Soft-delete in rooms.db
                    db_sql("UPDATE rooms SET deleted = 1 WHERE room_name = ?;", 'rooms', params=[room], chat_room=False)

                    # 2. DO NOT delete room database file (Data Retention)

                    # 3. Update room_dict
                    if room in room_dict:
                        del room_dict[room]

                    # 4. Notify everyone in the room to leave
                    Server.send(str(['Room Deleted', {'room': room}]), room=sio_room_key(room))
                    print(f"Room '{room}' soft-deleted by owner '{username}'")
                else:
                    Server.send(str(['Room Error', "Only owners can delete this room."]), room=sid)
        elif room.lower() == 'mainroom':
            Server.send(str(['Room Error', "The mainroom cannot be deleted."]), room=sid)

    elif msg[0] == 'Mark Unread':
        data = msg[1]
        try:
            username = data['username']
            password = data['password']
            room = data['room']
            index = data['index']
        except (KeyError, TypeError, AttributeError):
            return

        if check_credentials(username, password):
            try:
                index = int(index)
            except (ValueError, TypeError):
                return

            user_id = find_account_id_or_password_or_gender(username, 'id')
            is_dm = '.$@-@&.' in room
            has_access = False

            if is_dm:
                has_access = check_dm_access(room, username)
            else:
                has_access = check_room_access(room, username)

            if has_access:
                prev_timestamp = None
                target_id = room

                if is_dm:
                    primary_user_id = find_account_id_or_password_or_gender(room.split('.$@-@&.')[0], 'id')
                    primary_gender = find_account_id_or_password_or_gender(room.split('.$@-@&.')[0], 'gender')
                    secondary_user_id = find_account_id_or_password_or_gender(room.split('.$@-@&.')[1], 'id')

                    ids = sorted([int(primary_user_id), int(secondary_user_id)])
                    target_id = f"{ids[0]}-{ids[1]}"

                    convo_hash = f"{primary_user_id}-{secondary_user_id}"
                    anti_convo_hash = f"{secondary_user_id}-{primary_user_id}"

                    fm_to_gb = {'female': 'girls_dm', 'male': 'boys_dm'}
                    db_table = fm_to_gb[primary_gender]

                    curr_msg = db_sql(f"SELECT timestamp FROM {db_table} WHERE (convo_hash = ? OR convo_hash = ?) AND id = ?;", db_table, params=[convo_hash, anti_convo_hash, index], chat_room=False)
                    if curr_msg:
                        try:
                            dt = datetime.datetime.strptime(curr_msg[0][0], "%Y-%m-%d %H:%M:%S") - datetime.timedelta(seconds=1)
                            prev_timestamp = dt.strftime("%Y-%m-%d %H:%M:%S")
                        except Exception:
                            prev_timestamp = "1970-01-01 00:00:00"
                else:
                    target_id = room
                    curr_msg = db_sql("SELECT timestamp FROM messages WHERE id = ?;", room, params=[index], chat_room=True)
                    if curr_msg:
                        try:
                            dt = datetime.datetime.strptime(curr_msg[0][0], "%Y-%m-%d %H:%M:%S") - datetime.timedelta(seconds=1)
                            prev_timestamp = dt.strftime("%Y-%m-%d %H:%M:%S")
                        except Exception:
                            prev_timestamp = "1970-01-01 00:00:00"

                if prev_timestamp:
                    db_sql("INSERT OR REPLACE INTO last_read (user_id, target_id, is_dm, last_viewed) VALUES (?, ?, ?, ?);", 'last_read', params=[user_id, target_id, is_dm, prev_timestamp], chat_room=False)

                    if sid in sid_to_room_state:
                        sid_to_room_state[sid]['ignore_next_leave'] = True

    elif msg[0] == 'Delete Message':
        data = msg[1]
        try:
            username = data['username']
            password = data['password']
            index = data['index']
            room = data['room']
        except (KeyError, TypeError, AttributeError):
            return

        if not index: return # Safety check

        if check_credentials(username, password):
            is_dm = '.$@-@&.' in room
            my_id = find_account_id_or_password_or_gender(username, 'id')

            can_delete = False

            if is_dm:
                # Check if it's the sender
                if check_dm_access(room, username):
                    primary_user_id = find_account_id_or_password_or_gender(room.split('.$@-@&.')[0], 'id')
                    primary_gender = find_account_id_or_password_or_gender(room.split('.$@-@&.')[0], 'gender')
                    fm_to_gb = {'female': 'girl', 'male': 'boy'}
                    db_table = f"{fm_to_gb[primary_gender]}s_dm"

                    message_info = db_sql(f"SELECT sender_id FROM {db_table} WHERE id = ?;", db_table, params=[index], chat_room=False)
                    if message_info and message_info[0][0] == my_id:
                        can_delete = True
            else:
                # Check if it's the sender or admin
                if check_room_access(room, username):
                    message_info = db_sql("SELECT user_id FROM messages WHERE id = ?;", room, params=[index], chat_room=True)
                    if message_info:
                        sender_id = message_info[0][0]
                        if sender_id == my_id:
                            can_delete = True
                        else:
                            # Check if user is owner/manager
                            room_info = db_sql("SELECT owners, managers FROM rooms WHERE room_name = ?;", 'rooms', params=[room], chat_room=False)
                            if room_info:
                                owners = split(room_info[0][0])
                                managers = split(room_info[0][1])
                                if str(my_id) in owners or str(my_id) in managers:
                                    can_delete = True

            if can_delete:
                if is_dm:
                    primary_gender = find_account_id_or_password_or_gender(room.split('.$@-@&.')[0], 'gender')
                    fm_to_gb = {'female': 'girl', 'male': 'boy'}
                    db_table = f"{fm_to_gb[primary_gender]}s_dm"
                    db_sql(f"UPDATE {db_table} SET deleted = 1 WHERE id = ?;", db_table, params=[index], chat_room=False)
                else:
                    db_sql("UPDATE messages SET deleted = 1 WHERE id = ?;", room, params=[index], chat_room=True)

                Server.send(str(['Message Deleted', {'id': index, 'room': room}]), room=sio_room_key(room))

    elif msg[0] == 'Add GIF':
        data = msg[1]
        try:
            username = data['username']
            password = data['password']
            giphy_id = data['giphy_id']
            keywords = data['keywords']
        except (KeyError, TypeError, AttributeError):
            return

        if check_credentials(username, password):
            if find_account_id_or_password_or_gender(username, 'frozen'):
                print(f"[SECURITY WARNING] Frozen user {username} blocked from adding GIF.")
                return
            if is_admin(username):
                # Validate giphy_id
                if not giphy_id or not str(giphy_id).strip():
                    print(f"Add GIF Error: Empty giphy_id received from user {username}")
                    Server.send(str(['Add GIF Result', {'status': 'error', 'message': 'Invalid GIF ID'}]), room=sid)
                    return

                giphy_id = str(giphy_id).strip()

                # Clean keywords: lowercase, strip punctuation and spaces
                cleaned_keywords = []
                for kw in keywords:
                    cleaned = clean_keyword(kw)
                    if cleaned and cleaned not in cleaned_keywords:
                        cleaned_keywords.append(cleaned)

                if len(cleaned_keywords) < 1:
                    Server.send(str(['Add GIF Result', {'status': 'error', 'message': 'At least 1 keyword required'}]), room=sid)
                    return

                # Insert gif into whitelist_gifs (or get existing id)
                existing = db_sql("SELECT id FROM whitelist_gifs WHERE giphy_id = ?;", 'gif_whitelist', params=[giphy_id], chat_room=False)
                if existing:
                    gif_db_id = existing[0][0]
                    print(f"Add GIF: Using existing gif_db_id={gif_db_id} for giphy_id={giphy_id}")
                else:
                    gif_db_id = db_sql("INSERT INTO whitelist_gifs (giphy_id) VALUES (?);", 'gif_whitelist', params=[giphy_id], chat_room=False, provide_id=True)
                    print(f"Add GIF: Inserted new gif with gif_db_id={gif_db_id}, giphy_id={giphy_id}")

                if not gif_db_id:
                    print(f"Add GIF Error: Failed to get gif_db_id for giphy_id={giphy_id}")
                    Server.send(str(['Add GIF Result', {'status': 'error', 'message': 'Database error inserting GIF'}]), room=sid)
                    return

                # Insert keywords into gif_tags
                for kw in cleaned_keywords:
                    db_sql("INSERT INTO gif_tags (gif_id, keyword) VALUES (?, ?);", 'gif_whitelist', params=[gif_db_id, kw], chat_room=False)

                Server.send(str(['Add GIF Result', {'status': 'success', 'giphy_id': giphy_id}]), room=sid)
            else:
                Server.send(str(['Add GIF Result', {'status': 'error', 'message': 'Unauthorized - Admin only'}]), room=sid)
        else:
            Server.send(str(['Add GIF Result', {'status': 'error', 'message': 'Invalid password'}]), room=sid)

    elif msg[0] == 'GIF Search':
        data = msg[1]
        try:
            username = data['username']
            password = data['password']
            query = data['query']
        except (KeyError, TypeError, AttributeError):
            return

        if check_credentials(username, password):
            if find_account_id_or_password_or_gender(username, 'frozen'):
                print(f"[SECURITY WARNING] Frozen user {username} blocked from searching GIFs.")
                return
            try:
                # Clean the search query same way as keywords
                clean_query = clean_keyword(query)
                if not clean_query:
                    Server.send(str(['GIF Search Results', {'status': 'success', 'results': []}]), room=sid)
                    return

                # Local DB search: find giphy_ids where any keyword STARTS WITH the query
                results = db_sql(
                    "SELECT DISTINCT wg.giphy_id FROM whitelist_gifs wg JOIN gif_tags gt ON wg.id = gt.gif_id WHERE gt.keyword LIKE ? LIMIT 50;",
                    'gif_whitelist', params=[clean_query + '%'], chat_room=False
                )

                gif_list = [{'giphy_id': row[0]} for row in results]
                Server.send(str(['GIF Search Results', {'status': 'success', 'results': gif_list}]), room=sid)
            except Exception as e:
                print(f"GIF Search Error: {e}")
                Server.send(str(['GIF Search Results', {'status': 'error', 'message': 'Internal search error'}]), room=sid)

    elif msg[0] == 'Delete Whitelisted GIF':
        data = msg[1]
        try:
            username = data['username']
            password = data['password']
            giphy_id = data['giphy_id']
        except (KeyError, TypeError, AttributeError):
            return

        if check_credentials(username, password):
            if is_admin(username):
                # Delete from whitelist_gifs (gif_tags will be deleted by ON DELETE CASCADE)
                db_sql("DELETE FROM whitelist_gifs WHERE giphy_id = ?;", 'gif_whitelist', params=[giphy_id], chat_room=False)
                print(f"Delete GIF: Removed giphy_id={giphy_id} from whitelist (User: {username})")
                Server.send(str(['Delete Whitelisted GIF Result', {'status': 'success', 'giphy_id': giphy_id}]), room=sid)
            else:
                Server.send(str(['Delete Whitelisted GIF Result', {'status': 'error', 'message': 'Unauthorized - Admin only'}]), room=sid)
        else:
            Server.send(str(['Delete Whitelisted GIF Result', {'status': 'error', 'message': 'Invalid password'}]), room=sid)

    elif msg[0] == 'Get Matching Keywords':
        data = msg[1]
        try:
            username = data['username']
            password = data['password']
        except (KeyError, TypeError, AttributeError):
            return

        query = data.get('query', '')

        if check_credentials(username, password):
            try:
                # Clean query
                clean_query = clean_keyword(query)

                # If query is empty, show all unique keywords (limited)
                if not clean_query:
                    results = db_sql(
                        "SELECT DISTINCT keyword FROM gif_tags ORDER BY keyword ASC LIMIT 100;",
                        'gif_whitelist', chat_room=False
                    )
                else:
                    # Match keywords that START WITH the query
                    results = db_sql(
                        "SELECT DISTINCT keyword FROM gif_tags WHERE keyword LIKE ? ORDER BY keyword ASC LIMIT 50;",
                        'gif_whitelist', params=[clean_query + '%'], chat_room=False
                    )

                keyword_list = [row[0] for row in results]
                Server.send(str(['Matching Keywords Result', {'status': 'success', 'keywords': keyword_list, 'query': query}]), room=sid)
            except Exception as e:
                print(f"Get Matching Keywords Error: {e}")
                Server.send(str(['Matching Keywords Result', {'status': 'error', 'message': 'Failed to fetch keywords'}]), room=sid)
        else:
            Server.send(str(['Matching Keywords Result', {'status': 'error', 'message': 'Invalid credentials'}]), room=sid)

    elif msg[0] == 'Get GIF Keywords':
        data = msg[1]
        try:
            username = data['username']
            password = data['password']
            giphy_id = data['giphy_id']
        except (KeyError, TypeError, AttributeError):
            return

        if check_credentials(username, password):
            try:
                # Find current keywords for this GIF
                results = db_sql(
                    "SELECT gt.keyword FROM gif_tags gt JOIN whitelist_gifs wg ON gt.gif_id = wg.id WHERE wg.giphy_id = ?;",
                    'gif_whitelist', params=[giphy_id], chat_room=False
                )
                keyword_list = [row[0] for row in results]
                Server.send(str(['Get GIF Keywords Result', {'status': 'success', 'giphy_id': giphy_id, 'keywords': keyword_list}]), room=sid)
            except Exception as e:
                print(f"Get GIF Keywords Error: {e}")
                Server.send(str(['Get GIF Keywords Result', {'status': 'error', 'message': 'Failed to fetch keywords'}]), room=sid)
        else:
            Server.send(str(['Get GIF Keywords Result', {'status': 'error', 'message': 'Invalid credentials'}]), room=sid)

    elif msg[0] == 'Update GIF Keywords':
        data = msg[1]
        try:
            username = data['username']
            password = data['password']
            giphy_id = data['giphy_id']
            keywords = data['keywords']
        except (KeyError, TypeError, AttributeError):
            return

        if check_credentials(username, password):
            if is_admin(username):
                try:
                    # 1. Get internal gif_id
                    existing = db_sql("SELECT id FROM whitelist_gifs WHERE giphy_id = ?;", 'gif_whitelist', params=[giphy_id], chat_room=False)
                    if not existing:
                        Server.send(str(['Update GIF Keywords Result', {'status': 'error', 'message': 'GIF not found in whitelist'}]), room=sid)
                        return

                    gif_db_id = existing[0][0]

                    # 2. Clean new keywords
                    cleaned_keywords = []
                    for kw in keywords:
                        cleaned = clean_keyword(kw)
                        if cleaned and cleaned not in cleaned_keywords:
                            cleaned_keywords.append(cleaned)

                    if len(cleaned_keywords) < 1:
                        Server.send(str(['Update GIF Keywords Result', {'status': 'error', 'message': 'At least 1 keyword required'}]), room=sid)
                        return

                    # 3. Delete old tags
                    db_sql("DELETE FROM gif_tags WHERE gif_id = ?;", 'gif_whitelist', params=[gif_db_id], chat_room=False)

                    # 4. Insert new tags
                    for kw in cleaned_keywords:
                        db_sql("INSERT INTO gif_tags (gif_id, keyword) VALUES (?, ?);", 'gif_whitelist', params=[gif_db_id, kw], chat_room=False)

                    print(f"Update GIF: Updated keywords for giphy_id={giphy_id} (User: {username})")
                    Server.send(str(['Update GIF Keywords Result', {'status': 'success', 'giphy_id': giphy_id}]), room=sid)
                except Exception as e:
                    print(f"Update GIF Keywords Error: {e}")
                    Server.send(str(['Update GIF Keywords Result', {'status': 'error', 'message': 'Database error updating keywords'}]), room=sid)
            else:
                Server.send(str(['Update GIF Keywords Result', {'status': 'error', 'message': 'Unauthorized - Admin only'}]), room=sid)
        else:
            Server.send(str(['Update GIF Keywords Result', {'status': 'error', 'message': 'Invalid password'}]), room=sid)

    elif msg[0] == 'Search Usernames':
        data = msg[1]
        try:
            username = data['username']
            password = data['password']
        except (KeyError, TypeError, AttributeError):
            return

        query = data.get('query', '')

        if check_credentials(username, password):
            try:
                is_curr_admin = is_admin(username)
                clean_query = remove_go_spaces(query.lower())

                limit_val = 50 if is_curr_admin else 200
                if clean_query:
                    results = db_sql(
                        f"SELECT username, first_name, last_name, pl_dm_lock, pl_restricted_users FROM accounts WHERE LOWER(username) LIKE ? OR LOWER(first_name) LIKE ? OR LOWER(last_name) LIKE ? LIMIT {limit_val};",
                        'accounts', params=[f'%{clean_query}%', f'%{clean_query}%', f'%{clean_query}%'], chat_room=False
                    )
                else:
                    results = db_sql(
                        f"SELECT username, first_name, last_name, pl_dm_lock, pl_restricted_users FROM accounts LIMIT {limit_val};",
                        'accounts', chat_room=False
                    )

                if is_curr_admin:
                    user_list = [{
                        'username': row[0],
                        'first_name': row[1],
                        'last_name': row[2],
                        'profile_picture': f'{config.AVATAR_URL_PREFIX}/{row[0]}.png'
                    } for row in results]
                else:
                    curr_info = db_sql("SELECT pl_dm_lock, pl_restricted_users FROM accounts WHERE username = ?;", 'accounts', params=[username], chat_room=False)
                    curr_restricted_users = []
                    if curr_info:
                        curr_dm_lock = bool(curr_info[0][0])
                        if curr_dm_lock:
                            curr_restricted_str = curr_info[0][1]
                            if curr_restricted_str and curr_restricted_str.strip():
                                curr_restricted_users = [u.strip().lower() for u in curr_restricted_str.split(',') if u.strip()]

                    user_list = []
                    for row in results:
                        other_username = row[0]
                        if other_username.lower() == username.lower():
                            continue

                        other_dm_lock = bool(row[3])
                        other_restricted_list = []
                        if other_dm_lock:
                            other_restricted_str = row[4]
                            if other_restricted_str and other_restricted_str.strip():
                                other_restricted_list = [u.strip().lower() for u in other_restricted_str.split(',') if u.strip()]

                        # Custom restricted list check
                        if other_username.lower() in curr_restricted_users or username.lower() in other_restricted_list:
                            continue

                        user_list.append({
                            'username': other_username,
                            'first_name': row[1],
                            'last_name': row[2],
                            'profile_picture': f'{config.AVATAR_URL_PREFIX}/{other_username}.png'
                        })
                    user_list = user_list[:50]

                Server.send(str(['Search Usernames Results', {'status': 'success', 'results': user_list}]), room=sid)
            except Exception as e:
                print(f"Search Usernames Error: {e}")
                Server.send(str(['Search Usernames Results', {'status': 'error', 'message': 'Internal search error'}]), room=sid)

    elif msg[0] == 'Get Members':
        data = msg[1]
        try:
            username = data['username']
            password = data['password']
        except (KeyError, TypeError, AttributeError):
            return
        tab = data.get('tab', 'all')
        search_query = data.get('search_query', '')
        filters = data.get('filters', {})

        if check_credentials(username, password):
            try:
                is_curr_admin = is_admin(username)
                # Fetch current user info
                curr_info = db_sql("SELECT id, friends, pl_dm_lock, pl_restricted_users FROM accounts WHERE username = ?;", 'accounts', params=[username], chat_room=False)
                if not curr_info:
                    Server.send(str(['Get Members Results', {'status': 'error', 'message': 'User not found'}]), room=sid)
                    return
                curr_id = curr_info[0][0]
                curr_friends = split(curr_info[0][1])
                curr_dm_lock = bool(curr_info[0][2])
                curr_restricted_users = []
                if curr_dm_lock:
                    curr_restricted_str = curr_info[0][3]
                    if curr_restricted_str and curr_restricted_str.strip():
                        curr_restricted_users = [u.strip().lower() for u in curr_restricted_str.split(',') if u.strip()]

                # Fetch members (including current user)
                results = db_sql("SELECT id, username, first_name, last_name, dob, show_location, city, state, country, gender, last_seen, theme, pl_dm_lock, pl_restricted_users FROM accounts WHERE username != 'Server';", 'accounts', chat_room=False)

                member_list = []
                for row in results:
                    m_id, m_username, m_first_name, m_last_name, m_dob, m_show_location, m_city, m_state, m_country, m_gender, m_last_seen, m_theme, m_dm_lock, m_restricted_str = row

                    # Construct m_location dynamically
                    loc_parts = []
                    if m_city: loc_parts.append(m_city)
                    if m_state: loc_parts.append(m_state)
                    m_location = ", ".join(loc_parts) if loc_parts else m_country

                    # Calculate age (needed for filters and return payload)
                    m_age = get_user_age_from_dob(m_dob)

                    # Friend check
                    is_friend = str(m_id) in curr_friends

                    # Filter by tab == 'friends'
                    if tab == 'friends' and not is_friend:
                        continue

                    # Custom restricted list check (bypassed for admins)
                    if not is_curr_admin:
                        m_restricted_list = []
                        if m_dm_lock:
                            if m_restricted_str and m_restricted_str.strip():
                                m_restricted_list = [u.strip().lower() for u in m_restricted_str.split(',') if u.strip()]

                        if m_username.lower() in curr_restricted_users or username.lower() in m_restricted_list:
                            continue

                    # Filter by search_query
                    if search_query:
                        sq_clean = remove_go_spaces(search_query.lower())
                        if (sq_clean not in remove_go_spaces(m_username.lower()) and
                            sq_clean not in remove_go_spaces(m_first_name.lower()) and
                            sq_clean not in remove_go_spaces(m_last_name.lower())):
                            continue

                    # Filter by filters dict
                    if filters:
                        # Age filter
                        f_min_age = filters.get('min_age')
                        f_max_age = filters.get('max_age')
                        if f_min_age is not None and f_min_age != '':
                            try:
                                if m_age < int(f_min_age):
                                    continue
                            except ValueError:
                                pass
                        if f_max_age is not None and f_max_age != '':
                            try:
                                if m_age > int(f_max_age):
                                    continue
                            except ValueError:
                                pass

                        # Gender filter
                        f_gender = filters.get('gender')
                        if f_gender:
                            if isinstance(f_gender, list):
                                if m_gender not in f_gender:
                                    continue
                            elif isinstance(f_gender, str) and f_gender != '':
                                if m_gender != f_gender:
                                    continue

                        # Location filter
                        f_loc = filters.get('location')
                        if f_loc:
                            f_loc_clean = remove_go_spaces(f_loc.lower())
                            if not m_show_location:
                                continue
                            if (f_loc_clean not in remove_go_spaces(m_location.lower()) and
                                f_loc_clean not in remove_go_spaces(m_city.lower()) and
                                f_loc_clean not in remove_go_spaces(m_state.lower()) and
                                f_loc_clean not in remove_go_spaces(m_country.lower())):
                                continue

                    # Resolve user's theme color (their theme color main)
                    m_theme_config = theme_colors.get(m_theme, {})
                    color_main = m_theme_config.get('color_medium', '#C47A6B')

                    member_list.append({
                        'id': m_id,
                        'username': m_username,
                        'first_name': m_first_name,
                        'last_name': m_last_name,
                        'age': m_age,
                        'location': m_location if m_show_location else '',
                        'show_location': bool(m_show_location),
                        'city': m_city if m_show_location else '',
                        'state': m_state if m_show_location else '',
                        'country': m_country if m_show_location else '',
                        'gender': m_gender,
                        'last_seen': format_last_seen(m_last_seen),
                        'is_friend': is_friend,
                        'color_main': color_main
                    })

                # Sort results based on user selection
                sort_by = data.get('sort_by', 'last_name')
                if sort_by == 'first_name':
                    member_list.sort(key=lambda x: x['first_name'].lower())
                elif sort_by == 'username':
                    member_list.sort(key=lambda x: x['username'].lower())
                else:  # Default / last_name
                    member_list.sort(key=lambda x: x['last_name'].lower())

                # Limit results
                member_list = member_list[:200]
                Server.send(str(['Get Members Results', {'status': 'success', 'results': member_list}]), room=sid)
            except Exception as e:
                print(f"Get Members Error: {e}")
                Server.send(str(['Get Members Results', {'status': 'error', 'message': 'Internal search error'}]), room=sid)

    elif msg[0] == 'Add Friend':
        data = msg[1]
        try:
            username = data['username']
            password = data['password']
        except (KeyError, TypeError, AttributeError):
            return

        friend_username = data.get('friend_username')
        friend_id = data.get('friend_id')

        if check_credentials(username, password):
            try:
                if friend_id is None and friend_username:
                    friend_id = find_account_id_or_password_or_gender(friend_username, 'id')

                if friend_id:
                    curr_info = db_sql("SELECT id, friends FROM accounts WHERE username = ?;", 'accounts', params=[username], chat_room=False)
                    if curr_info:
                        curr_id = curr_info[0][0]
                        friends_list = split(curr_info[0][1])

                        if str(friend_id) not in friends_list:
                            friends_list.append(str(friend_id))
                            db_sql("UPDATE accounts SET friends = ? WHERE id = ?;", 'accounts', params=[join(friends_list), curr_id], chat_room=False)

                        Server.send(str(['Add Friend Result', {'status': 'success', 'friend_id': friend_id, 'friend_username': friend_username}]), room=sid)
            except Exception as e:
                print(f"Add Friend Error: {e}")
                Server.send(str(['Add Friend Result', {'status': 'error', 'message': str(e)}]), room=sid)

    elif msg[0] == 'Remove Friend':
        data = msg[1]
        try:
            username = data['username']
            password = data['password']
        except (KeyError, TypeError, AttributeError):
            return

        friend_username = data.get('friend_username')
        friend_id = data.get('friend_id')

        if check_credentials(username, password):
            try:
                if friend_id is None and friend_username:
                    friend_id = find_account_id_or_password_or_gender(friend_username, 'id')

                if friend_id:
                    curr_info = db_sql("SELECT id, friends FROM accounts WHERE username = ?;", 'accounts', params=[username], chat_room=False)
                    if curr_info:
                        curr_id = curr_info[0][0]
                        friends_list = split(curr_info[0][1])

                        if str(friend_id) in friends_list:
                            friends_list.remove(str(friend_id))
                            db_sql("UPDATE accounts SET friends = ? WHERE id = ?;", 'accounts', params=[join(friends_list), curr_id], chat_room=False)

                        Server.send(str(['Remove Friend Result', {'status': 'success', 'friend_id': friend_id, 'friend_username': friend_username}]), room=sid)
            except Exception as e:
                print(f"Remove Friend Error: {e}")
                Server.send(str(['Remove Friend Result', {'status': 'error', 'message': str(e)}]), room=sid)

    elif msg[0] == 'Admin Get User Conversations':
        data = msg[1]
        try:
            username = data['username']
            password = data['password']
            target_user = data['target_user']
        except (KeyError, TypeError, AttributeError):
            return

        if check_credentials(username, password) and is_admin(username):
            try:
                # VIP Admin check: Admin and Server have VIP privileges
                is_vip_admin = username.lower() in ['admin', 'server']
                target_pl_res = db_sql("SELECT pl_read_dms FROM accounts WHERE LOWER(username) = LOWER(?);", 'accounts', params=[target_user], chat_room=False)
                target_can_read_dms = bool(target_pl_res[0][0]) if (target_pl_res and target_pl_res[0][0] is not None) else True
                dms_locked = False
                if not is_vip_admin and not target_can_read_dms:
                    dms_locked = True

                # 1. Fetch DMs (only if authorized)
                dms = []
                target_id = find_account_id_or_password_or_gender(target_user, 'id')
                if not dms_locked:
                    dms_res = db_sql("SELECT dms FROM accounts WHERE username = ?;", 'accounts', params=[target_user], chat_room=False)
                    if dms_res and dms_res[0][0]:
                        dms_ids = split(dms_res[0][0])
                        for dm in dms_ids:
                            actual_dm_id = str(dm)
                            if actual_dm_id.startswith('u'):
                                actual_dm_id = actual_dm_id[1:]
                            dm_info_row = db_sql("SELECT username, first_name, last_name FROM accounts WHERE id = ?;", 'accounts', params=[actual_dm_id], chat_room=False)
                            if dm_info_row:
                                dm_info = dm_info_row[0]
                                dm_username = dm_info[0]
                                dms.append({
                                    'username': dm_username,
                                    'display_name': f"with {dm_username} ({dm_info[1]} {dm_info[2]})",
                                    'room_id': f"{target_user}.$@-@&.{dm_username}"
                                })

                # 2. Fetch Rooms (Private rooms target is in, and all Public rooms)
                private_rooms = []
                public_rooms = []
                all_rooms = db_sql("SELECT room_name, owners, managers, curators, members, emoji, room_type FROM rooms WHERE deleted = 0;", 'rooms', chat_room=False)
                for room in all_rooms:
                    room_name = room[0]
                    owners = split(room[1])
                    managers = split(room[2])
                    curators = split(room[3])
                    members = split(room[4])
                    emoji = room[5]
                    room_type = room[6]

                    if room_type == 'public':
                        public_rooms.append({
                            'name': room_name,
                            'emoji': emoji
                        })
                    else: # private
                        all_members = owners + managers + curators + members
                        if str(target_id) in all_members:
                            private_rooms.append({
                                'name': room_name,
                                'emoji': emoji
                            })

                Server.send(str(['Admin Get User Conversations Result', {
                    'status': 'success',
                    'target_user': target_user,
                    'dms': dms,
                    'dms_locked': dms_locked,
                    'private_rooms': private_rooms,
                    'public_rooms': public_rooms
                }]), room=sid)
            except Exception as e:
                print(f"Admin Get User Conversations Error: {e}")
                Server.send(str(['Admin Get User Conversations Result', {'status': 'error', 'message': str(e)}]), room=sid)

    elif msg[0] == 'Admin Get Conversation Messages':
        data = msg[1]
        try:
            username = data['username']
            password = data['password']
            target_user = data['target_user']
            convo_type = data['convo_type']
            target_id = data['target_id']
        except (KeyError, TypeError, AttributeError):
            return

        before_id = data.get('before_id')
        filter_query = data.get('filter_query', '')

        if check_credentials(username, password) and is_admin(username):
            try:
                messages = []
                if convo_type == 'dm':
                    # VIP Admin check: Admin and Server have VIP privileges
                    is_vip_admin = username.lower() in ['admin', 'server']
                    target_pl_res = db_sql("SELECT pl_read_dms FROM accounts WHERE LOWER(username) = LOWER(?);", 'accounts', params=[target_user], chat_room=False)
                    other_pl_res = db_sql("SELECT pl_read_dms FROM accounts WHERE LOWER(username) = LOWER(?);", 'accounts', params=[target_id], chat_room=False)
                    target_can_read = bool(target_pl_res[0][0]) if (target_pl_res and target_pl_res[0][0] is not None) else True
                    other_can_read = bool(other_pl_res[0][0]) if (other_pl_res and other_pl_res[0][0] is not None) else True

                    if not is_vip_admin and (not target_can_read or not other_can_read):
                        Server.send(str(['Admin Get Conversation Messages Result', {
                            'status': 'error',
                            'locked': True,
                            'message': 'Access Denied: Parental controls restrict standard administrators from viewing direct messages for this user. Only VIP Admin accounts (Admin, Server) are authorized.',
                            'target_user': target_user,
                            'target_id': target_id,
                            'convo_type': convo_type
                        }]), room=sid)
                        return
                    user1_id = find_account_id_or_password_or_gender(target_user, 'id')
                    user2_id = find_account_id_or_password_or_gender(target_id, 'id')
                    convo_hash = f"{user1_id}-{user2_id}"
                    anti_convo_hash = f"{user2_id}-{user1_id}"

                    params = []
                    query_parts = ["(convo_hash = ? OR convo_hash = ?)"]
                    params.extend([convo_hash, anti_convo_hash])

                    if before_id is not None:
                        query_parts.append("id < ?")
                        params.append(before_id)

                    if filter_query:
                        query_parts.append("LOWER(message) LIKE ?")
                        params.append(f"%{filter_query.lower()}%")

                    where_clause = " AND ".join(query_parts)

                    sql = f"SELECT id, sender_id, message, timestamp, reply_id, upload, reactions, deleted FROM boys_dm WHERE {where_clause} ORDER BY id DESC LIMIT 100;"
                    raw_messages = db_sql(sql, 'boys_dm', params=params, chat_room=False)
                    if not raw_messages:
                        sql = f"SELECT id, sender_id, message, timestamp, reply_id, upload, reactions, deleted FROM girls_dm WHERE {where_clause} ORDER BY id DESC LIMIT 100;"
                        raw_messages = db_sql(sql, 'girls_dm', params=params, chat_room=False)

                    if raw_messages:
                        raw_messages.reverse()
                    else:
                        raw_messages = []

                    for msg_row in raw_messages:
                        sender_username = find_username_from_id(msg_row[1])
                        if sender_username:
                            pfp = f'{config.AVATAR_URL_PREFIX}/{sender_username}.png'
                            sender_info = db_sql("SELECT theme FROM accounts WHERE username = ?;", 'accounts', params=[sender_username], chat_room=False)
                            sender_theme = sender_info[0][0] if sender_info else 'classic'
                        else:
                            sender_username = 'Unknown'
                            pfp = '/static/graphics/defaultMale.png'
                            sender_theme = 'classic'

                        color_dict = get_theme_colors(sender_theme)
                        color_light = color_dict.get('color_light', '#ffc67b')
                        color_dark = color_dict.get('color_dark', '#7e0808')

                        msg_text = msg_row[2]
                        if msg_row[7]:
                            msg_text = "(message has been deleted)"
                        messages.append({
                            'id': msg_row[0],
                            'username': sender_username,
                            'message': msg_text,
                            'timestamp': msg_row[3],
                            'upload': msg_row[5] if not msg_row[7] else "",
                            'reactions': get_reactions_with_usernames(msg_row[6]),
                            'deleted': msg_row[7],
                            'avatar': pfp,
                            'color_light': color_light,
                            'color_dark': color_dark
                        })

                elif convo_type == 'room':
                    params = []
                    query_parts = []

                    if before_id is not None:
                        query_parts.append("id < ?")
                        params.append(before_id)

                    if filter_query:
                        query_parts.append("LOWER(message) LIKE ?")
                        params.append(f"%{filter_query.lower()}%")

                    if query_parts:
                        where_clause = "WHERE " + " AND ".join(query_parts)
                    else:
                        where_clause = ""

                    sql = f"SELECT id, user_id, message, timestamp, reply_id, upload, reactions, deleted FROM messages {where_clause} ORDER BY id DESC LIMIT 100;"
                    raw_messages = db_sql(sql, target_id, params=params, chat_room=True)
                    if raw_messages:
                        raw_messages.reverse()
                    else:
                        raw_messages = []

                    for msg_row in raw_messages:
                        sender_username = find_username_from_id(msg_row[1])
                        if sender_username:
                            pfp = f'{config.AVATAR_URL_PREFIX}/{sender_username}.png'
                            sender_info = db_sql("SELECT theme FROM accounts WHERE username = ?;", 'accounts', params=[sender_username], chat_room=False)
                            sender_theme = sender_info[0][0] if sender_info else 'classic'
                        else:
                            sender_username = 'Unknown'
                            pfp = '/static/graphics/defaultMale.png'
                            sender_theme = 'classic'

                        color_dict = get_theme_colors(sender_theme)
                        color_light = color_dict.get('color_light', '#ffc67b')
                        color_dark = color_dict.get('color_dark', '#7e0808')

                        msg_text = msg_row[2]
                        if msg_row[7]:
                            msg_text = "(message has been deleted)"
                        messages.append({
                            'id': msg_row[0],
                            'username': sender_username,
                            'message': msg_text,
                            'timestamp': msg_row[3],
                            'upload': msg_row[5] if not msg_row[7] else "",
                            'reactions': get_reactions_with_usernames(msg_row[6]),
                            'deleted': msg_row[7],
                            'avatar': pfp,
                            'color_light': color_light,
                            'color_dark': color_dark
                        })

                Server.send(str(['Admin Get Conversation Messages Result', {
                    'status': 'success',
                    'target_user': target_user,
                    'convo_type': convo_type,
                    'target_id': target_id,
                    'before_id': before_id,
                    'filter_query': filter_query,
                    'messages': messages
                }]), room=sid)
            except Exception as e:
                print(f"Admin Get Conversation Messages Error: {e}")
                Server.send(str(['Admin Get Conversation Messages Result', {'status': 'error', 'message': str(e)}]), room=sid)

    elif msg[0] == 'Get Target Admin Data':
        data = msg[1]
        try:
            username = data['username']
            password = data['password']
            target_user = data['target_user']
        except (KeyError, TypeError, AttributeError):
            return

        if check_credentials(username, password) and is_admin(username):
            try:
                res = db_sql("SELECT frozen, pl_read_dms, pl_block_media, pl_dm_lock, pl_restricted_users, pl_curfew, pl_curfew_offline, pl_curfew_online, pl_block_games, username FROM accounts WHERE LOWER(username) = LOWER(?);", 'accounts', params=[target_user], chat_room=False)
                if res:
                    row = res[0]
                    target_data = {
                        'status': 'success',
                        'target_user': row[9],
                        'frozen': bool(row[0]),
                        'pl_read_dms': bool(row[1]) if row[1] is not None else True,
                        'pl_block_media': bool(row[2]),
                        'pl_dm_lock': bool(row[3]),
                        'pl_restricted_users': row[4],
                        'pl_curfew': bool(row[5]),
                        'pl_curfew_offline': row[6],
                        'pl_curfew_online': row[7],
                        'pl_block_games': bool(row[8])
                    }
                    Server.send(str(['Get Target Admin Data Result', target_data]), room=sid)
                else:
                    Server.send(str(['Get Target Admin Data Result', {'status': 'error', 'message': 'User not found'}]), room=sid)
            except Exception as e:
                print(f"Get Target Admin Data Error: {e}")
                Server.send(str(['Get Target Admin Data Result', {'status': 'error', 'message': str(e)}]), room=sid)

    elif msg[0] == 'Update Freeze Status':
        data = msg[1]
        try:
            username = data['username']
            password = data['password']
            target_user = data['target_user']
            frozen = int(data['frozen'])
        except (KeyError, TypeError, AttributeError):
            return

        if check_credentials(username, password) and is_admin(username):
            try:
                user_res = db_sql("SELECT username FROM accounts WHERE LOWER(username) = LOWER(?);", 'accounts', params=[target_user], chat_room=False)
                if user_res:
                    canonical_username = user_res[0][0]

                    if is_admin(canonical_username):
                        Server.send(str(['Update Freeze Status Result', {'status': 'error', 'message': 'Admins are not allowed to freeze other admins.'}]), room=sid)
                        return

                    db_sql("UPDATE accounts SET frozen = ? WHERE username = ?;", 'accounts', params=[frozen, canonical_username], chat_room=False)

                    # Clear from memory cache
                    if canonical_username in accounts_dict:
                        del accounts_dict[canonical_username]
                    for k in list(accounts_dict.keys()):
                        if k.lower() == canonical_username.lower():
                            del accounts_dict[k]

                    # Live notify target user
                    target_id = find_account_id_or_password_or_gender(canonical_username, 'id')
                    for client_sid, state in list(sid_to_room_state.items()):
                        if state.get('user_id') == target_id:
                            Server.send(str(['Account Freeze Status Changed', {'frozen': bool(frozen)}]), room=client_sid)

                    Server.send(str(['Update Freeze Status Result', {'status': 'success', 'target_user': canonical_username, 'frozen': frozen}]), room=sid)
                else:
                    Server.send(str(['Update Freeze Status Result', {'status': 'error', 'message': 'User not found'}]), room=sid)
            except Exception as e:
                print(f"Update Freeze Status Error: {e}")
                Server.send(str(['Update Freeze Status Result', {'status': 'error', 'message': str(e)}]), room=sid)

    elif msg[0] == 'Update Parental Locks':
        data = msg[1]
        try:
            username = data['username']
            password = data['password']
            target_user = data['target_user']
            locks = data['locks']
        except (KeyError, TypeError, AttributeError):
            return

        if check_credentials(username, password) and is_admin(username):
            try:
                user_res = db_sql("SELECT username FROM accounts WHERE LOWER(username) = LOWER(?);", 'accounts', params=[target_user], chat_room=False)
                if user_res:
                    canonical_username = user_res[0][0]
                    db_sql("""UPDATE accounts SET
                        pl_read_dms = ?,
                        pl_block_media = ?,
                        pl_dm_lock = ?,
                        pl_restricted_users = ?,
                        pl_curfew = ?,
                        pl_curfew_offline = ?,
                        pl_curfew_online = ?,
                        pl_block_games = ?
                        WHERE username = ?;""", 'accounts', params=[
                            int(locks.get('readDms', 1)),
                            int(locks.get('blockMedia', 0)),
                            int(locks.get('dmLock', 0)),
                            locks.get('restrictedUsers', ''),
                            int(locks.get('curfew', 0)),
                            locks.get('curfewOffline', '10:00 PM'),
                            locks.get('curfewOnline', '6:00 AM'),
                            int(locks.get('blockGames', 0)),
                            canonical_username
                        ], chat_room=False)

                    # Clear from memory cache
                    if canonical_username in accounts_dict:
                        del accounts_dict[canonical_username]
                    for k in list(accounts_dict.keys()):
                        if k.lower() == canonical_username.lower():
                            del accounts_dict[k]

                    Server.send(str(['Update Parental Locks Result', {'status': 'success', 'target_user': canonical_username}]), room=sid)
                else:
                    Server.send(str(['Update Parental Locks Result', {'status': 'error', 'message': 'User not found'}]), room=sid)
            except Exception as e:
                print(f"Update Parental Locks Error: {e}")
                Server.send(str(['Update Parental Locks Result', {'status': 'error', 'message': str(e)}]), room=sid)

    elif msg[0] == 'Dispatch Command':
        data = msg[1]
        username = data.get('username')
        password = data.get('password')
        target_user = data.get('target_user')
        command = data.get('command')

        if check_credentials(username, password) and is_admin(username):
            try:
                user_res = db_sql("SELECT username FROM accounts WHERE LOWER(username) = LOWER(?);", 'accounts', params=[target_user], chat_room=False)
                if user_res:
                    canonical_username = user_res[0][0]
                    target_id = find_account_id_or_password_or_gender(canonical_username, 'id')
                    dispatched_count = 0
                    for client_sid, state in list(sid_to_room_state.items()):
                        if state.get('user_id') == target_id:
                            Server.send(str(['Command', command]), room=client_sid)
                            dispatched_count += 1
                    print(f"Dispatch Command: Dispatched to user={canonical_username} (SIDs count={dispatched_count}): {command}")
                else:
                    print(f"Dispatch Command Error: Target user {target_user} not found")
            except Exception as e:
                print(f"Dispatch Command Error: {e}")

    elif msg[0] == 'Clear Unseen Action':
        data = msg[1]
        username = data.get('username')
        password = data.get('password')
        tab = data.get('tab')
        if check_credentials(username, password) and is_admin(username):
            clear_unseen_admin_action(username, tab)

    elif msg[0] == 'Get Admin Requests':
        data = msg[1]
        try:
            username = data['username']
            password = data['password']
        except (KeyError, TypeError, AttributeError):
            return

        if check_credentials(username, password) and is_admin(username):
            try:
                user_id = find_account_id_or_password_or_gender(username, 'id')
                sid_to_room_state[sid] = {'user_id': user_id, 'room': 'admin', 'is_dm': False}
                res = db_sql("SELECT id, requester, target_user, action_type, approvals, denials FROM admin_requests WHERE resolved = 0;", 'reports_alerts', chat_room=False)
                requests = []
                for row in res:
                    requests.append({
                        'id': row[0],
                        'requester': row[1],
                        'target_user': row[2],
                        'action_type': row[3],
                        'approvals': row[4],
                        'denials': row[5]
                    })
                Server.send(str(['Admin Requests Results', requests]), room=sid)
            except Exception as e:
                print(f"Get Admin Requests Error: {e}")

    elif msg[0] == 'Create Admin Request':
        data = msg[1]
        try:
            username = data['username']
            password = data['password']
            target_user = data['target_user']
            action_type = data['action_type']
        except (KeyError, TypeError, AttributeError):
            return

        if check_credentials(username, password) and is_admin(username):
            try:
                if is_admin(target_user):
                    Server.send(str(['Admin Request Vote Result', {'status': 'error', 'message': 'Admins are not allowed to modify other admins.'}]), room=sid)
                    return

                user_res = db_sql("SELECT username FROM accounts WHERE LOWER(username) = LOWER(?);", 'accounts', params=[target_user], chat_room=False)
                if not user_res:
                    Server.send(str(['Admin Request Vote Result', {'status': 'error', 'message': 'User not found.'}]), room=sid)
                    return
                canonical_username = user_res[0][0]

                existing = db_sql("SELECT id FROM admin_requests WHERE target_user = ? AND action_type = ? AND resolved = 0;", 'reports_alerts', params=[canonical_username, action_type], chat_room=False)
                if existing:
                    Server.send(str(['Admin Request Vote Result', {'status': 'error', 'message': f'A request to {action_type} this user is already pending.'}]), room=sid)
                    return

                db_sql("INSERT INTO admin_requests (requester, target_user, action_type, approvals, denials, resolved) VALUES (?, ?, ?, ?, '', 0);",
                       'reports_alerts', params=[username, canonical_username, action_type, username], chat_room=False)

                try:
                    add_unseen_admin_action('action-zone', except_admin=username)
                except Exception as e:
                    print(f"Error alerting action-zone: {e}")

                broadcast_admin_requests()
                Server.send(str(['Admin Request Vote Result', {'status': 'success', 'message': f'Proposed {action_type} request for {canonical_username} successfully.'}]), room=sid)
            except Exception as e:
                print(f"Create Admin Request Error: {e}")
                Server.send(str(['Admin Request Vote Result', {'status': 'error', 'message': str(e)}]), room=sid)

    elif msg[0] == 'Vote Admin Request':
        data = msg[1]
        try:
            username = data['username']
            password = data['password']
            request_id = int(data['request_id'])
            vote = data['vote']
        except KeyError:
            return

        if check_credentials(username, password) and is_admin(username):
            try:
                req_res = db_sql("SELECT id, requester, target_user, action_type, approvals, denials FROM admin_requests WHERE id = ? AND resolved = 0;", 'reports_alerts', params=[request_id], chat_room=False)
                if not req_res:
                    Server.send(str(['Admin Request Vote Result', {'status': 'error', 'message': 'Request not found or already resolved.'}]), room=sid)
                    return

                row = req_res[0]
                req_id, requester, target_user, action_type, approvals_str, denials_str = row

                approvals = approvals_str.split(',') if approvals_str else []
                approvals = [x for x in approvals if x]
                denials = denials_str.split(',') if denials_str else []
                denials = [x for x in denials if x]

                if username in approvals or username in denials:
                    Server.send(str(['Admin Request Vote Result', {'status': 'error', 'message': 'You have already voted on this request.'}]), room=sid)
                    return

                if vote == 'approve':
                    approvals.append(username)
                else:
                    denials.append(username)

                new_approvals_str = ','.join(approvals)
                new_denials_str = ','.join(denials)

                db_sql("UPDATE admin_requests SET approvals = ?, denials = ? WHERE id = ?;", 'reports_alerts', params=[new_approvals_str, new_denials_str, request_id], chat_room=False)

                threshold = 3 if action_type == 'delete' else 2
                executed_message = None

                if vote == 'deny':
                    db_sql("UPDATE admin_requests SET resolved = 1 WHERE id = ?;", 'reports_alerts', params=[request_id], chat_room=False)
                    executed_message = f"Request to {action_type} {target_user} was denied and cancelled by {username}."

                elif len(approvals) >= threshold:
                    db_sql("UPDATE admin_requests SET resolved = 1 WHERE id = ?;", 'reports_alerts', params=[request_id], chat_room=False)

                    if action_type == 'freeze':
                        db_sql("UPDATE accounts SET frozen = 1 WHERE LOWER(username) = LOWER(?);", 'accounts', params=[target_user], chat_room=False)

                        if target_user in accounts_dict:
                            del accounts_dict[target_user]
                        for k in list(accounts_dict.keys()):
                            if k.lower() == target_user.lower():
                                del accounts_dict[k]

                        target_id = find_account_id_or_password_or_gender(target_user, 'id')
                        for client_sid, state in list(sid_to_room_state.items()):
                            if state.get('user_id') == target_id:
                                Server.send(str(['Account Freeze Status Changed', {'frozen': True}]), room=client_sid)

                        executed_message = f"Threshold met. Account {target_user} has been frozen."

                    elif action_type == 'unfreeze':
                        db_sql("UPDATE accounts SET frozen = 0 WHERE LOWER(username) = LOWER(?);", 'accounts', params=[target_user], chat_room=False)

                        if target_user in accounts_dict:
                            del accounts_dict[target_user]
                        for k in list(accounts_dict.keys()):
                            if k.lower() == target_user.lower():
                                del accounts_dict[k]

                        target_id = find_account_id_or_password_or_gender(target_user, 'id')
                        for client_sid, state in list(sid_to_room_state.items()):
                            if state.get('user_id') == target_id:
                                Server.send(str(['Account Freeze Status Changed', {'frozen': False}]), room=client_sid)

                        executed_message = f"Threshold met. Account {target_user} has been unfrozen."

                    elif action_type == 'delete':
                        db_sql("DELETE FROM accounts WHERE LOWER(username) = LOWER(?);", 'accounts', params=[target_user], chat_room=False)

                        if target_user in accounts_dict:
                            del accounts_dict[target_user]
                        for k in list(accounts_dict.keys()):
                            if k.lower() == target_user.lower():
                                del accounts_dict[k]

                        target_id = find_account_id_or_password_or_gender(target_user, 'id')
                        for client_sid, state in list(sid_to_room_state.items()):
                            if state.get('user_id') == target_id:
                                Server.send(str(['Account Deleted Notification', {}]), room=client_sid)

                        executed_message = f"Threshold met. Account {target_user} has been permanently deleted."

                broadcast_admin_requests()
                Server.send(str(['Admin Request Vote Result', {'status': 'success', 'message': executed_message}]), room=sid)
            except Exception as e:
                print(f"Vote Admin Request Error: {e}")
                Server.send(str(['Admin Request Vote Result', {'status': 'error', 'message': str(e)}]), room=sid)


@Server.on('connect')
def on_connect():
    username = session.get('username')
    if username:
        user_id = find_account_id_or_password_or_gender(username, 'id')
        if user_id:
            session['user_id'] = user_id
            sid_to_user[request.sid] = {
                'user_id': user_id,
                'username': username
            }

@Server.on('disconnect')
def on_disconnect():
    sid_to_user.pop(request.sid, None)
    process_room_leave(request.sid)

@Server.on('message')
def recv(message):
    Server.start_background_task(Recv, message, request.sid)


if __name__ == "__main__":
    Server.run(app, host=config.HOST, port=config.PORT, debug=config.DEBUG)
