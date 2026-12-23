# Optional Windows desktop forwarding

The personal Windows build includes a desktop add-on in the private runtime archive.
It only supports the matching stable version. The regular T3 service and desktop can
still be updated independently. Forwarding is off until configured on a desktop.

1. Enable the preview tunnel on the remote computer. Confirm that its T3 environment
   and the Orca server refer to the same computer. Keep the existing Orca pairing.
2. In the local T3 state directory (normally `%USERPROFILE%\.t3\userdata`), create
   `fixed-forward.json` with the remote environment ID, for example
   `{"environmentId":"REPLACE_ME","remotePort":6768,"localPort":16769}`.
   A source build includes the feature. For a stock Windows build see below.
3. Copy `bridge.py` and `desktop_addon.py` into a private directory outside the
   application and place `bridge.json` beside them. Example
   `{"entry":16768,"forward":16769,"remote":6768,"tailnet":"100.64.0.1","updateWhenClosed":false}`.
   Use the actual remote Tailscale IPv4 address. Do not copy any pairing credentials.
4. Run `pythonw.exe -E -s bridge.py` with Python 3.11+ as the signed-in user.
   For unattended use, start the bridge at logon with restart on failure.
   Check `bridge.log` and validate the remote Orca runtime ID through
   `ws://127.0.0.1:16768` before preferring it in Orca. Keep the original
   Tailscale endpoint as a rollback option.

The desktop restores one loopback forward with bounded retry delays. A busy port
never causes silent renumbering. Stopping it manually lasts until the next desktop
launch. Each new connection requests the current preview route from T3. T3 manages
its own route selection, including any direct routes enabled for this environment.
A broken stream closes so Orca can reconnect. The bridge retries only the initial
WebSocket upgrade over Tailscale and prefers T3 again after a short cooldown.
Existing sessions stay on their chosen transport. Orca authenticates the remote
computer as usual. Use on trusted single-user Windows machines only.

## Stock desktop updates

With `updateWhenClosed` explicitly enabled, the bridge checks every two minutes
while the desktop is closed. It never quits or restarts an app. It uses the local
Jira updater's cached archive and checks its digest against the installed private
runtime. It replaces only an exact match of the stock tunnel module for the same
desktop version, saves a byte-identical backup beside the bridge and verifies all
packed members before replacement. Other versions, changed modules and missing
archives leave the desktop alone. Tailscale remains usable while waiting.

To revert, prefer the saved Tailscale endpoint first. Disable the bridge task and
stop its process. Remove the fixed forwarding rule. With the desktop closed, restore
only the backup matching the installed version and original archive checksum.
Never put one version's archive into a newer desktop.
