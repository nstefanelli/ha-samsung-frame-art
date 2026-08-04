"""Tests for the SmartThings client `/status` migration and auth hardening.

Covers review 03 findings:

- S#1  `/devices/{id}/states` has no timestamps -> use `/devices/{id}/status`
       and parse `components.main.<capability>.<attribute>.{value,timestamp}`.
- S#3  one shared `OAuth2Session` per SmartThings entry (refresh-token races),
       short-circuit unless the ST entry is LOADED.
- S#5  `samsungvd.mediaInputSource` is the real source; generic
       `mediaInputSource` is a null decoy on these TVs.
- S#8  `execute_command` must inspect `results[].status`.
- S#9  a failed health read must age out the cache (never serve stale ONLINE).
- S#10 retry only 5xx/transport, honor Retry-After on 429, and never let a
       command (POST) failure gate subsequent reads.
- S#11 `UNHEALTHY` maps to offline; `_token_refresh_failing` resets on any
       successful token acquisition.
- S#6 groundwork: `last_success_time` property.

The payload below mirrors a live capture from the bedroom Frame (LS03B):
switch off with a real timestamp, `samsungvd.mediaInputSource` carrying
HDMI3 + a 4-entry source map, the generic `mediaInputSource` null/empty,
`tvChannel` empty and stale, and `powerConsumptionReport` disabled.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

from samsung_frame_art_v2.api.smartthings import (
    SmartThingsClient,
    SmartThingsConfig,
)
from samsung_frame_art_v2.core.errors import SmartThingsError


SWITCH_TS = "2026-08-04T04:03:58.685Z"
SOURCE_TS = "2026-08-03T22:31:12.104Z"
CHANNEL_TS = "2025-12-29T18:02:44.000Z"
POWER_TS = "2026-08-04T03:55:00.000Z"


def _status_payload(*, power_consumption: bool = False) -> dict:
    """A realistic `GET /v1/devices/{id}/status` document."""
    main: dict = {
        "switch": {
            "switch": {"value": "off", "timestamp": SWITCH_TS},
        },
        "samsungvd.mediaInputSource": {
            "inputSource": {"value": "HDMI3", "timestamp": SOURCE_TS},
            "supportedInputSourcesMap": {
                "value": [
                    {"id": "dtv", "name": "TV"},
                    {"id": "HDMI1", "name": "Apple TV"},
                    {"id": "HDMI2", "name": "Xbox"},
                    {"id": "HDMI3", "name": "Sonos Arc"},
                ],
                "timestamp": SOURCE_TS,
            },
        },
        "mediaInputSource": {
            "inputSource": {"value": None, "timestamp": None},
            "supportedInputSources": {"value": [], "timestamp": None},
        },
        "tvChannel": {
            "tvChannel": {"value": "", "timestamp": CHANNEL_TS},
            "tvChannelName": {"value": "", "timestamp": CHANNEL_TS},
        },
        "audioVolume": {"volume": {"value": 7, "unit": "%", "timestamp": SOURCE_TS}},
        "audioMute": {"mute": {"value": "unmuted", "timestamp": SOURCE_TS}},
        "custom.disabledCapabilities": {
            "disabledCapabilities": {
                "value": [
                    "powerConsumptionReport",
                    "samsungvd.ambient",
                ],
                "timestamp": SOURCE_TS,
            }
        },
    }

    if power_consumption:
        main["custom.disabledCapabilities"]["disabledCapabilities"]["value"] = [
            "samsungvd.ambient"
        ]
        main["powerConsumptionReport"] = {
            "powerConsumption": {
                "value": {
                    "energy": 1234567,
                    "deltaEnergy": 42,
                    "power": 12.4,
                    "powerEnergy": 3.1,
                    "persistedEnergy": 0,
                    "energySaved": 0,
                    "start": "2026-08-04T03:40:00Z",
                    "end": "2026-08-04T03:55:00Z",
                },
                "timestamp": POWER_TS,
            }
        }
    else:
        main["powerConsumptionReport"] = {
            "powerConsumption": {"value": None, "timestamp": None}
        }

    return {"components": {"main": main}}


def _build_hass() -> MagicMock:
    hass = MagicMock()
    hass.config_entries = MagicMock()
    hass.config_entries.async_get_entry.return_value = MagicMock(
        data={"token": {"access_token": "abc"}}
    )
    return hass


def _build_client(**kwargs) -> SmartThingsClient:
    return SmartThingsClient(
        _build_hass(),
        SmartThingsConfig(device_id="device-1", entry_id="st-entry-1", **kwargs),
    )


class _FakeResponse:
    """Minimal aiohttp response stand-in usable as an async context manager."""

    def __init__(self, status=200, payload=None, text="", headers=None):
        self.status = status
        self._payload = payload if payload is not None else {}
        self._text = text
        self.headers = headers or {}

    async def json(self):
        return self._payload

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeSession:
    """Returns queued responses; repeats the last one when exhausted."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.calls: list[tuple[str, str]] = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url))
        if len(self._responses) > 1:
            return self._responses.pop(0)
        return self._responses[0]


