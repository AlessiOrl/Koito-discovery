import argparse
import json
import logging
import math
import os
import re
import secrets
import signal
import sqlite3
import sys
import time
from calendar import monthrange
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from functools import cache
from getpass import getpass
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit
from zoneinfo import ZoneInfo

from croniter import croniter

from .engine import (
    MAX_SEED_TRACKS, MINIMUM_LISTENS, PLAYLIST_SEED_SOURCES, RECENT_SEED_SOURCES,
    SEED_SOURCES, SPOTIFY_SEED_SOURCES, TARGET, Selector, discover,
)
from .services import (
    MBID, Koito, ListenBrainz, ServiceError, SPOTIFY_ID, Spotify, normal, request, song_keys, spotify_identity,
)


def env(name, default=""):
    return os.environ.get(name, default).strip()


LOOKBACK_SECONDS = {"d": 86400, "w": 7 * 86400}
DEFAULT_REPEAT_EXCLUSION_DAYS = 14


def days_before(day, days):
    return date.fromordinal(max(1, day.toordinal() - days))


@dataclass(frozen=True)
class SeedLookback:
    amount: int
    unit: str

    def __str__(self):
        return f"{self.amount}{self.unit}"

    def start_timestamp(self, now):
        if self.unit in LOOKBACK_SECONDS:
            return max(1, int(now.timestamp()) - self.amount * LOOKBACK_SECONDS[self.unit])
        months = self.amount * {"mo": 1, "y": 12}[self.unit]
        year, month_index = divmod(now.year * 12 + now.month - 1 - months, 12)
        if year < 1970:
            return 1
        month = month_index + 1
        day = min(now.day, monthrange(year, month)[1])
        return max(1, int(now.replace(year=year, month=month, day=day).timestamp()))


@dataclass(frozen=True)
class Playlist:
    id: str
    seed_source: str
    seed_lookback: SeedLookback | None = None
    repeat_exclusion_days: int = DEFAULT_REPEAT_EXCLUSION_DAYS
    seed_playlist_id: str = ""
    max_seed_tracks: int = MAX_SEED_TRACKS
    rerun_on_startup: bool = False

    @property
    def listenbrainz_id(self):
        return self.id.removeprefix("listenbrainz:") if self.id.startswith("listenbrainz:") else None

    @property
    def requires_recent_listens(self):
        return self.seed_lookback is None and self.seed_source in RECENT_SEED_SOURCES


def spotify_playlist_id(value):
    value = value.strip()
    if value.startswith("https://open.spotify.com/playlist/"):
        return urlsplit(value).path.split("/")[2]
    return value


def destination_id(value):
    value = value.strip()
    if value.startswith("https://listenbrainz.org/playlist/"):
        value = "listenbrainz:" + urlsplit(value).path.split("/")[2]
    return value.lower() if value.startswith("listenbrainz:") else spotify_playlist_id(value)


def parse_seed_setting(value, setting, choices, hint):
    source, separator, window = value.strip().casefold().partition("-") if isinstance(value, str) else ("", "", "")
    source = source.strip()
    if source not in choices:
        raise ValueError(f"{setting} received {value!r}. Expected one of {', '.join(sorted(choices))}. {hint}")
    if not separator:
        return source, None
    if source == "navidrome_playlist":
        raise ValueError(f"{setting} uses current playlist entries. Navidrome supplies no playlist addition dates.")
    match = re.fullmatch(r"([1-9][0-9]*)\s*(d|w|mo|y)", window.strip())
    if not match:
        raise ValueError(f"{setting} needs a positive lookback like 7d, 2w, 6mo, or 1y.")
    amount, unit = match.groups()
    return source, SeedLookback(int(amount), unit)


CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"


def read_config(path, required=True):
    def unique_keys(pairs):
        mapping = dict(pairs)
        if len(mapping) != len(pairs):
            raise ValueError(f"{path.name} contains a duplicate key.")
        return mapping

    if not required and not path.exists():
        return {}
    try:
        mapping = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique_keys)
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Cannot read {path.name}: {exc}") from exc
    if not isinstance(mapping, dict):
        raise ValueError(f"{path.name} must contain a JSON object.")
    return mapping


