# Premier Energy Moldova

Unofficial, experimental read-only Home Assistant app. Uses standard portal login via Chromium and publishes electricity billing data via MQTT. No official API. If access or verification fails, the fetch stops. Not affiliated with Premier Energy. Check portal terms before use.

## Installation and configuration
Add this repository to Home Assistant's App Store and install the prebuilt amd64 app. Enter portal and dedicated MQTT credentials only in local configuration. Default refresh interval: 12 hours (6–168 hours configurable). Use the MQTT Refresh button for an immediate request, rate-limited to one portal attempt per minute.

## Data and diagnostics
The existing 16 entities retain their MQTT identifiers. The consumption sensor exposes structured history in its `history` attribute (billed periods, not live telemetry). Eight additional diagnostic sensors report last portal result, sync duration, last attempt, last error, successful and failed attempt counts since startup, next scheduled sync and app version. Last successful sync remains the timestamp of the latest valid data. Connection status is the result of the last portal attempt, not continuous monitoring. Last sync duration covers the portal attempt and cache write; next scheduled sync is the regular interval, not queued manual requests. Errors use fixed descriptions rather than raw exception messages.

A successful fetch saves a per-account snapshot under `/data` and publishes it over MQTT. Portal errors do not discard or hide a valid snapshot; it remains visible while the app and MQTT connection are available. Before the first successful 0.0.4 fetch (if no cache exists), billing entities can be unavailable. The cache stores billing data, not credentials; protect backups and MQTT access. Counts reset after restart. Cache write failures are logged; a snapshot may not survive a restart in that case.

## Build and release
Commit changes to `dev` to trigger the automatic amd64 build and offline Chromium startup test. Manually run **Actions → Build and publish → Run workflow** on `dev` to publish a new versioned image to GHCR. Existing tags are skipped. Verify anonymous pull and runtime behavior before merging the matching code and config version to `main`. Do not change dev after publishing a release candidate without incrementing the version. Never manually build on a production Home Assistant host.

Version 0.0.3 was validated on HA OS for initial and manual sync, MQTT entities and history. Version 0.0.4 was validated on HA OS for native update, initial synchronization and diagnostic entities, and on Windows Docker for cache restoration and recovery after a simulated portal outage. Periodic 12-hour synchronization remains to be validated. Version 0.0.5 adds diagnostic display and documentation fixes; runtime validation is pending. Keep auto update disabled during testing; monitor host RAM and disk. No credentials are needed in GitHub.
