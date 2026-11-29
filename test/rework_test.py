"""Integration & regression tests for browser optimizations, bugfixes, and separated admin service."""

import importlib.util
import json
import os
import pickle
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import auth_engine
import battle_engine
import bot_engine
import game_settings
import save_engine
import session_codec


def _load_empires_server_module():
    spec = importlib.util.spec_from_file_location("empires_server_mod", ROOT / "empires-server.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_bot_compact_endgame_layout_zero_bloat():
    for bot in bot_engine.BOT_PROFILES:
        save = bot_engine._build_bot_save(bot)
        uo = save["user_object"]
        objs = uo["userInfo"]["world"]["objects"]
        roads = uo["userInfo"]["world"]["roadData"]
        assert uo.get("bot_layout_v4") is True
        assert roads == []
        assert 40 <= len(objs) <= 95
        for o in objs:
            item = game_settings.lookup_item_by_name(o["itemName"])
            assert item.get("-type") not in ("decoration", "plant", "rock", "prop")


def test_game_settings_o1_index_and_expansion_bounds():
    item = game_settings.lookup_item_by_code("U01")
    assert game_settings.lookup_item_by_name(item["-name"])["-code"] == "U01"

    mod = _load_empires_server_module()
    with mod.app.test_request_context():
        mod.session["user_object"] = {"userInfo": {"player": {"expansions": {"data": [0, 0]}}}}
        game_settings.unlock_expansion(500)
        assert len(mod.session["user_object"]["userInfo"]["player"]["expansions"]["data"]) >= 16


def test_session_codec_msgpack_and_pickle_fallback():
    ctx = battle_engine.BattleContext(map_name="C005", island="i1", replaying=True)
    raw = session_codec.encode_session_dict(None, {"user_object": {"ok": 1}, "battle": [ctx]})
    decoded = session_codec.decode_session_bytes(None, raw)
    assert isinstance(decoded["battle"][0], battle_engine.BattleContext)
    assert decoded["battle"][0].map_name == "C005"

    legacy_raw = pickle.dumps({"user_object": {"ok": 2}, "battle": [ctx]})
    decoded_legacy = session_codec.decode_session_bytes(None, legacy_raw)
    assert isinstance(decoded_legacy["battle"][0], battle_engine.BattleContext)
    assert decoded_legacy["user_object"]["ok"] == 2


def test_game_handlers_bugfixes_and_activated_features():
    mod = _load_empires_server_module()
    with mod.app.test_request_context():
        mod.session["user_object"] = {
            "unlockedResource": {},
            "pvp": {"immunity": [], "invaders": {"pve": {"quest": True}}},
            "userInfo": {
                "worldName": "TestIsle",
                "titanName": "Titan",
                "player": {
                    "uid": 1001,
                    "level": 10,
                    "xp": 1000,
                    "cash": 500,
                    "energy": 40,
                    "energyMax": 100,
                    "inventory": {"items": {"N01": 1}},
                    "starredQuests": [],
                    "seenQuests": [],
                    "tags": {},
                },
                "world": {
                    "campaign": {"current": "camp001"},
                    "resources": {
                        "coins": 5000, "energy": 40, "oil": 100, "wood": 100,
                        "aluminum": 10, "copper": 10, "gold": 10, "iron": 10, "uranium": 10,
                    },
                    "resourceOrder": ["aluminum", "copper", "gold", "iron", "uranium"],
                    "objects": [],
                },
            },
        }
        mod.session["quests"] = []
        mod.session["population"] = 5

        # Energy refill cash subtraction order + resources sync
        mod.purchase_energy_refill_response({})
        player = mod.session["user_object"]["userInfo"]["player"]
        res = mod.session["user_object"]["userInfo"]["world"]["resources"]
        assert player["energy"] == 100
        assert res["energy"] == 100
        assert player["cash"] == 440

        # use_item_response removes depleted item & ignores missing cleanly
        mod.use_item_response("N01")
        assert "N01" not in player["inventory"]["items"]
        mod.use_item_response("MISSING_ITEM")

        # buy_item respects amount (>1)
        meta = {"newPVE": 0}
        mod.buy_item(meta, "N01", 3)
        assert player["inventory"]["items"]["N01"] == 3

        # Activated state handlers
        mod.immunity_response([{"hours": 12}], extend=False)
        assert len(mod.session["user_object"]["pvp"]["immunity"]) == 1
        mod.set_titan_name_response(["MechaTitan"])
        assert mod.session["user_object"]["userInfo"]["titanName"] == "MechaTitan"
        mod.fav_quest_response(["Q101", True])
        assert "Q101" in player["starredQuests"]
        mod.seen_quest_notification_response(["Q101"])
        assert "Q101" in player["seenQuests"]
        mod.set_current_campaign_response(["camp002"])
        assert mod.session["user_object"]["userInfo"]["world"]["campaign"]["current"] == "camp002"
        mod.start_mayhem_response(["ev1"])
        assert len(player["m_mayhemEvents"]) == 1
        mod.stop_mayhem_response()
        assert player["m_mayhemEvents"] == []
        mod.unlock_resource_response(["uranium", 5])
        assert mod.session["user_object"]["unlockedResource"]["uranium"] == 5


def test_separated_admin_service_and_game_isolation(tmp_path):
    db_file = tmp_path / "shared_test.db"
    os.environ["DATABASE_URL"] = f"sqlite:///{db_file}"
    os.environ.pop("ADMIN_SERVICE_URL", None)

    import admin_server
    game_mod = _load_empires_server_module()

    admin_app = admin_server.app
    admin_app.config["TESTING"] = True

    game_mod.app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{db_file}"
    game_mod.app.config["TESTING"] = True
    if "sqlalchemy" not in game_mod.app.extensions:
        save_engine.db.init_app(game_mod.app)
    game_mod.app.session_interface = game_mod.AssetSkippingSessionInterface(admin_app.session_interface.inner)

    with game_mod.app.app_context():
        save_engine.db.create_all()
        auth_engine.ensure_account_columns()
        auth_engine.get_server_control()
        bot_engine.ensure_bot_accounts()

    with admin_app.app_context():
        # Create admin + regular player accounts with sessions
        admin_acc = auth_engine.Account(username="bossadmin", island_name="HQ", role="admin", session_id="session:adm1")
        admin_acc.set_password("secret123")
        player_acc = auth_engine.Account(username="pilotone", island_name="SoloIsle", role="player", session_id="session:ply1")
        player_acc.set_password("secret123")
        save_engine.db.session.add_all([admin_acc, player_acc])
        save_engine.db.session.commit()
        admin_id = admin_acc.id

        sess_model = admin_app.session_interface.sql_session_model
        sample_save = {
            "user_object": {
                "pvp": {"invaders": {"pve": {"quest": True}}, "immunity": []},
                "userInfo": {
                    "worldName": "SoloIsle",
                    "titanName": "Titan",
                    "player": {"uid": 555, "level": 7, "xp": 700, "cash": 500, "energy": 80, "energyMax": 100, "inventory": {"items": {}}},
                    "world": {"objects": [{"id": 1, "itemName": "Parliament"}], "roadData": [], "resources": {"coins": 1000, "wood": 50, "oil": 20, "iron": 10, "energy": 80}},
                },
            },
            "quests": [],
            "population": 12,
            "account_id": player_acc.id,
        }
        adm_save = {
            "account_id": admin_acc.id,
            "user_object": sample_save["user_object"],
            "quests": [],
            "population": 10,
        }
        save_engine.db.session.add(sess_model(session_id="session:ply1", data=session_codec.encode_session_dict(None, sample_save), expiry=datetime(2099, 1, 1)))
        save_engine.db.session.add(sess_model(session_id="session:adm1", data=session_codec.encode_session_dict(None, adm_save), expiry=datetime(2099, 1, 1)))
        save_engine.db.session.commit()

    game_client = game_mod.app.test_client()
    admin_client = admin_app.test_client()

    # 1. Game server health & isolation checks
    assert game_client.get("/healthz").status_code == 200
    r_hud = game_client.get("/api/status.json")
    assert r_hud.status_code == 200
    assert "Set-Cookie" not in r_hud.headers  # Read-only poll skips save rewrite!
    assert game_client.get("/admin").status_code == 302  # Unauthenticated -> /login.html
    assert game_client.get("/admin/bots.json").status_code == 401
    game_client.set_cookie("session", "adm1")
    assert game_client.get("/admin").status_code == 503
    assert game_client.get("/admin/bots.json").status_code == 503

    # 2. Admin auth guards (unauth, non-admin, suspended admin blocked)
    assert admin_client.get("/healthz").status_code == 200
    assert admin_client.get("/admin/status.json").status_code == 401
    assert admin_client.get("/admin/bots.json").status_code == 401
    assert admin_client.get("/admin/catalog.json").status_code == 401
    assert admin_client.get("/admin/icon/item/UM14.png").status_code == 401
    assert admin_client.get("/admin/save/inspect.json").status_code == 401
    game_client.delete_cookie("session")
    r_unauth_se = game_client.get("/save-editor")
    assert r_unauth_se.status_code == 302
    assert "/login.html" in r_unauth_se.headers.get("Location", "")

    admin_client.set_cookie("session", "ply1")
    game_client.set_cookie("session", "ply1")
    assert admin_client.get("/admin").status_code == 403
    assert admin_client.get("/admin/status.json").status_code == 403
    assert admin_client.get("/admin/bots.json").status_code == 403
    assert admin_client.get("/admin/catalog.json").status_code == 403
    assert admin_client.get("/admin/icon/item/UM14.png").status_code == 403
    assert admin_client.get("/admin/save/inspect.json").status_code == 403
    assert admin_client.post("/admin/save/inventory", json={"action": "add", "code": "UM14", "qty": 1}).status_code == 403
    assert admin_client.post("/admin/save/units", json={"mode": "set_level", "unit_code": "UM14", "level": 6}).status_code == 403
    assert game_client.get("/save-editor").status_code == 403
    assert game_client.get("/gazillionaire").status_code == 403

    # 3. Signed-in Admin exercises unified Admin + Save + Inventory + Unit APIs
    game_client.set_cookie("session", "adm1")
    r_redir = game_client.get("/save-editor")
    assert r_redir.status_code == 302
    assert "/admin?tab=save-editor" in r_redir.headers.get("Location", "")

    admin_client.set_cookie("session", "adm1")
    r_page = admin_client.get("/admin")
    assert r_page.status_code == 200
    assert b"Empires Admin &amp; Save Console" in r_page.data
    assert "no-store" in r_page.headers.get("Cache-Control", "")

    # In-game catalog + PNG icon endpoints
    r_cat = admin_client.get("/admin/catalog.json")
    assert r_cat.status_code == 200
    cat_data = json.loads(r_cat.data)
    assert any(u["code"] == "UM14" and len(u["upgrades"]) == 6 for u in cat_data["units"])
    assert "XD06" in cat_data["upgrades"]

    for icon_path in (
        "/admin/icon/item/UM14.png",
        "/admin/icon/item/N13.png",
        "/admin/icon/item/XD06.png",
        "/admin/icon/class/tank.png",
        "/admin/icon/resource/coins.png",
    ):
        r_ico = admin_client.get(icon_path)
        assert r_ico.status_code == 200
        assert r_ico.data[:4] == b"\x89PNG"
        assert "private" in r_ico.headers.get("Cache-Control", "")

    r_users = admin_client.get("/admin/users.json?q=pilot&page=1")
    assert r_users.status_code == 200
    users_data = json.loads(r_users.data)
    assert users_data["total"] == 1
    assert users_data["users"][0]["username"] == "pilotone"
    target_id = users_data["users"][0]["id"]

    r_ins = admin_client.get(f"/admin/users/{target_id}/inspect.json")
    assert r_ins.status_code == 200
    assert json.loads(r_ins.data)["object_count"] == 1

    assert admin_client.post(f"/admin/users/{target_id}/edit", json={"level": 15, "cash": 999}).status_code == 200
    assert admin_client.post(f"/admin/users/{target_id}/gift", json={"wood": 500, "item_code": "UC25", "item_count": 2}).status_code == 200

    # Inventory edit: add / set / remove + verify enriched metadata
    r_inv1 = admin_client.post("/admin/save/inventory", json={"account_id": target_id, "action": "add", "code": "UM14", "qty": 3})
    assert r_inv1.status_code == 200
    assert any(it["code"] == "UM14" and it["qty"] == 3 for it in json.loads(r_inv1.data)["inventory"])
    assert admin_client.post("/admin/save/inventory", json={"account_id": target_id, "action": "set", "code": "N13", "qty": 12}).status_code == 200
    assert admin_client.post("/admin/save/inventory", json={"account_id": target_id, "action": "remove", "code": "UC25"}).status_code == 200

    # Unit level & upgrade edit + bulk owned max
    r_u1 = admin_client.post("/admin/save/units", json={"account_id": target_id, "mode": "set_level", "unit_code": "UM14", "level": 4})
    assert r_u1.status_code == 200
    assert len(json.loads(r_u1.data)["research"]["UM14"]) == 4

    r_u2 = admin_client.post("/admin/save/units", json={"account_id": target_id, "mode": "toggle_upgrade", "unit_code": "UM14", "upgrade_code": "XR06", "enabled": True})
    assert r_u2.status_code == 200
    assert "XR06" in json.loads(r_u2.data)["research"]["UM14"]

    r_u3 = admin_client.post("/admin/save/units", json={"account_id": target_id, "mode": "bulk", "scope": "owned", "action": "max"})
    assert r_u3.status_code == 200
    assert len(json.loads(r_u3.data)["research"]["UM14"]) == 6

    # Patch level with XP sync & verify self-save edit isn't overwritten by session save
    assert admin_client.post("/admin/save/patch", json={"account_id": target_id, "level": 20, "sync_xp": True}).status_code == 200
    assert admin_client.post("/admin/save/inventory", json={"action": "add", "code": "N13", "qty": 7}).status_code == 200

    with admin_app.app_context():
        updated = save_engine.get_save_by_session_id("session:ply1")
        assert updated["user_object"]["userInfo"]["player"]["level"] == 20
        assert updated["user_object"]["userInfo"]["player"]["xp"] > 700
        assert updated["user_object"]["userInfo"]["player"]["cash"] == 999
        assert updated["user_object"]["userInfo"]["world"]["resources"]["wood"] == 550
        inv_map = updated["user_object"]["userInfo"]["player"]["inventory"]["items"]
        assert inv_map["UM14"] == 3
        assert inv_map["N13"] == 12
        assert "UC25" not in inv_map
        assert len(updated["user_object"]["userInfo"]["world"]["research"]["UM14"]) == 6

        self_saved = save_engine.get_save_by_session_id("session:adm1")
        assert self_saved["user_object"]["userInfo"]["player"]["inventory"]["items"]["N13"] == 7

        # Suspended admin must also lose admin panel access immediately
        adm_row = save_engine.db.session.get(auth_engine.Account, admin_id)
        adm_row.is_suspended = True
        save_engine.db.session.commit()
    assert admin_client.get("/admin/status.json").status_code == 403
    with admin_app.app_context():
        adm_row = save_engine.db.session.get(auth_engine.Account, admin_id)
        adm_row.is_suspended = False
        save_engine.db.session.commit()

    # 4. Bot endpoints & layout v4 status
    r_bots = admin_client.get("/admin/bots.json")
    assert r_bots.status_code == 200
    bots_data = json.loads(r_bots.data)
    assert len(bots_data["bots"]) == 5
    assert all(b["layout_version"] == "v4" for b in bots_data["bots"])

    # 5. Cross-pod DB Shutdown Sync (Admin -> Game HUD)
    assert admin_client.post("/admin/shutdown", json={"seconds": 45}).status_code == 200
    game_mod._shutdown_cache_ts = 0.0
    hud_after = json.loads(game_client.get("/api/status.json").data)
    assert 35 <= hud_after["shutdown_in"] <= 46

    assert admin_client.post("/admin/shutdown/cancel", json={}).status_code == 200
    game_mod._shutdown_cache_ts = 0.0
    assert json.loads(game_client.get("/api/status.json").data)["shutdown_in"] is None


def test_ally_consumable_healing_all_prng_sync(monkeypatch):
    """Reproduce Sunda Empire N13 BuffHealth desync: 1 damaged unit must not burn an extra PRNG roll."""
    monkeypatch.setattr(battle_engine, "report_battle_log", lambda *a: None)
    mod = _load_empires_server_module()
    with mod.app.test_request_context():
        mod.session["quests"] = []
        mod.session["battle_status"] = {}
        mod.session["fleets"] = {
            "fleet18_1001": {0: "UM14,850,0,0,0", 1: "UM14,850,0,0,0"},
            "fleet19_1001": {"pU72": 4},
        }
        mod.session["user_object"] = {
            "neighbors": [{"uid": 900005, "level": 40}],
            "pvp": {"immunity": [], "invaders": {"pve": {"quest": True}}},
            "userInfo": {
                "worldName": "Sunda Empire",
                "player": {"uid": 1001, "level": 12, "xp": 700, "cash": 500, "energy": 90, "energyMax": 105, "lastEnergyCheck": 9999999999, "tutorialProgress": "", "inventory": {"items": {}}},
                "world": {
                    "randSeedW": 794709172,
                    "randSeedZ": 1110711350,
                    "rewardRandSeedW": 1,
                    "rewardRandSeedZ": 2,
                    "research": {},
                    "campaign": {"current": "camp001", "active": {"C005": {"status": 0, "fleets": []}}, "mastery": {}},
                    "resources": {"coins": 1000, "energy": 90, "oil": 100, "wood": 100, "aluminum": 0, "copper": 0, "gold": 0, "iron": 0, "uranium": 0},
                    "resourceOrder": ["aluminum", "copper", "gold", "iron", "uranium"],
                },
            },
        }
        # 1 damaged unit (773 < 850) + 1 full-HP unit (850 == 850) -> AS3 leaves seed at (353460126, 267007066)
        mod.session["battle"] = ([773, 850], [9, 25, 25, 30], [], battle_engine.BattleContext())
        battle_engine.assign_consumable_response({"code": "A0A", "name": "900005", "fleet": "fleet19_1001", "map": "C005"})
        world = mod.session["user_object"]["userInfo"]["world"]
        assert (world["randSeedW"], world["randSeedZ"]) == (353460126, 267007066)
        assert mod.session["battle"][0] == [823, 850]

        # When 2 units are damaged, AS3 DOES roll once more -> advances beyond (353460126, 267007066)
        world["randSeedW"], world["randSeedZ"] = 794709172, 1110711350
        mod.session["battle"] = ([773, 800], [9, 25, 25, 30], [], battle_engine.BattleContext())
        battle_engine.assign_consumable_response({"code": "A0A", "name": "900005", "fleet": "fleet19_1001", "map": "C005"})
        assert (world["randSeedW"], world["randSeedZ"]) != (353460126, 267007066)
        assert mod.session["battle"][0] == [823, 850]


def test_out_of_session_save_backups_and_migration(tmp_path):
    """Backups live in save_backups table, migrate from legacy nested blobs, and restore cleanly."""
    db_file = tmp_path / "backup_test.db"
    os.environ["DATABASE_URL"] = f"sqlite:///{db_file}"

    import admin_server
    admin_app = admin_server.app
    admin_app.config["TESTING"] = True

    with admin_app.app_context():
        save_engine.db.create_all()
        auth_engine.ensure_account_columns()
        adm = auth_engine.Account(username="bkadmin", island_name="BKIsle", role="admin", session_id="session:bk1")
        adm.set_password("secret123")
        save_engine.db.session.add(adm)
        save_engine.db.session.commit()

        legacy_save = {
            "account_id": adm.id,
            "user_object": {
                "userInfo": {
                    "worldName": "BKIsle",
                    "player": {"uid": 42, "level": 10, "xp": 1000, "cash": 500, "playerResourceType": 3, "socialXpGood": 0, "socialLevelGood": 1, "socialXpBad": 0, "socialLevelBad": 1, "inventory": {"items": {}}},
                    "world": {"resources": {"coins": 2000}, "objects": []},
                }
            },
            "quests": [],
            "backup": {
                "user_object": {
                    "userInfo": {
                        "worldName": "BKIsle",
                        "player": {"uid": 42, "level": 5, "xp": 250, "cash": 100, "playerResourceType": 3, "socialXpGood": 0, "socialLevelGood": 1, "socialXpBad": 0, "socialLevelBad": 1, "inventory": {"items": {}}},
                        "world": {"resources": {"coins": 500}, "objects": []},
                    }
                },
                "quests": [],
                "message": "before lv10",
            },
        }
        sess_model = admin_app.session_interface.sql_session_model
        save_engine.db.session.add(
            sess_model(session_id="session:bk1", data=session_codec.encode_session_dict(None, legacy_save), expiry=datetime(2099, 1, 1))
        )
        save_engine.db.session.commit()

        migrated = save_engine.migrate_all_session_backups(sess_model)
        assert migrated == 1
        slim = save_engine.get_save_by_session_id("session:bk1")
        assert "backup" not in slim
        rows = save_engine.list_save_backups("session:bk1")
        assert len(rows) == 1
        assert rows[0].message == "before lv10"

    client = admin_app.test_client()
    client.set_cookie("session", "bk1")
    ins = json.loads(client.get("/admin/save/inspect.json").data)
    assert len(ins["backups"]) == 1

    # Patch cash -> creates another SaveBackup, then restore the legacy level-5 backup
    assert client.post("/admin/save/patch", json={"cash": 9999}).status_code == 200
    ins2 = json.loads(client.get("/admin/save/inspect.json").data)
    assert len(ins2["backups"]) == 2
    legacy_bk_id = ins["backups"][0]["id"]
    assert client.post("/admin/save/restore", json={"backup_id": legacy_bk_id}).status_code == 200

    with admin_app.app_context():
        restored = save_engine.get_save_by_session_id("session:bk1")
        assert "backup" not in restored
        assert restored["user_object"]["userInfo"]["player"]["level"] == 5
        assert restored["user_object"]["userInfo"]["player"]["cash"] == 100


def test_progress_upgrades_handles_items_without_unit_class():
    """Mech/special research entries lacking -unitClass must not crash countUpgrades quests."""
    import quest_engine
    mod = _load_empires_server_module()
    with mod.app.test_request_context():
        mod.session["user_object"] = {
            "userInfo": {
                "world": {
                    # MP01 is a mechpart without -unitClass; U01 is antitank infantry
                    "research": {"MP01": ["TD01"], "U01": ["XD01", "XA01"]},
                }
            }
        }
        extra = {}
        changed = quest_engine.progress_upgrades({"_unitClass": "antitank"}, "5", extra, 0)
        assert changed is True
        assert extra["total"] == 2


def test_collect_objects_to_inventory(tmp_path):
    """Admin can collect placed troops, buildings, or all storable objects into inventory safely."""
    db_file = tmp_path / "collect_test.db"
    os.environ["DATABASE_URL"] = f"sqlite:///{db_file}"

    import admin_server
    admin_app = admin_server.app
    admin_app.config["TESTING"] = True

    town_hall_name = game_settings.lookup_item_by_code("C01")["-name"]
    house_name = game_settings.lookup_item_by_code("R01")["-name"]
    troop_name = game_settings.lookup_item_by_code("U01")["-name"]

    with admin_app.app_context():
        save_engine.db.create_all()
        auth_engine.ensure_account_columns()
        adm = auth_engine.Account(username="coladm", island_name="ColIsle", role="admin", session_id="session:col1")
        adm.set_password("secret123")
        save_engine.db.session.add(adm)
        save_engine.db.session.commit()

        save = {
            "account_id": adm.id,
            "user_object": {
                "userInfo": {
                    "worldName": "ColIsle",
                    "player": {"uid": 99, "level": 10, "xp": 1000, "cash": 500, "playerResourceType": 3, "socialXpGood": 0, "socialLevelGood": 1, "socialXpBad": 0, "socialLevelBad": 1, "inventory": {"items": {}}},
                    "world": {
                        "resources": {"coins": 2000},
                        "objects": [
                            {"id": 1, "itemName": town_hall_name},
                            {"id": 2, "itemName": house_name},
                            {"id": 3, "itemName": troop_name},
                            {"id": 4, "itemName": troop_name},
                        ],
                    },
                }
            },
            "quests": [],
        }
        sess_model = admin_app.session_interface.sql_session_model
        save_engine.db.session.add(
            sess_model(session_id="session:col1", data=session_codec.encode_session_dict(None, save), expiry=datetime(2099, 1, 1))
        )
        save_engine.db.session.commit()

    client = admin_app.test_client()
    client.set_cookie("session", "col1")

    # Collect troops only
    r1 = json.loads(client.post("/admin/save/collect-to-inventory", json={"scope": "troops"}).data)
    assert r1["ok"] is True
    assert r1["collected_count"] == 2
    assert r1["remaining_objects"] == 2  # Town Hall + House remain

    # Collect buildings (Town Hall C01 remains)
    r2 = json.loads(client.post("/admin/save/collect-to-inventory", json={"scope": "buildings"}).data)
    assert r2["ok"] is True
    assert r2["collected_count"] == 1
    assert r2["remaining_objects"] == 1  # Town Hall C01 stays

    with admin_app.app_context():
        final_save = save_engine.get_save_by_session_id("session:col1")
        inv = final_save["user_object"]["userInfo"]["player"]["inventory"]["items"]
        assert inv["U01"] == 2
        assert inv["R01"] == 1
        assert "C01" not in inv