def load_playlists(required, directory=CONFIG_DIR):
    mapping = read_config(directory / "discovery_playlists.json", required)
    if not mapping:
        if required:
            raise ValueError("Add at least one destination to discovery_playlists.json.")
        return ()
    seeds = {}
    for name, spec in read_config(directory / "seed_playlists.json").items():
        if not name.strip() or not isinstance(spec, dict) or set(spec) - {"source", "id", "max_seed_tracks"}:
            raise ValueError(f"Invalid seed playlist definition for {name!r}.")
        source, lookback = parse_seed_setting(
            spec.get("source"), f"seed_playlists.json entry {name!r}, field source", PLAYLIST_SEED_SOURCES,
            "Set id to the playlist ID on that service.",
        )
        seed_id = spec.get("id")
        if not isinstance(seed_id, str) or not seed_id.strip():
            raise ValueError(f"Seed playlist {name!r} requires a playlist source and its ID.")
        seed_id = seed_id.strip()
        if source == "spotify_playlist":
            seed_id = spotify_playlist_id(seed_id)
            if not SPOTIFY_ID.fullmatch(seed_id):
                raise ValueError(f"Invalid Spotify playlist ID for seed playlist {name!r}.")
        limit = spec.get("max_seed_tracks", MAX_SEED_TRACKS)
        if type(limit) is not int or not 1 <= limit <= MAX_SEED_TRACKS:
            raise ValueError(f"max_seed_tracks for {name!r} must be between 1 and {MAX_SEED_TRACKS}.")
        seeds[name] = source, lookback, seed_id, limit

    playlists = {}
    for key, value in mapping.items():
        playlist_id = destination_id(key)
        if not (SPOTIFY_ID.fullmatch(playlist_id)
                or (playlist_id.startswith("listenbrainz:") and MBID.fullmatch(playlist_id.removeprefix("listenbrainz:")))):
            raise ValueError("Use a Spotify playlist ID or URL, or listenbrainz:PLAYLIST_MBID "
                             "as a key in discovery_playlists.json.")
        if playlist_id in playlists:
            raise ValueError("Each discovery playlist must have a different destination ID.")
        repeat_days = DEFAULT_REPEAT_EXCLUSION_DAYS
        rerun_on_startup = False
        seed_name = None
        if isinstance(value, dict):
            if (len({"seed_source", "seed_playlist"} & value.keys()) != 1
                    or set(value) - {"seed_source", "seed_playlist", "repeat_exclusion_days", "rerun_on_startup"}):
                raise ValueError(f"Playlist {playlist_id} requires either seed_source or seed_playlist "
                                 "and optionally repeat_exclusion_days and rerun_on_startup.")
            rerun_on_startup = value.get("rerun_on_startup", False)
            if type(rerun_on_startup) is not bool:
                raise ValueError(f"rerun_on_startup for playlist {playlist_id} must be true or false.")
            repeat_days = value.get("repeat_exclusion_days", DEFAULT_REPEAT_EXCLUSION_DAYS)
            if type(repeat_days) is not int or repeat_days < 0:
                raise ValueError(f"repeat_exclusion_days for playlist {playlist_id} must be a non-negative integer.")
            if "seed_playlist" in value:
                seed_name = value["seed_playlist"]
                if not isinstance(seed_name, str) or seed_name not in seeds:
                    raise ValueError(f"discovery_playlists.json destination {playlist_id} references unknown "
                                     f"seed_playlist {seed_name!r}. Names in seed_playlists.json: "
                                     f"{', '.join(sorted(seeds)) or '(none)'}.")
            value = value.get("seed_source")
        if seed_name is None:
            example_name = value if isinstance(value, str) and value in seeds else next(iter(seeds), "My playlist")
            example = json.dumps({"seed_playlist": example_name}, ensure_ascii=False)
            source, lookback = parse_seed_setting(
                value, f"discovery_playlists.json destination {playlist_id}, field seed_source",
                SEED_SOURCES - PLAYLIST_SEED_SOURCES,
                f"For a named playlist use {example} here and set its source to navidrome_playlist "
                "or spotify_playlist in seed_playlists.json.",
            )
            seed_id, limit = "", MAX_SEED_TRACKS
        else:
            source, lookback, seed_id, limit = seeds[seed_name]
            logging.info("Destination %s uses seed playlist %r (%s, ID %s, up to %d tracks)",
                         playlist_id, seed_name, source, seed_id, limit)
        if playlist_id.startswith("listenbrainz:") and source in SPOTIFY_SEED_SOURCES:
            raise ValueError(f"{playlist_id} uses Spotify seeds. Choose Koito history or a Navidrome seed playlist.")
        playlists[playlist_id] = Playlist(playlist_id, source, lookback, repeat_days, seed_id, limit, rerun_on_startup)
    return tuple(playlists.values())


