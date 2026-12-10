"""Tests for autoplay, playback speed, up next and subtitles."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

from freezegun.api import FrozenDateTimeFactory
import pytest
from pyytlounge import (
    AutoplayModeChangedEvent,
    AutoplayUpNextEvent,
    NowPlayingEvent,
    PlaybackSpeedEvent,
    PlaybackStateEvent,
    SubtitlesTrackEvent,
    VolumeChangedEvent,
)

from custom_components.youtube_on_tv.const import DOMAIN, SETTLE_DELAY
from custom_components.youtube_on_tv.coordinator import (
    PlayerStatus,
    TvState,
    _LoungeApi,
    _position_overrun,
    current_position,
)
from homeassistant.components.select import (
    ATTR_OPTION,
    DOMAIN as SELECT_DOMAIN,
    SERVICE_SELECT_OPTION,
)
from homeassistant.components.switch import DOMAIN as SWITCH_DOMAIN
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_ENTITY_PICTURE,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_OFF,
    STATE_ON,
    STATE_PAUSED,
    STATE_PLAYING,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .conftest import ENTRY_DATA, FakeLounge
from .harness import (
    MockConfigEntry,
    async_fire_time_changed,
)

PREFIX = "youtube_on_samsung_neo_qled"
AUTOPLAY_ID = f"switch.{PREFIX}_autoplay"
SPEED_ID = f"select.{PREFIX}_playback_speed"
UP_NEXT_ID = f"sensor.{PREFIX}_up_next"
SUBTITLES_ID = f"sensor.{PREFIX}_subtitles"
SUBTITLES_SWITCH_ID = f"switch.{PREFIX}_subtitles"
SESSION_SWITCH_ID = f"switch.{PREFIX}_remote_session"
QUALITY_ID = f"sensor.{PREFIX}_video_quality"
PLAYER_ID = f"media_player.{PREFIX}"
VIDEO_ID = "Yeke1krzPFM"
NEXT_ID = "SJZe9WkKcVc"


def _now_playing(video_id: str | None, state: str = "1") -> NowPlayingEvent:
    data = {"state": state}
    if video_id:
        data |= {"videoId": video_id, "currentTime": "10", "duration": "200"}
    return NowPlayingEvent(data)


async def _settle(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    freezer.tick(timedelta(seconds=SETTLE_DELAY + 0.1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def test_autoplay_switch(
    hass: HomeAssistant, init_integration: FakeLounge, freezer: FrozenDateTimeFactory
) -> None:
    """The switch follows the TV's autoplay setting and changes it."""
    assert hass.states.get(AUTOPLAY_ID).state == STATE_UNKNOWN
    entry = er.async_get(hass).async_get(AUTOPLAY_ID)
    assert entry.entity_category == "config"

    listener = init_integration.listener
    await listener.autoplay_changed(
        AutoplayModeChangedEvent({"autoplayMode": "ENABLED"})
    )
    await hass.async_block_till_done()
    assert hass.states.get(AUTOPLAY_ID).state == STATE_ON

    await hass.services.async_call(
        SWITCH_DOMAIN, SERVICE_TURN_OFF, {ATTR_ENTITY_ID: AUTOPLAY_ID}, blocking=True
    )
    init_integration.set_auto_play_mode.assert_awaited_once_with(False)
    await hass.services.async_call(
        SWITCH_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: AUTOPLAY_ID}, blocking=True
    )
    init_integration.set_auto_play_mode.assert_awaited_with(True)

    await listener.autoplay_changed(
        AutoplayModeChangedEvent({"autoplayMode": "DISABLED"})
    )
    await hass.async_block_till_done()
    assert hass.states.get(AUTOPLAY_ID).state == STATE_OFF

    await listener.autoplay_changed(
        AutoplayModeChangedEvent({"autoplayMode": "UNSUPPORTED"})
    )
    await _settle(hass, freezer)
    assert hass.states.get(AUTOPLAY_ID).state == STATE_UNAVAILABLE


