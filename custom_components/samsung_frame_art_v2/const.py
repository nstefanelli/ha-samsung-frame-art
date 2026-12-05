"""Constants for Samsung Frame Art Mode v2 integration."""
from __future__ import annotations

from collections.abc import Mapping
from enum import Enum
from typing import Any

from homeassistant.const import Platform

DOMAIN = "samsung_frame_art_v2"

# Configuration keys
CONF_HOST = "host"
CONF_NAME = "name"
CONF_MAC = "mac"
CONF_TOKEN_FILE = "token_file"
CONF_PORT = "port"
CONF_UPDATE_INTERVAL = "update_interval"
CONF_SOURCE_LIST = "source_list"
CONF_SMARTTHINGS_DEVICE_ID = "smartthings_device_id"
# Captured off the TV's REST endpoint by the config flow (P#30).
CONF_MODEL = "model"
CONF_SW_VERSION = "sw_version"
CONF_SMARTTHINGS_ENTRY_ID = "smartthings_entry_id"
# Local-only mode (v3.5): read the TV's own REST PowerState as power evidence
# when SmartThings is unavailable. Option, default on.
CONF_LOCAL_POWER_POLLING = "local_power_polling"


def identity_root(entry_data: Mapping[str, Any]) -> str:
    """The stable root of every identity this integration publishes (D4/P#4).

    Since v3.3 the config-entry unique_id, the device-registry identifiers and
    all entity unique_ids hang off the SmartThings device id, which survives a
    DHCP lease change; the IP does not, and re-rooting on it orphaned all 24
    entities whenever the TV moved.

    The host fallback is not dead code: `async_migrate_entry` deliberately
    leaves an entry that has no SmartThings device id on host-based ids (a
    hard failure there would take the TV out of Home Assistant entirely), so
    this must return the same root the migration chose.
    """
    return entry_data.get(CONF_SMARTTHINGS_DEVICE_ID) or entry_data[CONF_HOST]


def token_file_path(hass: Any, identity: str) -> str:
    """Token file path for a NEW config entry.

    Existing entries keep whatever path they were created with — see
    `async_migrate_entry`; rewriting a live token path silently unpairs the
    integration and makes the user re-accept the prompt on the TV.
    """
    slug = "".join(char if char.isalnum() else "_" for char in identity)
    return hass.config.path(f".samsung_frame_v2_{slug}_token")


# Default values
DEFAULT_NAME = "Samsung Frame TV"
DEFAULT_PORT = 8002
DEFAULT_UPDATE_INTERVAL = 30

# Connection and API constants
REST_API_PORT = 8001
REST_API_TIMEOUT = 1.0
# Local-only mode (v3.5). The power read is a plain GET of /api/v2/ on the
# REST port; a TV that is fully off does not answer at all, so "no answer" is
# off evidence — but only after this many consecutive silent polls, so one
# dropped packet cannot report a lit panel as dark.
DEFAULT_LOCAL_POWER_POLLING = True
LOCAL_POWER_TIMEOUT = 3.0
LOCAL_UNREACHABLE_OFF_POLLS = 2
# Source key sequences (v3.6). Recent Frames ignore KEY_HDMI1-4; the only
# local way to change input is driving the source bar: open it, anchor at
# the left end, step right, Enter. A source-list value such as
#   KEY_SOURCE+2000+KEY_LEFT*10+KEY_RIGHT*4+KEY_ENTER
# is sent key by key: `*N` repeats, a bare number pauses that many ms.
# `NOOP` accepts the source without sending anything (an input the TV never
# leaves). Keys closer than ~350 ms apart were dropped live (LS03B).
SOURCE_SEQUENCE_KEY_INTERVAL = 0.5
SOURCE_SEQUENCE_MAX_STEPS = 60
SOURCE_NOOP = "NOOP"
# Local power-off (v3.5.2): press KEY_POWER and keep it down until the TV's
# own REST API stops saying "on" (an LS03B reaches standby ~4 s in), then
# drop the session WITHOUT a release. A release that reaches a TV which has
# already gone to standby is read as a fresh press and turns it back on
# (observed live 2026-12-05 with a fixed 3.5 s hold).
LOCAL_POWER_OFF_MAX_HOLD = 8.0
LOCAL_POWER_OFF_POLL_INTERVAL = 0.5
# Wake-on-LAN: each target gets this many packets. One packet did not wake a
# half-awake LS03B (REST answering "standby"); a burst of three did.
WOL_PACKET_REPEATS = 3
MAX_CONNECTION_FAILURES = 3

