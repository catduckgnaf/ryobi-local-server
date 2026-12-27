# Ryobi Local Server

This is the LAN emulator, not the Home Assistant integration. Its client lives in `catduckgnaf/ryobi_gdo`. See [README.md](README.md) for operating modes.

## Protocol changes

- Trace handlers in `server/routes.py` through `server/models.py` and `server/state.py`. Check the client before changing field names, types or error responses.
- Keep dashboard behavior separate from device protocol compatibility. Exercise a client with the old response shape when adding fields.
- Use sanitized fixtures under `tests/fixtures/`. Never record live credentials or device identifiers. Do not trigger takeover, redirect network traffic or actuate a garage door to test a change.

## Verification and packaging

The Tests workflow uses Python 3.11. From the root in an isolated environment, run `python -m pip install -e '.[dev]'` and `python -m pytest -q`.

For packaging changes, check both the standalone Docker setup and `ryobi_gdo_local/`. The image workflow runs on pushes to `main`. A passing PR test is not evidence that a new image has been published or installed.
