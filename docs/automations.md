# Automations and actions

Entity ids below assume a TV named "Samsung Neo QLED"; use your own. The full list is in [Entities](entities.md).

## Skip ads

The Skip ad button is unavailable until the TV allows skipping, so becoming available is the trigger:

```yaml
automation:
  - alias: Skip YouTube ads
    triggers:
      - trigger: state
        entity_id: button.youtube_on_samsung_neo_qled_skip_ad
        from: unavailable
    actions:
      - action: button.press
        target:
          entity_id: button.youtube_on_samsung_neo_qled_skip_ad
```

This presses skip as soon as the TV offers it, usually five seconds in. It can't do more than the TV's own remote: an ad that YouTube doesn't let you skip still plays in full, so this isn't a replacement for Premium. Muting, below, covers those.

## Mute ads

This also covers ads that can't be skipped. Volume belongs to the TV, so this uses the TV's own media player entity, not this integration's. Thanks to [Nik_Fiend](https://community.home-assistant.io/u/nik_fiend) for [the idea](https://community.home-assistant.io/t/youtube-on-tv-see-and-control-what-the-youtube-app-on-your-tv-is-playing/1026146/8):

```yaml
automation:
  - alias: Mute YouTube ads
    triggers:
      - trigger: state
        entity_id: binary_sensor.youtube_on_samsung_neo_qled_ad_playing
        to: "on"
        id: mute
      - trigger: state
        entity_id: binary_sensor.youtube_on_samsung_neo_qled_ad_playing
        to: "off"
        id: unmute
    actions:
      - action: media_player.volume_mute
        target:
          entity_id: media_player.samsung_neo_qled   # your TV, not youtube_on_*
        data:
          is_volume_muted: "{{ trigger.id == 'mute' }}"
```

It doesn't remember what the TV was before the ad, so an ad that starts while the TV is already muted leaves it unmuted at the end, and muting or unmuting by hand during an ad is overridden as well. Covering those cases means remembering the previous state: a scene snapshotted when the ad starts, or a helper recording whether this automation was the one that muted. How well that works depends on your TV's own integration — some send mute as a toggle rather than setting it, so replaying a snapshot that says "muted" unmutes instead, and the automation has to compare with the current state and only send a change when the two differ.

## Play a video

`media_player.play_media` takes a video id or any YouTube video URL (`youtube.com/watch`, `youtu.be`, Shorts or live links):

```yaml
action: media_player.play_media
target:
  entity_id: media_player.youtube_on_samsung_neo_qled
data:
  media_content_type: video
  media_content_id: https://www.youtube.com/watch?v=dQw4w9WgXcQ
```

It works while YouTube is open, including switching from a video that's already playing. If YouTube is closed, the integration opens it on the TV with that video. **The first time a device does that, the TV asks you to allow it**, so confirm on the TV once.

Turning the media player on or off opens and closes YouTube on the TV the same way. Both need the TV's address, so a TV added with a TV code needs [open actions](#open-youtube-on-a-tv-added-with-a-code) instead.

### Open YouTube on a TV added with a code

The Lounge protocol can't start the app, and a TV added with a code has no address for DIAL. Give it **open actions** instead: *Settings > Devices & services > YouTube on TV*, the TV's entry, **Configure**. They're ordinary actions (script syntax), for example for an Apple TV:

```yaml
- action: media_player.turn_on
  target:
    entity_id: media_player.living_room_apple_tv
- action: media_player.select_source
  target:
    entity_id: media_player.living_room_apple_tv
  data:
    source: YouTube
```

When the TV's YouTube app is offline (the player shows `off`: the app closed or went to the background), the actions run before `play_media` (any `enqueue` mode). The integration then waits up to 45 seconds for the app's Lounge session to come back, and fails the call if it doesn't. With open actions set, the player also gets **turn on**, which runs them. Calling a script works too (`action: script.my_open_youtube`). There is no turn off: closing the app needs DIAL.

## Queue videos

`media_player.play_media` takes Home Assistant's standard `enqueue` option:

| `enqueue` | Effect |
|---|---|
| `add` | Appends the video to the end of the queue |
| `next` | Plays the video after the current one |
| `replace` | Replaces the whole queue with the video |
| `play` or none | Plays the video now |