def _patch_session(responses):
    return patch(
        "samsung_frame_art_v2.api.smartthings.async_get_clientsession",
        return_value=_FakeSession(responses),
    )


# ---------------------------------------------------------------------------
# S#1 / S#5 — /status parsing
# ---------------------------------------------------------------------------


class TestStatusParsing:
    def test_flat_shape_and_timestamps(self) -> None:
        parsed = _build_client()._parse_status(_status_payload())

        assert parsed["switch"] == "off"
        assert parsed["_switch_timestamp"] == SWITCH_TS
        assert parsed["volume"] == 7
        assert parsed["mute"] == "unmuted"
        assert parsed["tvChannelName"] == ""
        assert parsed["_tvChannelName_timestamp"] == CHANNEL_TS

    def test_samsungvd_input_source_wins_over_null_generic(self) -> None:
        parsed = _build_client()._parse_status(_status_payload())

        assert parsed["inputSource"] == "HDMI3"
        assert parsed["_inputSource_timestamp"] == SOURCE_TS
        source_map = parsed["supportedInputSourcesMap"]
        assert isinstance(source_map, list)
        assert len(source_map) == 4
        assert {"id": "HDMI3", "name": "Sonos Arc"} in source_map

    def test_generic_input_source_used_when_samsungvd_absent(self) -> None:
        payload = _status_payload()
        del payload["components"]["main"]["samsungvd.mediaInputSource"]
        payload["components"]["main"]["mediaInputSource"] = {
            "inputSource": {"value": "HDMI1", "timestamp": SOURCE_TS},
            "supportedInputSourcesMap": {
                "value": '[{"id": "HDMI1", "name": "Apple TV"}]',
                "timestamp": SOURCE_TS,
            },
        }

        parsed = _build_client()._parse_status(payload)

        assert parsed["inputSource"] == "HDMI1"
        assert parsed["supportedInputSourcesMap"] == [
            {"id": "HDMI1", "name": "Apple TV"}
        ]

    def test_power_consumption_present(self) -> None:
        parsed = _build_client()._parse_status(
            _status_payload(power_consumption=True)
        )

        assert parsed["power_consumption"] == pytest.approx(12.4)
        assert parsed["_power_consumption_timestamp"] == POWER_TS

    def test_power_consumption_absent_when_capability_disabled(self) -> None:
        parsed = _build_client()._parse_status(_status_payload())

        assert "power_consumption" not in parsed
        assert "_power_consumption_timestamp" not in parsed

    def test_empty_document_never_fabricates_keys(self) -> None:
        parsed = _build_client()._parse_status({"components": {"main": {}}})

        assert parsed == {}

    @pytest.mark.asyncio
    async def test_get_device_status_uses_status_endpoint(self) -> None:
        client = _build_client()
        client._request = AsyncMock(return_value=_status_payload())

        status = await client.get_device_status(force=True)

        client._request.assert_awaited_once()
        method, endpoint = client._request.await_args.args[:2]
        assert method == "GET"
        assert endpoint == "/devices/device-1/status"
        assert status["switch"] == "off"
        assert status["_switch_timestamp"] == SWITCH_TS

    @pytest.mark.asyncio
    async def test_force_bypasses_the_rate_limiter(self) -> None:
        """v3.3: transitional polls (5s) must not park in the 10s limiter."""
        client = _build_client()
        client._request = AsyncMock(return_value=_status_payload())
        client._rate_limiter.acquire = AsyncMock()

        await client.get_device_status(force=True)
        client._rate_limiter.acquire.assert_not_awaited()

        await client.get_device_status()
        client._rate_limiter.acquire.assert_awaited_once()


