# Changelog

## 0.0.5
- Display `No errors` instead of `None` for the Last error sensor.
- Add dedicated icons to all eight diagnostic sensors.
- Include the changelog in the app directory for Home Assistant updates.
- Update documentation with v0.0.4 validation status.

## 0.0.4
- Eight diagnostic sensors; UTC timestamps, safe error messages and sync duration in logs.
- Keep the last valid billing data available during portal errors and refreshes.
- Restore a per-account persistent snapshot from /data after restart.
- Separate MQTT app availability from data availability and preserve existing entity IDs.
- Validate portal data before replacing the snapshot; keep 60-second refresh rate limit.
- Update Docker version metadata and documentation.

## 0.0.3
- Prebuilt GHCR distribution and manual CI release with browser smoke test.
- MQTT reconnect handling, refresh button and signal-aware shutdown.
- Translated configuration labels.

## 0.0.2
- Chromium headless-only image, validated locally on Windows Docker.
