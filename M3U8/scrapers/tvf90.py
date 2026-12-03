import base64
import binascii
import re
from functools import partial
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from selectolax.lexbor import LexborHTMLParser as HTMLParser

from .utils import Cache, Event, Time, get_logger, leagues, network

log = get_logger(__name__)

urls: dict[str, dict[str, str | float]] = {}

TAG = "TVF90"

CACHE_FILE = Cache(TAG, exp=19_800)

API_FILE = Cache(f"{TAG}-api", exp=28_800)

API_URL = "https://api.wqxag.com/diaries.json"

BASE_URL = "https://tvf90.com"


def cleanup(s: str) -> str:
    return re.sub(r"(\r|\n|\t)", "", s).strip()


def decode_b64_url(raw_b64: str) -> str | None:
    val = raw_b64.strip()
    if not val:
        return None
    if val.startswith(("http://", "https://")):
        return val
    try:
        padded = val + "=" * (-len(val) % 4)
        decoded = base64.urlsafe_b64decode(padded).decode("utf-8").strip()
        return decoded if decoded.startswith(("http://", "https://")) else None
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None


async def process_event(url: str, url_num: int) -> str | None:
    if not (
        html_data := await network.request(
            url,
            url_num,
            headers={"Referer": BASE_URL},
            log=log,
        )
    ):
        return

    soup = HTMLParser(html_data.content)

    iframe = soup.css_first("iframe#player-frame")

    if not iframe or not (ifr_src := iframe.attributes.get("src")):
        log.warning(f"URL {url_num}) No iframe source found.")
        return

    elif not (
        ifr_src_data := await network.request(
            urljoin(BASE_URL, ifr_src) if ifr_src.startswith("/") else ifr_src,
            url_num,
            headers={"Referer": url},
            log=log,
        )
    ):
        return

    valid_m3u8 = re.compile(r'"src"\s?:"([^"]*)"', re.I)

    if not (match := valid_m3u8.search(ifr_src_data.text)):
        log.warning(f"URL {url_num}) No M3U8 found")
        return

    splits = urlsplit(match[1])

    params = [(k, v) for k, v in parse_qsl(splits.query) if k.lower() != "ip"]

    log.info(f"URL {url_num}) Captured M3U8")

    return urlunsplit(splits._replace(query=urlencode(params)))


async def get_events() -> list[Event]:
    now = Time.rn()

    events: list[Event] = []

    if not (api_data := API_FILE.load(per_entry=False)):
        log.info("Refreshing API cache")

        api_data = {"timestamp": now.timestamp()}

        if r := await network.request(API_URL, log=log):
            try:
                api_data: dict[str, Any] = r.json()
            except Exception as e:
                log.warning(f"Failed to parse API JSON: {e}")
                api_data = {}

            api_data["timestamp"] = now.timestamp()

        API_FILE.write(api_data)

    for event_info in api_data.get("data", []):
        if not (stream_attrs := event_info.get("attributes")):
            continue

        elif not (stream_embeds := stream_attrs.get("embeds", {}).get("data")):
            continue

        event_name = stream_attrs.get("diary_description", "")

        event_date = stream_attrs.get("date_diary", "")

        if not event_name or event_date != f"{now.date()}":
            continue

        try:
            sport, name = (
                i.strip()
                for i in re.split(
                    r"[:–-]",
                    event_name,
                    maxsplit=1,
                )
            )
        except ValueError:
            sport, name = "Live Event", event_name

        sport, name = cleanup(sport), cleanup(name)

        for frames in stream_embeds:
            if not (frames_attrs := frames.get("attributes")):
                continue

            elif not (ifr_href := frames_attrs.get("embed_iframe")):
                continue

            splits = urlsplit(ifr_href)

            if not (b64_link := dict(parse_qsl(splits.query)).get("r")):
                continue

            if not (decoded_link := decode_b64_url(b64_link)):
                log.warning(f"Skipping malformed base64 link for {name}")
                continue

            embed_name = frames_attrs.get("embed_name", "Server")

            events.append(
                Event(
                    sport=sport,
                    name=f"{name} | {embed_name}",
                    link=decoded_link,
                    timestamp=now.timestamp(),
                )
            )

    return events


async def scrape() -> None:
    if cached_sources := CACHE_FILE.load():
        urls.update({k: v for k, v in cached_sources.items() if v["source"]})

        log.info(f"Loaded {len(urls)} event(s) from cache")

        return

    log.info(f'Scraping from "{BASE_URL}"')

    if events := await get_events():
        log.info(f"Processing {len(events)} new URL(s)")

        for i, ev in enumerate(events, start=1):
            handler = partial(
                process_event,
                url=ev.link,
                url_num=i,
            )

            source = await network.safe_process(
                handler,
                url_num=i,
                semaphore=network.HTTP_S,
                log=log,
            )

            key = f"[{ev.sport}] {ev.name} ({TAG})"

            tvg_id, logo = leagues.get_tvg_info(ev.sport, ev.name)

            entry = {
                "source": source,
                "logo": logo,
                "refer": ev.link,
                "timestamp": ev.timestamp,
                "tvg-id": tvg_id or "Live.Event.us",
            }

            cached_sources[key] = entry

            if source:
                urls[key] = entry

        log.info(f"Collected and cached {len(urls)} event(s)")

    else:
        log.info("No events found")

    CACHE_FILE.write(cached_sources)
