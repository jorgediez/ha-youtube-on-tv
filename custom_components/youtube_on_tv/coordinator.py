"""Lounge session and playback state for YouTube on TV."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import contextlib
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
import json
import logging
import time
from typing import TYPE_CHECKING, Any
import uuid

import aiohttp
from pyytlounge import (
    AdPlayingEvent,
    AdStateEvent,
    AutoplayModeChangedEvent,
    AutoplayUpNextEvent,
    DisconnectedEvent,
    EventListener,
    NowPlayingEvent,
    PlaybackSpeedEvent,
    PlaybackStateEvent,
    State,
    SubtitlesTrackEvent,
    YtLoungeApi,
)
from pyytlounge.exceptions import (
    NotConnectedException,
    NotLinkedException,
    NotSupportedException,
)
import voluptuous as vol

from homeassistant.const import CONF_HOST
from homeassistant.core import CALLBACK_TYPE, Context, HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.script import Script, async_validate_actions_config
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import (
    AD_END_GRACE,
    AD_MAX_AD_SECONDS,
    AD_OVERRUN,
    AD_RESUME_POSITION,
    APP_STATE_INTERVAL,
    CONF_APP_URL,
    CONF_OPEN_ACTIONS,
    CONF_SCREEN_ID,
    CONF_SESSION_ENABLED,
    DOMAIN,
    LOGGER,
    LOUNGE_DEVICE_NAME,
    OPEN_TIMEOUT,
    OUTAGE_WARNING_DELAY,
    POSITION_OVERRUN,
    POSITION_TOLERANCE,
    RECONNECT_MAX_DELAY,
    RECONNECT_MIN_DELAY,
    SETTLE_DELAY,
    STALE_CHECK_INTERVAL,
    STALE_REPLY_TIMEOUT,
)
from .dial import (
    DialError,
    async_get_app_state,
    async_get_run_url,
    async_launch_app,
    async_stop_app,
)

if TYPE_CHECKING:
    from . import YouTubeOnTvConfigEntry

OEMBED_URL = "https://www.youtube.com/oembed"
THUMBNAIL_URL = "https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
MAX_TITLE_CACHE = 200
# oEmbed requests at once; a long playlist would otherwise send one per video.
MAX_TITLE_FETCHES = 4
SUBTITLES_OFF = "off"

# Errors from pyytlounge when YouTube doesn't return a lounge token for the
# screen id, i.e. the TV revoked or rotated it.
_AUTH_ERRORS = (KeyError, IndexError, TypeError, ValueError)
_CONNECTION_ERRORS = (aiohttp.ClientError, TimeoutError)
# Namespace of the id Home Assistant presents to YouTube as a remote, one per
# config entry. Never change it: a new id leaves the old remote behind.
_REMOTE_ID_NAMESPACE = uuid.UUID("700dd796-7c7d-47d4-affc-a4d549deef84")
# Consecutive link failures in the background before asking to re-pair, so
# a transient bad reply from YouTube doesn't trigger a reauth.
MAX_AUTH_FAILURES = 3
# A subscribe call shorter than this is followed by a pause, to avoid a
# tight loop if the server keeps ending requests immediately.
MIN_SUBSCRIBE_SECONDS = 1.0
# YouTube sends something on the event stream at least every 30 seconds, a
# "noop" when nothing else happens. A stream silent for longer than this died
# without closing, for example when a router dropped the connection, and
# pyytlounge would wait on it forever: the entities would stay on the last
# state with nothing updating them. It is then reopened. iSponsorBlockTV
# reopens after 60 seconds for the same reason; this leaves a wider margin.
LOUNGE_SILENCE_SECONDS = 90.0
# Ad states that mean an ad is on screen. Other labels arrive as an ad ends.
_AD_RUNNING_STATES = (State.Playing, State.Advertisement, State.Starting)
# While waiting for the app to come online after the open actions, the TV is
# asked what's playing this often: a screen that just came online answers.
OPEN_POLL_SECONDS = 2.0

# After a queue change from Home Assistant, the TV keeps reporting the old
# queue for a moment; reports that don't match the change are ignored for up
# to this many seconds, so the list doesn't jump back and forth.
QUEUE_SETTLE_SECONDS = 5.0

# Not every "now playing" report carries the queue, so there may be none known
# yet when a video is added, for example right after connecting. The TV is
# asked and given this long to answer, because adding to a queue it reported
# is reliable while "addVideo" is not.
QUEUE_REQUEST_SECONDS = 3.0
# Seconds to wait for the TV to join the session after opening YouTube on it.
LAUNCH_TIMEOUT = 20
# A video sent as soon as the TV joins the session may be lost: the app then
# restores the video it showed last, over it. The video is sent once more as
# soon as the TV starts another one, or if it hasn't started this many seconds
# later.
PLAY_RETRY_SECONDS = 5.0
# How often the state is checked while waiting for a video to start.
VIDEO_POLL_SECONDS = 0.5


class PlayerStatus(StrEnum):
    """Simplified state of the YouTube app."""

    OFF = "off"
    IDLE = "idle"
    PLAYING = "playing"
    PAUSED = "paused"
    BUFFERING = "buffering"


@dataclass(frozen=True, slots=True)
class TvState:
    """Published playback state."""

    status: PlayerStatus = PlayerStatus.OFF
    video_id: str | None = None
    title: str | None = None
    channel: str | None = None
    duration: float | None = None
    position: float | None = None
    position_updated_at: datetime | None = None
    ad_playing: bool = False
    ad_skippable: bool = False
    # App settings, kept across videos and when playback stops.
    autoplay: bool | None = None
    autoplay_supported: bool = True
    playback_speed: float | None = None
    subtitles: str | None = None
    subtitles_code: str | None = None
    subtitles_track: str | None = None
    subtitles_kind: str | None = None
    subtitles_style: dict[str, Any] | None = None
    # Last language actually used, kept while subtitles are off.
    last_subtitles_code: str | None = None
    last_subtitles_name: str | None = None
    # Tied to the current video, cleared when playback stops.
    video_quality: str | None = None
    video_quality_levels: tuple[int, ...] | None = None
    up_next_video_id: str | None = None
    up_next_title: str | None = None
    # The TV's play queue, in order, and the index of the playing video in it.
    # Kept while idle, cleared when the app closes.
    queue: tuple[str, ...] = ()
    queue_index: int | None = None

    @property
    def thumbnail_url(self) -> str | None:
        """Return the video thumbnail URL."""
        if self.video_id is None:
            return None
        return THUMBNAIL_URL.format(video_id=self.video_id)

    @property
    def up_next_thumbnail_url(self) -> str | None:
        """Return the thumbnail URL of the next video."""
        if self.up_next_video_id is None:
            return None
        return THUMBNAIL_URL.format(video_id=self.up_next_video_id)


class _LoungeApi(YtLoungeApi):
    """Adds what pyytlounge doesn't cover: video quality and the play queue.

    The TV reports the resolution through "onVideoQualityChanged" and the
    queue in "nowPlaying"; the library ignores both, so they are picked up
    here. The queue commands are the ones the YouTube phone app sends.
    """

    def __init__(self, coordinator: YouTubeOnTvCoordinator, *args: Any) -> None:
        super().__init__(*args)
        self._coordinator = coordinator
        # pyytlounge picks a random remote id for each client, so every
        # restart or reload connected as a new remote while YouTube kept the
        # old one in the TV's lounge, and the new one was put in a lounge
        # without the TV. The same id each time replaces the old remote, as
        # the screen id did before pyytlounge 3.5.0, while staying distinct
        # from other clients of the TV such as iSponsorBlockTV.
        self.auth.device_id = str(
            uuid.uuid5(_REMOTE_ID_NAMESPACE, str(coordinator.config_entry.entry_id))
        )

    async def connect(self) -> bool:
        """Connect, dropping a half-set session if the reply can't be handled.

        pyytlounge sets the session ids as it reads the reply and the event
        id only after the whole reply. If an event in between raises (a TV
        on a YouTube Kids profile raises NotSupportedException), connected()
        stays True with no event id, and every later request fails before
        it is sent. Clearing the session makes the next retry start afresh.
        """
        try:
            return await super().connect()
        except BaseException:
            self._connection_lost()
            raise

    async def _process_event(self, event_type: str, args: list[Any]) -> None:
        # Any event, "noop" included, shows the stream is alive.
        self._coordinator.note_lounge_activity()
        if event_type == "onVideoQualityChanged" and args:
            self._coordinator.handle_video_quality(args[0])
        await super()._process_event(event_type, args)
        # After the now playing event, so the queue index uses its video.
        if event_type == "nowPlaying" and args and isinstance(args[0], dict):
            self._coordinator.handle_queue(args[0])
        if event_type == "loungeStatus" and args and isinstance(args[0], dict):
            self._coordinator.handle_lounge_status(args[0])

    async def add_video(self, video_id: str) -> bool:
        """Append a video to the end of the queue."""
        return await self._command("addVideo", {"videoId": video_id})

    async def insert_video(self, video_id: str) -> bool:
        """Queue a video to play after the current one."""
        return await self._command("insertVideo", {"videoId": video_id})

    async def set_playlist(
        self,
        video_ids: list[str],
        index: int,
        current_time: float = 0,
        list_id: str = "",
    ) -> bool:
        """Replace the queue, playing video_ids[index] from current_time."""
        return await self._command(
            "setPlaylist",
            {
                "videoIds": ",".join(video_ids),
                "videoId": video_ids[index],
                "currentIndex": index,
                "currentTime": current_time,
                "listId": list_id,
            },
        )


class _Listener(EventListener):
    """Forwards pyytlounge events to the coordinator."""

    def __init__(self, coordinator: YouTubeOnTvCoordinator) -> None:
        super().__init__()
        self._coordinator = coordinator

    async def now_playing_changed(self, event: NowPlayingEvent) -> None:
        LOGGER.debug(
            "nowPlaying: video=%s state=%s position=%s duration=%s",
            event.video_id,
            event.state.name,
            event.current_time,
            event.duration,
        )
        self._coordinator.handle_now_playing(event)

    async def playback_state_changed(self, event: PlaybackStateEvent) -> None:
        LOGGER.debug(
            "onStateChange: state=%s position=%s duration=%s",
            event.state.name,
            event.current_time,
            event.duration,
        )
        self._coordinator.handle_playback_state(
            event.state, event.current_time, event.duration
        )

    async def ad_state_changed(self, event: AdStateEvent) -> None:
        LOGGER.debug(
            "onAdStateChange: state=%s skip_enabled=%s position=%s",
            event.ad_state.name,
            event.is_skip_enabled,
            event.current_time,
        )
        self._coordinator.handle_ad_state(event.ad_state, event.is_skip_enabled)

    async def ad_playing_changed(self, event: AdPlayingEvent) -> None:
        LOGGER.debug(
            "adPlaying: state=%s skip_enabled=%s skippable=%s bumper=%s duration=%s",
            event.ad_state.name,
            event.is_skip_enabled,
            event.is_skippable,
            event.is_bumper,
            event.duration,
        )
        self._coordinator.handle_ad_playing(
            event.duration, event.is_skip_enabled, event.is_bumper
        )

    async def disconnected(self, event: DisconnectedEvent) -> None:
        self._coordinator.handle_disconnected()

    async def autoplay_changed(self, event: AutoplayModeChangedEvent) -> None:
        self._coordinator.handle_autoplay(event.enabled, event.supported)

    async def autoplay_up_next_changed(self, event: AutoplayUpNextEvent) -> None:
        self._coordinator.handle_up_next(event.video_id)

    async def subtitles_track_changed(self, event: SubtitlesTrackEvent) -> None:
        self._coordinator.handle_subtitles(event)

    async def playback_speed_changed(self, event: PlaybackSpeedEvent) -> None:
        self._coordinator.handle_playback_speed(event.playback_speed)


class YouTubeOnTvCoordinator(DataUpdateCoordinator[TvState]):
    """Keeps a Lounge session open and publishes the TV's playback state.

    Updates are pushed by the TV; there is no polling of YouTube.
    """

    config_entry: YouTubeOnTvConfigEntry

    def __init__(self, hass: HomeAssistant, entry: YouTubeOnTvConfigEntry) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass, LOGGER, config_entry=entry, name=DOMAIN, always_update=False
        )
        self.data = TvState()
        self.api = _LoungeApi(
            self, LOUNGE_DEVICE_NAME, _Listener(self), logging.getLogger("pyytlounge")
        )
        self._screen_id: str = entry.data[CONF_SCREEN_ID]
        self._app_url: str | None = entry.data.get(CONF_APP_URL)
        # Working state; published to self.data immediately or after settling.
        self._state = TvState()
        self._app_running: bool | None = None
        # Some TVs may only label ads in the playback state; that is trusted
        # until one sends a real ad event.
        self._seen_ad_event = False
        # When the session went down, and whether that was reported.
        self._offline_since: datetime | None = None
        self._offline_warned = False
        # Last YouTube app state reported by DIAL; None if the TV didn't answer.
        self.app_state: str | None = None
        self._unsub_settle: CALLBACK_TYPE | None = None
        # An ad's end waiting to be published, and the bound on how long an
        # ad can be on screen without the TV mentioning it again.
        self._unsub_ad_end: CALLBACK_TYPE | None = None
        self._unsub_ad_overrun: CALLBACK_TYPE | None = None
        # What the TV said about the ad on screen: how long it runs, and
        # whether it is a bumper, the sting that introduces an ad break.
        self._ad_duration: float | None = None
        self._ad_is_bumper = False
        self._task: asyncio.Task[None] | None = None
        self._titles: dict[str, tuple[str | None, str | None]] = {}
        # Titles being fetched, so a repeated queue report doesn't fetch again.
        self._titles_pending: set[str] = set()
        self._title_slots = asyncio.Semaphore(MAX_TITLE_FETCHES)
        # When the TV last sent a playback event, and when it was last asked
        # what's playing by the staleness check.
        self._last_event_at: datetime | None = None
        self._stale_asked_at: datetime | None = None
        self._unsub_stale_reply: CALLBACK_TYPE | None = None
        # Id of the TV's queue, and a queue change sent but not yet reported.
        self._list_id: str = ""
        self._pending_queue: tuple[tuple[str, ...], float] | None = None
        # The last queue the TV itself reported.
        self._reported_queue: tuple[str, ...] | None = None
        # Set to cut a reconnect wait short, after the app was opened.
        self._reconnect_now = asyncio.Event()
        # Set while the TV is in the session: after opening the app, a command
        # waits for it, since one sent before the TV joins never reaches it.
        self._tv_in_session = asyncio.Event()
        # Bound on how long the open event stream may stay silent.
        self._silence: asyncio.Timeout | None = None
        self._unsupported_warned = False

    @property
    def app_running(self) -> bool | None:
        """Return whether YouTube runs on the TV, None if not known."""
        return self._app_running

    @property
    def has_app_state(self) -> bool:
        """Return True if the TV's DIAL endpoint is known and polled."""
        return self._app_url is not None

    @property
    def open_actions(self) -> list[dict[str, Any]]:
        """Return the actions that open YouTube on a TV without DIAL."""
        return self.config_entry.options.get(CONF_OPEN_ACTIONS) or []

    @property
    def working_state(self) -> TvState:
        """Return the latest state, including changes not yet published."""
        return self._state

    @property
    def host(self) -> str | None:
        """Return the TV's host, if known."""
        return self.config_entry.data.get(CONF_HOST)

    @property
    def available(self) -> bool:
        """Return whether the entities have live data.

        Publishing state marks the coordinator successful, so a disabled
        session is tracked separately rather than through that flag.
        """
        return self.session_enabled and self.last_update_success

    @property
    def session_enabled(self) -> bool:
        """Return whether the TV should see Home Assistant as connected.

        A connected remote stops the TV playing Shorts, so this can be turned
        off without removing the integration.
        """
        return self.config_entry.options.get(CONF_SESSION_ENABLED, True)

    async def async_start(self) -> None:
        """Link to the screen and start listening in the background.

        The session is closed by async_shutdown, which Home Assistant runs when
        the entry unloads or its setup fails.
        """
        await self.api.__aenter__()
        entry = self.config_entry
        if self.session_enabled:
            try:
                await self._async_link()
            except _CONNECTION_ERRORS as err:
                raise ConfigEntryNotReady(
                    translation_domain=DOMAIN,
                    translation_key="cannot_connect",
                    translation_placeholders={"error": str(err)},
                ) from err
            except ConfigEntryAuthFailed as err:
                # One bad reply doesn't prove the screen id was revoked. The
                # session loop links again and asks to re-pair only after
                # MAX_AUTH_FAILURES in a row, as it does while running.
                LOGGER.debug(
                    "Could not link %s at startup (%r); retrying in the background",
                    entry.title,
                    err.__cause__ or err,
                )
            self._start_listening()
        else:
            self._set_available(False)

        entry.async_on_unload(
            async_track_time_interval(
                self.hass, self._async_check_stale, STALE_CHECK_INTERVAL
            )
        )
        if self._app_url:
            entry.async_on_unload(
                async_track_time_interval(
                    self.hass, self._async_check_app_state, APP_STATE_INTERVAL
                )
            )
            await self._async_check_app_state()

    @callback
    def _start_listening(self) -> None:
        """Run the session in the background until it is stopped.

        Turning the session switch on while it's already on comes here too,
        as Home Assistant calls turn_on whatever the state. A second loop
        would subscribe on the same session and, with its task forgotten,
        keep reconnecting after the switch is turned off.
        """
        if self._task is not None and not self._task.done():
            return
        entry = self.config_entry
        self._task = entry.async_create_background_task(
            self.hass, self._async_run(), f"{DOMAIN} lounge {entry.entry_id}"
        )

    async def _async_stop_listening(self, *, terminate: bool) -> None:
        """Stop the session, telling the TV about it only if terminate.

        A disconnect sends "MDX_SESSION_DISCONNECT_REASON_DISCONNECTED_BY_USER",
        which is what the phone app sends to stop casting: the TV stops
        playing and drops its queue. That belongs to turning the remote
        session off, where the point is that the TV no longer sees a remote,
        but not to Home Assistant restarting or the entry reloading, which
        would interrupt whoever is watching. Dropping the session quietly
        leaves the TV playing; YouTube's servers time the session out.
        """
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        if self.api.session is None or self.api.session.closed:
            return
        if terminate and self.api.connected():
            try:
                async with asyncio.timeout(5):
                    await self.api.disconnect()
            except (*_CONNECTION_ERRORS, NotConnectedException) as err:
                LOGGER.debug("Error disconnecting: %s", err)

    async def async_set_session_enabled(self, enabled: bool) -> None:
        """Connect to or disconnect from the TV, and remember the choice."""
        self.hass.config_entries.async_update_entry(
            self.config_entry,
            options={**self.config_entry.options, CONF_SESSION_ENABLED: enabled},
        )
        if enabled:
            self._start_listening()
            return

        await self._async_stop_listening(terminate=True)
        self._cancel_settle()
        self._cancel_ad_timers()
        self._state = TvState()
        self.async_set_updated_data(self._state)
        self._set_available(False)

    async def async_shutdown(self) -> None:
        """Disconnect from the screen."""
        await super().async_shutdown()
        self._cancel_settle()
        self._cancel_ad_timers()
        if self._unsub_stale_reply is not None:
            self._unsub_stale_reply()
            self._unsub_stale_reply = None
        await self._async_stop_listening(terminate=False)
        if self.api.session is not None and not self.api.session.closed:
            await self.api.close()

    # Connection handling

    async def _async_link(self) -> None:
        """Get a lounge token for the stored screen id."""
        try:
            linked = await self.api.pair_with_screen_id(
                self._screen_id, self.config_entry.title
            )
        except _AUTH_ERRORS as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="screen_revoked"
            ) from err
        if not linked:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="screen_revoked"
            )

    async def _async_run(self) -> None:
        """Keep the session connected and consume events until unloaded."""
        delay = RECONNECT_MIN_DELAY
        auth_failures = 0
        while True:
            try:
                await self._async_connect_and_subscribe()
            except ConfigEntryAuthFailed:
                auth_failures += 1
                self._set_available(False)
                if auth_failures < MAX_AUTH_FAILURES:
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, RECONNECT_MAX_DELAY)
                    continue
                LOGGER.warning(
                    "YouTube no longer accepts the screen id of %s; re-pairing needed",
                    self.config_entry.title,
                )
                self._set_available(False)
                self.config_entry.async_start_reauth(self.hass)
                return
            except NotSupportedException:
                auth_failures = 0
                self._set_available(False)
                self._warn_if_unsupported()
                await self._async_reconnect_wait(delay)
                delay = min(delay * 2, RECONNECT_MAX_DELAY)
            except (
                *_CONNECTION_ERRORS,
                NotConnectedException,
                NotLinkedException,
            ) as err:
                auth_failures = 0
                LOGGER.debug("Lounge connection error: %s", err)
                self._set_available(False)
                self._warn_if_offline_for_long(err)
                await self._async_reconnect_wait(delay)
                delay = min(delay * 2, RECONNECT_MAX_DELAY)
            except Exception:  # noqa: BLE001
                # This loop is the only thing that keeps the entities fed, and
                # nothing restarts it, so an error it doesn't know is retried
                # rather than left to end it. Anything reaching here is a bug
                # or a new error from the library, hence the traceback.
                auth_failures = 0
                LOGGER.exception(
                    "Unexpected error from the lounge session of %s; retrying",
                    self.config_entry.title,
                )
                self._set_available(False)
                await self._async_reconnect_wait(delay)
                delay = min(delay * 2, RECONNECT_MAX_DELAY)
            else:
                delay = RECONNECT_MIN_DELAY
                auth_failures = 0
                self._unsupported_warned = False

    async def _async_reconnect_wait(self, delay: float) -> None:
        """Wait before reconnecting, or less if the app was just opened."""
        self._reconnect_now.clear()
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(delay):
                await self._reconnect_now.wait()

    async def _async_connect_and_subscribe(self) -> None:
        relinked = False
        if not self.api.linked():
            await self._async_link()
            relinked = True
        if not self.api.connected():
            if not await self.api.connect():
                if self.api.linked():
                    raise NotConnectedException("Lounge refused the connection")
                # pyytlounge drops the token when YouTube refuses it. A stale
                # token is relinked at once on the next round; refused again
                # with a fresh one, the next try waits like any lost connection
                # instead of looping as fast as YouTube answers.
                if relinked:
                    raise NotConnectedException(
                        "Lounge refused the connection right after linking"
                    )
                return
            LOGGER.debug("Connected to %s", self.config_entry.title)
            await self.api.get_now_playing()

        # Also covers resuming a session that was turned off and on again,
        # where the client is still connected and no connect is needed.
        self._set_available(True)
        started = time.monotonic()
        silence: asyncio.Timeout | None = None
        try:
            async with asyncio.timeout(LOUNGE_SILENCE_SECONDS) as silence:
                self._silence = silence
                await self.api.subscribe()
        except TimeoutError:
            if silence is None or not silence.expired():
                raise  # not ours: a connection error, handled as before
            await self._async_reopen_silent_stream()
            return
        finally:
            self._silence = None
        if time.monotonic() - started < MIN_SUBSCRIBE_SECONDS:
            # Guard against a tight loop if the server ends requests at once.
            await asyncio.sleep(MIN_SUBSCRIBE_SECONDS)

    @callback
    def note_lounge_activity(self) -> None:
        """Push back the silence bound: the event stream is alive."""
        silence = self._silence
        if silence is not None and not silence.expired():
            silence.reschedule(self.hass.loop.time() + LOUNGE_SILENCE_SECONDS)

    async def _async_reopen_silent_stream(self) -> None:
        """Prepare to reopen an event stream that went silent.

        The session itself is kept, so the next subscribe reopens the stream
        on it: no new connection, which a TV would announce on screen as a
        device connecting. Asking what's playing resyncs whatever changed
        while the stream was dead; if YouTube dropped the session in the
        meantime, the request is refused, pyytlounge forgets the session and
        the next round connects anew, as after any lost session.
        """
        LOGGER.debug(
            "No events from %s for %s seconds; reopening the event stream",
            self.config_entry.title,
            LOUNGE_SILENCE_SECONDS,
        )
        with contextlib.suppress(*_CONNECTION_ERRORS, NotConnectedException):
            await self.api.get_now_playing()

    @callback
    def _set_available(self, available: bool) -> None:
        if available:
            if self._offline_warned:
                LOGGER.warning(
                    "Reconnected to %s after %s",
                    self.config_entry.title,
                    dt_util.utcnow() - (self._offline_since or dt_util.utcnow()),
                )
            self._offline_since = None
            self._offline_warned = False
        elif self._offline_since is None:
            self._offline_since = dt_util.utcnow()
        if self.last_update_success == available:
            return
        self.last_update_success = available
        self.async_update_listeners()

    @callback
    def _warn_if_offline_for_long(self, error: Exception) -> None:
        """Report a session that has stayed down, once."""
        if self._offline_warned or self._offline_since is None:
            return
        if dt_util.utcnow() - self._offline_since < OUTAGE_WARNING_DELAY:
            return
        self._offline_warned = True
        LOGGER.warning(
            "Not connected to %s since %s, still retrying: %s",
            self.config_entry.title,
            self._offline_since.isoformat(timespec="seconds"),
            error or type(error).__name__,
        )

    @callback
    def _warn_if_unsupported(self) -> None:
        """Report a screen the lounge API won't control, once.

        pyytlounge refuses a screen whose client is blacklisted, which today
        means YouTube Kids: picking a kids profile on the TV is enough. The
        session keeps retrying, so it comes back on its own once normal
        YouTube is on screen again.
        """
        if self._unsupported_warned:
            return
        self._unsupported_warned = True
        LOGGER.warning(
            "%s is running a YouTube client that can't be controlled, such as "
            "YouTube Kids; retrying until normal YouTube is back on screen",
            self.config_entry.title,
        )

    async def _async_check_app_state(self, _now: datetime | None = None) -> None:
        """Poll DIAL to detect the YouTube app closing or the TV turning off."""
        assert self._app_url is not None
        app_state = await async_get_app_state(self.hass, self._app_url)
        if app_state != self.app_state:
            self.app_state = app_state
            self.async_update_listeners()
        running = app_state == "running"
        if running == self._app_running:
            return
        self._app_running = running
        if not running:
            self._update(self._cleared(PlayerStatus.OFF), immediate=True)
        elif self.api.connected():
            try:
                await self.api.get_now_playing()
            except (*_CONNECTION_ERRORS, NotConnectedException) as err:
                LOGGER.debug("Error requesting now playing: %s", err)
        elif self._state.status is PlayerStatus.OFF:
            self._update(replace(self._state, status=PlayerStatus.IDLE), immediate=True)

    # Commands

    async def async_launch(self, video_id: str | None = None) -> None:
        """Open YouTube on the TV, optionally playing a video."""
        assert self._app_url is not None
        try:
            await async_launch_app(self.hass, self._app_url, video_id)
        except DialError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="launch_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        await self._async_check_app_state()

    async def async_stop(self) -> None:
        """Close YouTube on the TV."""
        assert self._app_url is not None
        run_url = await async_get_run_url(self.hass, self._app_url)
        if run_url is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="launch_failed",
                translation_placeholders={
                    "error": "the TV didn't report a running app"
                },
            )
        try:
            await async_stop_app(self.hass, run_url)
        except DialError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="stop_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        await self._async_check_app_state()

    async def async_open_if_closed(self) -> None:
        """Open YouTube on a TV without DIAL if its Lounge screen is offline.

        Without DIAL the app state is not known; a TV whose Lounge session
        ended (the app closed or went to the background) shows as off. Does
        nothing when no open actions are set: the command is sent anyway.
        """
        if self.has_app_state or not self.open_actions:
            return
        if self._state.status is not PlayerStatus.OFF and self.api.connected():
            return
        await self.async_open()

    async def async_open(self) -> None:
        """Run the open actions, then wait for the app to come online.

        Online means the Lounge session is back and the TV answered what's
        playing (the player is no longer off).
        """
        try:
            sequence = await async_validate_actions_config(
                self.hass, cv.SCRIPT_SCHEMA(self.open_actions)
            )
            script = Script(
                self.hass,
                sequence,
                f"{self.config_entry.title} open",
                DOMAIN,
                running_description="open YouTube",
            )
            await script.async_run(context=Context())
        except (vol.Invalid, HomeAssistantError) as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="launch_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        # The session waits out its backoff while the app is closed; retry now.
        self._reconnect_now.set()
        try:
            async with asyncio.timeout(OPEN_TIMEOUT):
                while (
                    self._state.status is PlayerStatus.OFF or not self.api.connected()
                ):
                    if self.api.connected():
                        with contextlib.suppress(
                            *_CONNECTION_ERRORS, NotConnectedException
                        ):
                            await self.api.get_now_playing()
                    await asyncio.sleep(OPEN_POLL_SECONDS)
        except TimeoutError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="open_timeout",
                translation_placeholders={"seconds": str(OPEN_TIMEOUT)},
            ) from err

    async def async_command(
        self, command: Callable[..., Awaitable[bool]], *args: Any
    ) -> None:
        """Send a command to the TV."""
        try:
            ok = await command(*args)
        except (*_CONNECTION_ERRORS, NotConnectedException) as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"error": str(err) or type(err).__name__},
            ) from err
        if not ok:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"error": "not connected"},
            )

    # Queue

    def title(self, video_id: str) -> tuple[str | None, str | None]:
        """Return the known title and channel of a video."""
        return self._titles.get(video_id, (None, None))

    async def async_queue_add(self, video_id: str) -> None:
        """Append a video to the queue, or play it if nothing plays."""
        # First, as a queue just sent is known before its video plays.
        if (known := await self._async_queue_to_change()) is not None:
            queue, index = known
            await self._async_resend_queue((*queue, video_id), index)
            return
        if self._state.video_id is None:
            await self.async_command(self.api.play_video, video_id)
            return
        LOGGER.debug("Queue unknown; adding %s with addVideo", video_id)
        await self.async_command(self.api.add_video, video_id)
        await self._async_request_queue()

    async def async_queue_next(self, video_id: str) -> None:
        """Queue a video after the playing one, or play it if nothing plays.

        A video can play with no queue known here: started on the TV itself,
        or playing on after the session dropped and came back. The TV still
        keeps its own queue, so the video is inserted there; playing it
        would replace the video on screen.
        """
        if (known := await self._async_queue_to_change()) is not None:
            queue, index = known
            after = [*queue[: index + 1], video_id, *queue[index + 1 :]]
            await self._async_resend_queue(tuple(after), index)
            return
        if self._state.video_id is None:
            await self.async_command(self.api.play_video, video_id)
            return
        LOGGER.debug("Queue unknown; queueing %s next with insertVideo", video_id)
        await self.async_command(self.api.insert_video, video_id)
        await self._async_request_queue()

    async def async_queue_replace(self, video_ids: list[str]) -> None:
        """Replace the whole queue and play its first video."""
        await self.async_play_list(video_ids)

    async def async_play_list(
        self,
        video_ids: list[str],
        index: int = 0,
        position: float = 0,
        list_id: str = "",
    ) -> None:
        """Replace the queue and play video_ids[index] from position.

        With a Mix's list id the TV carries on with the Mix after the list,
        as it does when the phone app casts one.
        """
        was_closed = self._app_running is False
        await self.async_ensure_running(video_ids[index])
        args = (video_ids, index, round(position, 1), list_id)
        self._reported_queue = None
        if was_closed:
            # The TV may play that video because it was opened with it, or
            # restored it, so the queue it reports has to have the list.
            if await self._async_play_once_open(
                video_ids[index], self.api.set_playlist, *args
            ) and not await self._async_tv_has_queue(video_ids):
                LOGGER.debug("The TV's queue lacks the list; sending it again")
                await self.async_command(self.api.set_playlist, *args)
        else:
            await self.async_command(self.api.set_playlist, *args)
            if self._state.video_id == video_ids[index]:
                # The playing video starts over; the TV has yet to say so.
                self._update_setting(
                    replace(
                        self._state,
                        position=position,
                        position_updated_at=dt_util.utcnow(),
                    )
                )
        self._note_queue(tuple(video_ids), index, list_id)

    async def async_queue_extend(
        self, video_ids: list[str], *, after_current: bool, list_id: str = ""
    ) -> None:
        """Queue several videos at the end, or after the playing one.

        Sent as one new queue, so the playing video keeps playing. With
        nothing playing the list is played, and list_id goes with it.
        """
        known = await self._async_queue_to_change()
        if known is None:
            # Read after the wait: the TV can move on or stop meanwhile.
            playing = self._state.video_id
            if playing is None:
                await self.async_play_list(video_ids, list_id=list_id)
                return
            # Playing and the TV reported no queue: the playing video heads
            # the new queue, so it keeps playing.
            await self.async_queue_set([playing, *video_ids], 0)
            return
        queue, index = list(known[0]), known[1]
        at = index + 1 if after_current else len(queue)
        queue[at:at] = video_ids
        await self._async_resend_queue(tuple(queue), index)

    async def async_ensure_running(self, video_id: str) -> None:
        """Open YouTube on the TV if it's closed, so a command reaches it.

        A command sent while the app is closed is accepted by YouTube's
        servers and never reaches the TV. The app is opened with the video,
        which some TVs play; others, Samsung among them, ignore it and show
        their last screen. Either way this returns once the TV has joined the
        session, so the command sent next reaches it. A TV added with a code
        opens through its open actions, if it has any; otherwise the command
        is sent anyway.
        """
        if not self.has_app_state:
            await self.async_open_if_closed()
            return
        if self._app_running is not False:
            return
        self._tv_in_session.clear()
        await self.async_launch(video_id)
        try:
            async with asyncio.timeout(LAUNCH_TIMEOUT):
                await self._tv_in_session.wait()
        except TimeoutError:
            LOGGER.debug(
                "%s didn't join the session after YouTube was opened",
                self.config_entry.title,
            )

    async def async_open_and_play(self, video_id: str) -> None:
        """Open YouTube on the TV and play a video on it."""
        await self.async_ensure_running(video_id)
        if self._state.video_id == video_id:
            # The TV played the video it was opened with.
            return
        await self._async_play_once_open(video_id, self.api.play_video, video_id)

    async def _async_play_once_open(
        self, video_id: str, command: Callable[..., Awaitable[bool]], *args: Any
    ) -> bool:
        """Send a command that plays video_id to a TV that was just opened.

        It is sent again if the TV ignores it or restores its last video.
        Return True if sending it once was enough.
        """
        before = self._state.video_id
        await self.async_command(command, *args)
        if await self._async_wait_for_video(video_id, before, PLAY_RETRY_SECONDS):
            return True
        if self._state.video_id not in (None, before):
            LOGGER.debug(
                "%s played %s instead of %s; sending it again",
                self.config_entry.title,
                self._state.video_id,
                video_id,
            )
        else:
            LOGGER.debug(
                "%s didn't start %s; sending it again",
                self.config_entry.title,
                video_id,
            )
        await self.async_command(command, *args)
        return False

    async def _async_tv_has_queue(self, video_ids: list[str]) -> bool:
        """Return False if the queue the TV reports lacks some of video_ids.

        A TV that reports no queue gets the benefit of the doubt.
        """
        await self._async_request_queue()
        deadline = time.monotonic() + QUEUE_REQUEST_SECONDS
        while time.monotonic() < deadline:
            if set(video_ids) <= set(self._reported_queue or ()):
                return True
            await asyncio.sleep(0.1)
        return self._reported_queue is None

    async def _async_wait_for_video(
        self, video_id: str, before: str | None, seconds: float
    ) -> bool:
        """Wait for the TV to play video_id.

        Return True once it does. Return False after seconds, or as soon as
        the TV plays a video other than video_id and before, the one it
        played when video_id was sent.
        """
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(seconds):
                # Polled, not an Event: the video id arrives through whichever
                # of several state updates the TV happens to send first.
                while (playing := self._state.video_id) != video_id:
                    if playing not in (None, before):
                        return False
                    await asyncio.sleep(VIDEO_POLL_SECONDS)
                return True
        return False

    async def async_queue_set(self, queue: list[str], index: int) -> None:
        """Reorder or trim the queue without interrupting the playing video.

        queue[index] must be the playing video. The TV reloads the queue and
        carries on from the current position; tested without a visible gap.
        """
        state = self._state
        if state.video_id is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="no_video"
            )
        if not 0 <= index < len(queue) or queue[index] != state.video_id:
            # The TV moved on since the caller read the queue.
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="queue_changed"
            )
        await self._async_resend_queue(tuple(queue), index)

    async def _async_queue_to_change(self) -> tuple[tuple[str, ...], int] | None:
        """Return the queue and where the playing video sits in it, or None.

        Not every "now playing" report carries the queue, so none may be known
        yet, for example right after connecting. The TV is asked rather than
        adding blind, because what it reports can be sent back reliably.
        """
        deadline = time.monotonic() + QUEUE_REQUEST_SECONDS
        asked = False
        while True:
            state = self._state
            if state.queue and state.queue_index is not None:
                return state.queue, state.queue_index
            if state.video_id is None:
                return None
            if not asked:
                await self._async_request_queue()
                asked = True
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(0.1)

    async def _async_resend_queue(self, queue: tuple[str, ...], index: int) -> None:
        """Send the whole queue, carrying on with queue[index] where it is.

        This is how a video is added to a known queue, rather than with
        "addVideo" or "insertVideo": those only work on a queue this remote
        set itself. Against the list a TV built for playback started with
        its own remote, both were seen to fail on a Samsung Tizen TV: the
        added video either started playing at once or was dropped silently.
        Sending the list is reliable, and re-sending the playing video
        doesn't interrupt it.
        """
        state = self._state
        # A video just sent may not play yet: it starts from the beginning.
        position = current_position(state) if queue[index] == state.video_id else 0
        # A list id from an older queue would not match this one.
        list_id = self._list_id if state.queue_index is not None else ""
        LOGGER.debug("Sending the queue: %d videos, playing at %d", len(queue), index)
        self._reported_queue = None
        await self.async_command(
            self.api.set_playlist, list(queue), index, round(position, 1), list_id
        )
        self._note_queue(queue, index, list_id)

    async def _async_request_queue(self) -> None:
        """Ask the TV what's playing, which reports its queue too."""
        with contextlib.suppress(*_CONNECTION_ERRORS, NotConnectedException):
            await self.api.get_now_playing()

    @callback
    def _note_queue(self, queue: tuple[str, ...], index: int, list_id: str) -> None:
        """Publish a queue change sent to the TV before the TV reports it."""
        if not set(queue) <= set(self._reported_queue or ()):
            # Else the TV already reported this queue, with its own id.
            self._list_id = list_id
        self._pending_queue = (queue, time.monotonic() + QUEUE_SETTLE_SECONDS)
        self._set_queue(queue, index)

    @callback
    def handle_queue(self, data: dict[str, Any]) -> None:
        """Handle the queue the TV reports along with what's playing."""
        raw = data.get("mdxExpandedReceiverVideoIdList")
        queue = None
        if raw is not None:
            queue = tuple(video_id for video_id in raw.split(",") if video_id)
            self._reported_queue = queue
        if self._pending_queue is not None:
            expected, deadline = self._pending_queue
            if queue != expected and time.monotonic() < deadline:
                # Maybe still the old queue, so its id is not taken either.
                return
            self._pending_queue = None
        if list_id := data.get("listId"):
            self._list_id = list_id
        if queue is None:
            return
        self._set_queue(queue, _queue_index(queue, self._state))

    @callback
    def _set_queue(self, queue: tuple[str, ...], index: int | None) -> None:
        state = self._state
        if (queue, index) == (state.queue, state.queue_index):
            return
        self._update_setting(replace(state, queue=queue, queue_index=index))
        # Nearest to the playing video first: those are shown and played
        # soonest, and the fetches run a few at a time.
        start = index or 0
        order = sorted(range(len(queue)), key=lambda i: abs(i - start))
        for video_id in dict.fromkeys(queue[i] for i in order):
            if video_id not in self._titles:
                self._async_request_title(video_id)

    # Event handling

    @callback
    def handle_lounge_status(self, status: dict[str, Any]) -> None:
        """Note whether the TV is in the session, from its list of devices."""
        in_session = _screen_in_session(status)
        if in_session:
            self._tv_in_session.set()
        elif in_session is False:
            self._tv_in_session.clear()

    @callback
    def handle_now_playing(self, event: NowPlayingEvent) -> None:
        """Handle a now playing event."""
        self._last_event_at = dt_util.utcnow()
        if not event.video_id:
            self._update(self._idle_state(), immediate=True)
            return
        self._app_running = True
        # A TV reporting a video is in the session.
        self._tv_in_session.set()
        if event.video_id != self._state.video_id:
            title, channel = self._titles.get(event.video_id, (None, None))
            up_next = self._state.up_next_video_id
            self._state = replace(
                self._state,
                video_id=event.video_id,
                title=title,
                channel=channel,
                duration=None,
                position=None,
                position_updated_at=None,
                # The queued video is now playing; the TV announces the next.
                up_next_video_id=None if up_next == event.video_id else up_next,
                up_next_title=(
                    None if up_next == event.video_id else self._state.up_next_title
                ),
            )
            if self._state.queue:
                self._state = replace(
                    self._state,
                    queue_index=_queue_index(self._state.queue, self._state),
                )
            if event.video_id not in self._titles:
                self._async_request_title(event.video_id)
        self.handle_playback_state(event.state, event.current_time, event.duration)

    @callback
    def handle_playback_state(
        self, state: State, current_time: float | None, duration: float | None
    ) -> None:
        """Handle a playback state change."""
        self._last_event_at = dt_util.utcnow()
        current = self._state
        if state is State.Advertisement:
            # Position and duration refer to the ad, not the video. Whether an
            # ad is on screen comes from the ad events: a TV sends one last
            # "Advertisement" state just after an ad is skipped, which would
            # otherwise turn the ad sensor back on for a second.
            new = replace(
                current,
                status=PlayerStatus.PLAYING,
                ad_playing=current.ad_playing or not self._seen_ad_event,
                position=None,
                duration=None,
                position_updated_at=None,
            )
            if self._past_the_ad(current_time, duration):
                # Unless the position is past the end of the ad: that is the
                # video coming back where the break interrupted it, so there
                # is no point waiting to see whether another ad follows.
                self._cancel_ad_timers()
                new = replace(new, ad_playing=False, ad_skippable=False)
            self._update(new, immediate=True)
            return
        if current.video_id is None:
            return
        if state in (State.Playing, State.Paused):
            new = replace(
                current,
                status=(
                    PlayerStatus.PLAYING
                    if state is State.Playing
                    else PlayerStatus.PAUSED
                ),
                position=current_time,
                position_updated_at=dt_util.utcnow(),
                duration=duration or current.duration,
            )
            if not self._seen_ad_event or self._resumed_content(current_time):
                # Without ad events, content playing again is the only sign
                # that an ad finished. A TV that sends them announces each ad
                # of a break as "playing" too, carrying the ad's own duration,
                # so clearing on that alone would drop the sensor between ads.
                self._cancel_ad_timers()
                new = replace(new, ad_playing=False, ad_skippable=False)
            # A seek shows up as a short pause, so let pauses settle.
            self._update(new, immediate=state is State.Playing)
            return
        # Stopped, Starting, Buffering, Cued, AdSkipped: short-lived states seen
        # while loading, seeking and between ads and content.
        new = replace(current, status=PlayerStatus.BUFFERING)
        ad_over = state is State.AdSkipped or (
            state is State.Starting and self._resumed_content(current_time)
        )
        if ad_over:
            self._cancel_ad_timers()
            new = replace(new, ad_playing=False, ad_skippable=False)
        # These states are short-lived, so they settle before being published,
        # except for the end of an ad: whatever follows the ad sensor should
        # not be kept waiting.
        self._update(new, immediate=ad_over)

    @callback
    def _past_the_ad(self, position: float | None, duration: float | None) -> bool:
        """Whether a position is the video resuming after the ad on screen.

        An ad is announced with its own length, and the states it sends carry
        its own position, so a position past that length belongs to the video
        the break interrupted. It also has to be short of the video's end: a
        video skipped to its last second reports a position past any ad, and
        a trailing announcement for the ad just skipped would then turn the
        sensor back on. Whatever the TV does after the video ends, going idle
        clears the ad within a tenth of a second.
        """
        return (
            self._state.ad_playing
            and position is not None
            and duration is not None
            and self._ad_duration is not None
            and self._ad_duration < position < duration
        )

    @callback
    def _resumed_content(self, position: float | None) -> bool:
        """Whether a playback state means the video is back after an ad.

        An ad is always played from its own beginning, and a TV reports the
        next ad of a break at exactly zero, so any position at all is the
        video: either resuming where the ad interrupted it, or a fraction of
        a second into one that an ad played before. A video the TV reports
        without a position yet looks the same as the next ad of the break,
        and there the end is published by the wait instead.
        """
        return (
            self._state.ad_playing
            and position is not None
            and position > AD_RESUME_POSITION
        )

    @callback
    def handle_ad_playing(
        self, duration: float | None, skip_enabled: bool, is_bumper: bool
    ) -> None:
        """Handle the TV announcing that an ad is on screen.

        That is what the event means, whatever ad state it carries: a Samsung
        QN900F sends "stopped" with it at the start of every ad, and a running
        state only sometimes and late. Reading the state instead left ads
        undetected, up to seventeen seconds late, or dropped halfway through a
        break.
        """
        self._last_event_at = dt_util.utcnow()
        self._seen_ad_event = True
        self._ad_duration = duration
        self._ad_is_bumper = is_bumper
        self._cancel_ad_end()
        self._arm_ad_overrun(duration)
        new = replace(self._state, ad_playing=True, ad_skippable=skip_enabled)
        self._update(new, immediate=True)

    @callback
    def handle_ad_state(self, ad_state: State, skip_enabled: bool) -> None:
        """Handle an ad state change."""
        self._last_event_at = dt_util.utcnow()
        self._seen_ad_event = True
        if ad_state in _AD_RUNNING_STATES:
            # Whether the skip button is up is reported separately from the ad
            # state, so it is trusted as sent.
            self._cancel_ad_end()
            if self._unsub_ad_overrun is None:
                # No announcement came with this ad, so its length is unknown.
                self._arm_ad_overrun(None)
            new = replace(self._state, ad_playing=True, ad_skippable=skip_enabled)
        else:
            # The TV marks the end of every ad, including between the ads of
            # one break, where the next is announced a fraction of a second
            # later. Publishing the end at once would drop the sensor between
            # them, and the trailing events of a finished ad arrive after
            # playback has resumed, so the end waits for what follows it.
            # Skipping an ad is such an end: on a Samsung QN900F the next ad
            # of the break was announced 0.65 seconds after the skip, and
            # clearing at once there left the following ad unmuted.
            self._schedule_ad_end()
            new = replace(self._state, ad_skippable=skip_enabled)
        self._update(new, immediate=True)

    @callback
    def _schedule_ad_end(self) -> None:
        """Publish the end of an ad unless another one follows it."""
        if not self._state.ad_playing or self._unsub_ad_end is not None:
            return
        if self._ad_is_bumper:
            # A bumper introduces an ad break and is never the last ad in
            # one, so the ad behind it is worth waiting for however long the
            # TV takes to load it. On a cold start that was 2.9 seconds. The
            # bound on how long an ad can run still applies.
            return
        self._unsub_ad_end = async_call_later(
            self.hass, AD_END_GRACE, self._ad_break_over
        )

    @callback
    def _ad_break_over(self, _now: datetime) -> None:
        """Clear the ad, no further one having followed the last end."""
        self._unsub_ad_end = None
        self._cancel_ad_timers()
        if not self._state.ad_playing:
            return
        self._update(
            replace(self._state, ad_playing=False, ad_skippable=False), immediate=True
        )

    @callback
    def _arm_ad_overrun(self, duration: float | None) -> None:
        """Bound how long an ad can run without the TV mentioning it again."""
        self._cancel_ad_overrun()
        seconds = (
            duration + AD_OVERRUN
            if duration is not None and duration > 0
            else AD_MAX_AD_SECONDS
        )
        self._unsub_ad_overrun = async_call_later(self.hass, seconds, self._ad_overran)

    @callback
    def _ad_overran(self, _now: datetime) -> None:
        """Clear an ad the TV never said anything more about."""
        self._unsub_ad_overrun = None
        self._cancel_ad_timers()
        if not self._state.ad_playing:
            return
        LOGGER.debug(
            "%s never reported the end of the ad; clearing it",
            self.config_entry.title,
        )
        self._update(
            replace(self._state, ad_playing=False, ad_skippable=False), immediate=True
        )

    @callback
    def _cancel_ad_end(self) -> None:
        if self._unsub_ad_end is not None:
            self._unsub_ad_end()
            self._unsub_ad_end = None

    @callback
    def _cancel_ad_overrun(self) -> None:
        if self._unsub_ad_overrun is not None:
            self._unsub_ad_overrun()
            self._unsub_ad_overrun = None

    @callback
    def _cancel_ad_timers(self) -> None:
        """Stop waiting on an ad and forget what the TV said about it."""
        self._cancel_ad_end()
        self._cancel_ad_overrun()
        self._ad_duration = None
        self._ad_is_bumper = False

    @callback
    def handle_autoplay(self, enabled: bool, supported: bool) -> None:
        """Handle the autoplay setting being reported."""
        new = replace(self._state, autoplay=enabled, autoplay_supported=supported)
        if not supported:
            # The TV reports autoplay as unsupported for a moment right after
            # connecting, which would make the switch flicker to unavailable.
            self._update(new, immediate=False)
            return
        self._update_setting(new)

    @callback
    def handle_up_next(self, video_id: str | None) -> None:
        """Handle the video autoplay will play next."""
        title = self._titles.get(video_id, (None, None))[0] if video_id else None
        self._update_setting(
            replace(self._state, up_next_video_id=video_id, up_next_title=title)
        )
        if video_id and video_id not in self._titles:
            self._async_request_title(video_id)

    @callback
    def handle_subtitles(self, event: SubtitlesTrackEvent) -> None:
        """Handle a subtitles track change; no language means off."""
        if (
            event.video_id
            and self._state.video_id
            and event.video_id != self._state.video_id
        ):
            return
        style = None
        if event.style:
            with contextlib.suppress(ValueError, TypeError):
                style = json.loads(event.style)
        language = event.language_name or event.language_code
        self._update_setting(
            replace(
                self._state,
                subtitles=language or SUBTITLES_OFF,
                subtitles_code=event.language_code,
                subtitles_track=event.track_name or None,
                subtitles_kind=event.kind,
                subtitles_style=style if isinstance(style, dict) else None,
                last_subtitles_code=event.language_code
                or self._state.last_subtitles_code,
                last_subtitles_name=language or self._state.last_subtitles_name,
            )
        )

    @callback
    def note_subtitles(self, code: str | None, name: str | None) -> None:
        """Record subtitles set from Home Assistant, before the TV reports it."""
        self._update_setting(
            replace(
                self._state,
                subtitles=name or SUBTITLES_OFF,
                subtitles_code=code,
                last_subtitles_code=code or self._state.last_subtitles_code,
                last_subtitles_name=name or self._state.last_subtitles_name,
            )
        )

    @callback
    def handle_video_quality(self, data: dict[str, Any]) -> None:
        """Handle the TV reporting the resolution it is playing."""
        video_id = data.get("videoId")
        if video_id and self._state.video_id and video_id != self._state.video_id:
            return
        levels = None
        raw_levels = data.get("availableQualityLevels")
        if raw_levels:
            with contextlib.suppress(ValueError, TypeError):
                parsed = json.loads(raw_levels)
                if isinstance(parsed, list):
                    levels = tuple(int(level) for level in parsed)
        self._update_setting(
            replace(
                self._state,
                video_quality=data.get("qualityLevel") or None,
                video_quality_levels=levels,
            )
        )

    @callback
    def handle_playback_speed(self, speed: float) -> None:
        """Handle a playback speed change."""
        state = self._state
        if state.status is PlayerStatus.PLAYING and state.position is not None:
            # Fix the position reached at the old speed, so the new one only
            # applies from now on.
            state = replace(
                state,
                position=current_position(state),
                position_updated_at=dt_util.utcnow(),
            )
        self._update_setting(replace(state, playback_speed=speed))

    @callback
    def _update_setting(self, new: TvState) -> None:
        """Store a setting change without disturbing a settling state.

        Setting events arrive in bursts around seeks and ads; publishing them
        at once would also publish a half-finished playback transition.
        """
        if self._unsub_settle is not None:
            self._state = new
        else:
            self._update(new, immediate=True)

    @callback
    def handle_disconnected(self) -> None:
        """Handle the TV ending the session (e.g. YouTube sent to background)."""
        LOGGER.debug("%s ended the lounge session", self.config_entry.title)
        self._tv_in_session.clear()
        self._cancel_ad_timers()
        self._update(self._cleared(PlayerStatus.OFF), immediate=True)

    async def _async_check_stale(self, _now: datetime | None = None) -> None:
        """Detect a player that stopped without sending an event.

        When YouTube drops to its profile picker or home screen mid-video, the
        TV goes silent, and the last "playing" state would otherwise stay
        forever. A TV with an active player answers "what's playing" at once.
        """
        state = self.data
        if not self.session_enabled:
            return
        if state.status not in (PlayerStatus.PLAYING, PlayerStatus.BUFFERING):
            return
        if _position_overrun(state):
            LOGGER.debug("%s played past its end; assuming stopped", state.video_id)
            self._update(self._idle_state(), immediate=True)
            return
        if self._unsub_stale_reply is not None or not self.api.connected():
            return
        self._stale_asked_at = dt_util.utcnow()
        try:
            asked = await self.api.get_now_playing()
        except (*_CONNECTION_ERRORS, NotConnectedException) as err:
            LOGGER.debug("Error requesting now playing: %s", err)
            return
        if not asked:
            # YouTube rejected the request instead of raising, so the TV was
            # never asked and no answer is coming. Silence only means the
            # player stopped when the question actually reached the TV.
            LOGGER.debug(
                "Asking %s what's playing wasn't accepted", self.config_entry.title
            )
            return
        self._unsub_stale_reply = async_call_later(
            self.hass, STALE_REPLY_TIMEOUT, self._stale_reply_timeout
        )

    @callback
    def _stale_reply_timeout(self, _now: datetime) -> None:
        """Go idle if the TV didn't answer the staleness check."""
        self._unsub_stale_reply = None
        answered = (
            self._last_event_at is not None
            and self._stale_asked_at is not None
            and self._last_event_at >= self._stale_asked_at
        )
        if answered or self._state.status not in (
            PlayerStatus.PLAYING,
            PlayerStatus.BUFFERING,
        ):
            return
        LOGGER.debug(
            "%s didn't answer; assuming the player stopped", self.config_entry.title
        )
        self._update(self._idle_state(), immediate=True)

    def _idle_state(self) -> TvState:
        if self._app_running is False:
            return self._cleared(PlayerStatus.OFF)
        return self._cleared(PlayerStatus.IDLE)

    def _cleared(self, status: PlayerStatus) -> TvState:
        """Return a state without a video, keeping the app's settings."""
        return TvState(
            status=status,
            autoplay=self._state.autoplay,
            autoplay_supported=self._state.autoplay_supported,
            playback_speed=self._state.playback_speed,
            subtitles=self._state.subtitles,
            subtitles_code=self._state.subtitles_code,
            subtitles_track=self._state.subtitles_track,
            subtitles_kind=self._state.subtitles_kind,
            subtitles_style=self._state.subtitles_style,
            last_subtitles_code=self._state.last_subtitles_code,
            last_subtitles_name=self._state.last_subtitles_name,
            queue=self._state.queue if status is PlayerStatus.IDLE else (),
        )

    @callback
    def _update(self, new: TvState, *, immediate: bool) -> None:
        """Store a new working state and publish it now or once it settles."""
        self._state = new
        self._cancel_settle()
        if immediate:
            self._publish()
        else:
            self._unsub_settle = async_call_later(
                self.hass, SETTLE_DELAY, self._publish_settled
            )

    @callback
    def _publish_settled(self, _now: datetime) -> None:
        self._unsub_settle = None
        self._publish()

    @callback
    def _publish(self) -> None:
        if _equivalent(self.data, self._state):
            # Keep the published position so the frontend doesn't jump.
            self._state = replace(
                self._state,
                position=self.data.position,
                position_updated_at=self.data.position_updated_at,
            )
            return
        if self.data.ad_playing != self._state.ad_playing:
            LOGGER.debug(
                "ad playing: %s -> %s (player %s)",
                self.data.ad_playing,
                self._state.ad_playing,
                self._state.status,
            )
        self.async_set_updated_data(self._state)

    @callback
    def _cancel_settle(self) -> None:
        if self._unsub_settle is not None:
            self._unsub_settle()
            self._unsub_settle = None

    @callback
    def _async_request_title(self, video_id: str) -> None:
        if video_id in self._titles_pending:
            return
        self._titles_pending.add(video_id)
        self.config_entry.async_create_background_task(
            self.hass,
            self._async_fetch_title(video_id),
            f"{DOMAIN} title {video_id}",
        )

    async def _async_fetch_title(self, video_id: str) -> None:
        """Look up the video title and channel with YouTube oEmbed."""
        try:
            async with self._title_slots:
                found = await self._async_request_oembed(video_id)
        finally:
            self._titles_pending.discard(video_id)
        if found is None:
            return
        title, channel = found
        if len(self._titles) >= MAX_TITLE_CACHE:
            self._titles.pop(next(iter(self._titles)))
        self._titles[video_id] = (title, channel)
        new = self._state
        if new.video_id == video_id:
            new = replace(new, title=title, channel=channel)
        if new.up_next_video_id == video_id:
            new = replace(new, up_next_title=title)
        if new == self._state:
            if video_id in self._state.queue:
                # Only the queue list shows this title.
                self.async_update_listeners()
            return
        self._state = new
        if self._unsub_settle is None:
            self._publish()

    async def _async_request_oembed(
        self, video_id: str
    ) -> tuple[str | None, str | None] | None:
        """Return a video's title and channel, or None to try again later.

        A video oEmbed doesn't know (private, removed) is remembered without
        a title; a rate limit, server error or network error is not, so the
        next report asks again.
        """
        session = async_get_clientsession(self.hass)
        try:
            async with session.get(
                OEMBED_URL,
                params={
                    "url": f"https://www.youtube.com/watch?v={video_id}",
                    "format": "json",
                },
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status == 200:
                    data = await response.json(content_type=None)
                    return data.get("title"), data.get("author_name")
                LOGGER.debug(
                    "oEmbed returned HTTP %s for %s", response.status, video_id
                )
                if response.status == 429 or response.status >= 500:
                    return None
                return None, None
        except (*_CONNECTION_ERRORS, ValueError) as err:
            LOGGER.debug("Error fetching title of %s: %s", video_id, err)
            return None


def _screen_in_session(status: dict[str, Any]) -> bool | None:
    """Return whether a loungeStatus lists the TV, None if it can't be read."""
    try:
        devices = json.loads(status.get("devices") or "[]")
        return any(device.get("type") == "LOUNGE_SCREEN" for device in devices)
    except ValueError, TypeError, AttributeError:
        return None


def _queue_index(queue: tuple[str, ...], state: TvState) -> int | None:
    """Return where the playing video sits in the queue.

    A video can be queued twice; the occurrence nearest the last known index
    is taken, since the TV doesn't report the index itself.
    """
    if state.video_id is None or state.video_id not in queue:
        return None
    matches = [i for i, video_id in enumerate(queue) if video_id == state.video_id]
    if state.queue_index is None:
        return matches[0]
    return min(matches, key=lambda i: abs(i - state.queue_index))


def current_position(state: TvState) -> float:
    """Return the playback position now, extrapolated while playing."""
    if state.position is None:
        return 0.0
    if state.status is not PlayerStatus.PLAYING or state.position_updated_at is None:
        return state.position
    return state.position + _played_since(state, state.position_updated_at)


def _played_since(state: TvState, since: datetime) -> float:
    """Return how many seconds of video have played since a time.

    The position moves at the playback speed, not one second per second.
    """
    elapsed = (dt_util.utcnow() - since).total_seconds()
    return elapsed * (state.playback_speed or 1)


def _position_overrun(state: TvState) -> bool:
    """Return True if a playing video's position is well past its end."""
    if (
        state.status is not PlayerStatus.PLAYING
        or state.position is None
        or state.duration is None
        or state.position_updated_at is None
    ):
        return False
    played = _played_since(state, state.position_updated_at)
    return state.position + played > state.duration + POSITION_OVERRUN


def _equivalent(old: TvState, new: TvState) -> bool:
    """Return True if new only differs from old by the expected playback progress.

    The progress expected is one second per second whatever the playback
    speed, because that is how the frontend moves the published position: a
    report is only kept back when it shows what the frontend already does.
    """
    if replace(old, position=None, position_updated_at=None) != replace(
        new, position=None, position_updated_at=None
    ):
        return False
    if old.position is None or new.position is None:
        return old.position == new.position
    if old.position_updated_at is None or new.position_updated_at is None:
        return False
    expected = old.position
    if old.status is PlayerStatus.PLAYING:
        expected += (new.position_updated_at - old.position_updated_at).total_seconds()
    return abs(expected - new.position) < POSITION_TOLERANCE
