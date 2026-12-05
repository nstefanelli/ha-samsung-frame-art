# Samsung Frame Art Mode v2

A Home Assistant custom integration for Samsung Frame TVs that provides comprehensive control over Art Mode, artwork management, and TV functions. This v2 version uses the built-in SmartThings integration for OAuth handling, eliminating token expiration issues.

## What's New in v2

- **No More OAuth Setup** - Uses the built-in SmartThings integration instead of custom OAuth
- **No Token Expiration** - No more 24-hour PAT token expiration or OAuth refresh issues
- **Simpler Setup** - Just configure SmartThings integration first, then add this integration
- **Reliable Source Switching** - Direct SmartThings API calls with proper source name display

## Prerequisites

1. **Samsung Frame TV** (2019 or newer recommended)
2. **Built-in SmartThings Integration** - Must be configured in Home Assistant first
3. TV must be linked to your Samsung account in the SmartThings app
4. TV and Home Assistant on the same network
5. Enable "IP Remote" on the TV:
   - Settings > General > Network > Expert Settings > IP Remote = On

## Local-only mode (no SmartThings)

If the SmartThings integration is missing, needs reauthentication, or keeps
failing, a TV that was already set up keeps working locally instead of going
unavailable:

- **Power on**: Wake-on-LAN, also sent to the broadcast address of Home
  Assistant's own subnet that contains the TV, so a TV whose network stack is
  fully asleep still receives it. Home Assistant needs an interface on the
  TV's subnet for that (a second NIC or VLAN interface is enough).
- **Power off**: KEY_POWER held until the TV itself reports standby, then
  the session is dropped without a key release (a release that reaches a TV
  already in standby turns it back on). Works from the TV input and from art
  mode.
- **Power state**: the TV's own REST API (`PowerState` on port 8001), read once
  per update. A Frame that is fully off does not answer at all; two silent
  updates in a row count as off.
- **Art mode, artwork, sources, keys**: unchanged, over the local WebSocket.

The REST read can be turned off under the integration's options ("Read power
state from the TV when SmartThings is unavailable") if a TV ever wakes up by
itself; state then only updates when you send a command. As soon as a
SmartThings account that lists the TV is loaded again, the integration
reloads itself back onto SmartThings.

Samsung TVs only accept the local remote-control WebSocket from clients on
their own subnet. If Home Assistant reaches the TV through a router, the TV
answers every connection with `ms.channel.timeOut` and never shows the
"Allow" prompt.

Adding a *new* TV still requires SmartThings during setup.

### Switching inputs without SmartThings

Recent Frames ignore the discrete `KEY_HDMI1`-`KEY_HDMI4` keys, so input
switching drives the TV's source bar instead. In the integration's options,
each source line is `Name=VALUE`, where VALUE is a single key, a key
sequence, or `NOOP`:

```
Apple TV=KEY_SOURCE+2000+KEY_LEFT*10+KEY_RIGHT*5+KEY_ENTER
Matrix=KEY_SOURCE+2000+KEY_LEFT*10+KEY_RIGHT*4+KEY_ENTER
PC=NOOP
```

`+` joins keys (sent 0.5 s apart), `KEY_X*N` repeats a key, and a bare number
pauses that many milliseconds. Anchor at the left end of the bar with plenty
of `KEY_LEFT`s so the sequence works whatever input the TV is on — note that
the bar's leftmost stop is the `<` arrow, one before SmartThings. Count the
items once with the TV in front of you; the sequence breaks if the bar's order
changes (a device added or removed before the target). `NOOP` accepts a source
the TV never has to leave, e.g. the single input an HDMI matrix feeds. Without
SmartThings the TV cannot report its input, so the current source is the last
one Home Assistant selected.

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

## Configuration

### Step 1: Configure SmartThings Integration

If not already done:

1. Go to Settings > Devices & Services > Add Integration
2. Search for "SmartThings"
3. Follow the OAuth flow to link your Samsung account
4. Ensure your Frame TV appears in the SmartThings devices

### Step 2: Add Samsung Frame Art Mode v2

1. Go to Settings > Devices & Services > Add Integration
2. Search for "Samsung Frame Art Mode v2"
3. Select your SmartThings integration from the dropdown
4. Select your Frame TV from the device list
5. Enter the TV's IP address and optional MAC address (for Wake-on-LAN)
6. **First Connection**: The TV will show an "Allow" popup - approve it with your remote

## Features

- **Art Mode Control**: Toggle Art Mode on/off via switch entity
- **Artwork Management**: Browse, select, upload, and delete artwork
- **Slideshow Control**: Configure automatic artwork rotation
- **Source Selection**: Switch between Art Mode, HDMI inputs, and streaming apps
- **Power Control**: Turn TV on/off with Wake-on-LAN and SmartThings support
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

### SmartThings Sources Not Showing

Check the logs for SmartThings API responses:
1. Enable debug logging for `custom_components.samsung_frame_art_v2`
2. Look for "SmartThings sources from map" log entries
3. Verify your TV is linked in the SmartThings app

### SmartThings Integration Not Found

1. Ensure the SmartThings integration is configured and loaded
2. Check that your TV appears in SmartThings devices
3. Try restarting Home Assistant

### Art Mode Not Working

1. Ensure you have a Frame TV model (not a regular Samsung TV)
2. Check the Connection Status sensor for connection issues
3. Review Home Assistant logs for error messages

### Power Control Not Working

1. SmartThings integration must be properly configured
2. Check that your TV is online in the SmartThings app
3. The integration uses SmartThings for true power control; Art Mode is exposed as a source, not as an "off" state

## Comparison with v1

| Feature | v1 | v2 |
|---------|----|----|
| OAuth Setup | Manual (Client ID/Secret) | Uses built-in SmartThings |
| Token Expiration | 24-hour PAT or OAuth refresh | Handled by SmartThings integration |
| SmartThings Dependency | Optional | Required |
| Setup Complexity | Complex | Simple |
| Source Names | Raw IDs (HDMI1) | Custom names (Apple TV) |
| API Calls | pysmartthings library | Direct HTTP + fallback |

## Dependencies

- **SmartThings Integration** - Built-in Home Assistant integration (required)
- **Vendored samsungtvws library** - Included for WebSocket communication

## Changelog

See [`docs/CHANGELOG.md`](docs/CHANGELOG.md).

## Credits

- Based on the original Samsung Frame Art Mode integration
- Art Mode API implementation from samsungtvws library (NickWaterton fork)
- SmartThings API approach inspired by ha-samsungtv-smart

## License

The integration code under `custom_components/samsung_frame_art_v2/`
(excluding `samsungtvws/`) is licensed under the MIT License — see
[`LICENSE`](LICENSE).

The vendored `custom_components/samsung_frame_art_v2/samsungtvws/` library
is licensed under LGPL-3.0 and has been locally modified — see
[`custom_components/samsung_frame_art_v2/samsungtvws/LICENSE`](custom_components/samsung_frame_art_v2/samsungtvws/LICENSE)
for the full license text and
[`custom_components/samsung_frame_art_v2/samsungtvws/NOTICE`](custom_components/samsung_frame_art_v2/samsungtvws/NOTICE)
for upstream attribution and the modification statement.
