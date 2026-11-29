"""Game catalog metadata & in-game SWF/PNG icon extraction for the Admin Console."""

from functools import lru_cache
from io import BytesIO
import os
import re
import struct
import threading
import xml.etree.ElementTree as ET
import zlib

from PIL import Image

import game_settings
from quest_settings import quest_titles
from save_engine import install_path


_SETTINGS = game_settings.game_settings.get("settings", {})
_ITEMS = _SETTINGS.get("items", {}).get("item", [])
_ITEMS_BY_CODE = {e["-code"]: e for e in _ITEMS if "-code" in e}

_RESOURCE_ICONS = {
    "cash": "templates/img/epoints.png",
    "coins": "templates/img/Coins_96.png",
    "wood": "templates/img/WoodStack_01_96.png",
    "oil": "templates/img/Oil_96.png",
    "xp": "templates/img/xp.png",
    "energy": "assets/game/GeneralAssetGroup_UI.swf/Energy_48.png",
    "aluminum": "templates/img/Aluminum_60.png",
    "copper": "templates/img/Copper_60.png",
    "gold": "templates/img/Gold_60.png",
    "iron": "templates/img/Iron_60.png",
    "uranium": "templates/img/Uranium_60.png",
    "default": "templates/img/icon.png",
}

_LOC_CACHE = None
_CATALOG_CACHE = None
_UNIT_CLASSES_BY_NAME = None
_RESEARCH_TEMPLATES = None
_SWF_LOCK = threading.Lock()
_SAFE_KEY_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _asset_root():
    return os.path.join(install_path(), "assets", "sol_assets_octdict", "assets")


def _load_localization():
    global _LOC_CACHE
    if _LOC_CACHE is not None:
        return _LOC_CACHE
    loc = {}
    xml_path = os.path.join(install_path(), "assets", "29oct2012", "en_US.xml")
    if os.path.exists(xml_path):
        try:
            root = ET.parse(xml_path).getroot()
            for elem in root.findall(".//string"):
                key = elem.attrib.get("key")
                if not key:
                    continue
                orig = elem.find("original")
                txt = (orig.text if orig is not None and orig.text else elem.text) or ""
                txt = txt.strip()
                if txt:
                    loc[key] = txt
        except Exception as exc:
            print("Warning: failed to parse en_US.xml:", exc)
    _LOC_CACHE = loc
    return _LOC_CACHE


def _research_templates():
    global _RESEARCH_TEMPLATES
    if _RESEARCH_TEMPLATES is not None:
        return _RESEARCH_TEMPLATES
    out = {}
    raw_list = _SETTINGS.get("researchTemplates", {}).get("researchTemplate", [])
    if isinstance(raw_list, dict):
        raw_list = [raw_list]
    for rt in raw_list:
        code = rt.get("-code")
        ups = rt.get("upgrade") or []
        if isinstance(ups, dict):
            ups = [ups]
        if code:
            out[code] = [u["-code"] for u in ups if isinstance(u, dict) and u.get("-code")]
    _RESEARCH_TEMPLATES = out
    return out


def _unit_classes():
    global _UNIT_CLASSES_BY_NAME
    if _UNIT_CLASSES_BY_NAME is not None:
        return _UNIT_CLASSES_BY_NAME
    raw = _SETTINGS.get("unitClasses", {}).get("unitClass", [])
    if isinstance(raw, dict):
        raw = [raw]
    _UNIT_CLASSES_BY_NAME = {c["-name"]: c for c in raw if isinstance(c, dict) and c.get("-name")}
    return _UNIT_CLASSES_BY_NAME


def localized_name(item):
    """Return human-readable display name for an item dict."""
    if not item:
        return ""
    loc = _load_localization()
    raw_name = item.get("-name") or item.get("-code") or ""
    for suffix in ("_menuName", "_sentenceName"):
        found = loc.get(raw_name + suffix)
        if found:
            return found
    return raw_name.replace("_", " ").strip()


def _format_upgrade_desc(item):
    mod = item.get("modifier") or {}
    pct = "%" if str(mod.get("-percent", "")).lower() == "true" else ""
    parts = []
    for key, label in (
        ("-damage", "Dmg +"),
        ("-accuracy", "Acc +"),
        ("-strength", "HP +"),
        ("-shields", "Shield +"),
        ("-reduceBuildTime", "Time -"),
        ("-reduceCost", "Cost -"),
        ("-efficiency", "Eff +"),
    ):
        val = mod.get(key)
        if val is not None:
            parts.append(f"{label}{val}{pct}")
    return ", ".join(parts) or localized_name(item)


