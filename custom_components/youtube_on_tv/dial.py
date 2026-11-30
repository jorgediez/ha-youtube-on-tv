"""DIAL helpers: read the YouTube screen id and app state from a TV."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import html
import re
import socket
from urllib.parse import urljoin, urlparse

import aiohttp
from aiohttp import hdrs

from homeassistant.components import ssdp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import DIAL_ST, DIAL_TIMEOUT, LOGGER

# Where common DIAL servers publish their device description, tried when the
# TV hasn't been seen by SSDP (e.g. it's on another subnet). The description
# gives the TV's name and model. {host} is replaced.
KNOWN_DESCRIPTION_URLS = (
    "http://{host}:7678/nservice/",  # Samsung Tizen
    "http://{host}:8008/ssdp/device-desc.xml",  # Chromecast, Google/Android TV
)

# YouTube app URLs of common DIAL servers, the last resort (no TV name).
ORIGIN = "https://www.youtube.com"

KNOWN_APP_URLS = (
    "http://{host}:8080/ws/app/YouTube",  # Samsung Tizen
    "http://{host}:8008/apps/YouTube",  # Chromecast, Google/Android TV
    "http://{host}:8060/dial/YouTube",  # Roku
    "http://{host}:36866/apps/YouTube",  # LG webOS
)


# The most of a reply read from a TV. DIAL documents are a few KiB; a reply
# far bigger than that isn't a TV answering.
MAX_REPLY_BYTES = 256 * 1024


class DialError(Exception):
    """Base error for DIAL lookups."""


class DialConnectionError(DialError):
    """The TV's DIAL endpoint couldn't be reached."""


class DialNoScreenError(DialError):
    """The TV answered but exposes no YouTube screen id."""


@dataclass(frozen=True, slots=True)
class DialScreen:
    """A YouTube screen found through DIAL."""

    app_url: str
    screen_id: str
    name: str | None = None
    udn: str | None = None
    manufacturer: str | None = None
    model: str | None = None


def _tag(xml: str, tag: str) -> str | None:
    """Return the text of the first <tag> element in a DIAL/UPnP document."""
    match = re.search(rf"<{tag}>\s*([^<]*?)\s*</{tag}>", xml)
    return html.unescape(match.group(1)) if match and match.group(1) else None


@dataclass(frozen=True, slots=True)
class _Reply:
    """A TV's answer to a GET, read in full."""

    status: int
    headers: Mapping[str, str]
    text: str


async def _get(session: aiohttp.ClientSession, url: str) -> _Reply:
    """GET a DIAL URL, reading at most MAX_REPLY_BYTES of the reply."""
    # DIAL has no redirects; following one could lead anywhere on the network.
    try:
        async with session.get(
            url,
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=DIAL_TIMEOUT),
        ) as response:
            length = response.headers.get(hdrs.CONTENT_LENGTH, "")
            if length.isdigit() and int(length) > MAX_REPLY_BYTES:
                raise DialConnectionError(f"{url} sent a reply of {length} bytes")
            body = bytearray()
            async for chunk in response.content.iter_chunked(64 * 1024):
                body += chunk
                if len(body) > MAX_REPLY_BYTES:
                    raise DialConnectionError(
                        f"{url} sent a reply over {MAX_REPLY_BYTES} bytes"
                    )
            try:
                text = body.decode(response.charset or "utf-8", errors="replace")
            except LookupError:
                text = body.decode("utf-8", errors="replace")
            return _Reply(response.status, response.headers, text)
    except (aiohttp.ClientError, TimeoutError) as err:
        raise DialConnectionError(f"Error requesting {url}: {err}") from err


async def async_get_app_state(hass: HomeAssistant, app_url: str) -> str | None:
    """Return the YouTube app state ("running", "stopped", ...) or None if unknown."""
    try:
        reply = await _get(async_get_clientsession(hass), app_url)
    except DialConnectionError:
        return None
    if reply.status != 200:
        return None
    state = _tag(reply.text, "state")
    return state.lower() if state else None


async def async_launch_app(
    hass: HomeAssistant, app_url: str, video_id: str | None = None
) -> str | None:
    """Open the YouTube app on the TV, optionally playing a video.

    The TV may ask the viewer to allow the remote device the first time.
    Returns the URL of the running app, used to stop it again.
    """
    data = {"v": video_id, "t": "0"} if video_id else None
    session = async_get_clientsession(hass)
    # Only the status and the LOCATION header matter; the body is left unread.
    try:
        async with session.post(
            app_url,
            data=data,
            headers={"Origin": ORIGIN},
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=DIAL_TIMEOUT),
        ) as response:
            status = response.status
            location = response.headers.get(hdrs.LOCATION)
    except (aiohttp.ClientError, TimeoutError) as err:
        raise DialConnectionError(f"Error launching {app_url}: {err}") from err
    if status not in (200, 201):
        raise DialError(f"{app_url} returned HTTP {status} on launch")
    return location