# Exponential backoff configuration (v3.0+)
BACKOFF_INITIAL_DELAY = 1.0
BACKOFF_MAX_DELAY = 60.0
BACKOFF_MULTIPLIER = 2.0
BACKOFF_JITTER = 0.25

# SmartThings retry configuration
ST_MAX_RETRIES = 2
ST_MIN_STATUS_INTERVAL = 10.0

# SmartThings device health (/devices/{id}/health) cache TTL. Health tells us
# whether the cloud actually has contact with the TV; status endpoints keep
# serving stale values while the device is OFFLINE.
ST_HEALTH_CACHE_TTL = 60.0

# MAC auto-discovery (for WoL) retry interval when the TV REST API
# doesn't answer while the TV is on
MAC_DISCOVERY_RETRY_INTERVAL = 300.0
MAC_DISCOVERY_TIMEOUT = 10.0

# State machine timeouts
POWER_TRANSITION_TIMEOUT = 45.0
ART_MODE_TRANSITION_TIMEOUT = 10.0

# Polling intervals
OFF_UPDATE_INTERVAL = 60
# While a power command is in flight the coordinator must poll fast enough to
# resolve it before POWER_TRANSITION_TIMEOUT expires (C#3). Keep this well
# below POWER_TRANSITION_TIMEOUT.
TRANSITIONAL_UPDATE_INTERVAL = 5

# --- v3.3 evidence classification (D1) -----------------------------------
# A SmartThings capability value is only a usable discriminator while it is
# recent. `tvChannelName` in particular goes stale for months on some models.
ST_EVIDENCE_MAX_AGE = 120.0
# powerConsumptionReport is published on a ~15 minute cadence, so it needs a
# wider window than the instantaneous capabilities.
ST_POWER_REPORT_MAX_AGE = 1200.0
# Watts below which a Frame is genuinely dark (art mode draws tens of watts).
ST_DARK_POWER_THRESHOLD_W = 2.0
# How long a POSITIVE art-panel sighting stays usable as "the panel is lit
# right now" (C1). This is only a backstop: any subsequent observation that
# fails to see a lit art panel revokes the confirmation immediately, so the
# age limit matters solely when observations stop arriving at all. Two OFF
# polls is the shortest window that cannot expire on a healthy TV.
ART_CONFIRMATION_MAX_AGE = max(120.0, OFF_UPDATE_INTERVAL * 2)
# Forced (cache- and backoff-bypassing) health re-reads are rate limited while
# the coordinator is trying to escape UNKNOWN/STANDBY, so recovery does not
# generate the load that prevents recovery (C#5).
FORCED_HEALTH_MIN_INTERVAL = 15.0
FORCED_HEALTH_MIN_POLLS = 2
# A stable OFF/STANDBY reading is served from cache for this many consecutive
# polls while SmartThings is merely unreadable, before failing (S#4).
ST_UNREADABLE_GRACE_POLLS = 3
# Consecutive "no power evidence at all" polls before a Repairs issue is
# raised instead of staying silently unavailable forever (C#5).
NO_EVIDENCE_ISSUE_THRESHOLD = 10
# Consecutive `ms.channel.timeOut` / `ms.channel.unauthorized` handshake
# rejections before the WebSocket pairing is declared lost and a Repairs issue
# is raised (P#16). Three is enough to rule out a one-off busy TV.
WS_PAIRING_ISSUE_THRESHOLD = 3
# Timeout for the single, user-initiated REST identity check in the config
# flow. Generous compared with REST_API_TIMEOUT because a human is waiting and
# a Frame in art standby answers slowly.
CONFIG_FLOW_REST_TIMEOUT = 5.0

