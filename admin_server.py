"""Standalone Admin Console microservice isolated from the gameplay process.

Shares PostgreSQL (`accounts`, `sessions`, `gift_drops`, `gift_claims`,
`chat_messages`, `support_tickets`, `bot_config`, `server_control`) and uses
the same MsgSpecSerializer + secret key so session cookies authenticate cleanly.
Heavy DB scans (user lists, bot status, save inspection, drops, tickets) run here
instead of inside gameplay pods.
"""

from datetime import datetime, timedelta
import getopt
import json
import os
import sys

from flask import Flask, Response, make_response, redirect, render_template, request, session
from flask.sessions import SecureCookieSession, SessionInterface
from flask_compress import Compress
from flask_session import Session
from itsdangerous import want_bytes
from werkzeug.middleware.proxy_fix import ProxyFix

import auth_engine
import bot_engine
import session_codec
from save_engine import (
    base_path,
    configure_database_engine,
    count_sessions,
    db,
    decode_save,
    get_dict,
    get_save_by_session_id,
    save_database_uri,
    store_session,
    validate_save,
)
from save_migration import release_date, version


class AdminSessionInterface(SessionInterface):
    """Skip session DB round-trips on /healthz and avoid re-writing save blobs on polling GETs."""

    READONLY_GET_PATHS = (
        "/admin/status.json",
        "/admin/users.json",
        "/admin/bots.json",
        "/admin/tickets.json",
    )

    def __init__(self, inner):
        self.inner = inner

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def open_session(self, app, req):
        if req.path == "/healthz":
            return SecureCookieSession()
        return self.inner.open_session(app, req)

    def save_session(self, app, sess, response):
        if req_is_readonly():
            return
        self.inner.save_session(app, sess, response)


def req_is_readonly():
    if request.path == "/healthz":
        return True
    if request.method == "GET" and (
        request.path in AdminSessionInterface.READONLY_GET_PATHS
        or request.path.endswith("/inspect.json")
    ):
        return True
    return False