@dataclass(frozen=True)
class Config:
    koito_url: str = ""
    koito_token: str = ""
    client_id: str = ""
    client_secret: str = ""
    playlists: tuple[Playlist, ...] = ()
    redirect: str = ""
    market: str = "IT"
    provider: str = "auto"
    mb_contact: str = ""
    slack: str = ""
    navidrome_url: str = ""
    navidrome_api_key: str = ""
    navidrome_username: str = ""
    navidrome_password: str = ""
    spotify_request_interval: float = 1.0
    listenbrainz_token: str = ""

    @classmethod
    def load(cls, command):
        url = env("KOITO_URL").rstrip("/")
        client_id = env("SPOTIFY_CLIENT_ID")
        secret = env("SPOTIFY_CLIENT_SECRET")
        redirect = env("SPOTIFY_REDIRECT_URI", "http://127.0.0.1:8765/callback")
        market = env("MARKET", "IT").upper()
        provider = env("RECOMMENDATIONS_PROVIDER", "auto")
        slack = env("SLACK_WEBHOOK_URL")

        if command in {"history", "run", "preview", "schedule"}:
            parsed = urlsplit(url)
            if parsed.scheme not in {"https", "http"} or not parsed.hostname or (
                parsed.username or parsed.password or parsed.query or parsed.fragment
            ):
                raise ValueError("Set KOITO_URL to your Koito server URL.")
        if command == "authorize" and (not client_id or not secret):
            raise ValueError("Set SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET.")
        needs_playlists = command in {"run", "preview", "schedule"}
        playlists = load_playlists(needs_playlists) if needs_playlists or command == "authorize" else ()
        if len(market) != 2 or not (market.isascii() and market.isalpha()):
            raise ValueError("MARKET must be a two-letter country code.")
        if provider not in {"auto", "spotify", "listenbrainz"}:
            raise ValueError("RECOMMENDATIONS_PROVIDER must be auto, spotify, or listenbrainz.")
        if slack and urlsplit(slack).scheme != "https":
            raise ValueError("SLACK_WEBHOOK_URL must use HTTPS.")
        try:
            interval = float(env("SPOTIFY_REQUEST_INTERVAL_SECONDS", "1"))
            if not math.isfinite(interval) or interval < 0:
                raise ValueError
        except ValueError:
            raise ValueError("SPOTIFY_REQUEST_INTERVAL_SECONDS must be a finite non-negative number.") from None
        return cls(url, env("KOITO_API_KEY"), client_id, secret, playlists, redirect, market,
                   provider, env("MUSICBRAINZ_CONTACT"), slack, env("NAVIDROME_URL"), env("NAVIDROME_API_KEY"),
                   env("NAVIDROME_USERNAME"), os.environ.get("NAVIDROME_PASSWORD", ""), interval, env("LISTENBRAINZ_TOKEN"))


