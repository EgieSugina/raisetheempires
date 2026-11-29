"""Standalone Unified Admin & Save Editor microservice isolated from gameplay pods.

Shares PostgreSQL (`accounts`, `sessions`, `gift_drops`, `gift_claims`,
`chat_messages`, `support_tickets`, `bot_config`, `server_control`) and uses
the same MsgSpecSerializer + secret key so session cookies authenticate cleanly.
Heavy DB scans, icon extraction, save/inventory/unit-upgrade editing run here
instead of inside gameplay pods.
"""

import copy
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
import game_catalog
import quest_engine
import session_codec
from save_engine import (
    base_path,
    configure_database_engine,
    count_sessions,
    db,
    decode_save,
    extract_backup_snapshot,
    get_dict,
    get_save_backup,
    get_save_by_session_id,
    insert_save_backup,
    list_save_backups,
    migrate_save_backup_chain,
    save_database_uri,
    store_session,
    validate_save,
)
from save_migration import release_date, version


_FULL_EXPANSION_WORDS = [0xFFFFFFFF] * 16


class AdminSessionInterface(SessionInterface):
    """Skip session DB round-trips on /healthz and avoid clobbering store_session writes."""

    def __init__(self, inner):
        self.inner = inner

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def open_session(self, app, req):
        if req.path == "/healthz":
            return SecureCookieSession()
        return self.inner.open_session(app, req)

    def save_session(self, app, sess, response):
        # Admin service never mutates session cookies directly; all save writes go
        # explicitly through store_session(save), preventing stale session overwrites.
        return


def _json_response(payload, status=200):
    return Response(
        json.dumps(payload, default=lambda o: "<not serializable>"),
        status=status,
        mimetype="application/json",
    )


def _backup_save(save, message):
    save["saved_on"] = datetime.now().timestamp()
    save.pop("backup", None)
    sid = save.get("session_id")
    if sid:
        insert_save_backup(sid, extract_backup_snapshot(save), message=message)


def _format_backup_row_label(row):
    ts = datetime.fromtimestamp(row.created_at or 0).strftime("%d %b %Y %H:%M:%S")
    ver = row.save_version or "UNKNOWN"
    msg = row.message or ""
    return f"{ts} @{ver} {msg}".strip()


def _enriched_inventory(player):
    items = (player.get("inventory") or {}).get("items") or {}
    out = []
    for code, qty in sorted(items.items()):
        try:
            q_int = int(qty)
        except (TypeError, ValueError):
            q_int = 0
        meta = game_catalog.get_item_summary(code)
        out.append({**meta, "qty": q_int})
    return out


def _quest_buckets(save):
    quests = save.get("quests") or []
    incomplete = {e["name"] for e in quests if e.get("name") and not e.get("complete")}
    complete = {e["name"] for e in quests if e.get("name") and e.get("complete")}
    all_titles = game_catalog.get_catalog()["quests"]
    return {
        "not_started": [[q, t] for q, t in all_titles.items() if q not in complete and q not in incomplete],
        "incomplete": [[q, t] for q, t in all_titles.items() if q in incomplete],
        "complete": [[q, t] for q, t in all_titles.items() if q in complete],
    }