# ---------------------------------------------------------------------------
# S#8 — command result validation
# ---------------------------------------------------------------------------


class TestCommandResultValidation:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("body", "expected"),
        [
            ({"results": [{"id": "1", "status": "ACCEPTED"}]}, True),
            ({"results": [{"id": "1", "status": "COMPLETED"}]}, True),
            (
                {
                    "results": [
                        {"id": "1", "status": "ACCEPTED"},
                        {"id": "2", "status": "COMPLETED"},
                    ]
                },
                True,
            ),
            ({"results": [{"id": "1", "status": "FAILED"}]}, False),
            ({"results": [{"id": "1", "status": "REFUSED"}]}, False),
            (
                {
                    "results": [
                        {"id": "1", "status": "ACCEPTED"},
                        {"id": "2", "status": "FAILED"},
                    ]
                },
                False,
            ),
            ({"results": []}, False),
            ({}, False),
        ],
    )
    async def test_execute_command_requires_accepted_results(
        self, body: dict, expected: bool
    ) -> None:
        client = _build_client()
        client._request = AsyncMock(return_value=body)

        assert await client.execute_command("switch", "on") is expected

    @pytest.mark.asyncio
    async def test_execute_command_false_on_request_failure(self) -> None:
        client = _build_client()
        client._request = AsyncMock(return_value=None)

        assert await client.execute_command("switch", "on") is False


# ---------------------------------------------------------------------------
# S#6 groundwork — last_success_time
# ---------------------------------------------------------------------------


class TestLastSuccessTime:
    @pytest.mark.asyncio
    async def test_advances_only_on_successful_round_trip(self) -> None:
        client = _build_client()
        client._async_get_token = AsyncMock(return_value="tok")

        assert client.last_success_time is None

        with _patch_session([_FakeResponse(200, _status_payload())]):
            await client._request("GET", "/devices/device-1/status")
        first = client.last_success_time
        assert first is not None

        with _patch_session([_FakeResponse(404, text="nope")]):
            assert await client._request("GET", "/devices/device-1/status") is None
        assert client.last_success_time == first

    @pytest.mark.asyncio
    async def test_not_set_when_no_token(self) -> None:
        client = _build_client()
        client._async_get_token = AsyncMock(return_value=None)

        assert await client._request("GET", "/devices/device-1/status") is None
        assert client.last_success_time is None


# ---------------------------------------------------------------------------
# S#9 — health cache aging
# ---------------------------------------------------------------------------


