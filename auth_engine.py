"""Accounts for the login and register pages.

A save is keyed by the Flask session cookie, so an account is only a named
handle on one of those cookies: signing in restores the cookie that belongs to
the username, and the save loads exactly as it did before.

Passwords are stored as a Werkzeug hash, never in the clear. This is a local
preservation server with no password reset, so the hash is all there is.
"""

import re
from datetime import datetime

from werkzeug.security import check_password_hash, generate_password_hash

from save_engine import db

USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{3,20}$")
MIN_PASSWORD_LENGTH = 6
MAX_ISLAND_NAME_LENGTH = 30
SESSION_KEY_PREFIX = "session:"


class Account(db.Model):
    __tablename__ = "accounts"

    id = db.Column(db.Integer, primary_key=True)
    # Stored lower case so "Egie" and "egie" cannot both be registered.
    username = db.Column(db.String(20), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    island_name = db.Column(db.String(MAX_ISLAND_NAME_LENGTH), nullable=False)
    # Row id of this account's save in the sessions table, "session:<cookie>".
    session_id = db.Column(db.String(255), nullable=True)
    role = db.Column(db.String(20), default="player", nullable=False)
    is_suspended = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.now)

    @property
    def is_admin(self):
        return self.role == "admin"

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    @property
    def cookie_value(self):
        """The session cookie that loads this account's save, or None."""
        if not self.session_id:
            return None
        return self.session_id.split(":", 1)[1] if ":" in self.session_id else self.session_id


def ensure_account_columns():
    """Add new columns to existing accounts table if missing (SQLite & PostgreSQL)."""
    from sqlalchemy import inspect, text
    cols = {col["name"] for col in inspect(db.engine).get_columns("accounts")}
    if "is_suspended" not in cols:
        db.session.execute(text("ALTER TABLE accounts ADD COLUMN is_suspended BOOLEAN NOT NULL DEFAULT FALSE"))
        db.session.commit()
    if "role" not in cols:
        db.session.execute(text("ALTER TABLE accounts ADD COLUMN role VARCHAR(20) NOT NULL DEFAULT 'player'"))
        db.session.commit()
    db.session.execute(text("UPDATE accounts SET role = 'admin' WHERE username = 'asep' AND role != 'admin'"))
    db.session.commit()


def normalise_username(username):
    return (username or "").strip().lower()


def find_account(username):
    return Account.query.filter_by(username=normalise_username(username)).first()


def check_credentials(username, password):
    """Return (account, error). The error never says which half was wrong."""
    account = find_account(username)
    if account is None or not account.check_password(password or ""):
        return None, "Wrong username or password."
    if account.is_suspended:
        return None, "Account is suspended."
    return account, None


def validate_registration(username, password, confirm, island_name):
    """Return the first problem with these details, or None if they are fine."""
    username = (username or "").strip()
    island_name = (island_name or "").strip()

    if not USERNAME_PATTERN.match(username):
        return ("Username must be 3 to 20 characters, using letters, digits, "
                "dot, dash or underscore.")
    if len(password or "") < MIN_PASSWORD_LENGTH:
        return f"Password must be at least {MIN_PASSWORD_LENGTH} characters."
    if password != confirm:
        return "The two passwords do not match."
    if not island_name:
        return "Give your island a name."
    if len(island_name) > MAX_ISLAND_NAME_LENGTH:
        return f"Island name must be at most {MAX_ISLAND_NAME_LENGTH} characters."
    if find_account(username) is not None:
        return "That username is taken."
    return None


def create_account(username, password, island_name):
    uname = normalise_username(username)
    role = "admin" if uname == "asep" and Account.query.filter_by(role="admin").first() is None else "player"
    account = Account(username=uname,
                      island_name=island_name.strip(),
                      role=role)
    account.set_password(password)
    db.session.add(account)
    db.session.commit()
    return account


def attach_save(account, sid):
    """Remember which save row belongs to this account."""
    account.session_id = SESSION_KEY_PREFIX + sid
    db.session.commit()


