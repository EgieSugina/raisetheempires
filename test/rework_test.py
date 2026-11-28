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

    # 2. Admin auth guards (unauth & non-admin blocked)
    assert admin_client.get("/healthz").status_code == 200
    assert admin_client.get("/admin/status.json").status_code == 401
    assert admin_client.get("/admin/bots.json").status_code == 401

    admin_client.set_cookie("session", "ply1")
    assert admin_client.get("/admin/status.json").status_code == 403
    assert admin_client.get("/admin/bots.json").status_code == 403

    # 3. Signed-in Admin exercises reworked APIs
    admin_client.set_cookie("session", "adm1")
    r_page = admin_client.get("/admin")
    assert r_page.status_code == 200
    assert b"Empires Ops Console" in r_page.data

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

    with admin_app.app_context():
        updated = save_engine.get_save_by_session_id("session:ply1")
        assert updated["user_object"]["userInfo"]["player"]["level"] == 15
        assert updated["user_object"]["userInfo"]["player"]["cash"] == 999
        assert updated["user_object"]["userInfo"]["world"]["resources"]["wood"] == 550
        assert updated["user_object"]["userInfo"]["player"]["inventory"]["items"]["UC25"] == 2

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