async def test_settings_survive_playback_stopping(
    hass: HomeAssistant, init_integration: FakeLounge
) -> None:
    """Autoplay and speed are app settings, kept when the player goes off."""
    listener = init_integration.listener
    await listener.autoplay_changed(
        AutoplayModeChangedEvent({"autoplayMode": "ENABLED"})
    )
    await listener.playback_speed_changed(PlaybackSpeedEvent({"playbackSpeed": "1.5"}))
    await listener.now_playing_changed(_now_playing(VIDEO_ID))
    await listener.disconnected(None)
    await hass.async_block_till_done()

    assert hass.states.get(PLAYER_ID).state == STATE_OFF
    assert hass.states.get(AUTOPLAY_ID).state == STATE_ON
    assert hass.states.get(SPEED_ID).state == "1_5"


@pytest.mark.parametrize(
    ("speed", "expected"),
    [
        ("1", "1"),
        ("1.0", "1"),
        ("0.25", "0_25"),
        ("1.75", "1_75"),
        ("1.1", STATE_UNKNOWN),
    ],
)
async def test_playback_speed_state(
    hass: HomeAssistant, init_integration: FakeLounge, speed: str, expected: str
) -> None:
    """Reported speeds map to the select's options."""
    assert hass.states.get(SPEED_ID).state == STATE_UNKNOWN
    await init_integration.listener.playback_speed_changed(
        PlaybackSpeedEvent({"playbackSpeed": speed})
    )
    await hass.async_block_till_done()
    assert hass.states.get(SPEED_ID).state == expected


@pytest.mark.parametrize(
    ("speed", "expected"), [(None, 60), (1, 60), (2, 70), (0.5, 55)]
)
def test_position_follows_playback_speed(
    freezer: FrozenDateTimeFactory, speed: float | None, expected: float
) -> None:
    """The position moves at the playback speed."""
    state = TvState(
        status=PlayerStatus.PLAYING,
        video_id=VIDEO_ID,
        position=50,
        position_updated_at=dt_util.utcnow(),
        duration=200,
        playback_speed=speed,
    )
    freezer.tick(timedelta(seconds=10))
    assert current_position(state) == expected
    assert current_position(replace(state, status=PlayerStatus.PAUSED)) == 50


def test_overrun_follows_playback_speed(freezer: FrozenDateTimeFactory) -> None:
    """A slowed-down video near its end isn't taken as played past it."""
    state = TvState(
        status=PlayerStatus.PLAYING,
        video_id=VIDEO_ID,
        position=190,
        position_updated_at=dt_util.utcnow(),
        duration=200,
    )
    freezer.tick(timedelta(seconds=60))
    assert _position_overrun(replace(state, playback_speed=1))
    assert not _position_overrun(replace(state, playback_speed=0.5))


async def test_speed_change_keeps_the_position_reached(
    hass: HomeAssistant, init_integration: FakeLounge, freezer: FrozenDateTimeFactory
) -> None:
    """A new speed applies from the change on, not to the time played before."""
    coordinator = hass.config_entries.async_entries(DOMAIN)[0].runtime_data
    listener = init_integration.listener
    await listener.now_playing_changed(_now_playing(VIDEO_ID))
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=10))
    await listener.playback_speed_changed(PlaybackSpeedEvent({"playbackSpeed": "2"}))
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=5))
    # 10 s from 10 s at 1x, then 5 s at 2x.
    assert current_position(coordinator.data) == pytest.approx(30)


async def test_playback_speed_select(
    hass: HomeAssistant, init_integration: FakeLounge
) -> None:
    """Selecting a speed sends it to the TV."""
    await hass.services.async_call(
        SELECT_DOMAIN,
        SERVICE_SELECT_OPTION,
        {ATTR_ENTITY_ID: SPEED_ID, ATTR_OPTION: "1_25"},
        blocking=True,
    )
    init_integration.set_playback_speed.assert_awaited_once_with(1.25)


async def test_up_next(hass: HomeAssistant, init_integration: FakeLounge) -> None:
    """Up next shows the queued video, and clears once it starts playing."""
    listener = init_integration.listener
    await listener.now_playing_changed(_now_playing(VIDEO_ID))
    await listener.autoplay_up_next_changed(AutoplayUpNextEvent({"videoId": NEXT_ID}))
    await hass.async_block_till_done()

    state = hass.states.get(UP_NEXT_ID)
    assert state.state == "Dolor y Gloria"
    assert state.attributes["video_id"] == NEXT_ID
    assert state.attributes[ATTR_ENTITY_PICTURE] == (
        f"https://i.ytimg.com/vi/{NEXT_ID}/hqdefault.jpg"
    )

    await listener.now_playing_changed(_now_playing(NEXT_ID))
    await hass.async_block_till_done()
    assert hass.states.get(UP_NEXT_ID).state == STATE_UNKNOWN


