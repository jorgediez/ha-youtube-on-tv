"""Tests for playing a list of video ids, and media source ids."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import json
from unittest.mock import AsyncMock, call, patch

import pytest
from pyytlounge import NowPlayingEvent, State

from custom_components.youtube_on_tv.media_player import parse_video_list
from homeassistant.components.media_player import (
    ATTR_MEDIA_CONTENT_ID,
    ATTR_MEDIA_CONTENT_TYPE,
    ATTR_MEDIA_ENQUEUE,
    ATTR_MEDIA_EXTRA,
    DOMAIN as MP_DOMAIN,
    SERVICE_PLAY_MEDIA,
)
from homeassistant.components.media_source import PlayMedia
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from .conftest import APP_URL, FakeLounge
from .harness import MockConfigEntry

PLAYER_ID = "media_player.youtube_on_samsung_neo_qled"
A, B, C, D = "aqz-KE-bpKQ", "eRsGyueVLvQ", "R6MlUcmOul8", "jNQXAC9IVRw"
QUEUE_LIST_ID = "RQKYQmR-w0UahoeD2K7QcARqr3DiA"
MIX = "RDqyUPz6_TciY"
COORDINATOR = "custom_components.youtube_on_tv.coordinator"
RESOLVE = (
    "custom_components.youtube_on_tv.media_player.media_source.async_resolve_media"
)


async def _playing(
    hass: HomeAssistant,
    api: FakeLounge,
    entry: MockConfigEntry,
    video_id: str,
    queue: list[str] | None,
) -> None:
    await api.listener.now_playing_changed(
        NowPlayingEvent(
            {
                "videoId": video_id,
                "currentTime": "100",
                "duration": "600",
                "state": str(State.Playing.value),
            }
        )
    )
    if queue is not None:
        entry.runtime_data.handle_queue(
            {
                "listId": QUEUE_LIST_ID,
                "mdxExpandedReceiverVideoIdList": ",".join(queue),
            }
        )
    await hass.async_block_till_done()


async def _play_list(
    hass: HomeAssistant,
    media_id: str,
    enqueue: str | None = None,
    extra: dict | None = None,
    media_type: str = "playlist",
) -> None:
    data = {
        ATTR_ENTITY_ID: PLAYER_ID,
        ATTR_MEDIA_CONTENT_ID: media_id,
        ATTR_MEDIA_CONTENT_TYPE: media_type,
    }
    if enqueue:
        data[ATTR_MEDIA_ENQUEUE] = enqueue
    if extra is not None:
        data[ATTR_MEDIA_EXTRA] = extra
    await hass.services.async_call(MP_DOMAIN, SERVICE_PLAY_MEDIA, data, blocking=True)


def test_parse_video_list() -> None:
    assert parse_video_list(f"{A}, {B},{C},") == [A, B, C]
    assert parse_video_list(A) == [A]
    assert parse_video_list(f"{A},https://youtu.be/{B}") is None
    assert parse_video_list("") is None
    assert parse_video_list(f"{A},short") is None


@pytest.mark.parametrize("enqueue", [None, "play", "replace"])
async def test_list_plays_as_one_queue(
    hass: HomeAssistant, init_integration: FakeLounge, enqueue: str | None
) -> None:
    """A comma list is one setPlaylist, from its first video."""
    await _play_list(hass, f"{A},{B},{C}", enqueue)
    init_integration.set_playlist.assert_awaited_once_with([A, B, C], 0, 0, "")
    init_integration.play_video.assert_not_awaited()
    init_integration.add_video.assert_not_awaited()


async def test_list_id_keeps_the_mix_going(
    hass: HomeAssistant, init_integration: FakeLounge
) -> None:
    """A Mix's list id goes along as listId."""
    await _play_list(hass, f"{A},{B}", extra={"list_id": MIX})
    init_integration.set_playlist.assert_awaited_once_with([A, B], 0, 0, MIX)