class GiftDrop(db.Model):
    __tablename__ = "gift_drops"

    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(120), nullable=False)
    cash = db.Column(db.Integer, default=0, nullable=False)
    coins = db.Column(db.Integer, default=0, nullable=False)
    wood = db.Column(db.Integer, default=0, nullable=False)
    oil = db.Column(db.Integer, default=0, nullable=False)
    iron = db.Column(db.Integer, default=0, nullable=False)
    energy = db.Column(db.Integer, default=0, nullable=False)
    item_code = db.Column(db.String(32), default="", nullable=False)
    item_count = db.Column(db.Integer, default=0, nullable=False)
    max_claims = db.Column(db.Integer, default=10, nullable=False)
    created_by = db.Column(db.String(40), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.now)


class GiftClaim(db.Model):
    __tablename__ = "gift_claims"
    __table_args__ = (db.UniqueConstraint("drop_id", "account_id", name="uq_drop_account"),)

    id = db.Column(db.Integer, primary_key=True)
    drop_id = db.Column(db.Integer, nullable=False, index=True)
    account_id = db.Column(db.Integer, nullable=False, index=True)
    claimed_at = db.Column(db.DateTime, default=datetime.now)


class ChatMessage(db.Model):
    __tablename__ = "chat_messages"

    id = db.Column(db.Integer, primary_key=True)
    account_id = db.Column(db.Integer, nullable=False, index=True)
    sender_name = db.Column(db.String(40), nullable=False)
    sender_role = db.Column(db.String(20), default="player", nullable=False)
    message = db.Column(db.String(400), nullable=False)
    gift_drop_id = db.Column(db.Integer, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.now)


class SupportTicket(db.Model):
    __tablename__ = "support_tickets"

    id = db.Column(db.Integer, primary_key=True)
    account_id = db.Column(db.Integer, nullable=False, index=True)
    username = db.Column(db.String(40), nullable=False)
    island_name = db.Column(db.String(40), nullable=False)
    subject = db.Column(db.String(120), nullable=False)
    message = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(20), default="open", nullable=False)
    admin_reply = db.Column(db.Text, default="", nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.now)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)


class Friendship(db.Model):
    __tablename__ = "friendships"
    __table_args__ = (db.UniqueConstraint("requester_id", "addressee_id", name="uq_friend_pair"),)

    id = db.Column(db.Integer, primary_key=True)
    requester_id = db.Column(db.Integer, nullable=False, index=True)
    addressee_id = db.Column(db.Integer, nullable=False, index=True)
    status = db.Column(db.String(20), default="pending", nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.now)


class ServerControl(db.Model):
    """Single-row shared control state so game and admin services share shutdown timers."""

    __tablename__ = "server_control"

    id = db.Column(db.Integer, primary_key=True)
    shutdown_at = db.Column(db.Float, nullable=True)
    maintenance_banner = db.Column(db.String(255), default="", nullable=False)
    updated_by = db.Column(db.String(40), default="", nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)


class SaveBackup(db.Model):
    """Out-of-session save backup snapshots so session blobs stay small."""

    __tablename__ = "save_backups"

    id = db.Column(db.Integer, primary_key=True)
    session_id = db.Column(db.String(255), nullable=False, index=True)
    created_at = db.Column(db.Float, nullable=False, default=lambda: datetime.now().timestamp())
    message = db.Column(db.String(255), default="", nullable=False)
    save_version = db.Column(db.String(64), default="", nullable=False)
    data = db.Column(db.LargeBinary, nullable=False)


def get_server_control():
    row = db.session.get(ServerControl, 1)
    if row is None:
        row = ServerControl(id=1, shutdown_at=None, maintenance_banner="", updated_by="")
        db.session.add(row)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            row = db.session.get(ServerControl, 1)
    return row


def set_shutdown_at(target_ts, updated_by=""):
    row = get_server_control()
    if row is None:
        return None
    row.shutdown_at = target_ts
    row.updated_by = (updated_by or "")[:40]
    db.session.commit()
    return row

