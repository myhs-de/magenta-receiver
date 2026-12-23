# MagentaTV

Unofficial Home Assistant integration for MagentaTV One: media player, remote,
current programme, Bundesliga EPG, channel list, installed apps and artwork.
Uses the receiver's local ADB connection. Not affiliated with Deutsche Telekom.
The Telekom "T" is a trademark of Deutsche Telekom AG and only identifies the supported device.

## Installation (HACS)
1. HACS > three dots > Custom repositories.
2. Add `https://github.com/myhs-de/magenta-receiver`, type Integration.
3. Install MagentaTV, restart Home Assistant, then add the integration.

Details and receiver setup: see INSTALLATION.txt (German).

## Channel list and station logos
No channel list or station logos are included. Put your own files
in `/config/magenta_one_private/` and restart Home Assistant:

- `favorites.json`: same format as `magenta_one_favorites.example.json`, numbered from 1 without gaps
- `logos/<number>.png`: one logo per channel number

Without them the source list stays empty unless you use the local favourites
file option. Updates never touch this folder.

## Artwork
MagentaTV EPG, XMLTV DE-Magenta and EPGShare when available;
TVmaze (optional, CC BY-SA) for unique exact series matches, with attribution
in the entity; Google Play app icons for confirmed app names; channel logos
as a fallback. Marks and logos belong to their respective owners.

Seit 0.5.2: alle erkannten App-Paket-IDs werden zusätzlich im Hintergrund gegen öffentliche Google-Play-Store-Seiten abgeglichen. Kein Login, keine Account-Daten.

Live TV behält seinen Namen und das offizielle Google-Play-Icon der MagentaTV-App. Der Play Store verwendet das Icon der offiziellen Play-Website. Für nicht öffentlich gelistete interne Apps wird kein artfremdes Logo verwendet.

## 0.5.3
Persistent app icon cache, optional APK raster icon fallback, lazy six-hour TV guide with station thumbnails, legacy ADB mDNS discovery, adaptive polling, repairs, per-box file synchronisation. The account favourites API and TLS pairing remain unsupported. No device-side modifications.

## 0.5.4
Only streaming metadata: title, explicitly reported series/season/episode, duration and playback position when available from the foreground Android media session. Position uses the Android elapsedRealtime clock. Missing information remains unknown.

## 0.5.5
TV SPIELFILM is the preferred programme-image source via public RSS and dated schedule pages. Falls back to the existing sources if no unique current programme image can be identified. EPG data and receiver control are unchanged.

## 0.5.6
MagentaTV programme artwork takes precedence. TV SPIELFILM is the first fallback, before the previous XMLTV and TVmaze sources. No other functional changes.

## 0.5.7
Shared in-memory EPG and validated programme-image cache (16 MiB, 40 images). No new persistent artwork writes, unchanged coordinator states suppressed, stable playback progress anchors, and unchanged app catalogs not rewritten.

## 0.5.8
TV SPIELFILM fallback expanded through its official public station sitemap (loaded only on demand, cached in RAM for 24 hours) and verified built-in sender URLs. Handles alternate sender names and lazy-loaded programme images. Schedule, date, title and station checks remain mandatory; numbered sports channels are never mapped to the general sports channel. Only parsed metadata is cached, not full HTML. Invalid RSS images trigger a programme detail lookup rather than immediately abandoning the source. No additional persistent storage.

## 0.5.9
Dedicated verified TV SPIELFILM Sky station pages, precise live-sport title/subtitle matching on the current broadcast, and XMLTV subtitle matching. Supports comma-containing lazy image URLs. Additional media player attribute epg_bild_tvspielfilm_status reports the reason if image matching fails. Numbered regional/parallel sports stations remain independent; if no provider has the actual programme image the existing station logo is used. No new persistent writes.

## 0.6.0
Shared in-memory final EPG/artwork decision cache across receivers, bounded to 32 entries with separate expiry for failed and successful results, without mixing different artwork settings. Failed provider calls have a short retry cooldown. Diagnostic reason is retained even on unforeseen TV SPIELFILM exceptions. Large, transient catalogue, diagnostic and image-link attributes are excluded from Home Assistant's recorder history but remain available on live entities. No new persistent caches, no configuration changes.

## 0.6.1
Streaming title detection also supports a uniquely active foreground media session without a registered media-button receiver, or with an inactive background receiver. Explicit camelCase series, season, episode and title metadata are supported. The media player exposes app_metadaten_status for missing titles and ambiguous sessions. No extra ADB commands, polling, writes or app-account login; titles are only available if Android/the streaming app actually publishes metadata. Includes all 0.6.0 improvements.

## 0.6.2
Corrects the DMAX app name for com.mekmedia.dmax.prod. Google Play remains the preferred icon source; existing official installed-app icon fallback is used if available. On explicit download of integration diagnostics only, checks the active streaming app's Android Watch Next provider if MediaSession has no title. The diagnostic reports availability and counts of recent/position-compatible entries without revealing viewing titles. No automatic history-based title assignment, polling or additional persistent storage. The actual provider still needs verification on the installed box.

## 0.6.4
Removes the additional MagentaTV web-guide image lookup from 0.6.3. TV Movie public station JSON-LD schedules have first priority for artwork, followed by TV SPIELFILM, existing original MagentaTV EPG artwork, XMLTV and exact TVmaze episode/series fallback. TV Movie schedules are cached in memory (12 station entries, 30 minutes), exact station/title/time checks and placeholder filtering apply. No new persistent writes or polling intervals. Existing EPG titles, times, controls and configuration remain unchanged.

## 0.6.5
Original valid MagentaTV EPG artwork takes precedence again, followed by TV Movie, TV SPIELFILM, XMLTV and TVmaze episode/series artwork, then the station logo. The additional MagentaTV web-guide lookup remains removed. No additional queries if the original image works; otherwise unchanged.

## 0.6.6
Removes TV SPIELFILM as an artwork provider, including network lookup, provider diagnostics and provider code. MagentaTV > TV Movie > XMLTV > TVmaze episode/series > station logo. Shared programme matching is retained without network access. No other changes.

## 0.6.13
Channel list, station logos and the MagentaTV wordmark are no longer part of the integration. The list and logos are read from `/config/magenta_one_private/`. No other functional changes.