class TestHealthCacheAging:
    @pytest.mark.asyncio
    async def test_failed_read_ages_out_cached_online(self) -> None:
        client = _build_client()
        client._request = AsyncMock(return_value={"state": "ONLINE"})
        assert await client.get_device_health() == "ONLINE"

        # A failing read must not leave the stale ONLINE servable.
        client._request = AsyncMock(return_value=None)
        assert await client.get_device_health(force=True) is None

        client._request = AsyncMock(return_value=None)
        assert await client.get_device_health() is None
        client._request.assert_awaited()

    @pytest.mark.asyncio
    async def test_force_still_bypasses_cache_and_backoff(self) -> None:
        client = _build_client()
        client._request = AsyncMock(return_value={"state": "ONLINE"})
        assert await client.get_device_health() == "ONLINE"

        client._backoff.record_failure()
        client._request = AsyncMock(return_value={"state": "OFFLINE"})

        assert await client.get_device_health(force=True) == "OFFLINE"
        client._request.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_unhealthy_maps_to_offline(self) -> None:
        client = _build_client()
        client._request = AsyncMock(return_value={"state": "UNHEALTHY"})

        assert await client.async_is_online() is False


# ---------------------------------------------------------------------------
# S#10 — retry predicate, Retry-After, read/write decoupling
# ---------------------------------------------------------------------------


class TestRetryPolicy:
    def test_predicate_retries_transport_and_5xx_only(self) -> None:
        from samsung_frame_art_v2.api.smartthings import _should_retry

        assert _should_retry(aiohttp.ClientError()) is True
        assert _should_retry(asyncio.TimeoutError()) is True
        assert _should_retry(SmartThingsError("boom", status_code=500)) is True
        assert _should_retry(SmartThingsError("boom", status_code=503)) is True
        assert _should_retry(SmartThingsError("rate", status_code=429)) is True
        assert _should_retry(SmartThingsError("nope", status_code=404)) is False
        assert _should_retry(SmartThingsError("nope", status_code=403)) is False
        assert _should_retry(SmartThingsError("nope", status_code=400)) is False

    def test_retry_after_header_honored_and_capped(self) -> None:
        from samsung_frame_art_v2.api.smartthings import (
            MAX_RETRY_AFTER_SLEEP,
            _retry_delay,
        )

        err = SmartThingsError("rate", status_code=429, details={"retry_after": 3.0})
        assert _retry_delay(err, 1.0) == pytest.approx(3.0)

        capped = SmartThingsError(
            "rate", status_code=429, details={"retry_after": 600.0}
        )
        assert _retry_delay(capped, 1.0) == pytest.approx(MAX_RETRY_AFTER_SLEEP)

        plain = SmartThingsError("boom", status_code=500)
        assert _retry_delay(plain, 1.0) == pytest.approx(1.0)

    @pytest.mark.asyncio
    async def test_4xx_is_not_retried(self) -> None:
        client = _build_client()
        client._async_get_token = AsyncMock(return_value="tok")
        session = _FakeSession([_FakeResponse(404, text="not found")])

        with patch(
            "samsung_frame_art_v2.api.smartthings.async_get_clientsession",
            return_value=session,
        ):
            assert await client._request("GET", "/devices/device-1/status") is None

        assert len(session.calls) == 1

    @pytest.mark.asyncio
    async def test_5xx_is_retried(self) -> None:
        client = _build_client()
        client._async_get_token = AsyncMock(return_value="tok")
        session = _FakeSession([_FakeResponse(503, text="unavailable")])

        with patch(
            "samsung_frame_art_v2.api.smartthings.async_get_clientsession",
            return_value=session,
        ), patch("samsung_frame_art_v2.core.retry.asyncio.sleep", AsyncMock()):
            assert await client._request("GET", "/devices/device-1/status") is None

        # max_retries=2 -> 3 attempts total
        assert len(session.calls) == 3

    @pytest.mark.asyncio
    async def test_429_sleeps_for_retry_after(self) -> None:
        client = _build_client()
        client._async_get_token = AsyncMock(return_value="tok")
        session = _FakeSession(
            [
                _FakeResponse(429, text="slow down", headers={"Retry-After": "3"}),
                _FakeResponse(200, _status_payload()),
            ]
        )
        sleeper = AsyncMock()

        with patch(
            "samsung_frame_art_v2.api.smartthings.async_get_clientsession",
            return_value=session,
        ), patch("samsung_frame_art_v2.core.retry.asyncio.sleep", sleeper):
            result = await client._request("GET", "/devices/device-1/status")

        assert result is not None
        sleeper.assert_awaited_once()
        assert sleeper.await_args.args[0] == pytest.approx(3.0)

    @pytest.mark.asyncio
    async def test_command_failure_does_not_gate_reads(self) -> None:
        client = _build_client()
        client._async_get_token = AsyncMock(return_value="tok")

        with _patch_session([_FakeResponse(500, text="boom")]), patch(
            "samsung_frame_art_v2.core.retry.asyncio.sleep", AsyncMock()
        ):
            assert await client.execute_command("switch", "on") is False

        assert client.is_in_backoff is False

    @pytest.mark.asyncio
    async def test_read_failure_still_gates_reads(self) -> None:
        client = _build_client()
        client._async_get_token = AsyncMock(return_value="tok")

        with _patch_session([_FakeResponse(500, text="boom")]), patch(
            "samsung_frame_art_v2.core.retry.asyncio.sleep", AsyncMock()
        ):
            assert await client.get_device_status(force=True) is None

        assert client.is_in_backoff is True