def _as_list(val):
    if isinstance(val, list):
        return val
    if isinstance(val, dict):
        return [val]
    return []


def _candidate_icon_urls(item):
    urls = []
    imgs = _as_list(item.get("image"))
    for pref in ("icon", "screenIcon", "sw", "ne"):
        for im in imgs:
            if isinstance(im, dict) and im.get("-name") == pref and im.get("-url"):
                urls.append(im["-url"])
    for im in imgs:
        if isinstance(im, dict) and im.get("-url") and im["-url"] not in urls:
            urls.append(im["-url"])
    ref_defs = _as_list((item.get("referenceImage") or {}).get("define"))
    for d in ref_defs:
        if isinstance(d, dict) and d.get("-name") == "$Icon" and d.get("-value") and d["-value"] not in urls:
            urls.append(d["-value"])
    ucls = item.get("-unitClass")
    if ucls:
        cls_info = _unit_classes().get(ucls) or {}
        if cls_info.get("-icon"):
            urls.append(cls_info["-icon"])
    return urls


def _extract_swf_symbol(swf_path, sym):
    """Extract a single named bitmap symbol from a SWF without retaining the SWF in RAM."""
    with _SWF_LOCK:
        with open(swf_path, "rb") as fh:
            raw = fh.read()
        sig = raw[:3]
        if sig == b"CWS":
            body = zlib.decompress(raw[8:])
        elif sig == b"FWS":
            body = raw[8:]
        else:
            return None
        del raw

        nbits = body[0] >> 3
        pos = (5 + 4 * nbits + 7) // 8 + 4
        bitmap_spans = {}
        symbols = {}
        jpeg_tables = None
        while pos + 2 <= len(body):
            tc = struct.unpack_from("<H", body, pos)[0]
            tag_type = tc >> 6
            length = tc & 0x3F
            pos += 2
            if length == 0x3F:
                length = struct.unpack_from("<I", body, pos)[0]
                pos += 4
            start = pos
            pos += length
            if tag_type == 8:
                jpeg_tables = body[start:pos]
            elif tag_type in (6, 20, 21, 35, 36, 90):
                cid = struct.unpack_from("<H", body, start)[0]
                bitmap_spans[cid] = (tag_type, start, pos)
            elif tag_type == 76:
                payload = body[start:pos]
                cnt = struct.unpack_from("<H", payload, 0)[0]
                p = 2
                for _ in range(cnt):
                    cid = struct.unpack_from("<H", payload, p)[0]
                    p += 2
                    end = payload.index(0, p)
                    name = payload[p:end].decode("utf-8", "replace")
                    p = end + 1
                    symbols[name] = cid
                    symbols[name.lower()] = cid
            elif tag_type == 0:
                break

        cid = symbols.get(sym) or symbols.get(sym.lower())
        if cid is None or cid not in bitmap_spans:
            return None
        tag_type, start, end = bitmap_spans[cid]
        try:
            return _decode_swf_bitmap(tag_type, body[start:end], jpeg_tables)
        except Exception:
            return None


def _clean_jpeg_bytes(data):
    if data.startswith(b"\xff\xd9\xff\xd8"):
        return data[4:]
    return data