async def async_stop_app(hass: HomeAssistant, run_url: str) -> None:
    """Close the YouTube app on the TV."""
    session = async_get_clientsession(hass)
    # Only the status matters; the body is left unread.
    try:
        async with session.delete(
            run_url,
            headers={"Origin": ORIGIN},
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=DIAL_TIMEOUT),
        ) as response:
            status = response.status
    except (aiohttp.ClientError, TimeoutError) as err:
        raise DialConnectionError(f"Error stopping {run_url}: {err}") from err
    if status not in (200, 204):
        raise DialError(f"{run_url} returned HTTP {status} on stop")


async def async_get_run_url(hass: HomeAssistant, app_url: str) -> str | None:
    """Return the URL of the running app, as the TV reports it."""
    try:
        reply = await _get(async_get_clientsession(hass), app_url)
    except DialConnectionError:
        return None
    if reply.status != 200:
        return None
    match = re.search(r'<link[^>]*rel="run"[^>]*href="([^"]+)"', reply.text)
    if not match:
        return None
    run_url = urljoin(f"{app_url}/", match.group(1))
    if not await _async_same_host(hass, app_url, run_url):
        LOGGER.warning(
            "Not stopping YouTube: the TV at %s gave a stop link on another host, %s",
            app_url,
            run_url,
        )
        return None
    return run_url


async def _async_screen_from_app_url(
    session: aiohttp.ClientSession, app_url: str
) -> DialScreen:
    reply = await _get(session, app_url)
    if reply.status != 200:
        raise DialNoScreenError(f"{app_url} returned HTTP {reply.status}")
    screen_id = _tag(reply.text, "screenId")
    if not screen_id:
        raise DialNoScreenError(f"{app_url} has no screenId")
    return DialScreen(app_url=app_url, screen_id=screen_id)


async def async_get_screen_from_location(
    hass: HomeAssistant, location: str
) -> DialScreen:
    """Get the YouTube screen from a DIAL device description URL."""
    session = async_get_clientsession(hass)
    reply = await _get(session, location)
    if reply.status != 200:
        raise DialConnectionError(f"{location} returned HTTP {reply.status}")
    application_url = reply.headers.get("Application-URL")
    if not application_url:
        raise DialNoScreenError(f"{location} is not a DIAL server")

    description = reply.text

    if not await _async_same_host(hass, location, application_url):
        LOGGER.warning(
            "Ignoring the DIAL server at %s: its Application-URL, %s, is on "
            "another host",
            location,
            application_url,
        )
        raise DialNoScreenError(f"{location} points to another host")
    if not application_url.endswith("/"):
        application_url += "/"
    screen = await _async_screen_from_app_url(session, f"{application_url}YouTube")
    return DialScreen(
        app_url=screen.app_url,
        screen_id=screen.screen_id,
        name=_tag(description, "friendlyName"),
        udn=_tag(description, "UDN"),
        manufacturer=_tag(description, "manufacturer"),
        model=_tag(description, "modelName"),
    )


async def async_get_screen_from_host(hass: HomeAssistant, host: str) -> DialScreen:
    """Get the YouTube screen of a TV given only its host name or IP address."""
    for discovery in await ssdp.async_get_discovery_info_by_st(hass, DIAL_ST):
        if discovery.ssdp_location and _host_of(discovery.ssdp_location) == host:
            return await async_get_screen_from_location(hass, discovery.ssdp_location)

    error: DialError = DialConnectionError(f"No DIAL server found on {host}")
    for template in KNOWN_DESCRIPTION_URLS:
        try:
            return await async_get_screen_from_location(
                hass, template.format(host=host)
            )
        except DialNoScreenError as err:
            error = err
        except DialConnectionError:
            continue

    session = async_get_clientsession(hass)
    for template in KNOWN_APP_URLS:
        try:
            return await _async_screen_from_app_url(session, template.format(host=host))
        except DialNoScreenError as err:
            error = err
        except DialConnectionError:
            continue
    raise error


def _host_of(url: str) -> str | None:
    return urlparse(url).hostname


async def _async_same_host(hass: HomeAssistant, url: str, other: str) -> bool:
    """Return True if both HTTP URLs point to the same machine.

    The ports may differ: a TV can serve its description and its apps on
    different ports. A TV added by name reports its apps by IP address, so
    names that differ are resolved and match if they share an address.
    """
    parsed = [urlparse(url), urlparse(other)]
    if any(part.scheme not in ("http", "https") for part in parsed):
        return False
    host, other_host = (part.hostname for part in parsed)
    if not host or not other_host:
        return False
    if host == other_host:
        return True
    try:
        addresses = [
            {
                info[4][0]
                for info in await hass.loop.getaddrinfo(
                    name, None, type=socket.SOCK_STREAM
                )
            }
            for name in (host, other_host)
        ]
    except OSError, UnicodeError:
        return False
    return not addresses[0].isdisjoint(addresses[1])