```yaml
action: media_player.play_media
target:
  entity_id: media_player.youtube_on_samsung_neo_qled
data:
  media_content_type: video
  media_content_id: https://youtu.be/dQw4w9WgXcQ
  enqueue: next
```

With nothing playing, `add` and `next` play the video now.

Built in the user interface, the action puts the video inside a `media:` block
instead. `enqueue` goes next to that block, never inside it: Home Assistant
promotes only `media_content_id` and `media_content_type` out of `media:` and
silently drops the rest, so an `enqueue` in there is lost and the video plays
at once.

```yaml
action: media_player.play_media
target:
  entity_id: media_player.youtube_on_samsung_neo_qled
data:
  media:
    media_content_type: video
    media_content_id: https://youtu.be/dQw4w9WgXcQ
  enqueue: next
```

The **Queue** to-do list shows the same queue, including videos queued from a phone. Played videos show as completed. In the list:

- **Add** a YouTube link or video id to append it (or play it, if nothing plays).
- **Drag** a video to reorder the queue. The playing video keeps playing.
- **Delete** a video to remove it from the queue.

The playing video can't be moved or deleted, and a video dragged above it plays next instead. Reordering and deleting need a video playing, because the TV reloads the queue at the current position.

## Play a list of videos

With `media_content_type: playlist`, `media_content_id` is a comma list of video ids. They go to the TV as one queue, in one command, which is much faster than adding them one by one:

```yaml
action: media_player.play_media
target:
  entity_id: media_player.youtube_on_samsung_neo_qled
data:
  media_content_type: playlist
  media_content_id: dQw4w9WgXcQ,jNQXAC9IVRw,9bZkp7q19f0
  extra:
    list_id: RDdQw4w9WgXcQ
```

- With no `enqueue`, or `play` or `replace`, the list replaces the queue and plays from its first video.
- `add` appends the list to the queue, `next` puts it after the playing video; the playing video keeps playing. With nothing playing, both play the list. If the TV doesn't report its queue, the new queue is the playing video and the list.
- `extra.list_id` is optional: the id of the Mix or playlist the videos came from. The TV gets it with the new queue and, for a Mix, keeps the Mix going after the last video, as it does when the phone app casts one. With a video playing it is ignored for `add` and `next`, since the TV's queue keeps its own id.

The integration doesn't read a Mix or playlist itself: sending a list id alone starts its first video on the TV, but the TV then reports no queue, and it isn't clear that it stays in the Mix. Another integration that knows the videos (for example from a YouTube account) can pass them as a list.

`media-source://` ids work too: a media source that resolves to a video id plays it, and one that resolves with the media type `playlist` plays its comma list of ids.

## Taking a Shorts break

The TV won't play Shorts while Home Assistant is connected to it; see [Shorts](behavior.md#shorts). The **Remote session** switch disconnects on demand.

A dashboard button to disconnect and reconnect:

```yaml
type: button
name: YouTube remote
icon: mdi:cast-connected
tap_action:
  action: perform-action
  perform_action: switch.toggle
  target:
    entity_id: switch.youtube_on_samsung_neo_qled_remote_session
```

To reconnect by itself after a while, so an evening of Shorts doesn't leave Home Assistant disconnected. The trigger measures how long the switch has been off, so a restart doesn't lose track:

```yaml
automation:
  - alias: Reconnect YouTube on TV after a Shorts break
    triggers:
      - trigger: state
        entity_id: switch.youtube_on_samsung_neo_qled_remote_session
        to: "off"
        for: "00:15:00"
    actions:
      - action: switch.turn_on
        target:
          entity_id: switch.youtube_on_samsung_neo_qled_remote_session
```

Or disconnect for a fixed time in one go, as a script:

```yaml
script:
  shorts_break:
    alias: Shorts break
    sequence:
      - action: switch.turn_off
        target:
          entity_id: switch.youtube_on_samsung_neo_qled_remote_session
      - delay: "00:15:00"
      - action: switch.turn_on
        target:
          entity_id: switch.youtube_on_samsung_neo_qled_remote_session
```

A script's `delay` is lost if Home Assistant restarts mid-break, which is why the automation above is the sturdier option.
