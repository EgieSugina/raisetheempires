import copy
import configparser
import json
import os
import shutil
import sys
from datetime import datetime
from functools import reduce
from pathlib import Path

import daiquiri
import editor
from flask import session,current_app
import logging

from flask_session.sqlalchemy import SqlAlchemySessionInterface
from flask_sqlalchemy import SQLAlchemy
from itsdangerous import want_bytes
import session_codec


crash_log = True

db = SQLAlchemy()

def lookup_object(id):
    [game_object] = [e for e in session['user_object']["userInfo"]["world"]["objects"] if e['id'] == id]
    return game_object


def lookup_object_save(save, id):
    [game_object] = [e for e in save['user_object']["userInfo"]["world"]["objects"] if e['id'] == id]
    return game_object


def lookup_objects_by_item_name(id):
    return [e for e in session['user_object']["userInfo"]["world"]["objects"] if e['itemName'] == id]


def lookup_objects_save_by_position(save, x, y, r):
    return [e for e in save['user_object']["userInfo"]["world"]["objects"]
            if x <= int(e["position"].split(",")[0]) <= (x + r) and
            y <= int(e["position"].split(",")[1]) <= (y + r)]


MAX_BACKUP_DEPTH = 2
MAX_SAVED_BACKUPS = 5
_BACKUP_SNAPSHOT_KEYS = (
    "user_object", "quests", "battle", "fleets", "population",
    "saved", "saved_on", "save_version", "original_save_version",
)


def trim_backup_chain(save, max_depth=MAX_BACKUP_DEPTH):
    """Cut the nested save["backup"]["backup"]... chain after max_depth levels."""
    cur, depth = save, 0
    while isinstance(cur, dict) and isinstance(cur.get("backup"), dict):
        depth += 1
        if depth >= max_depth:
            if "backup" in cur["backup"]:
                del cur["backup"]["backup"]
                return True
            return False
        cur = cur["backup"]
    return False


def extract_backup_snapshot(save_like):
    """Copy only save-state keys (never nested backup chains) for external backup storage."""
    return copy.deepcopy({k: save_like[k] for k in _BACKUP_SNAPSHOT_KEYS if k in save_like})


def insert_save_backup(session_id, snapshot_dict, message="", max_keep=MAX_SAVED_BACKUPS):
    """Persist a save backup row in save_backups and prune older entries beyond max_keep."""
    if not session_id or not snapshot_dict or "user_object" not in snapshot_dict:
        return None
    from auth_engine import SaveBackup

    ts = datetime.now().timestamp()
    snap = dict(snapshot_dict)
    snap["replaced_on"] = ts
    snap["message"] = str(message or "")[:255]
    raw = session_codec.encode_session_dict(None, snap)
    row = SaveBackup(
        session_id=session_id,
        created_at=ts,
        message=snap["message"],
        save_version=str(snap.get("save_version") or "")[:64],
        data=raw,
    )
    db.session.add(row)
    db.session.flush()
    stale = (
        SaveBackup.query.filter_by(session_id=session_id)
        .order_by(SaveBackup.id.desc())
        .offset(max_keep)
        .all()
    )
    for old in stale:
        db.session.delete(old)
    db.session.commit()
    return row


def list_save_backups(session_id, limit=20):
    if not session_id:
        return []
    from auth_engine import SaveBackup
    return (
        SaveBackup.query.filter_by(session_id=session_id)
        .order_by(SaveBackup.id.desc())
        .limit(limit)
        .all()
    )


def get_save_backup(session_id, backup_id):
    if not session_id:
        return None
    from auth_engine import SaveBackup
    row = SaveBackup.query.filter_by(id=int(backup_id), session_id=session_id).first()
    if row is None:
        return None
    return session_codec.decode_session_bytes(None, row.data)


