import logging
from collections import defaultdict
from datetime import date, timedelta
from random import Random

from .services import (
    MBID, Navidrome, ServiceError, artist_mbids, artist_names, available, normal,
    song_keys, spotify_identity,
)


MAX_SEED_TRACKS = 50
TARGET = 40
MINIMUM_LISTENS = 20
RECENT_SEED_SOURCES = {"latest", "most_played"}
PLAYLIST_SEED_SOURCES = {"navidrome_playlist", "spotify_playlist"}
SPOTIFY_SEED_SOURCES = {"liked", "spotify_playlist"}
LIBRARY_SEED_SOURCES = PLAYLIST_SEED_SOURCES | SPOTIFY_SEED_SOURCES
SEED_SOURCES = RECENT_SEED_SOURCES | LIBRARY_SEED_SOURCES | {"all_time"}


def playlist_seed_tracks(tracks, limit=MAX_SEED_TRACKS):
    unique = {}
    for track in tracks:
        unique.setdefault(track["id"], track)
        if len(unique) == limit:
            break
    return list(unique.values())


def seed_inputs(source, koito, spotify, history, end, start=None, *, seed_playlist_id="", navidrome=None,
                max_seed_tracks=MAX_SEED_TRACKS):
    if source == "most_played" and start is None:
        return history.artists, history.tracks
    if source in {"most_played", "all_time"}:
        start = start if start is not None else 1
        return (list(koito.ranking("top/artists", start, end, limit=50)),
                list(koito.ranking("top/tracks", start, end, limit=50)))

    if source == "liked":
        tracks = spotify.saved_tracks(start=start, end=end)
    elif source == "spotify_playlist":
        try:
            tracks = playlist_seed_tracks(
                (track for track in spotify.playlist_tracks(seed_playlist_id, start=start, end=end)
                if track.get("artists") and available(track, spotify.config.market)), max_seed_tracks
            )
        except ServiceError as exc:
            if exc.status in {403, 404}:
                raise RuntimeError(f"Spotify seed playlist {seed_playlist_id} could not be read. "
                                   "Check its ID and use a playlist the authorized account owns or collaborates on.") from exc
            raise
    elif source == "navidrome_playlist":
        tracks = playlist_seed_tracks(navidrome.playlist_tracks(seed_playlist_id), max_seed_tracks)
    else:
        tracks = koito.recent_tracks(end, start=start)
    artists = {}
    for track in tracks:
        if track["artists"]:
            artist = track["artists"][0]
            artists.setdefault(normal(artist["name"]), artist)
    return list(artists.values()), tracks


def resolve_seeds(koito, spotify, seed_artists, seed_tracks, source):
    artists = []
    for artist in seed_artists:
        if source in SPOTIFY_SEED_SOURCES:
            match = {"id": artist.get("id"), "name": artist["name"], "confidence": "Spotify library"}
        else:
            match = spotify.resolve_artist(artist["name"])
        if match and match["id"] and match["id"] not in {seed["id"] for seed in artists}:
            artists.append(match)
            if len(artists) == 3:
                break

    tracks, seen_artists = [], set()
    for track in seed_tracks:
        credits = track["artists"] or []
        if not credits or normal(credits[0]["name"]) in seen_artists:
            continue
        if source in SPOTIFY_SEED_SOURCES:
            match = {"id": track["id"], "name": track["name"], "artist": credits[0]["name"],
                     "confidence": "Spotify library"}
        elif source == "navidrome_playlist":
            match = spotify.resolve_seed_track({
                "id": track["id"], "name": track["title"], "artist": credits[0]["name"],
                "duration_ms": track["duration_ms"], "album": track["album"],
            })
        else:
            match = spotify.resolve_seed_track(koito.track_seed(track))
        if match and match["id"] not in {item["id"] for item in tracks}:
            tracks.append(match)
            seen_artists.add(normal(match["artist"]))
            if len(tracks) == 2:
                break
    return {"artists": artists, "tracks": tracks}