async def test_up_next_cleared_when_idle(
    hass: HomeAssistant, init_integration: FakeLounge
) -> None:
    """Up next and subtitles belong to the video and clear with it."""
    listener = init_integration.listener
    await listener.now_playing_changed(_now_playing(VIDEO_ID))
    await listener.autoplay_up_next_changed(AutoplayUpNextEvent({"videoId": NEXT_ID}))
    await listener.subtitles_track_changed(
        SubtitlesTrackEvent({"videoId": VIDEO_ID, "languageName": "English"})
    )
    await listener.now_playing_changed(_now_playing(None, "-1"))
    await hass.async_block_till_done()

    assert hass.states.get(UP_NEXT_ID).state == STATE_UNKNOWN
    # Subtitles are an app setting, kept until the TV reports a change.
    assert hass.states.get(SUBTITLES_ID).state == "English"


async def test_subtitles(hass: HomeAssistant, init_integration: FakeLounge) -> None:
    """Subtitles show the language, "off", and ignore other videos' tracks."""
    listener = init_integration.listener
    await listener.now_playing_changed(_now_playing(VIDEO_ID))
    await listener.subtitles_track_changed(
        SubtitlesTrackEvent(
            {"videoId": VIDEO_ID, "languageCode": "es", "languageName": "Spanish"}
        )
    )
    await hass.async_block_till_done()
    assert hass.states.get(SUBTITLES_ID).state == "Spanish"

    await listener.subtitles_track_changed(
        SubtitlesTrackEvent({"videoId": "otherVideo1", "languageName": "German"})
    )
    await hass.async_block_till_done()
    assert hass.states.get(SUBTITLES_ID).state == "Spanish"

    await listener.subtitles_track_changed(SubtitlesTrackEvent({"videoId": VIDEO_ID}))
    await hass.async_block_till_done()
    assert hass.states.get(SUBTITLES_ID).state == "off"

    # A new video keeps the setting; the TV reports it again if it changes.
    await listener.now_playing_changed(_now_playing(NEXT_ID))
    await hass.async_block_till_done()
    assert hass.states.get(SUBTITLES_ID).state == "off"