@pytest.mark.parametrize(
    ("enqueue", "expected"),
    [("add", [A, B, C, D]), ("next", [A, C, D, B])],
)
async def test_list_queued_after_the_playing_video(
    hass: HomeAssistant,
    init_integration: FakeLounge,
    mock_config_entry: MockConfigEntry,
    enqueue: str,
    expected: list[str],
) -> None:
    """add and next put the list in the TV's queue; the video keeps playing."""
    await _playing(hass, init_integration, mock_config_entry, A, [A, B])
    await _play_list(hass, f"{C},{D}", enqueue, extra={"list_id": MIX})
    videos, index, position, list_id = init_integration.set_playlist.await_args.args
    assert (videos, index) == (expected, 0)
    assert position >= 100
    # The queue keeps its own id; a Mix id only applies to a new queue.
    assert list_id == QUEUE_LIST_ID
    assert mock_config_entry.runtime_data.data.queue == tuple(expected)


async def test_list_next_without_known_queue_keeps_the_video(
    hass: HomeAssistant,
    init_integration: FakeLounge,
    mock_config_entry: MockConfigEntry,
) -> None:
    """With no queue reported, the playing video heads the new queue."""
    await _playing(hass, init_integration, mock_config_entry, A, None)
    await _play_list(hass, f"{B},{C}", "next")
    videos, index, position, list_id = init_integration.set_playlist.await_args.args
    assert (videos, index, list_id) == ([A, B, C], 0, "")
    assert position >= 100


async def test_list_add_plays_when_nothing_plays(
    hass: HomeAssistant, init_integration: FakeLounge
) -> None:
    await _play_list(hass, f"{B},{C}", "add", extra={"list_id": MIX})
    init_integration.set_playlist.assert_awaited_once_with([B, C], 0, 0, MIX)


@pytest.mark.parametrize(
    ("now_playing", "expected"),
    [(D, [D, B, C]), (None, [B, C])],
    ids=["next video", "ended"],
)
async def test_list_added_while_the_tv_moves_on(
    hass: HomeAssistant,
    init_integration: FakeLounge,
    mock_config_entry: MockConfigEntry,
    now_playing: str | None,
    expected: list[str],
) -> None:
    """The video playing after the TV was asked for its queue counts."""
    await _playing(hass, init_integration, mock_config_entry, A, None)
    coordinator = mock_config_entry.runtime_data

    async def moved_on() -> None:
        coordinator._state = replace(coordinator._state, video_id=now_playing)

    with patch.object(coordinator, "_async_queue_to_change", side_effect=moved_on):
        await _play_list(hass, f"{B},{C}", "add")
    assert init_integration.set_playlist.await_args.args[0] == expected


@pytest.mark.parametrize(
    "media_id",
    [f"{A},not-an-id", "", f"https://youtu.be/{A},{B}", "RDqyUPz6_TciY"],
)
async def test_list_rejects_non_ids(
    hass: HomeAssistant, init_integration: FakeLounge, media_id: str
) -> None:
    """Only video ids: a Mix or playlist id needs its videos expanded first."""
    with pytest.raises(ServiceValidationError) as err:
        await _play_list(hass, media_id)
    assert err.value.translation_key == "invalid_video_list"
    init_integration.set_playlist.assert_not_awaited()


async def test_link_with_type_playlist_plays_the_video(
    hass: HomeAssistant, init_integration: FakeLounge
) -> None:
    """A link to one video plays, whatever the media type says."""
    await _play_list(hass, f"https://www.youtube.com/watch?v={A}")
    init_integration.play_video.assert_awaited_once_with(A)
    init_integration.set_playlist.assert_not_awaited()


async def test_list_rejects_a_bad_list_id(
    hass: HomeAssistant, init_integration: FakeLounge
) -> None:
    with pytest.raises(ServiceValidationError) as err:
        await _play_list(hass, A, extra={"list_id": "no spaces allowed"})
    assert err.value.translation_key == "invalid_list_id"
    init_integration.set_playlist.assert_not_awaited()