def radio_candidates(radio, history, seed_artists, seed_tracks, blacklist, day, audit, *,
                     include_familiar, library_artists=False, source_artist_mbid=None):
    artist_by_id = {artist["id"]: artist for artist in seed_artists if artist.get("id") is not None}
    track_artists = [artist_by_id.get(t["artists"][0].get("id"), t["artists"][0])
                     for t in seed_tracks if t["artists"]]
    similar_artists = seed_artists[:3] + track_artists + seed_artists[3:]
    groups = [(similar_artists, 9, "similar")]
    if include_familiar:
        groups = [(similar_artists, 5, "similar"), (history.familiar_artists[:12], 4, "familiar")]
    chosen = set()
    suggestions = defaultdict(list)
    popularity_bands = [(0, 100), (25, 100), (50, 100), (10, 90)]
    low, high = popularity_bands[day.toordinal() % len(popularity_bands)]
    for artists, limit, group in groups:
        seed_count = 0
        lookup_count = 0
        for artist in artists:
            name = normal(artist["name"])
            if not name or name in chosen:
                continue
            chosen.add(name)
            # Match Koito credits by ID and credits from other services by an unambiguous name.
            known_mbid = (history.artist_mbids_by_name.get(name) if library_artists
                          else history.artist_mbids_by_id.get(artist.get("id")))
            mbid = artist.get("musicbrainz_id") or known_mbid
            if not mbid or not MBID.fullmatch(mbid):
                if group == "similar" and lookup_count == 20:
                    continue
                lookup_count += 1
                mbid = source_artist_mbid(artist) if source_artist_mbid else None
                if not mbid or not MBID.fullmatch(mbid):
                    mbid = radio.artist_mbid(artist)
                if not mbid or not MBID.fullmatch(mbid):
                    continue
            audit["radio_seeds"].append({"name": artist["name"], "mbid": mbid})
            seed_count += 1
            mode = "medium" if day.toordinal() % 3 == 0 else "easy"
            try:
                results = radio.radio(mbid, mode, low, high)
            except ServiceError as exc:
                if exc.status != 404:
                    raise
                results = {}
            for related, recordings in results.items():
                if group == "familiar" and related != mbid:
                    continue
                if related in history.recent_mbids:
                    continue
                suggestions[related].extend(recordings)
            if seed_count == limit:
                break
    if not audit["radio_seeds"]:
        raise RuntimeError("No MusicBrainz artist IDs available. Set MUSICBRAINZ_CONTACT or enrich the seed artists.")

    # Round-robin across artists before resolving Spotify tracks.
    rng = Random(day.isoformat())
    familiar_groups, similar_groups = [], []
    for mbid, recordings in suggestions.items():
        name = normal(recordings[0].get("similar_artist_name") or "") if recordings else ""
        groups = familiar_groups if mbid in history.known_mbids or name in history.known_names else similar_groups
        groups.append(recordings)
    rng.shuffle(familiar_groups)
    rng.shuffle(similar_groups)
    artist_groups = familiar_groups + similar_groups
    for recordings in artist_groups:
        rng.shuffle(recordings)
    seen_recordings = set()
    for index in range(max(map(len, artist_groups), default=0)):
        for recordings in artist_groups:
            if index >= len(recordings):
                continue
            item = recordings[index]
            mbid = item["recording_mbid"]
            name = normal(item.get("similar_artist_name") or "")
            if mbid in seen_recordings:
                continue
            seen_recordings.add(mbid)
            if mbid in history.heard_recordings or name in history.recent_names or name in blacklist["artists"]:
                audit["excluded"].append({"recording_mbid": mbid, "reason": "heard or blacklisted in Koito"})
                continue
            yield item


def from_radio(radio, spotify, suggestions, history, blacklist, audit):
    batch_size = 30
    for start in range(0, len(suggestions), batch_size):
        batch = suggestions[start:start + batch_size]
        metadata = radio.metadata([item["recording_mbid"] for item in batch], bool(blacklist["genres"]))
        for item in batch:
            mbid = item["recording_mbid"]
            detail = metadata.get(mbid) or {}
            recording = detail.get("recording") or {}
            artists = (detail.get("artist") or {}).get("artists") or []
            release = detail.get("release") or {}
            names = [a["name"] for a in artists]
            artist = item.get("similar_artist_name") or (names[0] if names else "")
            name = recording.get("name")
            genres = {normal(tag["tag"]) for tags in (detail.get("tag") or {}).values()
                      for tag in tags or [] if tag.get("tag")}
            if not name or not artist:
                audit["excluded"].append({"recording_mbid": mbid, "reason": "missing metadata"})
                continue
            reason = None
            if song_keys(name, [artist, *names]) & history.heard_songs:
                reason = "heard track"
            elif artist_names(artists) & (history.recent_names | blacklist["artists"]):
                reason = "recent or blacklisted artist"
            elif genres & blacklist["genres"] or normal(name) in blacklist["tracks"]:
                reason = "blacklist"
            if reason:
                audit["excluded"].append({"recording_mbid": mbid, "name": name, "reason": reason})
                continue
            credits = [{**entry, "musicbrainz_id": entry.get("artist_mbid")} for entry in artists]
            if spotify is None:
                if not MBID.fullmatch(mbid):
                    continue
                track = {"id": mbid.lower(), "name": name, "artists": credits or [{"name": artist}],
                         "uri": f"https://musicbrainz.org/recording/{mbid.lower()}",
                         "recording_mbid": mbid.lower(), "album": {"release_date": release.get("date") or ""}}
                yield track, (), genres, item.get("total_listen_count")
                continue
            track = spotify.match_track(name, names[0] if names else artist, recording.get("length") or 0,
                                        release.get("name") or "",
                                        tuple(isrc.upper() for isrc in recording.get("isrcs") or []))
            if not track:
                audit["excluded"].append({"recording_mbid": mbid, "name": name,
                                          "reason": "no reliable playable Spotify match"})
                continue
            yield track, credits, genres, item.get("total_listen_count")


