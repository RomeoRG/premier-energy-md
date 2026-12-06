# Premier Energy Moldova

Unofficial, experimental read-only Home Assistant app. Uses standard portal login via Chromium and publishes electricity billing data via MQTT. No official API. If access or verification fails, the fetch stops.

## Build and release
Run **Actions → Build and publish → Run workflow**. The workflow builds amd64, checks browser startup without network access, then publishes the versioned image to GHCR. Set the package visibility to Public and verify anonymous pull before adding this repository to Home Assistant.

Do not build locally on a production Home Assistant host. Version 0.0.2 worked on Windows Docker; peak cgroup memory was about 628 MiB. Version 0.0.3 still needs runtime testing. Keep start on boot and watchdog disabled during testing.

No credentials are needed in GitHub. Enter credentials only in local app configuration. MQTT credentials should be dedicated and restricted.

Not affiliated with Premier Energy. Check portal terms before use.