def migrate_save_backup_chain(save_dict, session_id):
    """Move any legacy nested save['backup'] chain into save_backups and strip it from the dict."""
    if not isinstance(save_dict, dict) or not isinstance(save_dict.get("backup"), dict):
        return False
    chain = []
    cur = save_dict.get("backup")
    while isinstance(cur, dict) and len(chain) < 10:
        chain.append(cur)
        cur = cur.get("backup")
    if session_id:
        for snap in reversed(chain):
            if "user_object" in snap:
                insert_save_backup(
                    session_id,
                    extract_backup_snapshot(snap),
                    message=snap.get("message") or "migrated legacy backup",
                )
    save_dict.pop("backup", None)
    return True


def migrate_all_session_backups(sess_model=None):
    """One-time startup migration: move nested backup chains out of sessions into save_backups."""
    if sess_model is None:
        sess_model = current_app.session_interface.sql_session_model
    migrated = 0
    for rec in sess_model.query.all():
        raw = want_bytes(rec.data)
        if b"backup" not in raw:
            continue
        save = decode_save(raw)
        if save is None or not isinstance(save.get("backup"), dict):
            continue
        if migrate_save_backup_chain(save, rec.session_id):
            rec.data = session_codec.encode_session_dict(None, save)
            migrated += 1
    if migrated:
        db.session.commit()
    return migrated


def create_backup(message):
    timestamp = datetime.now().timestamp()
    session["saved_on"] = timestamp
    session.pop("backup", None)
    sid = f"session:{session.sid}" if getattr(session, "sid", None) else session.get("session_id")
    if not sid:
        return
    try:
        if current_app and "sqlalchemy" in current_app.extensions:
            insert_save_backup(sid, extract_backup_snapshot(session), message=message)
    except Exception as exc:
        db.session.rollback()
        print("Warning: failed to store SaveBackup:", exc)

DEFAULT_POSTGRES_URL = "postgresql+psycopg://empires:empires_local_dev@127.0.0.1:5435/raisetheempires"


def save_database_uri(root_path, instance_path):
    if os.environ.get("USE_SQLITE") != "1":
        env_url = (os.environ.get("DATABASE_URL") or DEFAULT_POSTGRES_URL).strip()
        if env_url.startswith("postgres://"):
            env_url = "postgresql+psycopg://" + env_url[len("postgres://"):]
        elif env_url.startswith("postgresql://"):
            env_url = "postgresql+psycopg://" + env_url[len("postgresql://"):]
        print("DATABASE", env_url.split("@")[-1])
        return env_url

    save_db_path = os.path.join(my_games_path(), "save.db")

    if os.path.samefile(my_games_path(), root_path):
        new_save_db_path = os.path.join(instance_path, "save.db")
        if os.path.exists(save_db_path):
            if not os.path.exists(new_save_db_path):
                print("INFORMATION: You're running from source, and because of Flask update save.db has to be moved to the instance folder. Installs out of folder should be unaffected")
                if not os.path.exists(instance_path):
                    os.makedirs(instance_path)
                backup_save_dir_path = os.path.join(my_games_path(), "backup-save-db")
                if not os.path.exists(backup_save_dir_path):
                    os.makedirs(backup_save_dir_path)
                shutil.copy(save_db_path, backup_save_dir_path)
                shutil.move(save_db_path, new_save_db_path)
                print("Moved your save.db to", instance_path, "and a backup can be found at", backup_save_dir_path)
            else:
                print("WARNING: You have a save.db in both the root as the instance folder (when running from source), only the instance one will be used!")
        save_db_path = new_save_db_path

    print("SQLITE", f"sqlite:///{save_db_path}")

    return f"sqlite:///{save_db_path}"


def configure_database_engine(engine):
    """Enable WAL mode on SQLite so concurrent reads/writes don't block."""
    if engine.dialect.name == "sqlite":
        from sqlalchemy import event

        @event.listens_for(engine, "connect")
        def _set_sqlite_pragma(dbapi_conn, _conn_record):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.close()


def my_games_path():
    return config['InstallFolders']['MyGamesPath']


def install_path():
    return config['InstallFolders']['InstallPath']