def is_recent(release_date, today):
    if not release_date:
        return False
    try:
        # Use the earliest possible date for releases with year or month precision.
        parts = release_date.split("-")
        released = date(int(parts[0]), int(parts[1]) if len(parts) > 1 else 1,
                        int(parts[2]) if len(parts) > 2 else 1)
    except ValueError:
        return False
    return today - timedelta(days=365) <= released <= today


class Selector:
    def __init__(self, spotify, history, blacklist, recent_ids, recent_songs, day, audit):
        self.spotify = spotify
        self.history = history
        self.blacklist = blacklist
        self.recent_ids = set(recent_ids)
        self.recent_songs = set(recent_songs)
        self.day = day
        self.rng = Random(day.isoformat())
        self.audit = audit
        self.artist_genres = {}
        self.pool = []

    def exclusion(self, track, credits, genres, ids, songs):
        if self.spotify is not None and not available(track, self.spotify.config.market):
            return "unavailable or non-music item"
        if ids & self.recent_ids or songs & self.recent_songs:
            return "playlist or candidate repeat"
        if songs & self.history.heard_songs:
            return "heard track"
        names = artist_names(credits)
        if names & self.history.recent_names or artist_mbids(credits) & self.history.recent_mbids:
            return "recent artist"
        if (names & self.blacklist["artists"] or normal(track["name"]) in self.blacklist["tracks"]
                or ids & self.blacklist["tracks"] or track["uri"].casefold() in self.blacklist["tracks"]):
            return "blacklist"
        if self.blacklist["genres"]:
            genres = set(genres)
            for artist in track.get("artists") or []:
                artist_id = artist.get("id")
                if self.spotify is None or not artist_id:
                    continue
                if artist_id not in self.artist_genres:
                    result = self.spotify.call(f"/artists/{artist_id}")
                    self.artist_genres[artist_id] = {normal(g) for g in result.get("genres") or []}
                genres.update(self.artist_genres[artist_id])
            if genres & self.blacklist["genres"]:
                return "blacklisted genre"
        return None

    def add(self, track, extra_credits=(), genres=(), radio_listens=None):
        credits = [*(track.get("artists") or []), *extra_credits]
        ids = spotify_identity(track) if self.spotify is not None else {track["recording_mbid"]}
        songs = song_keys(track.get("name") or "", [a["name"] for a in credits])
        reason = self.exclusion(track, credits, genres, ids, songs)
        if not songs:
            reason = reason or "missing track metadata"
        if reason:
            self.audit["excluded"].append({"id": track.get("id"), "name": track.get("name"), "reason": reason})
            return
        self.recent_ids.update(ids)
        self.recent_songs.update(songs)
        artist_new = not (artist_names(credits) & self.history.known_names
                          or artist_mbids(credits) & self.history.known_mbids)
        recent = is_recent((track.get("album") or {}).get("release_date"), self.day)
        popularity = track.get("popularity")
        if popularity is None:
            high_pop = radio_listens is not None and radio_listens >= 10000
            deep_cut = radio_listens is not None and radio_listens < 1000
        else:
            high_pop = popularity >= 80
            deep_cut = popularity < 35
        score = 2 * artist_new + 1 + recent - high_pop + self.rng.random() / 4
        self.pool.append({
            **({"recording_mbid": track["recording_mbid"]} if self.spotify is None else {}),
            "uri": track["uri"], "name": track["name"], "artists": [a["name"] for a in track["artists"]],
            "ids": sorted(ids), "songs": sorted(songs), "artist_new": artist_new,
            "recent": recent, "deep_cut": deep_cut, "score": round(score, 4),
        })

    def pick(self):
        ranked = sorted(self.pool, key=lambda x: x["score"], reverse=True)
        selected, used, artist_counts = [], set(), defaultdict(int)

        def take(count, category, qualifies, caps=(2, 4, TARGET)):
            for per_artist in caps:
                for track in ranked:
                    if count == 0 or len(selected) == TARGET:
                        return
                    artist = normal(track["artists"][0])
                    uri = track["uri"]
                    if uri in used or artist_counts[artist] >= per_artist or not qualifies(track):
                        continue
                    selected.append({**track, "category": category})
                    used.add(uri)
                    artist_counts[artist] += 1
                    count -= 1

        take(24, "new artist", lambda t: t["artist_new"])
        take(10, "familiar artist", lambda t: not t["artist_new"])
        take(6, "recent release or deep cut", lambda t: t["recent"] or t["deep_cut"])
        take(TARGET - len(selected), "remaining", lambda t: True)
        return selected