class State:
    def __init__(self, path):
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = path
        self.db = sqlite3.connect(path / "state.sqlite3", isolation_level=None, timeout=30)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS settings (
                name TEXT PRIMARY KEY, value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS cache (
                name TEXT PRIMARY KEY, value TEXT NOT NULL, expires INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS runs (
                id TEXT PRIMARY KEY, day TEXT NOT NULL, playlist TEXT NOT NULL,
                mode TEXT NOT NULL, status TEXT NOT NULL, details TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS runs_playlist_day ON runs(playlist, day, status);
        """)

    def close(self):
        self.db.close()

    @contextmanager
    def exclusive(self):
        # A separate database holds the process lock while state commits remain durable.
        with closing(sqlite3.connect(self.path / "lock.sqlite3", timeout=5)) as lock:
            try:
                lock.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                    raise RuntimeError("Another discovery command is running.") from None
                raise
            yield

    def get(self, name):
        row = self.db.execute("SELECT value FROM settings WHERE name = ?", (name,)).fetchone()
        return json.loads(row[0]) if row else None

    def set(self, name, value):
        self.db.execute("REPLACE INTO settings VALUES (?, ?)", (name, json.dumps(value)))

    def cache_get(self, name):
        row = self.db.execute("SELECT value FROM cache WHERE name = ? AND expires > ?",
                              (name, time.time())).fetchone()
        return json.loads(row[0]) if row else None

    def cache_set(self, name, value, days=30):
        self.db.execute("REPLACE INTO cache VALUES (?, ?, ?)",
                        (name, json.dumps(value), int(time.time()) + days * 86400))

    def record(self, audit):
        self.db.execute("REPLACE INTO runs VALUES (?, ?, ?, ?, ?, ?)", (
            audit["id"], audit["date"], audit["playlist_id"], audit["mode"], audit["status"],
            json.dumps(audit, ensure_ascii=False),
        ))

    def finalize(self, audit, pending_key):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.record(audit)
            self.db.execute("DELETE FROM settings WHERE name = ?", (pending_key,))
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def earlier_playlists(self, playlist, since):
        rows = self.db.execute("SELECT details FROM runs WHERE playlist = ? AND day >= ? AND status = 'published'",
                               (playlist, since.isoformat()))
        return (track for row in rows for track in json.loads(row[0])["selected"])

    def evaluated_since(self, playlist_id, slot):
        # Older workers stored startup and manual attempts only in the audit history.
        rows = self.db.execute(
            "SELECT details FROM runs WHERE playlist = ? AND day >= ? AND mode IN ('run', 'schedule')",
            (playlist_id, slot.date().isoformat()),
        )
        for (details,) in rows:
            started = json.loads(details).get("started_at")
            if started and datetime.fromisoformat(started).timestamp() >= slot.timestamp():
                return True
        return False

    def preview_playlist(self, preview_id):
        row = self.db.execute("SELECT playlist FROM runs WHERE id = ? AND status = 'preview'",
                              (preview_id,)).fetchone()
        return row[0] if row else None

    def preview(self, preview_id, playlist, day):
        row = self.db.execute("""
            SELECT details FROM runs AS preview
            WHERE preview.id = ? AND preview.playlist = ? AND preview.day = ? AND preview.status = 'preview'
            AND NOT EXISTS (
                SELECT 1 FROM runs AS published WHERE published.playlist = preview.playlist
                AND published.status = 'published' AND published.rowid > preview.rowid
            )
        """, (preview_id, playlist, day.isoformat())).fetchone()
        if not row:
            raise ValueError("Use a preview from today for this playlist, generated after its last publication.")
        audit = json.loads(row[0])
        if len(audit["selected"]) != TARGET:
            raise ValueError(f"The preview needs {TARGET} eligible tracks.")
        return audit

    def prune(self, day, repeat_days):
        self.db.execute("""
            DELETE FROM runs WHERE day < ? AND (status != 'published' OR day < ?)
        """, (days_before(day, 89).isoformat(), days_before(day, repeat_days).isoformat()))
        self.db.execute("DELETE FROM cache WHERE expires <= ?", (time.time(),))

    def audits(self, limit):
        rows = self.db.execute("SELECT details FROM runs ORDER BY rowid DESC LIMIT ?", (limit,))
        return [json.loads(row[0]) for row in rows]


def blacklist_from(path):
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    categories = {"artists", "tracks", "genres"}
    if not isinstance(value, dict) or set(value) - categories:
        raise ValueError("The blacklist must be an object with artists, tracks, or genres.")
    blacklist = {}
    for category in categories:
        entries = value.get(category, [])
        if not isinstance(entries, list) or not all(isinstance(item, str) for item in entries):
            raise ValueError(f"Blacklist {category} must be a list of strings.")
        blacklist[category] = {normal(entry) for entry in entries if normal(entry)}
        if category == "tracks":
            blacklist[category].update(entry.strip() for entry in entries)
            blacklist[category].update(entry.strip().casefold() for entry in entries)
    return blacklist


def authorize(config, spotify):
    state = secrets.token_urlsafe(24)
    scope = Spotify.SCOPE
    if any(playlist.seed_source == "liked" for playlist in config.playlists):
        scope += " user-library-read"
    query = urlencode({
        "client_id": config.client_id, "response_type": "code", "redirect_uri": config.redirect,
        "scope": scope, "state": state,
    })
    print(f"Open this URL in your browser:\n{Spotify.ACCOUNTS}/authorize?{query}\n")
    print("After consenting, copy the full URL from the browser address bar. "
          "The browser may report that the callback page cannot be reached.")
    callback = urlsplit(getpass("Callback URL (hidden): ").strip())
    expected = urlsplit(config.redirect)
    if (callback.scheme, callback.netloc, callback.path) != (expected.scheme, expected.netloc, expected.path):
        raise ValueError("The callback did not match SPOTIFY_REDIRECT_URI.")
    fields = parse_qs(callback.query)
    if fields.get("state") != [state] or len(fields.get("code", [])) != 1:
        raise ValueError("Spotify authorization failed or the callback is missing its code.")
    spotify.exchange(grant_type="authorization_code", code=fields["code"][0], redirect_uri=config.redirect)
    if not spotify.state.get("spotify_refresh_token"):
        raise RuntimeError("Spotify did not return a refresh token.")
    print("Spotify authorization saved.")


def excluded_playlist_tracks(playlist, spotify, radio, token, state, day):
    ids, songs = set(), set()
    if spotify is not None:
        for track in spotify.playlist_tracks():
            ids.update(spotify_identity(track))
            songs.update(song_keys(track["name"], [a["name"] for a in track.get("artists") or []]))
    else:
        for mbid, track in radio.playlist_tracks(playlist.listenbrainz_id, token):
            ids.add(mbid)
            if track.get("title") and track.get("creator"):
                songs.update(song_keys(track["title"], [track["creator"]]))
    repeat_days = playlist.repeat_exclusion_days
    if repeat_days:
        for track in state.earlier_playlists(playlist.id, days_before(day, repeat_days)):
            ids.update(track["ids"])
            songs.update(tuple(song) for song in track["songs"])
    return ids, songs


def publish(spotify, state, pending_key, audit):
    uris = [track["uri"] for track in audit["selected"]]
    seed_names = [seed["name"] for seed in audit["seeds"].get("artists", [])]
    if not seed_names:
        seed_names = [seed["name"] for seed in audit["radio_seeds"][:3]]
    seeds = " ".join(", ".join(seed_names).split())[:120]
    new_artists = sum(track["artist_new"] for track in audit["selected"])
    description = f'Koito discovery {audit["date"]} | Seeds: {seeds} | New artists: {new_artists}/{len(uris)}'
    if not audit.get("items_applied"):
        spotify.replace_items(uris)
        audit["items_applied"] = True
        state.set(pending_key, audit)
    try:
        spotify.update_description(description)
    except ServiceError as exc:
        audit["description_error"] = str(exc)
        logging.warning("Could not update the description for playlist %s (%s)", audit["playlist_id"], exc)
    audit["status"] = "published"
    state.finalize(audit, pending_key)
    logging.info("Published %d tracks to playlist %s for %s (%d tracks by new artists)",
                 len(uris), audit["playlist_id"], audit["date"], new_artists)


def run(config, playlist, state, now, mode, koito, get_history, preview_id=None):
    day = now.date()
    audit = {
        "id": secrets.token_hex(12), "date": day.isoformat(), "started_at": now.isoformat(),
        "playlist_id": playlist.id, "playlist": playlist.id, "seed_source": playlist.seed_source,
        "repeat_exclusion_days": playlist.repeat_exclusion_days,
        "mode": mode, "seeds": {}, "radio_seeds": [], "providers": [],
        "selected": [], "excluded": [],
    }
    if playlist.seed_playlist_id:
        audit["seed_playlist_id"] = playlist.seed_playlist_id
    pending_key = f"pending:{playlist.id}"
    radio = ListenBrainz(config.mb_contact, state)
    spotify = None if playlist.listenbrainz_id else Spotify(
        config, state, playlist.id, track_automatic_requests=mode == "schedule",
    )

    def publish_destination(audit):
        if spotify is not None:
            publish(spotify, state, pending_key, audit)
            return
        radio.replace_playlist_tracks(playlist.listenbrainz_id, config.listenbrainz_token, audit["selected"])
        audit["status"] = "published"
        audit["playlist_url"] = f"https://listenbrainz.org/playlist/{playlist.listenbrainz_id}"
        state.finalize(audit, pending_key)
        logging.info("Published %d tracks to %s", len(audit["selected"]), audit["playlist_url"])

    try:
        if spotify is None and not config.listenbrainz_token:
            raise ValueError("Set LISTENBRAINZ_TOKEN for a ListenBrainz destination.")
        if spotify is not None and (not config.client_id or not config.client_secret):
            raise ValueError("Set SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET for a Spotify destination.")
        pending = state.get(pending_key) if mode != "preview" else None
        if pending:
            if preview_id and preview_id != pending.get("preview_id"):
                raise RuntimeError("A playlist publication is pending. Run without --preview-id to finish it.")
            logging.info("Resuming publication to playlist %s for %s", playlist.id, pending["date"])
            publish_destination(pending)
            if preview_id or pending["date"] == day.isoformat():
                return pending
        if preview_id:
            preview = state.preview(preview_id, playlist.id, day)
            ids, songs = excluded_playlist_tracks(playlist, spotify, radio, config.listenbrainz_token, state, day)
            if any(ids.intersection(track["ids"]) or songs.intersection(map(tuple, track["songs"]))
                   for track in preview["selected"]):
                raise ValueError("The preview contains tracks excluded by the current playlist or repeat window. "
                                 "Generate a fresh preview.")
            audit = {**preview, "id": audit["id"], "mode": mode, "started_at": now.isoformat(),
                     "playlist": playlist.id, "preview_id": preview_id,
                     "repeat_exclusion_days": playlist.repeat_exclusion_days}
            logging.info("Publishing reviewed preview %s to playlist %s", preview_id, playlist.id)
            state.set(pending_key, audit)
            publish_destination(audit)
            return audit
        history = get_history()
        audit["listen_count"] = history.listens
        logging.info("Playlist %s has %d Koito listens in the last 30 days", playlist.id, history.listens)
        if playlist.requires_recent_listens and history.listens < MINIMUM_LISTENS:
            audit.update(status="skipped", reason=f"fewer than {MINIMUM_LISTENS} listens in 30 days")
        else:
            ids, songs = excluded_playlist_tracks(playlist, spotify, radio, config.listenbrainz_token, state, day)
            blacklist = blacklist_from(Path(env("BLACKLIST_PATH", str(CONFIG_DIR / "blacklist.json"))))
            selector = Selector(spotify, history, blacklist, ids, songs, day, audit)
            seed_start = None
            if playlist.seed_lookback:
                seed_start = playlist.seed_lookback.start_timestamp(now)
                audit["seed_lookback"] = str(playlist.seed_lookback)
                audit["seed_window_start"] = datetime.fromtimestamp(seed_start, now.tzinfo).isoformat()
            audit["selected"] = discover(config, playlist.seed_source, koito, spotify, radio, history,
                                         selector, now, audit, seed_start=seed_start,
                                         seed_playlist_id=playlist.seed_playlist_id,
                                         max_seed_tracks=playlist.max_seed_tracks)
            if mode == "preview":
                audit["status"] = "preview"
                if len(audit["selected"]) < TARGET:
                    audit.setdefault("reason", f"only {len(audit['selected'])} eligible tracks, need {TARGET} to publish")
            elif len(audit["selected"]) < TARGET:
                audit["status"] = "skipped"
                audit.setdefault("reason", f"only {len(audit['selected'])} eligible tracks, need {TARGET}")
            else:
                state.set(pending_key, audit)
                publish_destination(audit)
                return audit
        state.record(audit)
        if audit["status"] == "preview":
            detail = f' ({audit["reason"]})' if "reason" in audit else ""
            logging.info("Saved preview %s for playlist %s with %d tracks%s",
                         audit["id"], playlist.id, len(audit["selected"]), detail)
        else:
            logging.info("Skipped playlist %s (%s)", playlist.id, audit["reason"])
        return audit
    except Exception as exc:
        audit.update(status="error", error=str(exc))
        state.record(audit)
        if config.slack and mode != "preview":
            try:
                request("Slack", config.slack, method="POST",
                        body={"text": f"Koito discovery failed for {playlist.id} on {day}: {exc}"})
            except Exception as alert_error:
                logging.error("Failure alert could not be sent: %s", alert_error)
        raise


def run_playlists(config, playlists, state, now, mode, preview_id=None, cron_minute=None):
    state.prune(now.date(), max(p.repeat_exclusion_days for p in config.playlists))
    koito = Koito(config.koito_url, config.koito_token)
    minimum = MINIMUM_LISTENS if all(p.requires_recent_listens for p in playlists) else 0

    @cache
    def get_history():
        logging.info("Loading Koito listening history")
        return koito.history(int(now.timestamp()), minimum=minimum)

    results = []
    for playlist in playlists:
        try:
            if cron_minute is not None:
                state.set(f"last-cron-minute:{playlist.id}", cron_minute)
            seed_setting = playlist.seed_source
            if playlist.seed_lookback:
                seed_setting += f" - {playlist.seed_lookback}"
            logging.info("Starting %s for playlist %s (seed source %s, provider %s, repeat exclusion %d days)",
                         mode, playlist.id, seed_setting, "listenbrainz" if playlist.listenbrainz_id else config.provider,
                         playlist.repeat_exclusion_days)
            results.append(run(config, playlist, state, now, mode, koito, get_history, preview_id))
        except Exception as exc:
            logging.error("Playlist %s failed (%s)", playlist.id, exc)
            results.append({"playlist": playlist.id, "playlist_id": playlist.id, "status": "error",
                            "seed_source": playlist.seed_source, "repeat_exclusion_days": playlist.repeat_exclusion_days,
                            "error": str(exc)})
    return results


def print_json(data):
    print(json.dumps(data, ensure_ascii=False, indent=2))


def startup_playlists(config, state, expression, now):
    if not expression:
        return config.playlists
    minute = now.replace(second=0, microsecond=0)
    slot = minute if croniter.match(expression, minute.replace(tzinfo=None)) else croniter(expression, minute).get_prev(datetime)
    selected = []
    for playlist in config.playlists:
        if playlist.rerun_on_startup or state.get(f"pending:{playlist.id}"):
            selected.append(playlist)
            continue
        previous = state.get(f"last-cron-minute:{playlist.id}")
        attempted = previous is not None and previous * 60 >= slot.timestamp()
        if attempted or state.evaluated_since(playlist.id, slot):
            if slot == minute:
                state.set(f"last-cron-minute:{playlist.id}", int(minute.timestamp()) // 60)
            logging.info("Skipping startup for %s: already evaluated since cron slot %s", playlist.id, slot.isoformat())
        else:
            selected.append(playlist)
    return tuple(selected)


def schedule(config, state, tz):
    expression = env("RUN_CRON")
    if expression and (len(expression.split()) != 5 or not croniter.is_valid(expression)):
        raise ValueError("RUN_CRON must be a five-field cron expression.")

    startup_pending = env("RUN_ON_STARTUP", "false").casefold() in {"true", "1", "yes", "on"}
    if expression:
        logging.info("Cron schedule %s in %s", expression, tz.key)
    else:
        logging.info("Cron schedule disabled")

    try:
        hours = float(env("PLAYLIST_SPACING_HOURS", "24"))
        spacing = hours * 3600
        if not math.isfinite(spacing) or spacing < 0:
            raise ValueError
    except ValueError:
        raise ValueError("PLAYLIST_SPACING_HOURS must be a finite non-negative number.") from None

    destinations = {p.id: p for p in config.playlists}
    logging.info("Automatic playlist spacing is %g hours after the first Spotify API request", hours)
    last_report = None
    while True:
        try:
            now = datetime.now(tz)
            plan = state.get("automatic-playlist-schedule")
            if plan is None or startup_pending or scheduler_due(plan, state, destinations, expression, now, spacing):
                with state.exclusive():
                    now = datetime.now(tz)
                    plan = state.get("automatic-playlist-schedule")
                    if plan is None:
                        plan = {"queue": [], "cron_minute": None}
                    playlist = scheduled_playlist(plan, state, config, destinations, expression,
                                                  now, spacing, startup_pending)
                    startup_pending = False
                    state.set("automatic-playlist-schedule", plan)
                    if playlist:
                        run_playlists(config, (playlist,), state, now, "schedule",
                                      cron_minute=int(now.timestamp()) // 60)
            if plan["queue"]:
                spotify_ready = next_playlist_time(state, spacing)
                playlist_id = plan["queue"][0]
                ready = spotify_ready
                if spotify_ready > time.time():
                    for pid in plan["queue"]:
                        if pid in destinations and destinations[pid].listenbrainz_id:
                            playlist_id, ready = pid, 0
                            break
                report = (playlist_id, ready)
                if report != last_report:
                    eligibility = "now" if ready <= time.time() else f"from {datetime.fromtimestamp(ready, tz).isoformat()}"
                    logging.info("Next queued playlist %s eligible %s (%d queued)",
                                 report[0], eligibility, len(plan["queue"]))
                last_report = report
            else:
                last_report = None
        except Exception as exc:
            logging.error("%s", exc)
        time.sleep(10)


def next_playlist_time(state, spacing):
    last_request = state.get("last-automatic-spotify-request")
    spacing_deadline = last_request + spacing if last_request is not None else 0
    return max(spacing_deadline, state.get("spotify-rate-limit-until") or 0)


def cron_slot_due(plan, expression, now):
    return (expression and plan["cron_minute"] != int(now.timestamp()) // 60
            and croniter.match(expression, now.replace(tzinfo=None, second=0, microsecond=0)))


def scheduler_due(plan, state, destinations, expression, now, spacing):
    if cron_slot_due(plan, expression, now):
        return True
    if not plan["queue"]:
        return False
    return (now.timestamp() >= next_playlist_time(state, spacing)
            or any(pid not in destinations or destinations[pid].listenbrainz_id for pid in plan["queue"]))


def scheduled_playlist(plan, state, config, destinations, expression, now, spacing, startup):
    queue = [pid for pid in plan["queue"] if pid in destinations]
    minute = int(now.timestamp()) // 60
    cron_due = cron_slot_due(plan, expression, now)
    if cron_due:
        plan["cron_minute"] = minute
    if startup:
        eligible = startup_playlists(config, state, expression, now)
    elif cron_due:
        eligible = [p for p in config.playlists if state.get(f"last-cron-minute:{p.id}") != minute]
    else:
        eligible = ()
    for playlist in eligible:
        if playlist.id not in queue:
            queue.append(playlist.id)
    plan["queue"] = queue
    spotify_ready = now.timestamp() >= next_playlist_time(state, spacing)
    for index, pid in enumerate(queue):
        if destinations[pid].listenbrainz_id or spotify_ready:
            return destinations[queue.pop(index)]
    return None


def main():
    parser = argparse.ArgumentParser(description="Publish Spotify discovery playlists from your listening history.")
    parser.add_argument("command", choices=["authorize", "history", "preview", "run", "schedule", "audit"])
    parser.add_argument("--limit", type=int, default=1, help="Number of records to print with audit")
    parser.add_argument("--preview-id", help="Publish the exact tracks from a reviewed preview with run")
    parser.add_argument("--playlist", help="Run or preview just this destination ID or playlist URL")
    args = parser.parse_args()
    if args.preview_id and args.command != "run":
        parser.error("--preview-id requires the run command")
    if args.playlist and args.command not in {"run", "preview"}:
        parser.error("--playlist requires the run or preview command")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    os.umask(0o077)
    try:
        config = Config.load(args.command)
        tz = ZoneInfo(env("TZ", "Europe/Rome"))
        now = datetime.now(tz)
        if args.command == "history":
            history = Koito(config.koito_url, config.koito_token).history(
                int(now.timestamp()), minimum=0, include_lifetime=False)
            print_json({"listens": history.listens, "top_artists": history.artists, "top_tracks": history.tracks})
            return 0
        with closing(State(Path(env("DATA_DIR", "/data")))) as state:
            if args.command == "schedule":
                schedule(config, state, tz)
            elif args.command == "audit":
                print_json(state.audits(max(1, args.limit)))
            else:
                with state.exclusive():
                    if args.command == "authorize":
                        authorize(config, Spotify(config, state))
                    else:
                        playlists = config.playlists
                        if args.playlist:
                            target = destination_id(args.playlist)
                            playlists = tuple(p for p in playlists if target == p.id)
                            if not playlists:
                                raise ValueError(f"Unknown discovery playlist {args.playlist!r}.")
                        if args.preview_id:
                            playlist_id = state.preview_playlist(args.preview_id)
                            playlists = tuple(p for p in playlists if p.id == playlist_id)
                            if not playlists:
                                raise ValueError("The preview ID does not belong to a selected discovery playlist.")
                        results = run_playlists(config, playlists, state, datetime.now(tz), args.command,
                                                args.preview_id)
                        output = [{key: value for key, value in item.items() if key != "excluded"} for item in results]
                        print_json(output[0] if len(output) == 1 else output)
                        return int(any(item["status"] == "error" for item in results))
        return 0
    except Exception as exc:
        logging.error("%s", exc)
        return 1


def stop(signum, frame):
    raise SystemExit(0)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, stop)
    sys.exit(main())
