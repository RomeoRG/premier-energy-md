# Configuration
Enter portal user (8 digits) and password locally. Use your MQTT broker host, port and dedicated credentials. Default interval: 12 hours. The MQTT Refresh button requests another synchronization, rate-limited to one attempt per minute.

The app is read-only and experimental. No meter submission or payment. Consumption history is attached to the last billed consumption sensor; it is not live energy telemetry. If access fails, the app marks data unavailable.

Use a prebuilt public GHCR image only. Keep boot and watchdog off for the initial test. Monitor host RAM and disk. Stop the app if the host becomes unstable. Do not publish options.json or logs containing personal information.
