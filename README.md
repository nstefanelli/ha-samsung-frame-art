# Samsung Frame Art Mode v2

A Home Assistant custom integration for Samsung Frame TVs that provides
comprehensive control over Art Mode, artwork management, inputs, volume and
power — **entirely on your local network** (since v3.7.0; SmartThings is no
longer used or needed).

## How it talks to the TV

| Channel | What for |
|---|---|
| TV REST API (port 8001) | Is the TV on? (read once per update) |
| **IP Control** (port 1516, paired once) | Power on/off, art mode on/off, input switching and the current input, volume and mute |
| WebSocket (port 8002, paired once) | Artwork, matte, brightness, slideshow, remote keys |
| Wake-on-LAN | Power on from deep sleep |

IP Control is optional but strongly recommended: without it, inputs can only
be switched with remote-key sequences and the current input cannot be read.

## Prerequisites

1. **Samsung Frame TV** (2019 or newer recommended; IP Control verified on
   a 2022 LS03B).
2. Enable **IP Remote** on the TV: Settings > General > Network > Expert
   Settings > IP Remote = On.
3. A fixed IP address for the TV (DHCP reservation).
4. Home Assistant **on the TV's subnet** (a second NIC or VLAN interface is
   enough). The TV refuses the remote-control WebSocket from other subnets
   (`ms.channel.timeOut`, no Allow prompt), and Wake-on-LAN must be
   broadcast on the TV's own network. IP Control itself works across VLANs.

## Installation

### HACS (Recommended)

1. Open HACS in Home Assistant
2. Click the three dots menu and select "Custom repositories"
3. Add `https://github.com/nstefanelli/ha-samsung-frame-art` with category "Integration"
4. Search for "Samsung Frame Art Mode v2" and install
5. Restart Home Assistant

### Manual Installation

1. Download this repository (or `git clone https://github.com/nstefanelli/ha-samsung-frame-art`)
2. Copy the `custom_components/samsung_frame_art_v2` folder into your Home
   Assistant `config/custom_components/` directory
3. Restart Home Assistant

## Setup

Turn the TV **on and out of art mode** before you start — both pairing
prompts only appear on a TV that is showing a normal input.

1. Settings > Devices & Services > Add Integration > **Samsung Frame Art
   Mode v2**.
2. Enter the TV's IP address (and optionally a name). Home Assistant reads
   the MAC address (for Wake-on-LAN), model and the TV's unique id from the
   TV itself.
3. **Pair IP Control**: press Submit and select **Allow** on the TV within a
   minute. (Tick *Skip for now* to set up without it; pair later under
   Configure > Pair IP Control.)
4. **Pair the WebSocket**: the first time Home Assistant connects, the TV
   shows a second "Allow HomeAssistant" prompt — accept it too. The token is
   saved under `/config/.samsung_frame_v2_<id>_token`.

That is two prompts in total. A TV keeps **only one IP Control pairing**:
pairing IP Control from anything else (another Home Assistant, a script)
disconnects this one. If that happens Home Assistant raises a Repairs issue;
re-pair under Configure > Pair IP Control (TV on, not in art mode).

### Upgrading from v3.6 or earlier (SmartThings)

Existing entries keep working with the same entities, entity ids and
device — nothing to reconfigure. To get IP Control (input switching,
reliable power off, volume), open the integration's **Configure > Pair IP
Control** once. The SmartThings integration is no longer needed by this
integration.

## Power