async def test_media_source_video(
    hass: HomeAssistant, init_integration: FakeLounge
) -> None:
    """A media source id resolving to a video id plays that video."""
    with patch(
        RESOLVE, AsyncMock(return_value=PlayMedia(url=C, mime_type="video"))
    ) as resolve:
        await _play_list(
            hass, "media-source://youtube_account/feed/" + C, media_type="video"
        )
    resolve.assert_awaited_once()
    assert resolve.await_args.args[1] == "media-source://youtube_account/feed/" + C
    init_integration.play_video.assert_awaited_once_with(C)


async def test_media_source_playlist(
    hass: HomeAssistant, init_integration: FakeLounge
) -> None:
    """A media source id resolving to a playlist plays the ids as one queue."""
    with patch(
        RESOLVE, AsyncMock(return_value=PlayMedia(url=f"{A},{B}", mime_type="playlist"))
    ):
        await _play_list(
            hass, "media-source://youtube_account/mix/" + MIX, media_type="video"
        )
    init_integration.set_playlist.assert_awaited_once_with([A, B], 0, 0, "")


@pytest.mark.parametrize(
    ("restored", "sends"),
    [(None, 1), (D, 2), (A, 2)],
    ids=[
        "tv plays the list",
        "app restores its last video",
        "app restores the list's first video",
    ],
)
async def test_list_opens_closed_app(
    hass: HomeAssistant,
    init_integration: FakeLounge,
    mock_config_entry: MockConfigEntry,
    restored: str | None,
    sends: int,
) -> None:
    """With YouTube closed, a list the app overrode is sent again, as a video is."""
    coordinator = mock_config_entry.runtime_data
    coordinator._app_running = False
    in_session = {"devices": json.dumps([{"type": "LOUNGE_SCREEN", "name": "TV"}])}

    async def set_playlist(video_ids: list[str], *_: object) -> bool:
        first = init_integration.set_playlist.await_count <= 1
        queue = [restored] if restored and first else video_ids
        await _playing(hass, init_integration, mock_config_entry, queue[0], queue)
        return True

    init_integration.set_playlist.side_effect = set_playlist
    with (
        patch(
            f"{COORDINATOR}.async_launch_app",
            side_effect=lambda *_: coordinator.handle_lounge_status(in_session),
        ) as launch,
        # Only the early resend can finish in time.
        patch(f"{COORDINATOR}.PLAY_RETRY_SECONDS", 30),
        patch(f"{COORDINATOR}.VIDEO_POLL_SECONDS", 0.01),
        patch(f"{COORDINATOR}.QUEUE_REQUEST_SECONDS", 0.2),
    ):
        async with asyncio.timeout(2):
            await _play_list(hass, f"{A},{B}")
    launch.assert_awaited_once_with(hass, APP_URL, A)
    assert (
        init_integration.set_playlist.await_args_list
        == [call([A, B], 0, 0, "")] * sends
    )