# Command debouncing
COMMAND_DEBOUNCE_SECONDS = 0.5

# Slideshow defaults
DEFAULT_SLIDESHOW_DURATION = 15
DEFAULT_SLIDESHOW_SHUFFLE = True
DEFAULT_SLIDESHOW_CATEGORY = 2  # my pictures

# Default source list - Art Mode is treated as a source
DEFAULT_SOURCE_LIST = {
    "Art Mode": "ART_MODE",
    "TV": "KEY_TV",
    "HDMI 1": "KEY_HDMI1",
    "HDMI 2": "KEY_HDMI2",
    "HDMI 3": "KEY_HDMI3",
    "HDMI 4": "KEY_HDMI4",
}

# SmartThings source mapping (ST source ID -> display name)
# Older Frame TVs may use different formats for HDMI sources
ST_SOURCE_MAP = {
    # Standard format (newer TVs) - supports HDMI1-6
    "HDMI1": "HDMI 1",
    "HDMI2": "HDMI 2",
    "HDMI3": "HDMI 3",
    "HDMI4": "HDMI 4",
    "HDMI5": "HDMI 5",
    "HDMI6": "HDMI 6",
    # Alternate formats (older TVs)
    "HDMI 1": "HDMI 1",
    "HDMI 2": "HDMI 2",
    "HDMI 3": "HDMI 3",
    "HDMI 4": "HDMI 4",
    "HDMI 5": "HDMI 5",
    "HDMI 6": "HDMI 6",
    "hdmi1": "HDMI 1",
    "hdmi2": "HDMI 2",
    "hdmi3": "HDMI 3",
    "hdmi4": "HDMI 4",
    "hdmi5": "HDMI 5",
    "hdmi6": "HDMI 6",
    "HDMI-1": "HDMI 1",
    "HDMI-2": "HDMI 2",
    "HDMI-3": "HDMI 3",
    "HDMI-4": "HDMI 4",
    "HDMI-5": "HDMI 5",
    "HDMI-6": "HDMI 6",
    # TV sources
    "digitalTv": "TV",
    "dtv": "TV",
    "TV": "TV",
}

# Reverse map (display name -> ST source ID for commands)
ST_SOURCE_REVERSE_MAP = {
    "HDMI 1": "HDMI1",
    "HDMI 2": "HDMI2",
    "HDMI 3": "HDMI3",
    "HDMI 4": "HDMI4",
    "HDMI 5": "HDMI5",
    "HDMI 6": "HDMI6",
    "TV": "digitalTv",
}

# SmartThings commands
ST_COMMAND_SET_SOURCE = {
    "capability": "mediaInputSource",
    "command": "setInputSource",
}

# Device trigger types
TRIGGER_ART_MODE_ON = "art_mode_on"
TRIGGER_ART_MODE_OFF = "art_mode_off"
TRIGGER_ARTWORK_CHANGED = "artwork_changed"
TRIGGER_TV_TURNED_ON = "tv_turned_on"
TRIGGER_TV_TURNED_OFF = "tv_turned_off"


class ArtModeStatus(Enum):
    ON = "on"
    OFF = "off"
    UNAVAILABLE = "unavailable"

class TVState(Enum):
    ON = "on"
    OFF = "off"
    ART_MODE = "art_mode"
    STANDBY = "standby"
    UNKNOWN = "unknown"

MATTE_TYPES = ["none", "modernthin", "modern", "modernwide", "flexible",
               "shadowbox", "panoramic", "triptych", "mix", "squares"]

MATTE_COLORS = ["black", "neutral", "antique", "warm", "polar", "sand",
                "seafoam", "sage", "burgundy", "navy", "apricot",
                "byzantine", "lavender", "redorange", "skyblue", "turquoise"]