# ---------------------------------------------------------------------------
# S#3 / S#11 — OAuth session sharing and entry state gating
# ---------------------------------------------------------------------------


class TestOAuthSession:
    @pytest.fixture(autouse=True)
    def _clear_sessions(self):
        from samsung_frame_art_v2.api import smartthings as st_mod

        st_mod._OAUTH_SESSIONS.clear()
        yield
        st_mod._OAUTH_SESSIONS.clear()

    @staticmethod
    def _loaded_entry() -> MagicMock:
        from homeassistant.config_entries import ConfigEntryState

        entry = MagicMock()
        entry.entry_id = "st-entry-1"
        entry.domain = "smartthings"
        entry.state = ConfigEntryState.LOADED
        entry.data = {
            "auth_implementation": "cloud",
            "token": {"access_token": "stored-token"},
        }
        return entry

    @pytest.mark.asyncio
    async def test_session_is_cached_per_entry(self) -> None:
        from samsung_frame_art_v2.api import smartthings as st_mod

        entry = self._loaded_entry()
        hass = MagicMock()
        hass.config_entries.async_get_entry.return_value = entry
        client = SmartThingsClient(
            hass, SmartThingsConfig(device_id="d", entry_id="st-entry-1")
        )

        session = MagicMock()
        session.config_entry = entry
        session.async_ensure_token_valid = AsyncMock()
        session.token = {"access_token": "fresh-token"}

        with patch.object(
            st_mod.config_entry_oauth2_flow,
            "async_get_config_entry_implementation",
            AsyncMock(return_value=MagicMock()),
        ), patch.object(
            st_mod.config_entry_oauth2_flow, "OAuth2Session", return_value=session
        ) as session_cls:
            assert await client._async_get_token() == "fresh-token"
            assert await client._async_get_token() == "fresh-token"

        assert session_cls.call_count == 1
        assert st_mod._OAUTH_SESSIONS["st-entry-1"] is session

    @pytest.mark.asyncio
    async def test_concurrent_first_calls_share_one_session(self) -> None:
        """Two coordinators racing the first token fetch must not build two
        OAuth2Sessions — each has its own refresh lock, and two refreshes of
        the same rotating refresh token destroy the grant (S#3)."""
        from samsung_frame_art_v2.api import smartthings as st_mod

        entry = self._loaded_entry()
        hass = MagicMock()
        hass.config_entries.async_get_entry.return_value = entry
        client_a = SmartThingsClient(
            hass, SmartThingsConfig(device_id="d-a", entry_id="st-entry-1")
        )
        client_b = SmartThingsClient(
            hass, SmartThingsConfig(device_id="d-b", entry_id="st-entry-1")
        )

        async def _slow_impl(*args, **kwargs):
            # Yield control so both callers are past the cache miss before
            # either one stores a session.
            await asyncio.sleep(0)
            return MagicMock()

        def _make_session(*args, **kwargs):
            session = MagicMock()
            session.config_entry = entry
            session.async_ensure_token_valid = AsyncMock()
            session.token = {"access_token": "fresh-token"}
            return session

        with patch.object(
            st_mod.config_entry_oauth2_flow,
            "async_get_config_entry_implementation",
            AsyncMock(side_effect=_slow_impl),
        ), patch.object(
            st_mod.config_entry_oauth2_flow,
            "OAuth2Session",
            side_effect=_make_session,
        ):
            session_a, session_b = await asyncio.gather(
                client_a._async_get_oauth_session(entry),
                client_b._async_get_oauth_session(entry),
            )

        assert session_a is session_b
        assert st_mod._OAUTH_SESSIONS["st-entry-1"] is session_a

    @pytest.mark.asyncio
    async def test_short_circuits_when_entry_not_loaded(self) -> None:
        from homeassistant.config_entries import ConfigEntryState
        from samsung_frame_art_v2.api import smartthings as st_mod

        entry = self._loaded_entry()
        entry.state = ConfigEntryState.NOT_LOADED
        hass = MagicMock()
        hass.config_entries.async_get_entry.return_value = entry
        client = SmartThingsClient(
            hass, SmartThingsConfig(device_id="d", entry_id="st-entry-1")
        )

        with patch.object(
            st_mod.config_entry_oauth2_flow,
            "async_get_config_entry_implementation",
            AsyncMock(),
        ) as impl:
            assert await client._async_get_token() is None

        impl.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_stored_token_fallback_resets_refresh_failing(self) -> None:
        from samsung_frame_art_v2.api import smartthings as st_mod

        entry = self._loaded_entry()
        hass = MagicMock()
        hass.config_entries.async_get_entry.return_value = entry
        client = SmartThingsClient(
            hass, SmartThingsConfig(device_id="d", entry_id="st-entry-1")
        )
        client._token_refresh_failing = True

        with patch.object(
            st_mod.config_entry_oauth2_flow,
            "async_get_config_entry_implementation",
            AsyncMock(side_effect=ValueError("no implementation")),
        ):
            assert await client._async_get_token() == "stored-token"

        assert client._token_refresh_failing is False
        # ...which is exactly why it must not be exported: the streak flag is
        # the diagnostic Task 4 should read.
        stats = client.get_stats()
        assert "token_refresh_failing" not in stats
        assert stats["token_refresh_warned"] is True

    @pytest.mark.asyncio
    async def test_cached_session_replaced_when_entry_object_changes(self) -> None:
        from samsung_frame_art_v2.api import smartthings as st_mod

        entry = self._loaded_entry()
        hass = MagicMock()
        hass.config_entries.async_get_entry.return_value = entry
        client = SmartThingsClient(
            hass, SmartThingsConfig(device_id="d", entry_id="st-entry-1")
        )

        stale_session = MagicMock()
        stale_session.config_entry = MagicMock()  # a different (reloaded) entry
        st_mod._OAUTH_SESSIONS["st-entry-1"] = stale_session

        session = MagicMock()
        session.config_entry = entry
        session.async_ensure_token_valid = AsyncMock()
        session.token = {"access_token": "fresh-token"}

        with patch.object(
            st_mod.config_entry_oauth2_flow,
            "async_get_config_entry_implementation",
            AsyncMock(return_value=MagicMock()),
        ), patch.object(
            st_mod.config_entry_oauth2_flow, "OAuth2Session", return_value=session
        ):
            assert await client._async_get_token() == "fresh-token"

        assert st_mod._OAUTH_SESSIONS["st-entry-1"] is session
