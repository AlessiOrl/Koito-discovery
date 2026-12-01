# Koito Spotify Discovery

The Docker worker uses your listening history or Spotify Liked Songs to refresh one or more private Spotify playlists with 40 discoveries each. SoulSync can mirror each playlist. Run the worker manually or configure a cron schedule. The default market is Italy.

## Set up on Unraid

1. In Spotify, create a private playlist named **SoulSync Discovery — auto** under the account you will authorize. Copy its playlist link. For multiple discovery playlists, create a private Spotify playlist for each one.
2. In your Spotify Developer Dashboard, create an app and register `http://127.0.0.1:8765/callback` exactly as a redirect URI. Development Mode requires an active Premium subscription for the app owner. If you authorize a different Spotify account, add it to the app's user allowlist. [Spotify app requirements](https://developer.spotify.com/documentation/web-api/concepts/quota-modes) · [Redirect URI requirements](https://developer.spotify.com/documentation/web-api/concepts/redirect_uri)
3. Keep `seed_playlists.json`, `discovery_playlists.json`, and `blacklist.json` under `/mnt/user/appdata/discovery_songs/config`. Use `/mnt/user/appdata/projects/koito-discovery/.env` for the worker configuration. Copy `.env.example` there if needed. Fill in `KOITO_URL`, `KOITO_API_KEY`, `SPOTIFY_CLIENT_ID`, and `SPOTIFY_CLIENT_SECRET`. Use a Koito URL reachable from Docker, such as a public HTTPS URL or the Unraid host IP and Koito's published port. Containers on a shared Docker network can also use Koito's container name and port.
4. Set `MUSICBRAINZ_CONTACT` to a contact email or URL if Koito matches are missing MusicBrainz IDs. Artist-name lookups use this contact in the request's User-Agent. [MusicBrainz API rate limits](https://musicbrainz.org/doc/MusicBrainz_API/Rate_Limiting)

```sh
cd /mnt/user/appdata/discovery_songs
mkdir -p data
chown 10001:10001 data
docker compose build discovery
docker compose run --rm discovery history
docker compose run --rm discovery authorize
docker compose run --rm discovery preview
```

`authorize` prints a browser link. After you consent, copy the full URL from the address bar back into the terminal, even if the browser reports a connection error. The callback is handled interactively, so Compose needs no published port. Spotify refresh authorization is saved in the appdata `data` folder.

Review the 40 tracks and the `id` printed by `preview`. On the same local day, use that ID to publish the reviewed list.

```sh
docker compose run --rm discovery run --preview-id YOUR_PREVIEW_ID
docker compose up -d
docker compose logs -f discovery
```

If an existing Unraid Compose Manager project uses `alessiorl/koito-discovery:latest`, build the updated source with `docker compose build discovery` from `/mnt/user/appdata/discovery_songs`. Use the resulting `koito-discovery:local` image in that project's Compose file and replace the individual JSON mounts with the read-only config directory mount from `compose.yaml` before recreating the service. After switching to the new worker, remove the old `DISCOVERY_PLAYLISTS` assignment from the project's `.env`.

## Configure your discovery playlists