def base_path():
    return Path(sys.executable).parent if getattr(sys, 'frozen', False) else Path(__file__).parent


def log_path():
    if os.path.exists(my_games_path()):
        return my_games_path()
    else:
        print("Warning: folder in My games missing, falling back to install folder.")
        return "."


def set_crash_log(toggle):
    global crash_log

    crash_log = toggle


def exception_handler(exc_type, exc_value, exc_traceback):
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_traceback)
        return

    logger.error("Uncaught exception", exc_info=(exc_type, exc_value, exc_traceback))

# logger = logging.getLogger(__name__)
# handler = logging.StreamHandler(stream=sys.stdout)
# logger.addHandler(handler)


config = configparser.ConfigParser()
config.read('RaiseTheEmpires.ini')

daiquiri.setup(level=logging.INFO, outputs=(
    daiquiri.output.Stream(sys.stdout),
    daiquiri.output.File(os.path.join(log_path(), "log.txt"), formatter=daiquiri.formatter.TEXT_FORMATTER),
    ))
logger = daiquiri.getLogger(__name__)

sys.excepthook = exception_handler


def get_all_sessions():
    sess_int: SqlAlchemySessionInterface = current_app.session_interface
    sess_model = sess_int.sql_session_model
    # record = sess_model.query.filter_by(
    #         id=17).first()
    records = sess_model.query.all()
    return records

def decode_save(serialized_save):
    try:
        sess_int: SqlAlchemySessionInterface = current_app.session_interface
        return session_codec.decode_session_bytes(sess_int, serialized_save)
    except Exception as e:
        print("Skipping corrupt save")
        print(e)
        return None


def has_any_saves():
    sess_int: SqlAlchemySessionInterface = current_app.session_interface
    return sess_int.sql_session_model.query.first() is not None


def count_sessions():
    sess_int: SqlAlchemySessionInterface = current_app.session_interface
    return sess_int.sql_session_model.query.count()


def get_save_by_session_id(session_id):
    if not session_id:
        return None
    sess_int: SqlAlchemySessionInterface = current_app.session_interface
    record = sess_int.sql_session_model.query.filter_by(session_id=session_id).first()
    if record is None:
        return None
    save = decode_save(want_bytes(record.data))
    if save is not None and 'user_object' in save:
        return enrich_save(save, record)
    return None


def get_saves():
    return [enrich_save(save, record) for record in get_all_sessions() for save in [decode_save(want_bytes(record.data))] if save is not None and 'user_object' in save]


def enrich_save(save, record):
    save["session_id"] = record.session_id
    return save


def store_session(save):
    sess_int: SqlAlchemySessionInterface = current_app.session_interface
    sess_model = sess_int.sql_session_model
    record = sess_model.query.filter_by(
            session_id=save["session_id"]).first()
    if record is None:
        return False

    record.data = session_codec.encode_session_dict(sess_int, save)
    db.session.commit()
    return True


def validate_save(save, blank_allowed = False):
    player = get_dict(save, "user_object", "userInfo", "player")
    return (isinstance(player.get("level"), int) and
            isinstance(player.get("uid", {}), int) and
            isinstance(get_dict(save, "user_object", "userInfo").get("worldName"), str) and
            isinstance(player.get("xp", {}), (int, float)) and
            isinstance(player.get("playerResourceType", {}), int) and
            isinstance(get_dict(save, "user_object", "userInfo", "world", "resources").get("coins"), (int, float)) and
            isinstance(player.get("socialXpGood", {}), (int, float)) and
            isinstance(player.get("socialLevelGood", {}), int) and
            isinstance(player.get("socialXpBad", {}), (int, float)) and
            isinstance(player.get("socialLevelBad", {}), int)) or \
           (blank_allowed and 'user_object' not in save)


def get_dict(*args):
    return reduce((lambda a, b: a.get(b, {}) if isinstance(a.get(b, {}), dict) else {}), args)


class InvalidSaveException(Exception):
    """Exception when save is invalid while loading."""
    pass

