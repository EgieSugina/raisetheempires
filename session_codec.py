"""Shared Flask-Session msgpack codec with BattleContext and legacy pickle fallback."""

import pickle
import msgspec
from flask_session.base import MsgSpecSerializer

_BATTLE_CONTEXT_CLS = None
_PATCHED = False
_BATTLE_MARKER = b"BattleContext"


def _has_battle_marker(data):
    try:
        return _BATTLE_MARKER in bytes(data)
    except Exception:
        return True  # unknown type: take the safe, full-walk path


def _battle_context_cls():
    global _BATTLE_CONTEXT_CLS
    if _BATTLE_CONTEXT_CLS is None:
        from battle_engine import BattleContext
        _BATTLE_CONTEXT_CLS = BattleContext
    return _BATTLE_CONTEXT_CLS


def enc_hook(obj):
    bc_cls = _battle_context_cls()
    if isinstance(obj, bc_cls):
        return {
            "__type__": "BattleContext",
            "__v__": 1,
            "map_name": obj.map_name,
            "island": obj.island,
            "replaying": obj.replaying,
        }
    raise TypeError(f"Unsupported type for session serialization: {type(obj).__name__}")


def decode_objects(obj):
    if isinstance(obj, dict):
        if obj.get("__type__") == "BattleContext" or obj.get("type") == "BattleContext":
            return _battle_context_cls()(
                map_name=obj.get("map_name"),
                island=obj.get("island"),
                replaying=obj.get("replaying", False),
            )
        return {k: decode_objects(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [decode_objects(x) for x in obj]
    return obj


def patch_msgspec_serializer():
    """Patch Flask-Session's MsgSpecSerializer once so BattleContext round-trips cleanly."""
    global _PATCHED
    if _PATCHED:
        return
    _PATCHED = True
    original_init = MsgSpecSerializer.__init__

    def _patched_init(self, app, format):
        original_init(self, app, format)
        self.encoder = msgspec.msgpack.Encoder(enc_hook=enc_hook)
        original_decode = self.decode

        def _decode_wrapper(data):
            try:
                decoded = original_decode(data)
                # Rebuilding the whole save tree in Python costs ~2x the msgpack
                # decode itself; only do it when a BattleContext is actually inside.
                if not _has_battle_marker(data):
                    return decoded
                return decode_objects(decoded)
            except Exception:
                # Transparent fallback for any legacy pickle-encoded session row.
                return decode_objects(pickle.loads(data))

        self.decode = _decode_wrapper

    MsgSpecSerializer.__init__ = _patched_init


def encode_session_dict(sess_int, save_dict):
    """Encode a save dictionary using the active MsgSpecSerializer format."""
    data = dict(save_dict)
    data.pop("session_id", None)
    if sess_int is not None and getattr(sess_int, "serializer", None) is not None:
        return sess_int.serializer.encode(data)
    return msgspec.msgpack.Encoder(enc_hook=enc_hook).encode(data)


def decode_session_bytes(sess_int, raw_bytes):
    """Decode raw session bytes using MsgSpecSerializer, falling back to pickle if needed."""
    if not raw_bytes:
        return None
    if sess_int is not None and getattr(sess_int, "serializer", None) is not None:
        return sess_int.serializer.decode(raw_bytes)
    try:
        decoded = msgspec.msgpack.Decoder().decode(raw_bytes)
        return decode_objects(decoded) if _has_battle_marker(raw_bytes) else decoded
    except Exception:
        return decode_objects(pickle.loads(raw_bytes))