- **Power on**: from art mode, leaves art mode. Otherwise IP Control power-on
  (when the TV's network is still awake) plus Wake-on-LAN, which is what
  reaches a TV in deep sleep. Wake-on-LAN wakes the TV to its last input.
- **Power off**: IP Control power-off (standby in under 2 s). Without IP
  Control: KEY_POWER held until the TV reports standby.
- **Power state**: the TV's REST API, read once per update. A Frame that is
  fully off does not answer at all; two silent updates in a row count as
  off. The read can be turned off under Configure > Settings ("Read power
  state from the TV") if a TV ever wakes up by itself; state then only
  updates when you send a command.

## Sources

Configure > Settings has the source list, one `Name=VALUE` per line. VALUE
is one of:

| VALUE | Meaning |
|---|---|
| `ART_MODE` | Art mode (always present as "Art Mode") |
| `HDMI1`-`HDMI4`, `TV` | Switch input over IP Control (needs IP Control pairing). Leaves art mode first if needed. |
| `NOOP` | Accept the source without sending anything (an input the TV never leaves) |
| `KEY_…` or a `+` key sequence | Remote keys over the WebSocket (v3.6 syntax) |

The default list for new entries is `Art Mode=ART_MODE`, `TV=TV`,
`HDMI 1=HDMI1` … `HDMI 4=HDMI4`. Example:

```
Art Mode=ART_MODE
Apple TV=HDMI1
Matrix=HDMI2
PC=NOOP
Game=KEY_SOURCE+2000+KEY_LEFT*10+KEY_RIGHT*5+KEY_ENTER
```

With IP Control paired, the current source is **read from the TV** on every
update while it is on and mapped back to a name in this list (`HDMI2` →
"Matrix"); an input no line maps is shown raw (`HDMI3`). In art mode it is
"Art Mode". Without IP Control the current source is the last one Home
Assistant selected.

Key sequences (the fallback without IP Control — recent Frames ignore the
discrete `KEY_HDMI1`-`KEY_HDMI4` keys): `+` joins keys (sent 0.5 s apart),
`KEY_X*N` repeats a key, and a bare number pauses that many milliseconds.
Anchor at the left end of the source bar with plenty of `KEY_LEFT`s so the
sequence works whatever input the TV is on — the bar's leftmost stop is the
`<` arrow. The sequence breaks if the bar's order changes. A malformed value
fails the service call before anything is sent. An `HDMIx` value without IP
Control fails with an error asking you to pair it.

## Features

- **Art Mode Control**: Toggle Art Mode on/off via switch entity
- **Artwork Management**: Browse, select, upload, and delete artwork
- **Slideshow Control**: Configure automatic artwork rotation
- **Source Selection**: Switch between Art Mode and HDMI inputs (IP Control), or any input via key sequences; launch streaming apps
- **Power Control**: Turn TV on/off with IP Control and Wake-on-LAN
- **Device Triggers**: Automation triggers for art mode changes, artwork changes, and power events
- **Real-time Updates**: WebSocket connection for instant state changes
- **Honest power semantics (v3.3.0)**: `media_player` reports `idle` for
  *both* confirmed Art Mode and ambiguous standby (panel state genuinely
  unknown from the cloud alone) — this is deliberate: the toggle only ever
  turns the TV *off* from `idle`, so it can never mistakenly wake a dark TV.
  When no fresh evidence is available at all, the entity keeps its last
  known state and reports `assumed_state`, rather than going `unavailable`.
- **Entity services with flexible targeting**: services like `upload_image`,
  `select_artwork`, and `set_matte` accept `area_id`/`device_id`/`label_id`
  targets in addition to `entity_id`/`entry_id`.

## Entities

31 entities per TV.

### Media Player
- **Samsung Frame TV**: source selection and volume control. State is
  `on`/`idle`/`off`, where `idle` covers both confirmed Art Mode
  (`art_mode_active: true` attribute) and ambiguous standby
  (`panel_state: "unknown"` attribute) — the toggle is safe in both cases
  because it only ever calls `turn_off` from `idle`, never `turn_on`. When no
  fresh power evidence is available at all, the entity keeps its last known
  state and sets `assumed_state`.

### Switch
- **Art Mode**: toggle Art Mode on/off
- **Slideshow**: start/stop artwork rotation

### Binary Sensor
- **Art Mode Active**: whether the panel is confirmed showing artwork
- **Motion Detection**: whether the TV's motion sensor is enabled

### Sensor
- **State**: current TV state (`on`/`art_mode`/`standby`/`off`/`unknown`) —
  `standby` means the panel state is genuinely ambiguous from the available
  evidence (equivalent to `idle` on the media player)
- **Art Mode Status**: art mode status (on/off/unknown)
- **Current Artwork**: currently displayed artwork ID
- **Artwork Count**: number of artworks in the gallery — `unknown` rather
  than `0` while the art WebSocket is down
- **Current Source**: current input source
- **Brightness Sensor**: the TV's ambient light reading
- **Connection Status**: WebSocket connection status (diagnostic)
- **Error Count**: cumulative error count (diagnostic)
- **Last Update**: last successful data update (diagnostic)
- **Update Interval**: current polling interval (diagnostic)

### Select
- **Artwork**: select artwork from the gallery
- **Matte Type**: matte style, including `none` for no matte
- **Matte Color**: matte colour
- **Photo Filter**: filter applied to the current artwork
- **Motion Sensitivity**: TV motion-sensor sensitivity
- **Input Source**: TV input or mode (Art Mode, TV, HDMI 1-4)
- **Power Off Behaviour**: what `turn_off` does — art mode or fully dark

### Number
- **Art Brightness**: art mode brightness (0-100)

### Button
- **Power On** / **Power Off**
- **Art Mode On** / **Art Mode Off**
- **Next Artwork** / **Previous Artwork** / **Random Artwork**
- **Refresh**: force a poll

## Services

| Service | Description |
|---------|-------------|
| `samsung_frame_art_v2.upload_image` | Upload an image to the TV gallery |
| `samsung_frame_art_v2.select_artwork` | Select artwork by content ID |
| `samsung_frame_art_v2.delete_artwork` | Delete artwork from gallery |
| `samsung_frame_art_v2.set_matte` | Set matte/frame style and color |
| `samsung_frame_art_v2.set_slideshow` | Configure slideshow settings |
| `samsung_frame_art_v2.select_source` | Switch to Art Mode or HDMI input |
| `samsung_frame_art_v2.launch_app` | Launch a streaming app |
| `samsung_frame_art_v2.send_key` | Send remote key command |
| `samsung_frame_art_v2.random_artwork` | Select random artwork |
| `samsung_frame_art_v2.set_favorite` | Mark artwork as favorite |
| `samsung_frame_art_v2.set_brightness` | Set art mode brightness |
| `samsung_frame_art_v2.set_motion_sensitivity` | Set motion sensor sensitivity |

## Device Triggers

The integration provides the following device triggers for automations:

- **Art Mode turned on**: Fires when Art Mode is activated
- **Art Mode turned off**: Fires when Art Mode is deactivated
- **Artwork changed**: Fires when the displayed artwork changes
- **TV turned on**: Fires when the TV powers on
- **TV turned off**: Fires when the TV powers off

### Example Automation

```yaml
automation:
  - alias: "Dim lights when Art Mode activates"
    trigger:
      - platform: device
        device_id: !input frame_tv_device
        domain: samsung_frame_art_v2
        type: art_mode_on
    action:
      - service: light.turn_on
        target:
          entity_id: light.living_room
        data:
          brightness_pct: 30
```

## Troubleshooting

### TV Shows "Allow" Prompt Repeatedly

This happens when the token file is not saved or is in a different location:
1. Make sure the TV is fully ON (not in art mode standby) when authorizing
2. Click "Allow" on the TV when prompted
3. The token is saved to `/config/.samsung_frame_v2_{ip}_token`

### "Re-pair IP Control" Repairs issue

The TV rejected Home Assistant's IP Control token — usually because
something else paired with IP Control since (a TV keeps only one pairing).
Turn the TV on, leave art mode, and use Configure > Pair IP Control.

### IP Control pairing times out

Make sure IP Remote is on, the TV is on and **not in art mode** (the prompt
does not appear in art mode), and select Allow within a minute.

### Selecting HDMI fails with "nothing connected"

The TV refuses to switch to a port with nothing connected (or a device that
is off). Check the cable / device, or the `HDMIx` number in the source list.