def _unpremultiply_rgba(rgba_bytes):
    out = bytearray(rgba_bytes)
    for i in range(0, len(out), 4):
        a = out[i + 3]
        if 0 < a < 255:
            out[i] = min(255, (out[i] * 255) // a)
            out[i + 1] = min(255, (out[i + 1] * 255) // a)
            out[i + 2] = min(255, (out[i + 2] * 255) // a)
    return bytes(out)


def _decode_lossless(tag_type, payload):
    fmt = payload[2]
    w, h = struct.unpack_from("<HH", payload, 3)
    if w == 0 or h == 0 or w > 2048 or h > 2048:
        return None
    has_alpha = tag_type == 36
    if fmt == 3:
        table_size = payload[7] + 1
        raw = zlib.decompress(payload[8:])
        entry_sz = 4 if has_alpha else 3
        palette = raw[: table_size * entry_sz]
        pixels = raw[table_size * entry_sz :]
        stride = (w + 3) & ~3
        rgba = bytearray(w * h * 4)
        for y in range(h):
            row_off = y * stride
            for x in range(w):
                idx = pixels[row_off + x]
                poff = idx * entry_sz
                dst = (y * w + x) * 4
                rgba[dst] = palette[poff]
                rgba[dst + 1] = palette[poff + 1]
                rgba[dst + 2] = palette[poff + 2]
                rgba[dst + 3] = palette[poff + 3] if has_alpha else 255
        img_bytes = _unpremultiply_rgba(rgba) if has_alpha else bytes(rgba)
        return Image.frombytes("RGBA", (w, h), img_bytes)

    if fmt == 5:
        raw = zlib.decompress(payload[7:])
        # SWF format 5 is (A/X, R, G, B) -> reorder to (R, G, B, A)
        rgba = bytearray(w * h * 4)
        for i in range(0, min(len(raw), w * h * 4), 4):
            a = raw[i] if has_alpha else 255
            rgba[i] = raw[i + 1]
            rgba[i + 1] = raw[i + 2]
            rgba[i + 2] = raw[i + 3]
            rgba[i + 3] = a
        img_bytes = _unpremultiply_rgba(rgba) if has_alpha else bytes(rgba)
        return Image.frombytes("RGBA", (w, h), img_bytes)
    return None


def _decode_swf_bitmap(tag_type, payload, jpeg_tables):
    if tag_type in (20, 36):
        img = _decode_lossless(tag_type, payload)
    elif tag_type == 21:
        raw_img = _clean_jpeg_bytes(payload[2:])
        img = Image.open(BytesIO(raw_img)).convert("RGBA")
    elif tag_type == 6:
        raw_img = _clean_jpeg_bytes(payload[2:])
        if jpeg_tables and len(jpeg_tables) > 2:
            raw_img = _clean_jpeg_bytes(jpeg_tables[:-2]) + raw_img[2:]
        img = Image.open(BytesIO(raw_img)).convert("RGBA")
    elif tag_type in (35, 90):
        start = 8 if tag_type == 90 else 6
        alpha_offset = struct.unpack_from("<I", payload, 2)[0]
        raw_img = _clean_jpeg_bytes(payload[start : start + alpha_offset])
        img = Image.open(BytesIO(raw_img)).convert("RGBA")
        alpha_comp = payload[start + alpha_offset :]
        if alpha_comp:
            alpha_bytes = zlib.decompress(alpha_comp)
            if len(alpha_bytes) >= img.width * img.height:
                alpha_img = Image.frombytes("L", img.size, alpha_bytes[: img.width * img.height])
                img.putalpha(alpha_img)
                img = Image.frombytes("RGBA", img.size, _unpremultiply_rgba(img.tobytes()))
    else:
        return None

    if img is None:
        return None
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _extract_png_for_url(asset_url):
    if not asset_url:
        return None
    # Local templates/img shortcut (used for resource PNGs)
    local_candidate = os.path.join(install_path(), asset_url)
    if os.path.isfile(local_candidate):
        with open(local_candidate, "rb") as fh:
            return fh.read()

    rel = asset_url[7:] if asset_url.startswith("assets/") else asset_url
    base = _asset_root()
    if ".swf/" in rel:
        swf_rel, sym = rel.split(".swf/", 1)
        swf_path = os.path.join(base, swf_rel + ".swf")
        if not os.path.isfile(swf_path):
            return None
        return _extract_swf_symbol(swf_path, sym)

    direct_path = os.path.join(base, rel)
    if os.path.isfile(direct_path):
        with open(direct_path, "rb") as fh:
            return fh.read()
    return None


def _icon_cache_path(kind, key):
    safe_kind = _SAFE_KEY_RE.sub("_", str(kind))
    safe_key = _SAFE_KEY_RE.sub("_", str(key))
    return os.path.join(install_path(), "cache", "icons", safe_kind, f"{safe_key}.png")


@lru_cache(maxsize=256)
def get_icon_png(kind, key):
    """Return cached PNG bytes for an item, unit class, or resource icon."""
    disk_path = _icon_cache_path(kind, key)
    if os.path.isfile(disk_path):
        with open(disk_path, "rb") as fh:
            return fh.read()

    candidates = []
    if kind == "item":
        item = _ITEMS_BY_CODE.get(key)
        if item:
            candidates.extend(_candidate_icon_urls(item))
    elif kind == "class":
        cls_info = _unit_classes().get(key) or {}
        if cls_info.get("-icon"):
            candidates.append(cls_info["-icon"])
    elif kind == "resource":
        if key in _RESOURCE_ICONS:
            candidates.append(_RESOURCE_ICONS[key])

    candidates.append(_RESOURCE_ICONS["default"])
    for url in candidates:
        png = _extract_png_for_url(url)
        if png:
            try:
                os.makedirs(os.path.dirname(disk_path), exist_ok=True)
                tmp_path = f"{disk_path}.{threading.get_ident()}.tmp"
                with open(tmp_path, "wb") as fh:
                    fh.write(png)
                os.replace(tmp_path, disk_path)
            except OSError:
                pass
            return png
    return b""


def get_item_summary(code):
    item = _ITEMS_BY_CODE.get(code)
    if not item:
        return {
            "code": code,
            "name": code,
            "type": "unknown",
            "subtype": "",
            "unitClass": "",
        }
    return {
        "code": code,
        "name": localized_name(item),
        "type": item.get("-type", ""),
        "subtype": item.get("-subtype", ""),
        "unitClass": item.get("-unitClass", ""),
    }


def get_catalog():
    """Return compact, cached catalog of inventory items, upgradable units, upgrades, levels, and quests."""
    global _CATALOG_CACHE
    if _CATALOG_CACHE is not None:
        return _CATALOG_CACHE

    templates = _research_templates()
    upgrades = {}
    items_list = []
    units_list = []

    skip_item_types = {"Baddie", "Avatar", "VisitorAvatar", "Replay", "flashfeedtoken", "IslandGroup"}

    for it in _ITEMS:
        code = it.get("-code")
        if not code:
            continue
        itype = it.get("-type", "")
        subtype = it.get("-subtype", "")
        ucls = it.get("-unitClass", "")
        name = localized_name(it)

        if itype == "upgrade":
            upgrades[code] = {
                "code": code,
                "name": name,
                "subtype": subtype,
                "desc": _format_upgrade_desc(it),
            }

        rt_code = it.get("researchTemplate")
        unit_cfg = it.get("unit") if isinstance(it.get("unit"), dict) else {}
        if itype != "Baddie" and (rt_code or (unit_cfg and ucls)):
            up_codes = list(templates.get(rt_code, []))
            units_list.append({
                "code": code,
                "name": name,
                "subtype": subtype or "army",
                "unitClass": ucls or "",
                "tier": int(unit_cfg.get("-tier") or 1),
                "strength": int(unit_cfg.get("-strength") or 0),
                "researchTemplate": rt_code or "",
                "upgrades": up_codes,
            })

        if itype not in skip_item_types and itype != "buildablepart":
            items_list.append({
                "code": code,
                "name": name,
                "type": itype,
                "subtype": subtype,
                "unitClass": ucls,
            })

    # Include buildableparts at the end if admin wants to inspect/add parts
    for it in _ITEMS:
        code = it.get("-code")
        if code and it.get("-type") == "buildablepart":
            items_list.append({
                "code": code,
                "name": localized_name(it),
                "type": "buildablepart",
                "subtype": it.get("-subtype", ""),
                "unitClass": "",
            })

    levels = {}
    caps = {}
    for c in _as_list(_SETTINGS.get("energycaps", {}).get("energycap")):
        if c.get("-level") and c.get("-cap"):
            caps[int(c["-level"])] = int(c["-cap"])
    for lv in _as_list(_SETTINGS.get("levels", {}).get("level")):
        num = int(lv["-num"])
        levels[str(num)] = {
            "xp": int(lv.get("-requiredXP") or 0),
            "energyMax": caps.get(num, 121),
        }

    units_list.sort(key=lambda u: (u["subtype"], u["tier"], u["name"]))
    _CATALOG_CACHE = {
        "items": items_list,
        "units": units_list,
        "upgrades": upgrades,
        "levels": levels,
        "quests": dict(sorted(quest_titles.items())),
    }
    return _CATALOG_CACHE


def set_unit_level(save, unit_code, level):
    """Set a unit's upgrade level (0..len(template)) cleanly inside world['research']."""
    catalog = get_catalog()
    unit_info = next((u for u in catalog["units"] if u["code"] == unit_code), None)
    if unit_info is None:
        return None
    world = save.setdefault("user_object", {}).setdefault("userInfo", {}).setdefault("world", {})
    research = world.setdefault("research", {})
    tpl_upgrades = unit_info["upgrades"]
    clamped = max(0, min(len(tpl_upgrades), int(level)))
    if clamped == 0:
        research.pop(unit_code, None)
    else:
        research[unit_code] = list(tpl_upgrades[:clamped])
    return research.get(unit_code, [])
