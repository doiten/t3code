# Orca forwarding on Windows

The personal Windows build includes a desktop add-on in the private runtime archive.
It only supports the matching stable version. The regular T3 service and desktop can
still be updated independently. Forwarding is opt-in. A dedicated peer keeps working when the local desktop exits.

1. Enable the preview tunnel on the remote computer. Confirm that its T3 environment
   and the Orca server refer to the same computer. Keep the existing Orca pairing.
2. In the local T3 state directory (normally `%USERPROFILE%\.t3\userdata`), create
   `fixed-forward.json` with the remote environment ID, for example
   `{"environmentId":"REPLACE_ME","remotePort":6768,"localPort":16769}`.
   A source build includes the feature. For a stock Windows build see below.
3. Copy the contents of the private runtime's desktop-addon folder into a private
   service directory outside the app, Git checkout and versioned runtime. Place
   bridge.json beside bridge.py. Example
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

## Run without the local desktop

Use the same Windows user for setup and the logon task. Keep the remote Orca
server on port 6768, T3 service, T3 Connect and preview tunnel running. This
setup needs an existing Orca pairing to a Windows host with a main worktree
and the managed T3 CLI. Start with a working Tailscale connection to that host.
From the service directory, using the same Python installation as the task:

```powershell
python -E -s -m pip install -r requirements.txt
python -E -s -B enroll.py --pair --environment "<saved Orca host name>"
python -E -s -B probe.py
```

Enrollment opens a temporary remote Orca terminal. It checks both host
identities, requests one three-minute pairing code and exchanges it for a
renewable device session. The preview tunnel requires terminal:operate, which
also permits terminal commands. Only authorize a trusted PC. Windows DPAPI
protects the device key and session under the current user. Revoke the client
on the remote host to withdraw access. Pairing never runs during an upgrade.

Restart the bridge task after enrollment. By default, presence of the protected
peer file selects T3 Connect. Unpaired installations retain desktop forwarding.
Set "independent": true in bridge.json to insist on the dedicated route with
Tailscale as backup even if the peer file goes missing. Set it to false to
return to the desktop route. The probe exercises both routes on a temporary
listener. Verify the runtime identity in Orca after switching.

## Keep the bridge across upgrades

Keep the task pointed at the persistent service directory. A T3 upgrade stages
a clean copy in desktop-addon and leaves the running bridge, local configuration
and protected state alone. When updating the bridge itself, replace only source
files while stopped. Preserve bridge.json, the protected peer file, and the
fixed-forward.json in T3 user data. The generated desktop-addon/fixed-forward.json
is a separate desktop patch. Never copy one over the other.

The optional auto folder contains the private fork's idle Windows updater.
It supports an adjacent service folder or a service with auto inside. Keep its
task, transaction journal and recovery files outside versioned runtimes too.
It requires the existing Doiten-Jira-Update download task, Python 3.14,
PowerShell 7 and 7-Zip. Only run auto/register.ps1 to opt an existing download
task into automatic installation. The guard checks the paired host behind
127.0.0.1:16768 even with the desktop closed. A pre-existing outage defers
installation. The updater still validates the desktop add-on on port 16769.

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