def _collect_owned_unit_codes(save):
    uo = save.get("user_object") or {}
    ui = uo.get("userInfo") or {}
    inv = ((ui.get("player") or {}).get("inventory") or {}).get("items") or {}
    world = ui.get("world") or {}
    research = world.get("research") or {}
    catalog_units = {u["code"] for u in game_catalog.get_catalog()["units"]}
    name_to_code = {
        it["name"]: it["code"]
        for it in game_catalog.get_catalog()["items"]
        if it["code"] in catalog_units
    }

    owned = {c for c, qty in inv.items() if c in catalog_units and int(qty or 0) > 0}
    owned.update(c for c in research.keys() if c in catalog_units)
    for obj in (world.get("objects") or []):
        iname = obj.get("itemName")
        if iname in name_to_code:
            owned.add(name_to_code[iname])
        ref = obj.get("referenceItem")
        if isinstance(ref, str) and ref.split(":")[0] in catalog_units:
            owned.add(ref.split(":")[0])
    return owned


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

    def _resolve_target_save(raw_account_id=None):
        me = _current_account()
        aid = raw_account_id if raw_account_id not in (None, "") else (me.id if me else None)
        acc = db.session.get(auth_engine.Account, int(aid)) if aid is not None else me
        if acc is None:
            return None, None, _json_response({"error": "Account not found"}, 404)
        sid = acc.session_id
        if not sid and me and acc.id == me.id and getattr(session, "sid", None):
            sid = auth_engine.SESSION_KEY_PREFIX + session.sid
        save = get_save_by_session_id(sid)
        if save is None:
            return acc, None, _json_response({"error": "Account has no active save yet"}, 404)
        return acc, save, None

    @admin_app.before_request
    def _protect_admin():
        path = request.path
        if path == "/healthz":
            return None
        acc = _current_account()
        if acc is None:
            if request.is_json or path.endswith((".json", ".png")) or request.method == "POST":
                return _json_response({"error": "Authentication required"}, 401)
            return make_response(redirect("/login.html"))
        if not acc.is_admin or acc.is_suspended:
            if request.is_json or path.endswith((".json", ".png")) or request.method == "POST":
                return _json_response({"error": "Admin access required"}, 403)
            return ("Forbidden: admin access required.", 403)
        return None

    @admin_app.after_request
    def _security_headers(response):
        if request.path.startswith("/admin/icon/") and response.status_code == 200:
            response.headers["Cache-Control"] = "private, max-age=86400"
        else:
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        return response

    @admin_app.route("/healthz")
    def healthz():
        return Response('{"ok":true,"service":"empires-admin"}', mimetype="application/json")

    @admin_app.route("/")
    def root_redirect():
        return make_response(redirect("/admin"))

    @admin_app.route("/admin")
    def admin_page():
        acc = _current_account()
        return render_template(
            "admin.html",
            version=version,
            release_date=release_date,
            admin_port=admin_app.config.get("ADMIN_PORT", 5006),
            game_origin=os.environ.get("GAME_PUBLIC_URL", "/"),
            save_count=count_sessions(),
            self_account_id=acc.id if acc else "",
            self_username=acc.username if acc else "admin",
        )

    @admin_app.route("/admin/catalog.json")
    def admin_catalog_json():
        return _json_response(game_catalog.get_catalog())

    @admin_app.route("/admin/icon/<kind>/<key>.png")
    def admin_icon_png(kind, key):
        if kind not in ("item", "class", "resource"):
            return Response(b"", status=404, mimetype="image/png")
        png = game_catalog.get_icon_png(kind, key)
        if not png:
            return Response(b"", status=404, mimetype="image/png")
        return Response(png, mimetype="image/png")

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

        return _json_response({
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
        })

    # --- Unified Save, Inventory & Unit Editor endpoints --------------------

    @admin_app.route("/admin/save/inspect.json")
    def admin_save_inspect():
        acc, save, err = _resolve_target_save(request.args.get("account_id"))
        if err:
            return err
        me = _current_account()
        uo = save["user_object"]
        ui = uo.get("userInfo") or {}
        player = ui.get("player") or {}
        world = ui.get("world") or {}
        res = world.get("resources") or {}

        sid = save.get("session_id")
        if migrate_save_backup_chain(save, sid):
            store_session(save)
        backups = [
            {"index": i, "id": b.id, "label": _format_backup_row_label(b)}
            for i, b in enumerate(list_save_backups(sid))
        ]

        exp_data = ((player.get("expansions") or {}).get("data")) or []
        exp_bits = sum(int(w).bit_count() for w in exp_data if isinstance(w, int))

        return _json_response({
            "account": {
                "id": acc.id,
                "username": acc.username,
                "island_name": acc.island_name,
                "role": acc.role,
                "is_self": bool(me and me.id == acc.id),
            },
            "valid": validate_save(save, False),
            "worldName": ui.get("worldName"),
            "titanName": ui.get("titanName"),
            "save_version": save.get("save_version"),
            "population": save.get("population"),
            "player": {
                "uid": player.get("uid"),
                "level": player.get("level"),
                "xp": player.get("xp"),
                "cash": player.get("cash"),
                "energy": player.get("energy"),
                "energyMax": player.get("energyMax"),
                "playerResourceType": player.get("playerResourceType", 3),
                "expansions_unlocked": exp_bits,
                "unlocked_contracts": len(player.get("unlockedContracts") or []),
                "unlocked_units": len(player.get("unlockedUnits") or []),
            },
            "resources": {
                k: res.get(k, 0)
                for k in ("coins", "wood", "oil", "aluminum", "copper", "gold", "iron", "uranium")
            },
            "inventory": _enriched_inventory(player),
            "research": world.get("research") or {},
            "owned_units": sorted(_collect_owned_unit_codes(save)),
            "unlocked_contracts": list(player.get("unlockedContracts") or []),
            "unlocked_units": list(player.get("unlockedUnits") or []),
            "object_count": len(world.get("objects") or []),
            "road_count": len(world.get("roadData") or []),
            "rng": {"w": world.get("randSeedW"), "z": world.get("randSeedZ")},
            "quests": _quest_buckets(save),
            "backups": backups,
        })

    @admin_app.route("/admin/save/raw.json")
    def admin_save_raw_get():
        acc, save, err = _resolve_target_save(request.args.get("account_id"))
        if err:
            return err
        keys = (
            "user_object", "profilePic", "quests", "battle", "last_battle",
            "fleets", "population", "saved", "save_version", "original_save_version",
        )
        payload = {k: save.get(k) for k in keys}
        return _json_response({"account_id": acc.id, "username": acc.username, "savegame": payload})

    @admin_app.route("/admin/save/raw", methods=["POST"])
    def admin_save_raw_post():
        data = request.get_json(silent=True) or {}
        acc, save, err = _resolve_target_save(data.get("account_id"))
        if err:
            return err
        raw_text = data.get("savegame")
        try:
            edited = json.loads(raw_text) if isinstance(raw_text, str) else raw_text
        except Exception as exc:
            return _json_response({"error": f"Invalid JSON: {exc}"}, 400)
        if not isinstance(edited, dict) or "user_object" not in edited:
            return _json_response({"error": "Missing 'user_object' root key"}, 400)

        msg = (data.get("message") or "raw editor update").strip()[:120]
        _backup_save(save, f"before {msg}")
        save["saved"] = str(save.get("saved", "")) + "edit"
        for k in ("user_object", "profilePic", "quests", "battle", "last_battle", "fleets", "population", "save_version"):
            if k in edited:
                save[k] = edited[k]
        store_session(save)
        return _json_response({"ok": True, "valid": validate_save(save, False)})

    @admin_app.route("/admin/save/restore", methods=["POST"])
    def admin_save_restore():
        data = request.get_json(silent=True) or {}
        acc, save, err = _resolve_target_save(data.get("account_id"))
        if err:
            return err
        sid = save.get("session_id")
        backup_id = data.get("backup_id")
        if backup_id is None:
            idx = max(0, int(data.get("index") or 0))
            rows = list_save_backups(sid)
            if idx >= len(rows):
                return _json_response({"error": "Backup index not found"}, 404)
            backup_id = rows[idx].id
        restored = get_save_backup(sid, backup_id)
        if not isinstance(restored, dict) or "user_object" not in restored:
            return _json_response({"error": "Backup not found"}, 404)

        _backup_save(save, f"Revert to backup #{backup_id}")
        for k in ("user_object", "quests", "battle", "fleets", "population", "save_version", "original_save_version"):
            if k in restored:
                save[k] = restored[k]
        save.pop("backup", None)
        save["saved"] = str(save.get("saved", "")) + "restore"
        store_session(save)
        return _json_response({"ok": True})

    @admin_app.route("/admin/save/patch", methods=["POST"])
    def admin_save_patch():
        data = request.get_json(silent=True) or {}
        acc, save, err = _resolve_target_save(data.get("account_id"))
        if err:
            return err
        uo = save["user_object"]
        ui = uo.setdefault("userInfo", {})
        player = ui.setdefault("player", {})
        world = ui.setdefault("world", {})
        res = world.setdefault("resources", {})

        action = (data.get("action") or "").strip()
        _backup_save(save, action or "admin save patch")

        if action == "gazillionaire":
            player["cash"] = int(player.get("cash") or 0) + 10000
        elif action == "unlock_all_expansions":
            player["expansions"] = {"data": list(_FULL_EXPANSION_WORDS)}
        elif action == "unlock_all_contracts":
            unit_codes = [u["code"] for u in game_catalog.get_catalog()["units"]]
            contracts = list(player.get("unlockedContracts") or [])
            seen = set(contracts)
            for c in unit_codes:
                if c not in seen:
                    contracts.append(c)
                    seen.add(c)
            player["unlockedContracts"] = contracts
        elif action == "deprogress_map":
            campaign = world.setdefault("campaign", {}).setdefault("active", {})
            if campaign:
                last_map = sorted(campaign.keys())[-1]
                entry = campaign.get(last_map) or {}
                status = int(entry.get("status") or 0)
                island = (status & 4293918720) >> 20
                if island <= 0:
                    del campaign[last_map]
                else:
                    entry["status"] = (status & 1048575) | ((island - 1) << 20)
                    campaign[last_map] = entry
        else:
            if data.get("worldName"):
                wname = str(data["worldName"]).strip()[:auth_engine.MAX_ISLAND_NAME_LENGTH]
                ui["worldName"] = wname
                acc.island_name = wname
            if data.get("titanName"):
                ui["titanName"] = str(data["titanName"]).strip()[:40]
            if data.get("level") not in (None, ""):
                lv = max(1, min(150, int(data["level"])))
                player["level"] = lv
                if data.get("sync_xp", True):
                    lv_meta = game_catalog.get_catalog()["levels"].get(str(lv))
                    if lv_meta:
                        player["xp"] = lv_meta["xp"]
                        player["energyMax"] = lv_meta["energyMax"]
                        player["energy"] = lv_meta["energyMax"]
                        res["energy"] = lv_meta["energyMax"]
            for pfield in ("xp", "cash", "energy", "energyMax", "playerResourceType"):
                if data.get(pfield) not in (None, ""):
                    player[pfield] = int(data[pfield])
            if data.get("energy") not in (None, ""):
                res["energy"] = int(data["energy"])
            for rfield in ("coins", "wood", "oil", "aluminum", "copper", "gold", "iron", "uranium"):
                if data.get(rfield) not in (None, ""):
                    res[rfield] = int(data[rfield])
            if data.get("randSeedW") not in (None, ""):
                world["randSeedW"] = int(data["randSeedW"])
            if data.get("randSeedZ") not in (None, ""):
                world["randSeedZ"] = int(data["randSeedZ"])

        save["saved"] = str(save.get("saved", "")) + "edit"
        store_session(save)
        db.session.commit()
        return _json_response({"ok": True})

    @admin_app.route("/admin/save/inventory", methods=["POST"])
    def admin_save_inventory():
        data = request.get_json(silent=True) or {}
        acc, save, err = _resolve_target_save(data.get("account_id"))
        if err:
            return err
        player = save["user_object"].setdefault("userInfo", {}).setdefault("player", {})
        inv = player.setdefault("inventory", {}).setdefault("items", {})
        action = (data.get("action") or "set").strip().lower()
        code = (data.get("code") or "").strip()

        if action == "clear_zero":
            for k in [k for k, v in inv.items() if int(v or 0) <= 0]:
                del inv[k]
        elif not code:
            return _json_response({"error": "Item code required"}, 400)
        elif action == "remove":
            inv.pop(code, None)
        elif action == "add":
            qty = int(data.get("qty") or 1)
            new_qty = int(inv.get(code, 0)) + qty
            if new_qty <= 0:
                inv.pop(code, None)
            else:
                inv[code] = new_qty
        elif action == "set":
            qty = int(data.get("qty") or 0)
            if qty <= 0:
                inv.pop(code, None)
            else:
                inv[code] = qty
        else:
            return _json_response({"error": "Invalid inventory action"}, 400)

        save["saved"] = str(save.get("saved", "")) + "inv"
        store_session(save)
        return _json_response({"ok": True, "inventory": _enriched_inventory(player)})

    @admin_app.route("/admin/save/collect-to-inventory", methods=["POST"])
    def admin_save_collect_to_inventory():
        import game_settings

        data = request.get_json(silent=True) or {}
        acc, save, err = _resolve_target_save(data.get("account_id"))
        if err:
            return err
        scope = (data.get("scope") or "all").strip().lower()
        if scope not in ("troops", "buildings", "all"):
            return _json_response({"error": "Invalid scope (use troops, buildings, or all)"}, 400)

        ui = save["user_object"].setdefault("userInfo", {})
        player = ui.setdefault("player", {})
        world = ui.setdefault("world", {})
        inv = player.setdefault("inventory", {}).setdefault("items", {})
        objs = world.get("objects") or []

        def _classify(obj):
            item = game_settings._ITEMS_BY_NAME.get(obj.get("itemName"))
            if not item or not item.get("-code"):
                return None, None
            code = item["-code"]
            itype = item.get("-type", "")
            sub = item.get("-subtype", "")
            if code == "C01" or sub in ("plant", "rock", "prop", "hook") or itype in ("Baddie", "npc", "villain"):
                return None, None
            if item.get("-unitClass"):
                return "troops", code
            if itype == "building" or (itype == "Buildable" and sub not in ("plant", "rock", "prop", "hook")):
                if str(item.get("-storable", "true")).lower() == "false":
                    return None, None
                return "buildings", code
            return None, None

        _backup_save(save, f"collect {scope} to inventory")
        kept = []
        collected = 0
        for obj in objs:
            kind, code = _classify(obj)
            if kind and (scope == "all" or scope == kind):
                inv[code] = int(inv.get(code, 0)) + 1
                collected += 1
            else:
                kept.append(obj)

        world["objects"] = kept
        save["saved"] = str(save.get("saved", "")) + "collect"
        store_session(save)
        return _json_response({
            "ok": True,
            "collected_count": collected,
            "remaining_objects": len(kept),
            "inventory": _enriched_inventory(player),
        })

    @admin_app.route("/admin/save/units", methods=["POST"])
    def admin_save_units():
        data = request.get_json(silent=True) or {}
        acc, save, err = _resolve_target_save(data.get("account_id"))
        if err:
            return err
        ui = save["user_object"].setdefault("userInfo", {})
        player = ui.setdefault("player", {})
        world = ui.setdefault("world", {})
        research = world.setdefault("research", {})
        mode = (data.get("mode") or "set_level").strip().lower()

        if mode == "set_level":
            unit_code = (data.get("unit_code") or "").strip()
            res = game_catalog.set_unit_level(save, unit_code, int(data.get("level") or 0))
            if res is None:
                return _json_response({"error": f"Unknown unit code: {unit_code}"}, 404)
        elif mode == "toggle_upgrade":
            unit_code = (data.get("unit_code") or "").strip()
            up_code = (data.get("upgrade_code") or "").strip()
            unit_info = next((u for u in game_catalog.get_catalog()["units"] if u["code"] == unit_code), None)
            if unit_info is None or up_code not in unit_info["upgrades"]:
                return _json_response({"error": "Invalid unit or upgrade code"}, 400)
            cur = list(research.get(unit_code) or [])
            enable = data.get("enabled")
            if enable is None:
                enable = up_code not in cur
            if enable:
                if up_code not in cur:
                    cur.append(up_code)
                order = {c: idx for idx, c in enumerate(unit_info["upgrades"])}
                research[unit_code] = sorted(cur, key=lambda c: order.get(c, 999))
            else:
                cur = [c for c in cur if c != up_code]
                if cur:
                    research[unit_code] = cur
                else:
                    research.pop(unit_code, None)
        elif mode == "unlock_unit":
            unit_code = (data.get("unit_code") or "").strip()
            for field in ("unlockedContracts", "unlockedUnits"):
                lst = list(player.get(field) or [])
                if unit_code and unit_code not in lst:
                    lst.append(unit_code)
                player[field] = lst
        elif mode == "bulk":
            scope = (data.get("scope") or "owned").strip().lower()
            action = (data.get("action") or "max").strip().lower()
            target_codes = (
                _collect_owned_unit_codes(save)
                if scope == "owned"
                else {u["code"] for u in game_catalog.get_catalog()["units"]}
            )
            units_by_code = {u["code"]: u for u in game_catalog.get_catalog()["units"]}
            for ucode in target_codes:
                uinfo = units_by_code.get(ucode)
                if not uinfo or not uinfo["upgrades"]:
                    continue
                if action == "reset":
                    research.pop(ucode, None)
                elif action == "max":
                    research[ucode] = list(uinfo["upgrades"])
                elif action == "level":
                    game_catalog.set_unit_level(save, ucode, int(data.get("level") or 0))
        else:
            return _json_response({"error": "Invalid unit edit mode"}, 400)

        save["saved"] = str(save.get("saved", "")) + "unit"
        store_session(save)
        return _json_response({"ok": True, "research": world.get("research") or {}})

    @admin_app.route("/admin/save/quests", methods=["POST"])
    def admin_save_quests():
        data = request.get_json(silent=True) or {}
        acc, save, err = _resolve_target_save(data.get("account_id"))
        if err:
            return err
        qcode = (data.get("quest_code") or "").strip()
        action = (data.get("action") or "").strip().lower()
        qdef = quest_engine.lookup_quest(qcode)
        if not qcode or qdef is None:
            return _json_response({"error": f"Unknown quest: {qcode}"}, 404)

        quests = save.setdefault("quests", [])
        _backup_save(save, f"quest {action} {qcode}")
        tasks = quest_engine.get_tasks(qdef)
        if action == "unlock":
            if not any(e.get("name") == qcode for e in quests):
                quests.insert(0, {
                    "name": qcode,
                    "complete": False,
                    "expired": False,
                    "progress": [0] * len(tasks),
                    "completedTasks": 0,
                })
        elif action == "complete":
            totals = [int(t.get("_total") or 1) for t in tasks]
            mask = (1 << len(tasks)) - 1
            entry = next((e for e in quests if e.get("name") == qcode), None)
            if entry is None:
                quests.insert(0, {
                    "name": qcode,
                    "complete": True,
                    "expired": False,
                    "progress": totals,
                    "completedTasks": mask,
                })
            else:
                entry["complete"] = True
                entry["progress"] = totals
                entry["completedTasks"] = mask
            done = save["user_object"].setdefault("completedQuests", [])
            if qcode not in done:
                done.append(qcode)
        elif action == "remove":
            save["quests"] = [e for e in quests if e.get("name") != qcode]
        else:
            return _json_response({"error": "Invalid quest action"}, 400)

        save["saved"] = str(save.get("saved", "")) + "quest"
        store_session(save)
        return _json_response({"ok": True, "quests": _quest_buckets(save)})

    # --- Cluster & Ops routes ------------------------------------------------

    @admin_app.route("/admin/shutdown", methods=["POST"])
    def admin_shutdown():
        data = request.get_json(silent=True) or {}
        secs = max(5, min(600, int(data.get("seconds") or 30)))
        acc = _current_account()
        target = datetime.now().timestamp() + secs
        auth_engine.set_shutdown_at(target, updated_by=acc.username if acc else "admin")
        return _json_response({"ok": True, "shutdown_in": secs})

    @admin_app.route("/admin/shutdown/cancel", methods=["POST"])
    def admin_shutdown_cancel():
        acc = _current_account()
        auth_engine.set_shutdown_at(None, updated_by=acc.username if acc else "admin")
        return _json_response({"ok": True})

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
                return _json_response({"error": "Broadcast message empty"}, 400)
            msg = auth_engine.ChatMessage(
                account_id=acc.id,
                sender_name="SYSTEM",
                sender_role="admin",
                message=f"[ANNOUNCEMENT] {note[:280]}",
            )
            db.session.add(msg)
            db.session.commit()
            return _json_response({"ok": True, "broadcast": True})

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
            return _json_response({"error": "Specify at least one reward"}, 400)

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
        return _json_response({"ok": True, "drop_id": drop.id})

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
        return _json_response({"tickets": [_serialize_ticket(t) for t in rows]})

    @admin_app.route("/admin/tickets/<int:ticket_id>/reply", methods=["POST"])
    def admin_ticket_reply(ticket_id):
        t = db.session.get(auth_engine.SupportTicket, ticket_id)
        if t is None:
            return _json_response({"error": "Ticket not found"}, 404)
        data = request.get_json(silent=True) or {}
        reply = (data.get("reply") or "").strip()[:2000]
        status = (data.get("status") or ("replied" if reply else "closed")).strip().lower()
        if status not in ("open", "replied", "closed"):
            return _json_response({"error": "Invalid status"}, 400)
        if reply:
            t.admin_reply = reply
        t.status = status
        db.session.commit()
        return _json_response({"ok": True, "ticket": _serialize_ticket(t)})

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

        return _json_response({
            "users": rows,
            "total": total,
            "page": page,
            "per_page": per_page,
            "pages": pages,
        })

    @admin_app.route("/admin/users/<int:account_id>/inspect.json")
    def admin_user_inspect(account_id):
        acc = db.session.get(auth_engine.Account, account_id)
        if acc is None:
            return _json_response({"error": "User not found"}, 404)
        save = get_save_by_session_id(acc.session_id)
        if save is None:
            return _json_response({"error": "User has no save yet"}, 404)
        uo = save["user_object"]
        ui = uo.get("userInfo", {})
        player = ui.get("player", {})
        world = ui.get("world", {})
        quests = save.get("quests") or []
        return _json_response({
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
        })

    @admin_app.route("/admin/users/<int:account_id>/suspend", methods=["POST"])
    def admin_user_suspend(account_id):
        acc = db.session.get(auth_engine.Account, account_id)
        if acc is None:
            return _json_response({"error": "User not found"}, 404)
        data = request.get_json(silent=True) or {}
        if "suspended" in data:
            acc.is_suspended = bool(data["suspended"])
        else:
            acc.is_suspended = not bool(acc.is_suspended)
        db.session.commit()
        return _json_response({"ok": True, "is_suspended": acc.is_suspended})

    @admin_app.route("/admin/users/<int:account_id>/role", methods=["POST"])
    def admin_user_role(account_id):
        acc = db.session.get(auth_engine.Account, account_id)
        if acc is None:
            return _json_response({"error": "User not found"}, 404)
        data = request.get_json(silent=True) or {}
        new_role = (data.get("role") or "").strip().lower()
        if new_role not in ("admin", "player"):
            return _json_response({"error": "Invalid role"}, 400)
        me = _current_account()
        if me is not None and me.id == acc.id and new_role != "admin":
            return _json_response({"error": "Cannot demote yourself"}, 400)
        acc.role = new_role
        db.session.commit()
        return _json_response({"ok": True, "role": acc.role})

    @admin_app.route("/admin/users/<int:account_id>/edit", methods=["POST"])
    def admin_user_edit(account_id):
        acc = db.session.get(auth_engine.Account, account_id)
        if acc is None:
            return _json_response({"error": "User not found"}, 404)
        data = request.get_json(silent=True) or {}
        island_name = (data.get("island_name") or "").strip()
        new_password = data.get("password") or ""

        if island_name:
            acc.island_name = island_name[:auth_engine.MAX_ISLAND_NAME_LENGTH]
        if new_password:
            if len(new_password) < auth_engine.MIN_PASSWORD_LENGTH:
                return _json_response({"error": f"Password min {auth_engine.MIN_PASSWORD_LENGTH} chars"}, 400)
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
        return _json_response({"ok": True})

    @admin_app.route("/admin/users/<int:account_id>/gift", methods=["POST"])
    def admin_user_gift(account_id):
        acc = db.session.get(auth_engine.Account, account_id)
        if acc is None:
            return _json_response({"error": "User not found"}, 404)
        save = get_save_by_session_id(acc.session_id)
        if save is None:
            return _json_response({"error": "User has no save yet (must open game once first)"}, 400)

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
        return _json_response({"ok": True})

    @admin_app.route("/admin/users/<int:account_id>/delete", methods=["POST"])
    def admin_user_delete(account_id):
        acc = db.session.get(auth_engine.Account, account_id)
        if acc is None:
            return _json_response({"error": "User not found"}, 404)
        sid = acc.session_id
        db.session.delete(acc)
        if sid:
            sess_model = admin_app.session_interface.sql_session_model
            rec = sess_model.query.filter_by(session_id=sid).first()
            if rec is not None:
                db.session.delete(rec)
        db.session.commit()
        return _json_response({"ok": True})

    @admin_app.route("/admin/bots.json", methods=["GET"])
    def admin_bots_json():
        return _json_response(bot_engine.get_bots_status())

    @admin_app.route("/admin/bots/toggle", methods=["POST"])
    def admin_bots_toggle():
        cfg = bot_engine.get_bot_config()
        cfg.enabled = not cfg.enabled
        db.session.commit()
        return _json_response({"ok": True, "enabled": cfg.enabled})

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
        return _json_response({
            "ok": True,
            "interval_seconds": cfg.interval_seconds,
            "max_bots_per_target": cfg.max_bots_per_target,
            "min_target_level": cfg.min_target_level,
        })

    @admin_app.route("/admin/bots/trigger", methods=["POST"])
    def admin_bots_trigger():
        res = bot_engine.run_bot_invasions(force=True, announce=True)
        return _json_response({"ok": True, **res})

    return admin_app


session_codec.patch_msgspec_serializer()
app = create_admin_app()


if __name__ == "__main__":
    host = os.environ.get("ADMIN_HOST", "0.0.0.0")
    port = int(os.environ.get("ADMIN_PORT", "5006"))
    debug = False
    try:
        opts, _ = getopt.getopt(sys.argv[1:], "h:p:d", ["host=", "port=", "debug"])
    except getopt.GetoptError:
        opts = []
    for o, v in opts:
        if o in ("-h", "--host"):
            host = v
        elif o in ("-p", "--port"):
            port = int(v)
        elif o in ("-d", "--debug"):
            debug = True

    app.config["ADMIN_PORT"] = port
    with app.app_context():
        configure_database_engine(db.engine)
        db.create_all()
        auth_engine.ensure_account_columns()
        auth_engine.get_server_control()
        bot_engine.ensure_bot_accounts()

    print(f"Starting Empires Admin Console on http://{host}:{port}/admin")
    app.run(host=host, port=port, debug=debug)