async def test_setting_events_do_not_cut_settling(
    hass: HomeAssistant,
    init_integration: FakeLounge,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A speed event during a seek doesn't publish the seek's brief pause."""
    listener = init_integration.listener
    await listener.now_playing_changed(_now_playing(VIDEO_ID))
    await hass.async_block_till_done()
    states: list[str] = []
    hass.bus.async_listen(
        "state_changed",
        lambda event: (
            states.append(event.data["new_state"].state)
            if event.data["entity_id"] == PLAYER_ID
            else None
        ),
    )

    await listener.playback_state_changed(
        PlaybackStateEvent({"state": "2", "currentTime": "50", "duration": "200"})
    )
    await listener.playback_speed_changed(PlaybackSpeedEvent({"playbackSpeed": "1"}))
    await listener.playback_state_changed(
        PlaybackStateEvent({"state": "1", "currentTime": "50", "duration": "200"})
    )
    freezer.tick(timedelta(seconds=SETTLE_DELAY + 0.1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert STATE_PAUSED not in states
    assert hass.states.get(PLAYER_ID).state == STATE_PLAYING
    assert hass.states.get(SPEED_ID).state == "1"


async def test_commands_update_state_immediately(
    hass: HomeAssistant, init_integration: FakeLounge
) -> None:
    """HA shows the new setting at once; the TV confirms it seconds later."""
    await hass.services.async_call(
        SELECT_DOMAIN,
        SERVICE_SELECT_OPTION,
        {ATTR_ENTITY_ID: SPEED_ID, ATTR_OPTION: "1_5"},
        blocking=True,
    )
    assert hass.states.get(SPEED_ID).state == "1_5"

    await hass.services.async_call(
        SWITCH_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: AUTOPLAY_ID}, blocking=True
    )
    assert hass.states.get(AUTOPLAY_ID).state == STATE_ON

    # The TV's own report still wins.
    await init_integration.listener.autoplay_changed(
        AutoplayModeChangedEvent({"autoplayMode": "DISABLED"})
    )
    await hass.async_block_till_done()
    assert hass.states.get(AUTOPLAY_ID).state == STATE_OFF


async def test_failed_command_does_not_change_state(
    hass: HomeAssistant, init_integration: FakeLounge
) -> None:
    """A rejected command leaves the state alone."""
    init_integration.set_playback_speed.return_value = False
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            SELECT_DOMAIN,
            SERVICE_SELECT_OPTION,
            {ATTR_ENTITY_ID: SPEED_ID, ATTR_OPTION: "2"},
            blocking=True,
        )
    assert hass.states.get(SPEED_ID).state == STATE_UNKNOWN


async def test_autoplay_unsupported_flicker(
    hass: HomeAssistant, init_integration: FakeLounge, freezer: FrozenDateTimeFactory
) -> None:
    """The TV briefly reports autoplay as unsupported when connecting."""
    listener = init_integration.listener
    await listener.autoplay_changed(
        AutoplayModeChangedEvent({"autoplayMode": "UNSUPPORTED"})
    )
    await listener.autoplay_changed(
        AutoplayModeChangedEvent({"autoplayMode": "ENABLED"})
    )
    await _settle(hass, freezer)
    assert hass.states.get(AUTOPLAY_ID).state == STATE_ON

    # A TV that really doesn't support it still ends up unavailable.
    await listener.autoplay_changed(
        AutoplayModeChangedEvent({"autoplayMode": "UNSUPPORTED"})
    )
    await hass.async_block_till_done()
    assert hass.states.get(AUTOPLAY_ID).state == STATE_ON
    await _settle(hass, freezer)
    assert hass.states.get(AUTOPLAY_ID).state == STATE_UNAVAILABLE


async def test_video_quality(
    hass: HomeAssistant, init_integration: FakeLounge, mock_config_entry
) -> None:
    """The resolution the TV reports shows up as a sensor."""
    coordinator = mock_config_entry.runtime_data
    await init_integration.listener.now_playing_changed(_now_playing(VIDEO_ID))
    await hass.async_block_till_done()
    assert hass.states.get(QUALITY_ID).state == STATE_UNKNOWN

    coordinator.handle_video_quality(
        {
            "videoId": VIDEO_ID,
            "qualityLevel": "1080",
            "availableQualityLevels": "[0,1080,720,480,360,240,144]",
        }
    )
    await hass.async_block_till_done()
    state = hass.states.get(QUALITY_ID)
    assert state.state == "1080"
    assert state.attributes["available_levels"] == [0, 1080, 720, 480, 360, 240, 144]

    # A report for another video is ignored, and bad data doesn't break it.
    coordinator.handle_video_quality({"videoId": "otherVideo1", "qualityLevel": "144"})
    coordinator.handle_video_quality(
        {"videoId": VIDEO_ID, "qualityLevel": "720", "availableQualityLevels": "junk"}
    )
    await hass.async_block_till_done()
    state = hass.states.get(QUALITY_ID)
    assert state.state == "720"
    assert state.attributes["available_levels"] is None

    # It belongs to the video, so it clears when playback stops.
    await init_integration.listener.now_playing_changed(_now_playing(None, "-1"))
    await hass.async_block_till_done()
    assert hass.states.get(QUALITY_ID).state == STATE_UNKNOWN


async def test_video_quality_event_is_picked_up(hass: HomeAssistant) -> None:
    """The library doesn't dispatch onVideoQualityChanged, so we hook it."""
    coordinator = MagicMock()
    api = _LoungeApi(coordinator, "test")
    await api._process_event("onVideoQualityChanged", [{"qualityLevel": "720"}])
    coordinator.handle_video_quality.assert_called_once_with({"qualityLevel": "720"})
    # Events the library knows about still reach it.
    api.event_listener = AsyncMock()
    await api._process_event("onVolumeChanged", [{"volume": "50", "muted": "false"}])
    api.event_listener.volume_changed.assert_awaited_once()


async def test_subtitles_switch(
    hass: HomeAssistant, init_integration: FakeLounge
) -> None:
    """Subtitles can be turned off and back on in the last language used."""
    listener = init_integration.listener
    await listener.now_playing_changed(_now_playing(VIDEO_ID))
    assert hass.states.get(SUBTITLES_SWITCH_ID).state == STATE_UNKNOWN

    await listener.subtitles_track_changed(
        SubtitlesTrackEvent(
            {
                "videoId": VIDEO_ID,
                "languageCode": "es",
                "languageName": "Español",
                "kind": "asr",
                "style": '{"color": "#fff"}',
            }
        )
    )
    await hass.async_block_till_done()
    assert hass.states.get(SUBTITLES_SWITCH_ID).state == STATE_ON
    attrs = hass.states.get(SUBTITLES_ID).attributes
    assert attrs["language_code"] == "es"
    assert attrs["kind"] == "asr"
    assert attrs["style"] == {"color": "#fff"}

    await hass.services.async_call(
        SWITCH_DOMAIN,
        SERVICE_TURN_OFF,
        {ATTR_ENTITY_ID: SUBTITLES_SWITCH_ID},
        blocking=True,
    )
    init_integration.set_closed_captions.assert_awaited_once_with(None, VIDEO_ID)
    assert hass.states.get(SUBTITLES_SWITCH_ID).state == STATE_OFF
    assert hass.states.get(SUBTITLES_ID).state == "off"

    await hass.services.async_call(
        SWITCH_DOMAIN,
        SERVICE_TURN_ON,
        {ATTR_ENTITY_ID: SUBTITLES_SWITCH_ID},
        blocking=True,
    )
    init_integration.set_closed_captions.assert_awaited_with("es", VIDEO_ID)
    assert hass.states.get(SUBTITLES_SWITCH_ID).state == STATE_ON
    assert hass.states.get(SUBTITLES_ID).state == "Español"


async def test_subtitles_switch_errors(
    hass: HomeAssistant, init_integration: FakeLounge
) -> None:
    """Turning subtitles on needs a known language and a playing video."""
    await init_integration.listener.now_playing_changed(_now_playing(VIDEO_ID))
    await hass.async_block_till_done()
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            SWITCH_DOMAIN,
            SERVICE_TURN_ON,
            {ATTR_ENTITY_ID: SUBTITLES_SWITCH_ID},
            blocking=True,
        )
    assert err.value.translation_key == "no_subtitles_language"

    await init_integration.listener.now_playing_changed(_now_playing(None, "-1"))
    await hass.async_block_till_done()
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            SWITCH_DOMAIN,
            SERVICE_TURN_OFF,
            {ATTR_ENTITY_ID: SUBTITLES_SWITCH_ID},
            blocking=True,
        )
    assert err.value.translation_key == "no_video"
    init_integration.set_closed_captions.assert_not_awaited()


