import base64
import hashlib
import json
import logging
import re
import secrets
import time
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class ServiceError(RuntimeError):
    def __init__(self, service, path, status=None, message=""):
        self.retry_after = None
        self.status = status
        detail = f"HTTP {status}" if status else "request failed"
        if message:
            detail += f" ({message})"
        super().__init__(f"{service} {path}: {detail}")


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


HTTP = build_opener(NoRedirects())
SPOTIFY_ID = re.compile(r"[A-Za-z0-9]{22}")
MBID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)


def retry_delay(value, attempt):
    delay = 2 ** (attempt + 1)
    if value:
        try:
            delay = int(value)
        except ValueError:
            try:
                delay = (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
            except (TypeError, ValueError):
                pass
    return max(0, delay)


def spotify_error_message(response, authorization):
    try:
        message = json.loads(response.read(4096))["error"]["message"]
    except (HTTPException, OSError, ValueError, KeyError, TypeError):
        return ""
    if not isinstance(message, str):
        return ""
    prefix, _, token = authorization.partition(" ")
    if prefix.lower() == "bearer" and token:
        message = message.replace(token, "[redacted]")
    return " ".join(message.split())[:200]


def request(service, url, *, params=None, headers=None, method="GET", body=None, form=None,
            retry=True, throttle=None):
    if params:
        url = f"{url}?{urlencode(params)}"
    hdrs = {"Accept": "application/json", "User-Agent": "koito-discovery/1.0", **(headers or {})}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        hdrs["Content-Type"] = "application/json"
    if form is not None:
        data = urlencode(form).encode()
        hdrs["Content-Type"] = "application/x-www-form-urlencoded"
    # Keep query strings and webhook paths out of logs.
    path = "" if service == "Slack" else urlsplit(url).path
    attempts = 3 if retry else 1
    for attempt in range(attempts):
        if throttle:
            throttle()
        delay = retry_delay(None, attempt)
        try:
            with HTTP.open(Request(url, data=data, headers=hdrs, method=method), timeout=30) as response:
                raw = response.read()
            if service == "Slack" or not raw:
                return None
            try:
                return json.loads(raw)
            except ValueError:
                raise RuntimeError(f"{service} {path}: invalid JSON") from None
        except HTTPError as exc:
            status = exc.code
            delay = retry_delay(exc.headers.get("Retry-After"), attempt)
            message = spotify_error_message(exc, hdrs.get("Authorization", "")) if service == "Spotify" else ""
            exc.close()
            error = ServiceError(service, path, status, message)
            if status == 429:
                error.retry_after = delay
            if status != 429 and not 500 <= status <= 599:
                raise error from None
        except (URLError, OSError):
            error = ServiceError(service, path)
        if attempt + 1 == attempts or delay > 900:
            raise error from None
        logging.warning("%s, retrying in %.0fs", error, delay)
        time.sleep(delay)


def normal(value):
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    return "".join(char for char in decomposed if char.isalnum())


def song_title(value):
    # A remaster, clean edit or live version of a heard song is still familiar.
    base = re.sub(
        r"\s*(?:[-–—]\s+|\s*[\[(])[^)\]]*\b(?:remaster\w*|live|radio edit|"
        r"album version|single version|acoustic|demo|mono|stereo)\b[^)\]]*[)\]]?$",
        "", value, flags=re.I,
    )
    return normal(base or value)


def song_keys(title, names):
    return {(song_title(title), normal(name)) for name in names if name and title}


@dataclass(frozen=True)
class KoitoHistory:
    listens: int
    artists: list
    tracks: list
    recent_names: set
    recent_mbids: set
    familiar_artists: list
    known_names: set
    known_mbids: set
    heard_songs: set
    heard_recordings: set
    artist_mbids_by_id: dict = field(default_factory=dict)
    artist_mbids_by_name: dict = field(default_factory=dict)


class Koito:
    def __init__(self, base, token):
        if base.endswith("/apis/web/v1"):
            self.base = base
        else:
            self.base = f"{base}/apis/web/v1"
        self.headers = {"Authorization": f"Token {token}"} if token else {}

    def get(self, path, **params):
        return request("Koito", f"{self.base}/{path}", params=params, headers=self.headers)

    def items(self, path, start, end, limit, all_pages):
        page = 1
        while True:
            result = self.get(path, **{"from": start, "to": end, "limit": limit, "page": page})
            items = result["items"] or []
            yield from items
            if not all_pages or not result["has_next_page"]:
                return
            if not items or result.get("current_page", page) != page:
                raise RuntimeError("Koito returned an inconsistent history page")
            page += 1

    def ranking(self, path, start, end, limit=500, all_pages=False):
        for row in self.items(path, start, end, limit, all_pages):
            yield row.get("item", row)

    def recent_tracks(self, end, limit=50, *, start=None):
        if start is None:
            start = end - 30 * 86400
        tracks = {}
        for listen in self.items("listens", start, end, limit, all_pages=True):
            track = listen["track"]
            tracks.setdefault(track["id"], track)
            if len(tracks) == limit:
                break
        return list(tracks.values())

    def track_seed(self, track):
        details = self.get(f'track/{track["id"]}')
        album = self.get(f'album/{details["album_id"]}') if details.get("album_id") else {}
        return {
            "id": track["id"], "name": details["title"], "artist": details["artists"][0]["name"],
            "duration_ms": (details.get("duration") or 0) * 1000, "album": album.get("title", ""),
        }

    def history(self, end, minimum=20, include_lifetime=True):
        start = end - 30 * 86400
        listens = self.get("listens", **{"from": start, "to": end, "limit": 1})["total_record_count"]
        if listens < minimum:
            return KoitoHistory(listens, [], [], set(), set(), [], set(), set(), set(), set())
        artists = list(self.ranking("top/artists", start, end, all_pages=True))
        tracks = list(self.ranking("top/tracks", start, end, limit=50))
        if not include_lifetime:
            return KoitoHistory(listens, artists[:50], tracks, set(), set(), [], set(), set(), set(), set())
        known_artists = list(self.ranking("top/artists", 1, end, all_pages=True))
        recent_names = artist_names(artists)
        recent_mbids = artist_mbids(artists)
        heard_songs, heard_recordings = set(), set()
        for track in self.ranking("top/tracks", 1, end, all_pages=True):
            heard_songs.update(song_keys(track["title"], [a["name"] for a in track["artists"] or []]))
            if track.get("musicbrainz_id"):
                heard_recordings.add(track["musicbrainz_id"].lower())
        familiar = [artist for artist in known_artists if not artist_names([artist]) & recent_names
                    and not artist_mbids([artist]) & recent_mbids]
        artist_mbids_by_id = {artist["id"]: artist["musicbrainz_id"] for artist in known_artists
                              if artist.get("id") is not None and artist.get("musicbrainz_id")}
        mbids_by_name = defaultdict(set)
        for artist in known_artists:
            for name in artist_names([artist]):
                mbids_by_name[name].add(artist.get("musicbrainz_id"))
        artist_mbids_by_name = {name: next(iter(mbids)) for name, mbids in mbids_by_name.items()
                                if len(mbids) == 1 and None not in mbids}
        return KoitoHistory(
            listens, artists[:50], tracks[:50], recent_names, recent_mbids, familiar,
            set(mbids_by_name), artist_mbids(known_artists), heard_songs, heard_recordings,
            artist_mbids_by_id, artist_mbids_by_name,
        )


def artist_names(artists):
    names = set()
    for artist in artists:
        names.add(normal(artist["name"]))
        for alias in artist.get("aliases") or []:
            names.add(normal(alias if isinstance(alias, str) else alias.get("name", "")))
    return names - {""}


def artist_mbids(artists):
    return {artist["musicbrainz_id"].lower() for artist in artists if artist.get("musicbrainz_id")}


def spotify_identity(track):
    ids = {track.get("id"), (track.get("linked_from") or {}).get("id")} - {None, ""}
    isrc = (track.get("external_ids") or {}).get("isrc")
    if isrc:
        ids.add(f"isrc:{isrc.upper()}")
    return ids


def available(track, market):
    uri = track.get("uri") or ""
    track_id = track.get("id") or ""
    markets = track.get("available_markets")
    return (
        track.get("type") == "track" and SPOTIFY_ID.fullmatch(track_id) is not None
        and uri == f"spotify:track:{track_id}" and not track.get("is_local")
        and track.get("is_playable") is not False and not track.get("restrictions")
        and (markets is None or market in markets or track.get("is_playable") is True)
    )


def added_in_window(entry, start, end):
    if start is None:
        return True
    added_at = entry.get("added_at")
    if not isinstance(added_at, str):
        return False
    try:
        added = datetime.fromisoformat(added_at.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return False
    return added >= start and (end is None or added <= end)


class Spotify:
    API = "https://api.spotify.com/v1"
    last_request = None
    ACCOUNTS = "https://accounts.spotify.com"
    SCOPE = "playlist-read-private playlist-modify-private playlist-modify-public"

    def __init__(self, config, state, playlist_id="", *, track_automatic_requests=False):
        self.config = config
        self.state = state
        self.playlist_id = playlist_id
        self.track_automatic_requests = track_automatic_requests
        self.token = None
        self.expires = 0

    def exchange(self, **form):
        credentials = f"{self.config.client_id}:{self.config.client_secret}".encode()
        basic = base64.b64encode(credentials).decode()
        # A successfully exchanged authorization code may only be used once.
        result = request("Spotify OAuth", self.ACCOUNTS + "/api/token",
                         method="POST", form=form, headers={"Authorization": f"Basic {basic}"},
                         retry=form["grant_type"] == "refresh_token")
        if result.get("refresh_token"):
            self.state.set("spotify_refresh_token", result["refresh_token"])
        self.token = result["access_token"]
        self.expires = time.monotonic() + result["expires_in"] - 60

    def access_token(self):
        if self.token is None or time.monotonic() >= self.expires:
            refresh_token = self.state.get("spotify_refresh_token")
            if not refresh_token:
                raise RuntimeError("Spotify authorization is required. Run the authorize command.")
            self.exchange(grant_type="refresh_token", refresh_token=refresh_token)
        return self.token

    def pace(self):
        if Spotify.last_request is not None:
            wait = self.config.spotify_request_interval - (time.monotonic() - Spotify.last_request)
            if wait > 0:
                time.sleep(wait)
        Spotify.last_request = time.monotonic()
        if self.track_automatic_requests:
            # Commit when the first Web API request is about to be sent.
            self.state.set("last-automatic-spotify-request", time.time())
            self.track_automatic_requests = False

    def call(self, path, *, method="GET", params=None, body=None):
        until = self.state.get("spotify-rate-limit-until") or 0
        remaining = until - time.time()
        if remaining > 0:
            raise ServiceError("Spotify", path, 429, f"rate limit cooldown, {remaining:.0f}s remaining")

        def send():
            return request("Spotify", self.API + path, params=params, method=method, body=body,
                           headers={"Authorization": f"Bearer {self.access_token()}"}, throttle=self.pace)

        for attempt in range(2):
            try:
                return send()
            except ServiceError as exc:
                if exc.status == 401 and attempt == 0:
                    self.token = None
                    continue
                if exc.status == 429 and exc.retry_after is not None:
                    self.state.set("spotify-rate-limit-until", time.time() + exc.retry_after)
                    logging.warning("Spotify rate limited %s, pausing further API calls for %.0fs", path, exc.retry_after)
                raise

    def search(self, kind, query):
        result = self.call("/search", params={"q": query, "type": kind, "limit": 10,
                                              "market": self.config.market})
        return result[f"{kind}s"]["items"]

    def resolve_artist(self, name):
        key = f"spotify-artist:{normal(name)}"
        cached = self.state.cache_get(key)
        if cached is not None:
            return cached
        term = name.replace('"', "")
        matches = [a for a in self.search("artist", f'artist:"{term}"')
                   if normal(a["name"]) == normal(name) and SPOTIFY_ID.fullmatch(a.get("id") or "")]
        if len(matches) != 1:
            return {}
        result = {"id": matches[0]["id"], "name": matches[0]["name"], "confidence": "exact name"}
        self.state.cache_set(key, result)
        return result

    def match_track(self, name, artist, duration_ms=0, album="", isrcs=()):
        def matches(query):
            for track in self.search("track", query):
                credits = [normal(a["name"]) for a in track.get("artists") or []]
                if not available(track, self.config.market) or normal(artist) not in credits:
                    continue
                isrc = (track.get("external_ids") or {}).get("isrc")
                exact_isrc = bool(isrc and isrc.upper() in isrcs)
                if not exact_isrc and normal(track["name"]) != normal(name):
                    continue
                delta = abs(track["duration_ms"] - duration_ms) if duration_ms else 0
                if delta > 12000 and not exact_isrc:
                    continue
                album_match = bool(album and normal(track["album"]["name"]) == normal(album))
                yield (exact_isrc, album_match, -delta, credits[0] == normal(artist)), track

        name_term = name.replace('"', "")
        artist_term = artist.replace('"', "")
        best = max(matches(f'track:"{name_term}" artist:"{artist_term}"'),
                   default=None, key=lambda match: match[0])
        if not best and isrcs:
            best = max(matches(f"isrc:{isrcs[0]}"), default=None, key=lambda match: match[0])
        return best[1] if best else None

    def resolve_seed_track(self, seed):
        key = f'spotify-track:{self.config.market}:{seed["id"]}:{normal(seed["name"])}:{normal(seed["artist"])}'
        cached = self.state.cache_get(key)
        if cached is not None:
            return cached
        match = self.match_track(seed["name"], seed["artist"], seed["duration_ms"], seed["album"])
        if not match:
            return {}
        result = {
            "id": match["id"], "name": match["name"], "artist": seed["artist"],
            "confidence": "exact title and artist",
        }
        self.state.cache_set(key, result)
        return result

    def recommendations(self, artists, tracks):
        params = {"limit": 100, "market": self.config.market}
        if artists:
            params["seed_artists"] = ",".join(artists)
        if tracks:
            params["seed_tracks"] = ",".join(tracks)
        return self.call("/recommendations", params=params)["tracks"]

    def saved_tracks(self, *, start=None, end=None):
        try:
            page = self.call("/me/tracks", params={"limit": 50, "market": self.config.market})
        except ServiceError as exc:
            if exc.status == 403:
                raise RuntimeError("Spotify Liked Songs could not be read. "
                                   "Run authorize again with a liked playlist configured.") from exc
            raise
        tracks = []
        for entry in page["items"]:
            track = entry.get("track")
            if not track or not available(track, self.config.market) or not track.get("artists"):
                continue
            if added_in_window(entry, start, end):
                tracks.append(track)
        return tracks

    def playlist_tracks(self, playlist_id=None, *, start=None, end=None):
        playlist_id = playlist_id or self.playlist_id
        offset = 0
        while True:
            page = self.call(f"/playlists/{playlist_id}/items", params={
                "offset": offset, "limit": 50, "market": self.config.market,
            })
            for entry in page["items"]:
                item = entry.get("item") or entry.get("track")
                if item and item.get("type") == "track" and added_in_window(entry, start, end):
                    yield item
            if not page.get("next"):
                return
            if not page["items"]:
                raise RuntimeError("Spotify returned an empty playlist page with a next page")
            offset += len(page["items"])

    def replace_items(self, uris):
        self.call(f"/playlists/{self.playlist_id}/items", method="PUT", body={"uris": uris})

    def update_description(self, description):
        self.call(f"/playlists/{self.playlist_id}", method="PUT", body={"description": description})


class Navidrome:
    def __init__(self, base, api_key, username, password):
        parsed = urlsplit(base)
        if parsed.scheme not in {"https", "http"} or not parsed.hostname or (
            parsed.username or parsed.password or parsed.query or parsed.fragment
        ):
            raise ValueError("Set NAVIDROME_URL to the Navidrome server URL reachable from the worker.")
        if not api_key and (not username or not password):
            raise ValueError("Set NAVIDROME_API_KEY or both NAVIDROME_USERNAME and NAVIDROME_PASSWORD.")
        self.base = base.rstrip("/").removesuffix("/rest") + "/rest"
        self.api_key = api_key
        self.username = username
        self.password = password

    def get(self, endpoint, item_id, *, allow_missing=False):
        form = {"id": item_id, "v": "1.16.1", "c": "koito-discovery", "f": "json"}
        if self.api_key:
            form["apiKey"] = self.api_key
        else:
            salt = secrets.token_hex(8)
            token = hashlib.md5((self.password + salt).encode(), usedforsecurity=False).hexdigest()
            form.update(u=self.username, s=salt, t=token)
        path = f"/{endpoint}.view"
        payload = request("Navidrome", self.base + path, method="POST", form=form)
        response = (payload or {}).get("subsonic-response") or {}
        if response.get("status") == "ok":
            return response
        code = (response.get("error") or {}).get("code")
        if allow_missing and code == 70:
            return {}
        detail = f"Subsonic error {code}" if isinstance(code, int) else "invalid Subsonic response"
        raise ServiceError("Navidrome", path, message=detail)

    def playlist_tracks(self, playlist_id):
        playlist = self.get("getPlaylist", playlist_id)["playlist"]
        for entry in playlist.get("entry") or []:
            if not entry.get("id") or not entry.get("title") or entry.get("isDir"):
                continue
            artists = [{"id": a.get("id"), "name": a["name"], "musicbrainz_id": a.get("musicBrainzId")}
                       for a in entry.get("artists") or [] if a.get("name")]
            if not artists and entry.get("artist"):
                artists = [{"id": entry.get("artistId"), "name": entry["artist"]}]
            if artists:
                yield {"id": f'navidrome:{entry["id"]}', "title": entry["title"], "artists": artists,
                       "duration_ms": int((entry.get("duration") or 0) * 1000), "album": entry.get("album") or ""}

    def artist_mbid(self, artist):
        if artist.get("id"):
            response = self.get("getArtist", artist["id"], allow_missing=True)
            return (response.get("artist") or {}).get("musicBrainzId")
        return None


class ListenBrainz:
    API = "https://api.listenbrainz.org/1"

    def __init__(self, contact, state):
        self.contact = contact
        self.state = state
        self.mb_next = 0

    def playlist_tracks(self, playlist_id, token):
        payload = request("ListenBrainz", f"{self.API}/playlist/{playlist_id}",
                          headers={"Authorization": f"Token {token}"})
        tracks = payload["playlist"]["track"]
        for track in tracks:
            identifier = track["identifier"]
            if isinstance(identifier, list) and len(identifier) == 1:
                identifier = identifier[0]
            mbid = identifier.rsplit("/", 1)[-1] if isinstance(identifier, str) else ""
            if not MBID.fullmatch(mbid):
                raise ValueError(f"ListenBrainz playlist {playlist_id} returned an invalid recording ID.")
            yield mbid.lower(), track

    def replace_playlist_tracks(self, playlist_id, token, selected):
        url = f"{self.API}/playlist/{playlist_id}"
        headers = {"Authorization": f"Token {token}"}
        expected = [track["recording_mbid"] for track in selected]
        actual = [mbid for mbid, _ in self.playlist_tracks(playlist_id, token)]
        # Add first so a failed insert leaves the old playlist playable. After a
        # lost response, the next attempt recognizes the already inserted prefix.
        if actual[:len(expected)] != expected:
            request("ListenBrainz", f"{url}/item/add/0", method="POST", headers=headers, retry=False,
                    body={"playlist": {"track": [{"identifier": track["uri"]} for track in selected]}})
            actual = [mbid for mbid, _ in self.playlist_tracks(playlist_id, token)]
        if actual[:len(expected)] != expected:
            raise RuntimeError(f"Could not verify the new recordings in ListenBrainz playlist {playlist_id}.")
        if len(actual) > len(expected):
            request("ListenBrainz", f"{url}/item/delete", method="POST", headers=headers, retry=False,
                    body={"index": len(expected), "count": len(actual) - len(expected)})
            if [mbid for mbid, _ in self.playlist_tracks(playlist_id, token)] != expected:
                raise RuntimeError(f"Could not verify ListenBrainz playlist {playlist_id} after removing old tracks.")

    def artist_mbid(self, artist):
        if artist.get("musicbrainz_id"):
            return artist["musicbrainz_id"]
        name = artist["name"]
        key = f"musicbrainz-artist:{normal(name)}"
        cached = self.state.cache_get(key)
        if cached:
            return cached
        if not self.contact:
            return None

        def throttle():
            time.sleep(max(0, self.mb_next - time.monotonic()))
            self.mb_next = time.monotonic() + 1.1

        term = name.replace("\\", "\\\\").replace('"', '\\"')
        payload = request("MusicBrainz", "https://musicbrainz.org/ws/2/artist/",
                          params={"query": f'artist:"{term}"', "fmt": "json", "limit": 10},
                          headers={"User-Agent": f"KoitoDiscovery/1.0 ({self.contact})"},
                          throttle=throttle)
        matches = [a["id"] for a in payload["artists"] if normal(a["name"]) == normal(name)
                   and a.get("score") == 100]
        if len(matches) == 1:
            self.state.cache_set(key, matches[0])
            return matches[0]
        return None

    def radio(self, mbid, mode, low, high):
        return request("ListenBrainz", f"{self.API}/lb-radio/artist/{mbid}",
                       params={"mode": mode, "max_similar_artists": 18, "max_recordings_per_artist": 7,
                               "pop_begin": low, "pop_end": high})

    def metadata(self, recording_ids, include_tags):
        inc = "artist release tag" if include_tags else "artist release"
        return request("ListenBrainz", f"{self.API}/metadata/recording/", method="POST",
                       body={"recording_mbids": recording_ids, "inc": inc})