# The TV's matte vocabulary is `type_color`, with one exception the vendored
# contract is explicit about: "none" is the bare no-matte value and takes no
# colour. Because `matte_color` defaults to "neutral" at every layer — the
# service handler, the coordinator and the api — composing it naively made
# the advertised "none" option compose to the invalid id "none_neutral", so
# removing a matte could never work (C4). Every composition site goes through
# here.
MATTE_TYPE_NONE = "none"


def compose_matte_id(matte_type: str, matte_color: str | None) -> str:
    """Build the TV's `matte_id` from a type and an optional colour."""
    if matte_type == MATTE_TYPE_NONE or not matte_color:
        return matte_type
    return f"{matte_type}_{matte_color}"

PHOTO_FILTERS = ["none", "ink", "mono", "watercolor", "oil",
                 "cgrain", "sand", "sketch", "poster"]

PLATFORMS = [Platform.SWITCH, Platform.SENSOR, Platform.SELECT,
             Platform.BUTTON, Platform.MEDIA_PLAYER, Platform.NUMBER,
             Platform.BINARY_SENSOR]

# Services
SERVICE_UPLOAD_IMAGE = "upload_image"
SERVICE_SELECT_ARTWORK = "select_artwork"
SERVICE_DELETE_ARTWORK = "delete_artwork"
SERVICE_SET_MATTE = "set_matte"
SERVICE_SET_SLIDESHOW = "set_slideshow"
SERVICE_SELECT_SOURCE = "select_source"
SERVICE_LAUNCH_APP = "launch_app"
SERVICE_SEND_KEY = "send_key"
SERVICE_RANDOM_ARTWORK = "random_artwork"
SERVICE_SET_FAVORITE = "set_favorite"
SERVICE_SET_BRIGHTNESS = "set_brightness"
SERVICE_SET_MOTION_SENSITIVITY = "set_motion_sensitivity"

# Attributes
ATTR_CONTENT_ID = "content_id"
ATTR_MATTE_TYPE = "matte_type"
ATTR_MATTE_COLOR = "matte_color"
ATTR_FILE_PATH = "file_path"
ATTR_FILE_TYPE = "file_type"
ATTR_ARTWORK_LIST = "artwork_list"
ATTR_CURRENT_ARTWORK = "current_artwork"
ATTR_ART_MODE_STATUS = "art_mode_status"
ATTR_TV_STATE = "tv_state"
ATTR_SLIDESHOW_STATUS = "slideshow_status"
ATTR_SLIDESHOW_DURATION = "slideshow_duration"
# v3.3 power-truth attributes (D2/D3) — every coordinator success path carries
# these so entities can describe *why* they show what they show.
ATTR_LOCAL_DATA_STALE = "local_data_stale"
ATTR_PENDING_COMMAND = "pending_command"
ATTR_PANEL_STATE = "panel_state"
ATTR_POWER_SOURCE_OF_TRUTH = "power_source_of_truth"

# panel_state values
PANEL_STATE_ON = "on"
PANEL_STATE_ART = "art"
PANEL_STATE_DARK = "dark"
PANEL_STATE_UNKNOWN = "unknown"

# power_source_of_truth values
POWER_SOURCE_SMARTTHINGS = "smartthings"
POWER_SOURCE_WEBSOCKET = "websocket"
POWER_SOURCE_CACHED = "cached"
POWER_SOURCE_LOCAL = "local_rest"

# App IDs (verified for Samsung Frame TVs)
APPS = {
    "Netflix": "11101200001",
    "YouTube": "111299001912",
    "Amazon Prime Video": "3201512006785",
    "Disney+": "3201901017640",
    "Apple TV": "3201807016597",
    "Spotify": "3201606009684",
    "Plex": "3201512006963",
    "Hulu": "3201601007625",
    "HBO Max": "3201601007230",
    "Paramount+": "3201608010191",
}