async def test_remote_session_switch(
    hass: HomeAssistant,
    init_integration: FakeLounge,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Turning the session off disconnects, so the TV can play Shorts."""
    assert hass.states.get(SESSION_SWITCH_ID).state == STATE_ON
    assert hass.states.get(PLAYER_ID).state != STATE_UNAVAILABLE

    await hass.services.async_call(
        SWITCH_DOMAIN,
        SERVICE_TURN_OFF,
        {ATTR_ENTITY_ID: SESSION_SWITCH_ID},
        blocking=True,
    )
    await hass.async_block_till_done()

    init_integration.disconnect.assert_awaited_once()
    assert hass.states.get(SESSION_SWITCH_ID).state == STATE_OFF
    assert hass.states.get(PLAYER_ID).state == STATE_UNAVAILABLE
    # The choice is remembered, so a restart doesn't reconnect silently.
    assert mock_config_entry.options["session_enabled"] is False

    init_integration.subscribed.clear()
    await hass.services.async_call(
        SWITCH_DOMAIN,
        SERVICE_TURN_ON,
        {ATTR_ENTITY_ID: SESSION_SWITCH_ID},
        blocking=True,
    )
    await init_integration.subscribed.wait()
    await hass.async_block_till_done()

    assert hass.states.get(SESSION_SWITCH_ID).state == STATE_ON
    assert hass.states.get(PLAYER_ID).state != STATE_UNAVAILABLE
    assert mock_config_entry.options["session_enabled"] is True


async def test_remote_session_switch_on_twice(
    hass: HomeAssistant,
    init_integration: FakeLounge,
) -> None:
    """Turning the session on while it's on doesn't start a second one.

    The second session would keep reconnecting after the switch is turned
    off, so the TV would still see Home Assistant as a connected remote.
    """
    await hass.services.async_call(
        SWITCH_DOMAIN,
        SERVICE_TURN_ON,
        {ATTR_ENTITY_ID: SESSION_SWITCH_ID},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert init_integration.subscribe.await_count == 1

    await hass.services.async_call(
        SWITCH_DOMAIN,
        SERVICE_TURN_OFF,
        {ATTR_ENTITY_ID: SESSION_SWITCH_ID},
        blocking=True,
    )
    # Give a stray session the time to reconnect, as it would at once.
    for _ in range(20):
        await asyncio.sleep(0.01)

    assert init_integration.connect.await_count == 1
    assert not init_integration.connected()
    assert hass.states.get(PLAYER_ID).state == STATE_UNAVAILABLE


async def test_session_disabled_at_startup(
    hass: HomeAssistant,
    mock_lounge: list[FakeLounge],
    mock_app_state: AsyncMock,
) -> None:
    """A TV left disconnected stays disconnected after a restart."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Samsung Neo QLED",
        unique_id="uuid:disabled",
        data=dict(ENTRY_DATA),
        options={"session_enabled": False},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    api = mock_lounge[0]
    api.connect.assert_not_awaited()
    assert hass.states.get(SESSION_SWITCH_ID).state == STATE_OFF
    assert hass.states.get(PLAYER_ID).state == STATE_UNAVAILABLE


async def test_app_volume_state(
    hass: HomeAssistant, init_integration: FakeLounge
) -> None:
    """The player shows the YouTube app's own volume and mute."""
    listener = init_integration.listener
    await listener.now_playing_changed(_now_playing(VIDEO_ID))
    await listener.volume_changed(VolumeChangedEvent({"volume": "40", "muted": "true"}))
    await hass.async_block_till_done()

    state = hass.states.get(PLAYER_ID)
    assert state.attributes["volume_level"] == 0.4
    assert state.attributes["is_volume_muted"] is True


async def test_app_volume_commands(
    hass: HomeAssistant, init_integration: FakeLounge
) -> None:
    """Volume and mute actions send the YouTube app's own commands."""
    listener = init_integration.listener
    await listener.now_playing_changed(_now_playing(VIDEO_ID))
    await listener.volume_changed(
        VolumeChangedEvent({"volume": "40", "muted": "false"})
    )
    await hass.async_block_till_done()

    for service, data in (
        ("volume_set", {"volume_level": 0.25}),
        ("volume_up", {}),
        ("volume_mute", {"is_volume_muted": True}),
        ("volume_mute", {"is_volume_muted": False}),
    ):
        await hass.services.async_call(
            "media_player",
            service,
            {ATTR_ENTITY_ID: PLAYER_ID, **data},
            blocking=True,
        )

    assert [c.args for c in init_integration.set_volume.await_args_list] == [
        (25,),
        (50,),
    ]
    assert [c.args for c in init_integration.set_muted.await_args_list] == [
        (True, 40),
        (False, 40),
    ]


async def test_app_unmute_never_sends_zero_volume(
    hass: HomeAssistant, init_integration: FakeLounge
) -> None:
    """Unmuting with no usable volume known restores full volume."""
    listener = init_integration.listener
    await listener.now_playing_changed(_now_playing(VIDEO_ID))
    await listener.volume_changed(VolumeChangedEvent({"volume": "0", "muted": "true"}))
    await hass.async_block_till_done()

    await hass.services.async_call(
        "media_player",
        "volume_mute",
        {ATTR_ENTITY_ID: PLAYER_ID, "is_volume_muted": False},
        blocking=True,
    )

    init_integration.set_muted.assert_awaited_once_with(False, 100)
