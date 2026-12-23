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
The channel numbers must match the favourites on your receiver, so the integration
only uses your own list. Put these files in `/config/magenta_one_private/` and restart Home Assistant:

- `favorites.json`: same format as `magenta_one_favorites.example.json`, numbered from 1 without gaps
- `logos/<number>.png`: one logo per channel number

Updates never touch this folder. If `favorites.json` goes missing, the last loaded
favourites remain in use. Missing logos come from MagentaTV's public channel directory.
The provider's standard channel list is only used if you enable it in the options.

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

## 0.7.0
**Reliability**
- Selecting channels in quick succession no longer reports false errors; the latest selection wins and digits are never merged.
- `test_channels` no longer blocks all receiver control (bug since it was introduced).
- Two failed polls in a row keep the last state. An unreachable receiver is shown as `off` instead of `unavailable`; a missing debugging approval is still reported as a fault.
- Turning on first tries ADB, then Wake-on-LAN. Whether the receiver supports Wake-on-LAN in standby depends on its settings.
- The ADB key belongs to the receiver, not its IP address. If the receiver announces itself under a new address, the integration follows automatically.

**Speed**
- Status dumps are filtered on the receiver, after checking that the result is identical.
- Programme data appears immediately, images follow. A slow image source no longer blocks other channels or receivers.
- Volume, mute and power changes show at once.

**Operation**
- Next/previous switches the channel in live TV and still fast-forwards/rewinds in apps.
- Channel list and logos work without own files.
- Selecting a channel turns the receiver on first if needed.
- Descriptions for both actions; automatic tests.

**Changed attributes:** these diagnostic attributes moved from the media player to the downloadable diagnostics: `apps_ohne_logo`, `apps_ohne_namen`, `app_logo_quellen`, `app_logo_katalog`, `app_logos_lokal`, `app_katalog_geprueft`, `favoriten_erfasst`, `favoriten_erwartet`, `favoriten_diagnose`, `epg_bild_felder`, `epg_bild_tvmovie_status`, `app_metadaten_status`.

## 0.7.1
Personal favourites are always used. The provider's standard channel list is now opt-in, because its numbers do not match the favourites on the receiver. The last loaded favourites are kept if the file goes missing.

## 0.8.0
Optional: load the favourites from your own Telekom account. Open the integration's options, choose the sign-in with a code and confirm it on telekom.de/tv-login. You see the detected order before anything changes. The list is then synchronised daily and with a button; any failure keeps the last valid list.

- No password is stored, only an access key in Home Assistant's `.storage` folder (included in backups). Disconnecting deletes it.
- Only the favourites are read; nothing in the account is changed. A device named "Home Assistant" may appear there and count towards the device limit.
- The interface is unofficial and undocumented. It can stop working at any time and may not be covered by Telekom's terms. The protocol was understood with the help of the open-source project [pvr.magenta](https://github.com/nirvana-7777/pvr.magenta); no code was copied.

## 0.8.1
The order of the account favourites is detected by comparison with your known channel list, because the stored position can be missing, repeated or kept in the personal channel list. Failures now describe the structure of the reply (no channels or account data).

## 0.8.2
If the account does not state a clear channel order, you choose the one that matches your TV from the possible orders. The account is read independently of any earlier channel list. The list is cached in Home Assistant: restarts and channel changes never contact Telekom, only the daily synchronisation and the button do.

## 0.8.3
More possible orders for the account favourites: repeated positions, the personal channel list with gaps and any other numeric field of the entries. The sign-in dialog and the diagnostics show the structure of the reply (no channels or account data).

## 0.8.4
No more "?" instead of a picture: every announced image is answered with the programme image, the station logo or, as a last resort, the integration icon. Guide previews are loaded through Home Assistant instead of directly from other servers.

## 0.8.5
While changing channels, the logo of the selected station is shown at once instead of the MagentaTV logo. Logo addresses are kept across restarts.

## 0.8.6
Station logos are loaded through Telekom's image service, because the storage named in the channel directory does not answer directly. The favourites' logos are fetched once after a start. If a picture is missing, a neutral TV symbol is shown instead of the Telekom logo.
