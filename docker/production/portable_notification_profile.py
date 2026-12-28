# SPDX-License-Identifier: GPL-3.0-or-later
"""Strict non-executable profile input shared by operator and volume sealer."""
from datetime import datetime, timezone
import json

LIMIT = 16384
CHANNELS = {"email": "rconfig-backup-email", "telegram": "rconfig-telegram", "whatsapp": "rconfig-whatsapp"}
PRESENCE_EVENTS = {"presence.present", "presence.absent", "presence.error"}
CORE = "custom-backup-notifications"
NATIVE = "rconfig-native-backup-notifications"
SCHEMA = {
    CORE: {"enabled": False, "f02_from_utc": "", "local_presence_enabled": False,
           "local_presence_from_utc": "", **{"local_presence_events_" + c: "" for c in CHANNELS}},
    NATIVE: {"enabled": False, "from_utc": ""},
    CHANNELS["email"]: {"enabled": False, "host": "", "port": 465, "mode": "smtps",
                        "username": "", "password": "", "from": "", "recipient": ""},
    CHANNELS["telegram"]: {"enabled": False, "bot_token": "", "chat_id": ""},
    CHANNELS["whatsapp"]: {"enabled": False, "policy_approved": False, "from_utc": "",
                            "graph_version": "", "access_token": "", "phone_number_id": "", "recipient": "",
                            "template_language": "", "presence_policy_approved": False,
                            **{p + suffix: "" for p in ("template_", "body_fields_")
                               for suffix in ("success", "failed", "presence_present", "presence_absent", "presence_error")}},
}


def require(ok):
    if not ok:
        raise ValueError("portable notification profile refused")


def unique(pairs):
    out = {}
    for key, value in pairs:
        require(key not in out)
        out[key] = value
    return out


def parse(raw, *, prospective=False, modes=None, channels=None, now=None, allow_disabled=False):
    require(0 < len(raw) <= LIMIT)
    parsed = json.loads(raw, object_pairs_hook=unique)
    require(type(parsed) is dict and set(parsed) == {"version", "settings"}
            and type(parsed["version"]) is int and parsed["version"] == 1
            and type(parsed["settings"]) is dict and set(parsed["settings"]) <= set(SCHEMA))
    settings = parsed["settings"]
    for section, values in settings.items():
        require(type(values) is dict and set(values) <= set(SCHEMA[section]))
        for key, value in values.items():
            require(type(value) is type(SCHEMA[section][key]))
            if type(value) is str:
                require(len(value.encode("utf-8")) <= 4096 and not any(ord(c) < 32 or ord(c) == 127 for c in value))
            if key == "port":
                require(1 <= value <= 65535)
    full = {k: defaults | settings.get(k, {}) for k, defaults in SCHEMA.items()}
    active = {channel for channel, section in CHANNELS.items() if full[section]["enabled"]}
    core, native, wa = full[CORE], full[NATIVE], full[CHANNELS["whatsapp"]]
    managed = bool(core["f02_from_utc"])
    presence = core["local_presence_enabled"]
    sources = ({"native"} if native["enabled"] else set()) | ({"managed_sftp"} if managed else set()) | ({"local_presence"} if presence else set())
    if allow_disabled and settings == {}:
        require(channels is None or not channels)
        return b'{"settings":{},"version":1}\n'
    require(core["enabled"] and active and sources)
    require(bool(native["from_utc"]) == native["enabled"] and bool(core["local_presence_from_utc"]) == presence)
    require(modes is None or sources <= set(modes))
    require(channels is None or active == set(channels))
    if modes is not None:
        # The operator explicitly chooses which of the selected backup modes
        # can notify; no route or provider silently activates another source.
        require(set(modes) >= sources)
    events = {}
    for channel in CHANNELS:
        raw_events = core["local_presence_events_" + channel]
        values = raw_events.split(",") if raw_events else []
        require(set(values) <= PRESENCE_EVENTS and len(values) == len(set(values)))
        require(not values or (presence and channel in active))
        require(channel not in active or native["enabled"] or managed or bool(values))
        events[channel] = values
    require(not presence or any(events.values()))
    require(wa["policy_approved"] == ("whatsapp" in active)
            and wa["presence_policy_approved"] == bool(events["whatsapp"])
            and bool(wa["from_utc"]) == ("whatsapp" in active))
    now = now or datetime.now(timezone.utc)
    for section in full.values():
        for key, value in section.items():
            if key.endswith("from_utc") and value:
                date = datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                require(date.strftime("%Y-%m-%d %H:%M:%S") == value and (not prospective or date > now))
    # Exact canonical bytes; preserve unchanged prospective floors on repeat.
    out = (json.dumps(parsed, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False) + "\n").encode("ascii")
    require(len(out) <= LIMIT)
    return out

def maintenance_replacement(raw, *, modes=None, channels=None, prospective=False):
    content = parse(raw, modes=modes, channels=channels, prospective=prospective, allow_disabled=True)
    settings = json.loads(content)["settings"]
    for section in CHANNELS.values():
        values = settings.get(section, {})
        # No credentials or destination retained for a revoked channel.
        require(values.get("enabled") is True or values in ({}, {"enabled": False}))
    return content