async def test_list_sent_when_the_launch_played_its_first_video(
    hass: HomeAssistant,
    init_integration: FakeLounge,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A TV that plays the video it was opened with still needs the list, once.

    The queue it reported before the list was sent doesn't count.
    """
    mock_config_entry.runtime_data._app_running = False

    async def launch(*_: object) -> None:
        await _playing(hass, init_integration, mock_config_entry, A, [A])

    async def report(*_: object) -> bool:
        await _playing(hass, init_integration, mock_config_entry, A, [A, B])
        return True

    init_integration.get_now_playing.side_effect = report
    with patch(f"{COORDINATOR}.async_launch_app", side_effect=launch):
        await _play_list(hass, f"{A},{B}")
    init_integration.set_playlist.assert_awaited_once_with([A, B], 0, 0, "")


@pytest.mark.parametrize("before", ["dQw4w9WgXcQ", None], ids=["playing", "idle"])
@pytest.mark.parametrize(
    ("enqueue", "expected"), [("add", [A, B, C, D]), ("next", [A, C, D, B])]
)
async def test_list_queued_before_the_tv_reports_the_new_video(
    hass: HomeAssistant,
    init_integration: FakeLounge,
    mock_config_entry: MockConfigEntry,
    enqueue: str,
    expected: list[str],
    before: str | None,
) -> None:
    """A list queued right after another was played starts that one at 0."""
    if before:
        await _playing(hass, init_integration, mock_config_entry, before, [before])
    await _play_list(hass, f"{A},{B}", extra={"list_id": MIX})
    init_integration.set_playlist.reset_mock()
    await _play_list(hass, f"{C},{D}", enqueue)
    init_integration.set_playlist.assert_awaited_once_with(expected, 0, 0, MIX)


async def test_link_with_a_list_id_goes_as_a_list(
    hass: HomeAssistant, init_integration: FakeLounge
) -> None:
    """A Mix can start from the link of its first video."""
    await _play_list(hass, f"https://youtu.be/{A}", extra={"list_id": MIX})
    init_integration.set_playlist.assert_awaited_once_with([A], 0, 0, MIX)


async def test_late_report_of_the_old_queue_keeps_the_mix_id(
    hass: HomeAssistant,
    init_integration: FakeLounge,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A report the TV sent before it took the list has the old queue's id."""
    await _playing(hass, init_integration, mock_config_entry, D, [D])
    await _play_list(hass, f"{A},{B}", extra={"list_id": MIX})
    await _playing(hass, init_integration, mock_config_entry, D, [D])
    await _play_list(hass, f"{C},{D}", "add")
    init_integration.set_playlist.assert_awaited_with([A, B, C, D], 0, 0, MIX)


async def test_mix_id_is_not_sent_with_a_later_queue(
    hass: HomeAssistant,
    init_integration: FakeLounge,
    mock_config_entry: MockConfigEntry,
) -> None:
    """After a queue sent without an id, the next one has none either."""
    await _play_list(hass, f"{A},{B}", extra={"list_id": MIX})
    await _playing(hass, init_integration, mock_config_entry, D, None)
    with patch(f"{COORDINATOR}.QUEUE_REQUEST_SECONDS", 0.2):
        await _play_list(hass, f"{B},{C}", "add")
    await _play_list(hass, f"{A},{C}", "add")
    videos, _, _, list_id = init_integration.set_playlist.await_args.args
    assert (videos, list_id) == ([D, B, C, A, C], "")


async def test_failed_list_leaves_the_queue_its_id(
    hass: HomeAssistant,
    init_integration: FakeLounge,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A list that didn't reach the TV doesn't leave its id behind."""
    await _playing(hass, init_integration, mock_config_entry, A, [A, B])
    init_integration.set_playlist.return_value = False
    with pytest.raises(HomeAssistantError):
        await _play_list(hass, f"{C},{D}", extra={"list_id": MIX})
    init_integration.set_playlist.return_value = True
    await _play_list(hass, f"{C},{D}", "add")
    videos, _, _, list_id = init_integration.set_playlist.await_args.args
    assert (videos, list_id) == ([A, B, C, D], QUEUE_LIST_ID)


async def test_list_from_the_playing_video_starts_over(
    hass: HomeAssistant,
    init_integration: FakeLounge,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Adding right after it doesn't go back to where the video was before."""
    await _playing(hass, init_integration, mock_config_entry, A, [A])
    await _play_list(hass, f"{A},{B}")
    await _play_list(hass, f"{C},{D}", "add")
    videos, _, position, _ = init_integration.set_playlist.await_args.args
    assert videos == [A, B, C, D]
    assert position < 5


@pytest.mark.parametrize(
    ("enqueue", "expected"), [("add", [A, B, C]), ("next", [A, C, B])]
)
async def test_video_queued_before_an_idle_tv_reports_the_list(
    hass: HomeAssistant,
    init_integration: FakeLounge,
    enqueue: str,
    expected: list[str],
) -> None:
    """One video queued right after a list joins it instead of replacing it."""
    await _play_list(hass, f"{A},{B}")
    await _play_list(hass, C, enqueue, media_type="video")
    init_integration.play_video.assert_not_awaited()
    init_integration.set_playlist.assert_awaited_with(expected, 0, 0, "")