def create_admin_app():
    app_base_path = base_path()
    admin_app = Flask(__name__, root_path=app_base_path)
    admin_app.wsgi_app = ProxyFix(admin_app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    admin_app.secret_key = os.environ.get("SECRET_KEY", "raisetheempires-shared-secret")

    admin_app.config["SESSION_TYPE"] = "sqlalchemy"
    db_uri = save_database_uri(admin_app.root_path, admin_app.instance_path)
    admin_app.config["SQLALCHEMY_DATABASE_URI"] = db_uri
    admin_app.config["SQLALCHEMY_ENGINE_OPTIONS"] = (
        {"pool_pre_ping": True}
        if db_uri.startswith("sqlite:")
        else {"pool_pre_ping": True, "pool_size": 5, "max_overflow": 10}
    )
    admin_app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    admin_app.config["SESSION_SQLALCHEMY"] = db
    admin_app.config["SESSION_COOKIE_HTTPONLY"] = False
    admin_app.permanent_session_lifetime = timedelta(weeks=520)

    Compress(admin_app)
    db.init_app(admin_app)
    sess = Session()
    sess.init_app(admin_app)
    admin_app.session_interface = AdminSessionInterface(admin_app.session_interface)

    def _current_account():
        aid = session.get("account_id")
        if aid:
            acc = db.session.get(auth_engine.Account, aid)
            if acc is not None:
                return acc
        sid = getattr(session, "sid", None)
        if sid:
            return auth_engine.Account.query.filter_by(
                session_id=auth_engine.SESSION_KEY_PREFIX + sid
            ).first()
        return None

    @admin_app.before_request
    def _protect_admin():
        path = request.path
        if path in ("/healthz", "/"):
            return None
        acc = _current_account()
        if acc is None:
            if request.is_json or path.endswith(".json") or request.method == "POST":
                return Response(
                    json.dumps({"error": "Authentication required"}),
                    status=401,
                    mimetype="application/json",
                )
            return make_response(redirect("/login.html"))
        if not acc.is_admin or acc.is_suspended:
            if request.is_json or path.endswith(".json") or request.method == "POST":
                return Response(
                    json.dumps({"error": "Admin access required"}),
                    status=403,
                    mimetype="application/json",
                )
            return ("Forbidden: admin access required.", 403)
        return None

    @admin_app.route("/healthz")
    def healthz():
        return Response('{"ok":true,"service":"empires-admin"}', mimetype="application/json")

    @admin_app.route("/")
    def root_redirect():
        return make_response(redirect("/admin"))

    @admin_app.route("/admin")
    def admin_page():
        return render_template(
            "admin.html",
            version=version,
            release_date=release_date,
            admin_port=admin_app.config.get("ADMIN_PORT", 5006),
            game_origin=os.environ.get("GAME_PUBLIC_URL", "/"),
            save_count=count_sessions(),
        )

    @admin_app.route("/admin/status.json")
    def admin_status_json():
        user_object = session.get("user_object")
        player = get_dict(session, "user_object", "userInfo", "player")
        resources = get_dict(session, "user_object", "userInfo", "world", "resources")
        quests = session.get("quests") or []

        ctrl = db.session.get(auth_engine.ServerControl, 1)
        shutdown_in = (
            max(0, int(round(ctrl.shutdown_at - datetime.now().timestamp())))
            if ctrl and ctrl.shutdown_at
            else None
        )
        bot_cfg = bot_engine.get_bot_config()
        open_tickets = auth_engine.SupportTicket.query.filter_by(status="open").count()
        total_accounts = auth_engine.Account.query.filter(auth_engine.Account.role != "bot").count()
        suspended_count = auth_engine.Account.query.filter_by(is_suspended=True).count()

        payload = {
            "service": "empires-admin",
            "has_session": user_object is not None,
            "save_valid": validate_save(session, False) if user_object else False,
            "world_name": get_dict(session, "user_object", "userInfo").get("worldName"),
            "uid": player.get("uid"),
            "level": player.get("level"),
            "xp": player.get("xp"),
            "coins": resources.get("coins"),
            "cash": player.get("cash"),
            "energy": player.get("energy", resources.get("energy")),
            "wood": resources.get("wood"),
            "iron": resources.get("iron"),
            "oil": resources.get("oil"),
            "population": session.get("population"),
            "quests_complete": len([e for e in quests if e.get("complete")]),
            "quests_incomplete": len([e for e in quests if not e.get("complete")]),
            "save_version": session.get("save_version"),
            "save_count": count_sessions(),
            "total_accounts": total_accounts,
            "suspended_accounts": suspended_count,
            "open_tickets": open_tickets,
            "bots_enabled": bool(bot_cfg.enabled),
            "shutdown_in": shutdown_in,
        }
        return Response(json.dumps(payload, default=lambda o: "<not serializable>"), mimetype="application/json")

    @admin_app.route("/admin/shutdown", methods=["POST"])
    def admin_shutdown():
        data = request.get_json(silent=True) or {}
        secs = max(5, min(600, int(data.get("seconds") or 30)))
        acc = _current_account()
        target = datetime.now().timestamp() + secs
        auth_engine.set_shutdown_at(target, updated_by=acc.username if acc else "admin")
        return Response(json.dumps({"ok": True, "shutdown_in": secs}), mimetype="application/json")

    @admin_app.route("/admin/shutdown/cancel", methods=["POST"])
    def admin_shutdown_cancel():
        acc = _current_account()
        auth_engine.set_shutdown_at(None, updated_by=acc.username if acc else "admin")
        return Response(json.dumps({"ok": True}), mimetype="application/json")

    def _drop_summary(drop):
        parts = []
        for label, val in (
            ("Cash", drop.cash),
            ("Coins", drop.coins),
            ("Wood", drop.wood),
            ("Oil", drop.oil),
            ("Iron", drop.iron),
            ("Energy", drop.energy),
        ):
            if val > 0:
                parts.append(f"+{val} {label}")
        if drop.item_code and drop.item_count > 0:
            parts.append(f"+{drop.item_count}x {drop.item_code}")
        return ", ".join(parts) or "Gift"

    @admin_app.route("/admin/drop-gift", methods=["POST"])
    def admin_drop_gift():
        acc = _current_account()
        data = request.get_json(silent=True) or {}
        broadcast_only = bool(data.get("broadcast_only"))
        note = (data.get("note") or "").strip()

        if broadcast_only:
            if not note:
                return Response(json.dumps({"error": "Broadcast message empty"}), status=400, mimetype="application/json")
            msg = auth_engine.ChatMessage(
                account_id=acc.id,
                sender_name="SYSTEM",
                sender_role="admin",
                message=f"[ANNOUNCEMENT] {note[:280]}",
            )
            db.session.add(msg)
            db.session.commit()
            return Response(json.dumps({"ok": True, "broadcast": True}), mimetype="application/json")

        cash = max(0, int(data.get("cash") or 0))
        coins = max(0, int(data.get("coins") or 0))
        wood = max(0, int(data.get("wood") or 0))
        oil = max(0, int(data.get("oil") or 0))
        iron = max(0, int(data.get("iron") or 0))
        energy = max(0, int(data.get("energy") or 0))
        item_code = (data.get("item_code") or "").strip()[:32]
        item_count = max(0, int(data.get("item_count") or 0)) if item_code else 0
        max_claims = max(1, min(1000, int(data.get("max_claims") or 10)))

        if not any([cash, coins, wood, oil, iron, energy, item_count]):
            return Response(json.dumps({"error": "Specify at least one reward"}), status=400, mimetype="application/json")

        drop = auth_engine.GiftDrop(
            title=note[:120] if note else f"Gift Drop ({max_claims} orang pertama)",
            cash=cash,
            coins=coins,
            wood=wood,
            oil=oil,
            iron=iron,
            energy=energy,
            item_code=item_code,
            item_count=item_count,
            max_claims=max_claims,
            created_by=acc.username if acc else "admin",
        )
        db.session.add(drop)
        db.session.flush()

        msg = auth_engine.ChatMessage(
            account_id=acc.id,
            sender_name=acc.island_name or acc.username,
            sender_role="admin",
            message=f"[GIFT DROP] {_drop_summary(drop)} — {max_claims} orang pertama!",
            gift_drop_id=drop.id,
        )
        db.session.add(msg)
        db.session.commit()
        return Response(json.dumps({"ok": True, "drop_id": drop.id}), mimetype="application/json")

    def _serialize_ticket(t):
        return {
            "id": t.id,
            "account_id": t.account_id,
            "username": t.username,
            "island_name": t.island_name,
            "subject": t.subject,
            "message": t.message,
            "status": t.status,
            "admin_reply": t.admin_reply,
            "created_at": t.created_at.strftime("%Y-%m-%d %H:%M") if t.created_at else "",
        }

    @admin_app.route("/admin/tickets.json")
    def admin_tickets_json():
        status_filter = (request.args.get("status") or "").strip().lower()
        q = auth_engine.SupportTicket.query
        if status_filter in ("open", "replied", "closed"):
            q = q.filter_by(status=status_filter)
        rows = q.order_by(auth_engine.SupportTicket.id.desc()).limit(100).all()
        return Response(json.dumps({"tickets": [_serialize_ticket(t) for t in rows]}), mimetype="application/json")

    @admin_app.route("/admin/tickets/<int:ticket_id>/reply", methods=["POST"])
    def admin_ticket_reply(ticket_id):
        t = db.session.get(auth_engine.SupportTicket, ticket_id)
        if t is None:
            return Response(json.dumps({"error": "Ticket not found"}), status=404, mimetype="application/json")
        data = request.get_json(silent=True) or {}
        reply = (data.get("reply") or "").strip()[:2000]
        status = (data.get("status") or ("replied" if reply else "closed")).strip().lower()
        if status not in ("open", "replied", "closed"):
            return Response(json.dumps({"error": "Invalid status"}), status=400, mimetype="application/json")
        if reply:
            t.admin_reply = reply
        t.status = status
        db.session.commit()
        return Response(json.dumps({"ok": True, "ticket": _serialize_ticket(t)}), mimetype="application/json")

    @admin_app.route("/admin/users.json")
    def admin_users_json():
        """Paginated + searchable user directory decoding ONLY sessions on the current page."""
        search = (request.args.get("q") or "").strip().lower()
        role_filter = (request.args.get("role") or "").strip().lower()
        page = max(1, int(request.args.get("page") or 1))
        per_page = max(5, min(100, int(request.args.get("per_page") or 25)))

        q = auth_engine.Account.query
        if search:
            like = f"%{search}%"
            q = q.filter(
                db.or_(
                    auth_engine.Account.username.ilike(like),
                    auth_engine.Account.island_name.ilike(like),
                )
            )
        if role_filter in ("admin", "player", "bot", "suspended"):
            if role_filter == "suspended":
                q = q.filter_by(is_suspended=True)
            else:
                q = q.filter_by(role=role_filter)

        total = q.count()
        pages = max(1, (total + per_page - 1) // per_page)
        page = min(page, pages)
        accounts = q.order_by(auth_engine.Account.id.asc()).offset((page - 1) * per_page).limit(per_page).all()

        sids = [acc.session_id for acc in accounts if acc.session_id]
        saves_by_sid = {}
        if sids:
            sess_model = admin_app.session_interface.sql_session_model
            for rec in sess_model.query.filter(sess_model.session_id.in_(sids)).all():
                save = decode_save(want_bytes(rec.data))
                if save is not None and "user_object" in save:
                    save["session_id"] = rec.session_id
                    saves_by_sid[rec.session_id] = save

        rows = []
        for acc in accounts:
            save = saves_by_sid.get(acc.session_id)
            player = get_dict(save, "user_object", "userInfo", "player") if save else {}
            res = get_dict(save, "user_object", "userInfo", "world", "resources") if save else {}
            world = get_dict(save, "user_object", "userInfo", "world") if save else {}
            world_name = (
                (get_dict(save, "user_object", "userInfo").get("worldName") if save else None)
                or acc.island_name
            )
            rows.append({
                "id": acc.id,
                "username": acc.username,
                "island_name": world_name,
                "session_id": acc.session_id,
                "role": acc.role,
                "is_suspended": bool(acc.is_suspended),
                "created_at": acc.created_at.strftime("%Y-%m-%d %H:%M") if acc.created_at else "-",
                "has_save": save is not None,
                "uid": player.get("uid"),
                "level": player.get("level"),
                "xp": player.get("xp"),
                "cash": player.get("cash"),
                "coins": res.get("coins"),
                "wood": res.get("wood"),
                "oil": res.get("oil"),
                "iron": res.get("iron"),
                "energy": player.get("energy"),
                "energyMax": player.get("energyMax"),
                "object_count": len(world.get("objects") or []) if save else 0,
            })

        return Response(
            json.dumps({
                "users": rows,
                "total": total,
                "page": page,
                "per_page": per_page,
                "pages": pages,
            }, default=lambda o: "<not serializable>"),
            mimetype="application/json",
        )

    @admin_app.route("/admin/users/<int:account_id>/inspect.json")
    def admin_user_inspect(account_id):
        acc = db.session.get(auth_engine.Account, account_id)
        if acc is None:
            return Response(json.dumps({"error": "User not found"}), status=404, mimetype="application/json")
        save = get_save_by_session_id(acc.session_id)
        if save is None:
            return Response(json.dumps({"error": "User has no save yet"}), status=404, mimetype="application/json")
        uo = save["user_object"]
        ui = uo.get("userInfo", {})
        player = ui.get("player", {})
        world = ui.get("world", {})
        quests = save.get("quests") or []
        return Response(json.dumps({
            "id": acc.id,
            "username": acc.username,
            "worldName": ui.get("worldName"),
            "titanName": ui.get("titanName"),
            "uid": player.get("uid"),
            "level": player.get("level"),
            "xp": player.get("xp"),
            "cash": player.get("cash"),
            "energy": player.get("energy"),
            "energyMax": player.get("energyMax"),
            "resources": world.get("resources", {}),
            "object_count": len(world.get("objects") or []),
            "road_count": len(world.get("roadData") or []),
            "inventory_items": len((player.get("inventory") or {}).get("items") or {}),
            "quests_done": len([q for q in quests if q.get("complete")]),
            "quests_open": len([q for q in quests if not q.get("complete")]),
            "invaders_count": max(0, len((uo.get("pvp") or {}).get("invaders") or {}) - 1),
        }), mimetype="application/json")

    @admin_app.route("/admin/users/<int:account_id>/suspend", methods=["POST"])
    def admin_user_suspend(account_id):
        acc = db.session.get(auth_engine.Account, account_id)
        if acc is None:
            return Response(json.dumps({"error": "User not found"}), status=404, mimetype="application/json")
        data = request.get_json(silent=True) or {}
        if "suspended" in data:
            acc.is_suspended = bool(data["suspended"])
        else:
            acc.is_suspended = not bool(acc.is_suspended)
        db.session.commit()
        return Response(json.dumps({"ok": True, "is_suspended": acc.is_suspended}), mimetype="application/json")

    @admin_app.route("/admin/users/<int:account_id>/role", methods=["POST"])
    def admin_user_role(account_id):
        acc = db.session.get(auth_engine.Account, account_id)
        if acc is None:
            return Response(json.dumps({"error": "User not found"}), status=404, mimetype="application/json")
        data = request.get_json(silent=True) or {}
        new_role = (data.get("role") or "").strip().lower()
        if new_role not in ("admin", "player"):
            return Response(json.dumps({"error": "Invalid role"}), status=400, mimetype="application/json")
        me = _current_account()
        if me is not None and me.id == acc.id and new_role != "admin":
            return Response(json.dumps({"error": "Cannot demote yourself"}), status=400, mimetype="application/json")
        acc.role = new_role
        db.session.commit()
        return Response(json.dumps({"ok": True, "role": acc.role}), mimetype="application/json")

    @admin_app.route("/admin/users/<int:account_id>/edit", methods=["POST"])
    def admin_user_edit(account_id):
        acc = db.session.get(auth_engine.Account, account_id)
        if acc is None:
            return Response(json.dumps({"error": "User not found"}), status=404, mimetype="application/json")
        data = request.get_json(silent=True) or {}
        island_name = (data.get("island_name") or "").strip()
        new_password = data.get("password") or ""

        if island_name:
            acc.island_name = island_name[:auth_engine.MAX_ISLAND_NAME_LENGTH]
        if new_password:
            if len(new_password) < auth_engine.MIN_PASSWORD_LENGTH:
                return Response(
                    json.dumps({"error": f"Password min {auth_engine.MIN_PASSWORD_LENGTH} chars"}),
                    status=400,
                    mimetype="application/json",
                )
            acc.set_password(new_password)

        save = get_save_by_session_id(acc.session_id)
        if save is not None:
            if island_name:
                save["user_object"]["userInfo"]["worldName"] = acc.island_name
            player = save["user_object"]["userInfo"]["player"]
            res = save["user_object"]["userInfo"]["world"]["resources"]
            for field in ("level", "cash", "energy", "energyMax"):
                if data.get(field) not in (None, ""):
                    player[field] = int(data[field])
            if data.get("energy") not in (None, ""):
                res["energy"] = int(data["energy"])
            for rfield in ("coins", "wood", "oil", "iron"):
                if data.get(rfield) not in (None, ""):
                    res[rfield] = int(data[rfield])
            store_session(save)

        db.session.commit()
        return Response(json.dumps({"ok": True}), mimetype="application/json")

    @admin_app.route("/admin/users/<int:account_id>/gift", methods=["POST"])
    def admin_user_gift(account_id):
        acc = db.session.get(auth_engine.Account, account_id)
        if acc is None:
            return Response(json.dumps({"error": "User not found"}), status=404, mimetype="application/json")
        save = get_save_by_session_id(acc.session_id)
        if save is None:
            return Response(
                json.dumps({"error": "User has no save yet (must open game once first)"}),
                status=400,
                mimetype="application/json",
            )

        data = request.get_json(silent=True) or {}
        player = save["user_object"]["userInfo"]["player"]
        res = save["user_object"]["userInfo"]["world"]["resources"]

        for key in ("cash", "energy"):
            val = int(data.get(key) or 0)
            if val:
                player[key] = int(player.get(key, 0)) + val
        for key in ("coins", "wood", "oil", "iron"):
            val = int(data.get(key) or 0)
            if val:
                res[key] = int(res.get(key, 0)) + val

        item_code = (data.get("item_code") or "").strip()
        item_count = int(data.get("item_count") or 0)
        if item_code and item_count > 0:
            inv = player.setdefault("inventory", {}).setdefault("items", {})
            inv[item_code] = int(inv.get(item_code, 0)) + item_count

        store_session(save)
        return Response(json.dumps({"ok": True}), mimetype="application/json")

    @admin_app.route("/admin/users/<int:account_id>/delete", methods=["POST"])
    def admin_user_delete(account_id):
        acc = db.session.get(auth_engine.Account, account_id)
        if acc is None:
            return Response(json.dumps({"error": "User not found"}), status=404, mimetype="application/json")
        sid = acc.session_id
        db.session.delete(acc)
        if sid:
            sess_model = admin_app.session_interface.sql_session_model
            rec = sess_model.query.filter_by(session_id=sid).first()
            if rec is not None:
                db.session.delete(rec)
        db.session.commit()
        return Response(json.dumps({"ok": True}), mimetype="application/json")

    @admin_app.route("/admin/bots.json", methods=["GET"])
    def admin_bots_json():
        return Response(json.dumps(bot_engine.get_bots_status()), mimetype="application/json")

    @admin_app.route("/admin/bots/toggle", methods=["POST"])
    def admin_bots_toggle():
        cfg = bot_engine.get_bot_config()
        cfg.enabled = not cfg.enabled
        db.session.commit()
        return Response(json.dumps({"ok": True, "enabled": cfg.enabled}), mimetype="application/json")

    @admin_app.route("/admin/bots/config", methods=["POST"])
    def admin_bots_config():
        cfg = bot_engine.get_bot_config()
        data = request.get_json(silent=True) or {}
        if data.get("interval_seconds") is not None:
            cfg.interval_seconds = max(60, min(86400, int(data["interval_seconds"])))
        if data.get("max_bots_per_target") is not None:
            cfg.max_bots_per_target = max(1, min(5, int(data["max_bots_per_target"])))
        if data.get("min_target_level") is not None:
            cfg.min_target_level = max(1, min(100, int(data["min_target_level"])))
        db.session.commit()
        return Response(json.dumps({
            "ok": True,
            "interval_seconds": cfg.interval_seconds,
            "max_bots_per_target": cfg.max_bots_per_target,
            "min_target_level": cfg.min_target_level,
        }), mimetype="application/json")

    @admin_app.route("/admin/bots/trigger", methods=["POST"])
    def admin_bots_trigger():
        res = bot_engine.run_bot_invasions(force=True, announce=True)
        return Response(json.dumps({"ok": True, **res}), mimetype="application/json")

    return admin_app


session_codec.patch_msgspec_serializer()
app = create_admin_app()


if __name__ == "__main__":
    host = os.environ.get("ADMIN_HOST", "0.0.0.0")
    port = int(os.environ.get("ADMIN_PORT", "5006"))
    debug = False
    opts, _ = getopt.getopt(sys.argv[1:], "", ["host=", "port=", "debug"])
    for opt, val in opts:
        if opt == "--host":
            host = val
        elif opt == "--port":
            port = int(val)
        elif opt == "--debug":
            debug = True
    app.config["ADMIN_PORT"] = port
    with app.app_context():
        configure_database_engine(db.engine)
        db.create_all()
        auth_engine.ensure_account_columns()
        auth_engine.get_server_control()
    print(f"Starting Empires Admin Service on {host}:{port}")
    app.run(host=host, port=port, debug=debug)
