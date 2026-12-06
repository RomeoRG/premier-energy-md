# Configuration
Enter portal user (8 digits) and password locally. Use your MQTT broker host, port and dedicated credentials. Default interval: 12 hours (6–168 hours configurable). The MQTT Refresh button requests another synchronization, rate-limited to one attempt per minute.

# Data and diagnostics
The app is read-only and experimental. No meter submission or payment. Consumption history is attached to the last billed consumption sensor; it is not live energy telemetry.

The eight diagnostic entities report the last portal result, sync duration, last attempt, last error, success and failure counts since startup, next scheduled sync, and app version. Last successful sync indicates data freshness. After portal errors, valid cached data remains available while MQTT and the app are online. A cache is saved after each successful synchronization and restored after restart. If no valid cache exists, data is unavailable until a successful fetch. Cache write errors are logged. The next scheduled sync indicates the regular interval, not a queued manual refresh.

Use a prebuilt public GHCR image only. Keep boot and watchdog off for initial testing. Monitor host RAM and disk. Stop the app if the host becomes unstable. Do not publish options.json, billing cache files, or logs containing personal information. Protect backups and MQTT access.

Last error displays `No errors` before any failure and after a successful synchronization. Diagnostic counters reset when the application restarts.

## Billing statistics (0.1.0)
Eleven new entities supplement the existing 24. Change compares the previous available billed period (not necessarily the previous calendar month); percentage is unknown when the previous value is zero or missing. Min/max use up to 12 most recent periods; ties use the latest period. Latest billing year totals include only available periods in the year of the latest billed month, not necessarily a complete year. Daily average uses elapsed days between readings, not inclusive calendar dates, and requires matching invoice energy and billing month; otherwise unknown. Duplicate billing months suppress derived statistics rather than double-counting. All figures are billed consumption, not real-time usage. Historical invoice/payment extraction, CSV export, graphs and Energy Dashboard import are not included in this candidate.
