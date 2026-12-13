## Unreleased

- Fix: Battery level is read as Ryobi defines it, a signed byte where -1 means no battery is fitted. Before, the opener's "no battery" value (`0xff`) was dropped and Home Assistant kept showing an old 0% or 100%. Confirmed live: `0xff` with no battery, `0x64` (100) the moment a charged battery went in, sent straight away without a reconnect (#15).
- Fix: Battery and Wi-Fi signal are no longer invented. With nothing reported yet the server publishes no value instead of 100% and -55 dBm, and a battery level saved before a restart is not restored (the opener re-sends it on connect).
- New: The opener's Wi-Fi SSID and IP address from `wifiClientStatusSet` are published on the Wi-Fi module next to the signal (#16). The opener sends this only when it connects, so the signal is the value at the last connect.
- Dashboard shows "No battery" instead of -1%.
- Pair with `ryobi_gdo` 1.0.4 to show "no battery" as unavailable and the SSID and IP as attributes. Older integrations show -1 for no battery.

## 1.3.2

- New (beta, off by default): `cloud_mirror` keeps the Ryobi app working while the opener stays local (#25). The opener attaches locally exactly as in `local` mode; the server also keeps its own session to Ryobi with the opener's headers, copies status up and passes app commands down. A cloud failure is logged and retried with backoff and never touches local control. `cloud_mirror_status_only` sends status but ignores app commands. Ignored outside `local` mode.
- `GET /api/devices/<id>` adds a `cloud_mirror` block (connected, last error) only while the option is on; with it off the response is unchanged.
- Pair with `ryobi_gdo` 1.0.2 for the Cloud Mirror diagnostic sensor. Older integrations keep working and simply do not show it.
- Not yet confirmed on hardware. With the option off nothing changes; every existing test passes unchanged, and 29 new offline tests cover the default-off paths, cloud outages, refusals, slow clouds and command routing.

## 1.3.1 (2026-12-01)

- New: Vacation Mode works locally, both ways. The opener's keypad lock state is decoded from byte 10 of the module 5 / port 7 status frame, and on/off commands are sent as `Af////8=` and `AP////8=`, captured from the Ryobi cloud with opener confirmation. Decoded and contributed by @baroldgene in #20. Thank you, Barry!
- New: Live door position and the opener's stored upper travel limit are decoded (byte 7 and byte 9 of the same frame) and published as `doorPosition` and `maxDoorPosition`, so the `ryobi_gdo` 1.0.1 Current Position, Percent Open and Max Door Position sensors work in local mode. Decoded and contributed by @baroldgene in #21. Thank you again, Barry!
- Fix: Position is no longer restored from an old snapshot at startup (older snapshots stored the wrong byte); the server waits for fresh telemetry instead. Position starts unknown rather than a made-up default.
- Position-only updates (about every 1.5 seconds while the door moves) are still pushed to Home Assistant but no longer rewrite the state file each time.
- Docs: the feature map explains the position counter (including the one-unit drift at each end) and when the opener reports a door fault.
- The 2024 capture of the Ryobi cloud web app moved here from the archived `Ryobi-local-http` repository, under `tests/fixtures/tti.tiwiconnect.com` (#22).
- CI: the offline test suite now runs on every pull request and push to `main`, on Python 3.11 like the Docker image.
- Tests: offline tests cover the new decoding, sparse `0xfe`/`0xff` frames, the captured Vacation Mode frames and position-only updates.
- Pair with `ryobi_gdo` 1.0.1 for the new position and Door Fault entities.

## 1.3.0 (2026-11-30)

- New: Motion and safety-beam (obstruction) telemetry are decoded in local mode, so the `ryobi_gdo` Motion and Safety Sensor entities now follow the opener. Both come from the module 5 / port 7 status frame: obstruction is byte 1 and motion is byte 13. Only 0 and 1 are applied; 0xfe (unchanged in a sparse frame) and other values are ignored. Captured and contributed by @baroldgene in #18. Thank you!
- New: A multi-arch Docker image (`linux/amd64`, `linux/arm64`) is published to `ghcr.io/catduckgnaf/ryobi-local-server` on every push to `main`, tagged `latest`, the release version and the commit SHA (#18). The compose file now pulls it, so a plain Docker install no longer needs a local build.
- No `ryobi_gdo` integration release is needed. It already reads `motionSensor` and `sensorFlag`.

## 1.2.9 (2026-11-01)

- Door CLOSE is now sent to the opener as `////AP8=`. This frame is inferred, not captured. The captured OPEN frame is `ff ff ff 01 ff`, and light commands use 01 for on and 00 for off, so CLOSE sets byte 3 to 0. It matches `doorCommand 0 = close`, which the `ryobi_gdo` HACS integration and the archived knowledge base (2026-08-29) already document.
- README documents the binary frames and the door state enum.

## 1.2.8 (2026-11-01)

- Fix: Door state from opener telemetry now maps closed (0) and closing (2) as well as open (1) and opening (3). Before, any value except open was reported as unknown, so Home Assistant kept showing **open** after the door closed. Confirmed against live telemetry on 2026-11-01 ET: at 22:48 the door went opening to open (position 1 to 94), and at 22:53 it went closing to closed (94 to 0).
- Door commands are unchanged. Only the captured OPEN is sent; CLOSE is still rejected.
- Tests: 87 offline tests pass.

## 1.2.7 (2026-11-01)

- Fix: An ordinary Home Assistant or app connection that sends `srvWebSocketAuth` with a `varName` no longer claims the physical opener's command socket. Commands with no physical opener now return a JSON-RPC error and change no state (#10).
- Fix: A command the server cannot deliver to the opener returns a JSON-RPC error instead of an OK acknowledgement (#10).
- Docs: README and DOCS describe the opener modes, the verified local-only setup, and the certificate requirement.
- Verified live 2026-11-01 on a GD200 (fw 1.0.7) in `opener_mode: local` with `cloud_relay: false`: local authorization on connect, and a light on/off round trip confirmed by opener telemetry.
- Tests: 85 offline tests pass.

## 1.2.6 (2026-11-01)

- Fix: Local mode now authorizes the physical opener immediately after the WebSocket upgrade. The real cloud speaks first (`authorizedWebSocket` about 3 s after the 101, captured 2026-11-01 through cloud relay); the opener only sends `wskClientRegister`/`wskServerRegister` after that. The old server waited for `wskServerRegister`, so both sides waited and the opener dropped the session after about 20 s. Fixes the local half of #13.
- Fix: Takeover no longer rejects the cloud's authorization when it arrives before the opener's registration frame (`cloud authorization preceded opener registration`, `takeover.py:116`). That ordering is the normal one. Fixes #13.
- Fix: Commands fail closed and the stale socket is dropped when the opener's WebSocket has closed.
- Tests: regression test for authorize-on-connect; 84 offline tests pass.

## 1.2.5

- Fix: Prevent `opener_cert_pem` from writing literal `null` into certificate files when optional configuration is omitted.
- Fix: Add automatic fallback to self-signed `server.crt` / `server.key` if custom opener certificates fail to load.
- Fix: Ensure port 443 TLS listener stays active for physical GDO hardware connections.

# Changelog

## 1.2.4

### Features
- Keep phones and browsers connected to the Ryobi cloud through SNI pass-through.
- Offer experimental, explicitly enabled cloud-authenticated opener takeover. Cloud relay takes precedence and remains available for fallback.
- Send captured opener OPEN and light commands and display returned sparse telemetry without optimistic state updates.

### Fixes
- Support the physical opener's legacy TLS handshake and configured certificate chain.
- Reject incomplete opener authentication headers and ordinary-client telemetry injection in takeover mode.
- Reject disconnected or unsupported physical commands rather than reporting simulated success.
- Refuse relay/takeover startup when the cloud IPv4 address is missing or nonpublic, instead of silently routing the opener locally.
- Keep Wi-Fi SSID/IP values out of normal INFO logs and include the TLS bridge dependency in Python package metadata.

### Technical details and limits
- Add bounded authorization buffering, cloud TLS verification, disconnect cleanup, and bundled-source parity coverage.
- Offline suite: 73 tests passed before release packaging; final release validation is recorded in the release PR.
- Hardware takeover, phone-on-home-WiFi behavior, and physical commands are not yet validated. Every takeover reconnect still requires cloud authentication.
- No guessed CLOSE command, inferred movement direction, or cloud-independent startup is included. Keep cloud relay enabled until separately authorized live validation.
- Implementation: PR #8 and the preceding TLS/SNI branch work.