def discover(config, source, koito, spotify, radio, history, selector, now, audit, *,
             seed_start=None, seed_playlist_id="", max_seed_tracks=MAX_SEED_TRACKS):
    navidrome = None
    if source == "navidrome_playlist":
        navidrome = Navidrome(config.navidrome_url, config.navidrome_api_key,
                              config.navidrome_username, config.navidrome_password)
    if seed_playlist_id:
        logging.info("Reading %s seed playlist %s for playlist %s", source, seed_playlist_id, audit["playlist_id"])
    seed_artists, seed_tracks = seed_inputs(source, koito, spotify, history, int(now.timestamp()), seed_start,
                                           seed_playlist_id=seed_playlist_id, navidrome=navidrome, max_seed_tracks=max_seed_tracks)
    if not (seed_artists or seed_tracks):
        if seed_start is not None:
            audit.update(reason="no seeds found in the configured lookback", eligible_candidates=0)
            return []
        if source in PLAYLIST_SEED_SOURCES:
            audit.update(reason="seed playlist contains no usable tracks", eligible_candidates=0)
            return []
        if source != "most_played":
            raise RuntimeError(f"No seed artists or tracks available for {source}.")
    if seed_playlist_id:
        logging.info("Loaded %d seed tracks from playlist %s", len(seed_tracks), seed_playlist_id)
    if source in LIBRARY_SEED_SOURCES:
        for track in seed_tracks:
            if source in SPOTIFY_SEED_SOURCES:
                selector.recent_ids.update(spotify_identity(track))
            song = track["name"] if source in SPOTIFY_SEED_SOURCES else track["title"]
            selector.recent_songs.update(song_keys(song, [a["name"] for a in track["artists"]]))

    provider = config.provider if spotify is not None else "listenbrainz"
    unavailable = radio.state.cache_get(f"spotify-recommendations-unavailable:{config.client_id}") if provider == "auto" else False
    playlist_id = audit["playlist_id"]
    if provider == "spotify" or (provider == "auto" and not unavailable):
        audit["seeds"] = resolve_seeds(koito, spotify, seed_artists, seed_tracks, source)
        artists = [seed["id"] for seed in audit["seeds"]["artists"]]
        tracks = [seed["id"] for seed in audit["seeds"]["tracks"]]
        if artists or tracks:
            logging.info("Requesting Spotify recommendations for playlist %s with %d artist and %d track seeds",
                         playlist_id, len(artists), len(tracks))
            try:
                for track in spotify.recommendations(artists, tracks):
                    selector.add(track)
                audit["providers"].append("spotify")
            except ServiceError as exc:
                if provider != "auto" or exc.status not in (403, 404):
                    raise
                spotify.state.cache_set(f"spotify-recommendations-unavailable:{config.client_id}", True)
                audit["spotify_recommendations_status"] = exc.status
                logging.info("Spotify recommendations returned HTTP %d for playlist %s", exc.status, playlist_id)
        elif provider == "spotify":
            raise RuntimeError("No reliable Spotify seeds could be resolved.")
        else:
            logging.info("No reliable Spotify seeds could be resolved for playlist %s", playlist_id)
    elif provider == "auto":
        logging.info("Skipping Spotify recommendations for playlist %s after an earlier access error", playlist_id)

    if provider == "listenbrainz" or (provider == "auto" and len(selector.pool) < TARGET):
        logging.info("Requesting ListenBrainz recommendations for playlist %s (%d/%d eligible tracks so far)",
                     playlist_id, len(selector.pool), TARGET)
        audit["providers"].append("listenbrainz")
        suggestions = list(radio_candidates(
            radio, history, seed_artists, seed_tracks, selector.blacklist, now.date(), audit,
            include_familiar=source == "most_played" and seed_start is None,
            library_artists=source in PLAYLIST_SEED_SOURCES,
            source_artist_mbid=navidrome.artist_mbid if navidrome else None,
        ))
        candidates = suggestions[:220]
        logging.info("Evaluating up to %d ListenBrainz recordings for playlist %s (%d artist seeds, %s)",
                     len(candidates), playlist_id, len(audit["radio_seeds"]),
                     "Spotify matching" if spotify is not None else "MusicBrainz recording IDs")
        for candidate in from_radio(radio, spotify, candidates, history, selector.blacklist, audit):
            selector.add(*candidate)
            if len(selector.pool) >= 100:
                break
    audit["eligible_candidates"] = len(selector.pool)
    selected = selector.pick()
    logging.info("Selected %d/%d tracks for playlist %s (%d eligible candidates, %d exclusions)",
                 len(selected), TARGET, playlist_id, len(selector.pool), len(audit["excluded"]))
    return selected
