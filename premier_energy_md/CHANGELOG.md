# Changelog

## 0.1.1
- Add timed stages and classified, privacy-safe errors for browser startup, login, navigation, parsing, invoice details and history.
- Add optional debug logging for page numbers and consumption row count.
- Retry temporary timeouts, network and server failures after 5 and 15 minutes, then return to the configured interval. No early retry for verification, access denial, rate limiting, or invalid data.
- Keep the last valid snapshot and distinguish invoice-history warnings from core synchronization failures.
- Extend Diagnostics and attributes of the existing Last error sensor without adding MQTT entities.
- Add offline regression tests. Pending real portal and Home Assistant validation.

## 0.1.0
- Refine responsive dashboard, vertical charts and theme selection.
- Add responsive local billing dashboard with five tabs, charts, invoice table and live application diagnostics.
- Preserve both CSV formats and avoid fixed six-decimal float formatting.
- Add read-only Ingress Web UI and three CSV downloads from the latest valid snapshot.
- Add European (default) and International CSV formats to avoid decimal/date misinterpretation in regional Excel settings.
- Add eleven derived billing statistics while preserving all 24 existing MQTT identifiers.
- Calculate changes against the previous available billed period, extrema over up to 12 periods, and latest billing-year totals with coverage count.
- Calculate daily billed consumption using elapsed days between invoice readings only when invoice consumption and period match; otherwise unknown.
- Recalculate statistics from existing cache; daily consumption needs a matching fresh invoice record.
- Add twelve invoice statistics and structured invoice history, with configurable 12–60 month retention, bounded native pagination and cached fallback.
- Exclude advance invoices from electricity cost statistics; no payment transaction history or historical Energy Dashboard import.
- Runtime validation pending.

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