For a Spotify-free destination, see the [ListenBrainz and SoulSync setup](config/README.md#publish-to-listenbrainz-for-soulsync).

In `config/discovery_playlists.json`, map each destination Spotify playlist ID or link to its settings.

```json
{
  "YOUR_RECENT_PLAYLIST_ID": {"seed_source": "latest - 1y", "repeat_exclusion_days": 30},
  "YOUR_FAVORITES_PLAYLIST_ID": "liked - 6mo"
}
```

A string uses the default repeat exclusion of 14 days. Use an object with `seed_source` and `repeat_exclusion_days` to change it for a playlist. The worker excludes tracks published to that playlist up to the configured number of days ago. Set `repeat_exclusion_days` to `0` to skip checking past publications. Tracks on the current playlist are still excluded.

| Seed source | Default seed window |
| --- | --- |
| `latest` | Up to 50 distinct Koito tracks by latest play, within the last 30 days. |
| `most_played` | Koito's highest play counts for artists and tracks in the last 30 days. |
| `all_time` | Koito's highest play counts for artists and tracks across your full history. |
| `liked` | Playable tracks from Spotify's 50 most recently saved Liked Songs and their artists. |
| `navidrome_playlist` | The first 50 usable, distinct tracks from the configured Navidrome playlist. |
| `spotify_playlist` | The first 50 usable, distinct tracks from the configured Spotify playlist. |

Append ` - <lookback>` to a listening-history, Liked Songs, or Spotify playlist seed source. Lookbacks end at run time and accept whole-number days (`d`), weeks (`w`), calendar months (`mo`), and calendar years (`y`). For example, `latest - 2w` uses the latest distinct plays within two weeks, `most_played - 90d` ranks plays within 90 days, and `liked - 6mo` uses when songs were saved in Spotify. An explicit lookback limits `all_time` rankings to that window as well. A Spotify playlist lookback uses the date each track was added.

Run `docker compose run --rm discovery authorize` again after enabling `liked` for the first time, so Spotify grants read access to Liked Songs. Set `MUSICBRAINZ_CONTACT` when using `liked` with the ListenBrainz fallback, which needs to resolve Spotify artist names to MusicBrainz IDs. [Spotify saved tracks](https://developer.spotify.com/documentation/web-api/reference/get-users-saved-tracks)

`run` and `preview` process all configured playlists by default. Use `--playlist ID` to target one. Each preview ID identifies its own Spotify playlist.

```sh
docker compose run --rm discovery preview --playlist YOUR_RECENT_PLAYLIST_ID
docker compose run --rm discovery run --preview-id YOUR_PREVIEW_ID
```

### Use a playlist as the seed

In `config/seed_playlists.json`, give each input playlist a name. Start with `{}` if all destinations use listening history or Liked Songs.

```json
{
  "Road mix": {"source": "navidrome_playlist", "id": "NAVIDROME_PLAYLIST_ID"},
  "Recent jazz": {"source": "spotify_playlist - 2mo", "id": "SPOTIFY_SEED_PLAYLIST_ID", "max_seed_tracks": 25}
}
```

Use the same name in `config/discovery_playlists.json`. Several destinations can share a seed playlist.

```json
{
  "YOUR_OUTPUT_PLAYLIST_ID": {"seed_playlist": "Road mix", "repeat_exclusion_days": 30}
}
```

The worker takes the first 50 usable, distinct songs in playlist order by default. This gives it a pool of alternatives when matching seeds for a 40-track discovery playlist. Set `max_seed_tracks` from 1 through 50 on a named seed to use a smaller pool. A Spotify lookback filters tracks by date added before the cap is applied.

For Navidrome, use the playlist ID from its playlist page and set `NAVIDROME_URL` to the server URL reachable from Docker. Set `NAVIDROME_API_KEY` if your server supports Subsonic API keys, or set `NAVIDROME_USERNAME` and `NAVIDROME_PASSWORD`. Navidrome seeds use the current playlist order. [Navidrome Subsonic API support](https://www.navidrome.org/docs/developers/subsonic-api/) ? [OpenSubsonic getPlaylist](https://opensubsonic.github.io/docs/endpoints/getplaylist/)

For Spotify, use the ID or link of a playlist that the authorized account owns or collaborates on. The source playlist is read with the same Spotify authorization used for the destination. [Spotify playlist items API](https://developer.spotify.com/documentation/web-api/reference/get-playlists-items)

If ListenBrainz cannot resolve the seed artists from their available MusicBrainz IDs, configure `MUSICBRAINZ_CONTACT` so it can look them up by name.

## Schedule runs

Leave `RUN_CRON` blank for manual runs or an external scheduler. To schedule the container to run on Mondays and Thursdays at 06:00 in the configured time zone, set the following in `.env`.

```dotenv
TZ=Europe/Rome
RUN_CRON=0 6 * * 1,4
```

`RUN_CRON` uses the five cron fields for minute, hour, day of month, month, and day of week. With `RUN_ON_STARTUP=true`, each destination runs at startup if it has no evaluation since the latest cron slot in the configured time zone. Published, skipped, and failed attempts count. Previews do not count. Pending publications are resumed. Set `"rerun_on_startup": true` in a destination's settings to run it on every startup. With an empty cron expression, startup runs all destinations. Explicit manual commands still run on demand.

Cron and startup place eligible destinations in a persistent queue in configuration order. By default, the worker waits at least 24 hours after an automatic playlist's first Spotify Web API request before starting the next playlist. Set `PLAYLIST_SPACING_HOURS=6` for six-hour spacing. A playlist that sends no Spotify Web API requests adds no delay. An HTTP error still counts if the request reached the Web API. A Spotify cooldown delays the next start further. Restarts preserve the queue and repeated triggers merge requests for destinations already waiting. Manual runs bypass the queue.

Spotify Web API requests are spaced at least one second apart by default. Set `SPOTIFY_REQUEST_INTERVAL_SECONDS=2` for slower requests. The worker honors Spotify's retry delay and saves the cooldown when a rate-limited request fails.

Recreate the container for Compose to load updated environment values.

For Unraid cron or User Scripts, run the following command from the Compose project directory. It can also generate a playlist immediately or retry a failed publication.

```sh
docker compose run --rm -T discovery run
```

## Mirror in SoulSync

In your existing SoulSync instance, connect Spotify with the same account that owns the playlist. Import each playlist link as a **mirrored playlist**. Schedule the SoulSync refresh after the discovery run. If you use the Automations board, enable the **Refresh Mirrored Playlist → Discover Playlist → Sync Playlist** chain for this mirror. Configure your existing SoulSync download sources and keep library cleanup disabled if you want to retain audio files from prior days. [SoulSync mirrored playlist automation](https://github.com/Nezreka/SoulSync/blob/main/Support/AUTOMATIONS.md#mirrored-playlist-sync-pipeline)

## How discovery works

- Koito's web API provides the rolling 30-day count and rankings, plus lifetime artist and track history. Familiar artists eligible for the playlist are artists you played more than 30 days ago. [Koito API routes](https://github.com/gabehf/Koito/blob/v0.3.2/engine/routes.go)
- In `auto` mode, the worker tries Spotify Recommendations with up to three artist and two distinct-artist track seeds, then uses ListenBrainz radio if Spotify denies access or returns too few eligible tracks. The fallback uses Koito artists' MusicBrainz IDs and resolves recordings to Spotify tracks. Use `RECOMMENDATIONS_PROVIDER=listenbrainz` to select this path immediately, or `spotify` if your app has recommendation access. [Spotify Recommendations access](https://developer.spotify.com/blog/2024-11-27-changes-to-the-web-api) · [ListenBrainz radio API](https://listenbrainz.readthedocs.io/en/latest/users/api/core.html)
- Selection targets 24 tracks from new artists, 10 from older familiar artists, and 6 recent releases or deep cuts. Open spots are filled by the highest-ranked eligible tracks. When Spotify omits popularity, the fallback uses ListenBrainz listen counts when available. [Spotify API field changes](https://developer.spotify.com/documentation/web-api/tutorials/february-2026-migration-guide#removed-fields)
- Filters cover heard tracks, artists played in the last 30 days, unavailable and non-music items, the current playlist, and that playlist's publication history within its configured repeat window. The worker keeps the current playlist if there are fewer than 40 eligible tracks. The default `latest` and `most_played` settings require at least 20 listens in the last 30 days. With an explicit lookback, the worker can use any seeds it finds in that window. The existing recommendation filters still apply.
- Edit `config/blacklist.json` to exclude artist names, genres, and track names, IDs, or URIs. Genre matching uses available Spotify genres and ListenBrainz tags. The file is read on each run.
- Two retries cover transient API errors. To get failure alerts, set `SLACK_WEBHOOK_URL` to your own incoming webhook. Run records with seeds, exclusions and selected tracks are kept for 90 days. Longer repeat windows extend retention for published runs. A longer window uses whatever publication history is still available. The `/mnt/user/appdata/discovery_songs/data` directory also holds the Spotify refresh token and any pending playlist update.

```sh
docker compose run --rm discovery audit --limit 3
```
