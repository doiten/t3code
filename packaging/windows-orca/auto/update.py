"""Per-user Windows maintenance for the private T3 build. No credentials persisted."""

import argparse
import contextlib
import ctypes
import datetime
import hashlib
import json
import logging
import logging.handlers
import msvcrt
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SERVICE = ROOT.parent / "service"
if not SERVICE.is_dir():
    SERVICE = ROOT.parent
sys.path.insert(0, str(SERVICE))
import desktop_addon as adapter

LOCAL = Path(os.environ["LOCALAPPDATA"])
HOME = Path.home() / ".t3"
PROFILE = HOME / "userdata"
RUNTIME = HOME / "runtime"
VERSIONS = RUNTIME / "versions"
APP = LOCAL / "Programs/t3code"
EXE = "T3 Code (Beta).exe"
ORCA = LOCAL / "Programs/orca/resources/bin/orca.exe"
ORCADATA = Path(os.environ["APPDATA"]) / "orca"
UPDATER = LOCAL / "Doiten/JiraUpdater"
PS = Path("C:/Program Files/PowerShell/7/pwsh.exe")
SEVEN = Path("C:/Program Files/7-Zip/7z.exe")
JOURNAL = ROOT / "transaction.json"
STATE = ROOT / "status.json"
PROBE = ROOT / "next-check.json"
IDLE = 1200
log = logging.getLogger("maintenance")


class Hold(Exception):
    pass


class Bad(Exception):
    pass


def require(ok, reason):
    if not ok:
        raise Bad(reason)


def read(p):
    return json.loads(p.read_text("utf-8-sig"))


def save(p, data):
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False, dir=p.parent) as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, p)


def stamp():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def record(status, version="", reason=""):
    previous = read(STATE) if STATE.exists() else {}
    repeat = (
        previous.get("count", 1) + 1
        if previous.get("status") == status and previous.get("version") == version
        else 1
    )
    result = dict(time=stamp(), status=status, version=version, reason=reason, count=repeat)
    save(STATE, result)
    log.info("%s %s %s", status, version, reason)
    if (
        (status in ("verified", "rolled-back", "recovery-pending") and repeat == 1)
        or (status == "retry" and repeat == 3)
    ) and (ROOT / "notice.ps1").exists():
        try:
            run(
                Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-File",
                ROOT / "notice.ps1",
                status,
                timeout=12,
            )
        except Exception:
            log.warning("toast unavailable")
    return result


def why(exc):
    return str(exc) if isinstance(exc, (Bad, Hold)) else type(exc).__name__


def version(v):
    require(isinstance(v, str) and re.fullmatch(r"\d+\.\d+\.\d+", v), "unexpected version")
    return tuple(map(int, v.split(".")))


def sha(p):
    with p.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def run(*args, timeout=45, env=None):
    proc = subprocess.run(
        list(map(str, args)),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW,
        timeout=timeout,
        env=env,
    )
    require(proc.returncode == 0, Path(args[0]).name + " failed (" + str(proc.returncode) + ")")
    return proc.stdout.decode("utf-8-sig", errors="replace").strip()


def ps(code, timeout=40):
    return run(
        PS,
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        "$ErrorActionPreference='Stop';" + code,
        timeout=timeout,
    )


def runtime():
    return read(PROFILE / "server-runtime.json")


def state():
    return read(RUNTIME / "service-state.json")


def manifest(v):
    return UPDATER / "cache" / ("v" + v) / ("t3-" + v + "-win32-x64.zip")


def signed(exe, v):
    version(v)
    code = (
        r"""$p='"""
        + str(exe).replace("'", "''")
        + r"""';$s=Get-AuthenticodeSignature -LiteralPath $p
if($s.Status -ne 'Valid' -or $s.SignerCertificate.GetNameInfo([Security.Cryptography.X509Certificates.X509NameType]::SimpleName,$false) -cne 'T3 Tools Inc'){throw 'Untrusted publisher'}
(Get-Item -LiteralPath $p).VersionInfo.ProductVersion"""
    )
    require(ps(code) in (v, v + ".0"), "unexpected publisher version")


def server_health(v):
    r = runtime()
    require(
        r["serviceManaged"]
        and r["serverVersion"] == v
        and r["origin"] == "http://127.0.0.1:" + str(int(r["port"])),
        "server not ready",
    )
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    url = r["origin"] + "/.well-known/t3/environment"
    with op.open(url, timeout=5) as resp:
        require(resp.geturl() == url, "unexpected server redirect")
        d = json.load(resp)
    require(
        d["serverVersion"] == v
        and d["environmentId"] == (PROFILE / "environment-id").read_text().strip()
        and d["capabilities"]["serverSelfUpdate"] == "boot-service"
        and d["orchestrationProtocolVersion"] == 2,
        "server identity or protocol",
    )
    require(state()["activeVersion"] == v, "inconsistent service state")
    return d


def db_idle(db, now):
    terminal = {"completed", "failed", "cancelled", "interrupted", "rolled_back"}
    prefix = "orchestration_v2_"
    rules = {
        "projection_runs": terminal,
        "projection_run_attempts": terminal,
        "projection_provider_turns": terminal,
        "projection_subagents": terminal | {"idle", "stopped"},
        "projection_provider_sessions": {"ready", "stopped", "closed", "disconnected"},
        "projection_runtime_requests": {"resolved", "cancelled", "rejected", "expired"},
        "effect_outbox": {"succeeded", "cancelled", "dead_lettered"},
        "thread_launch_workflows": terminal | {"succeeded"},
    }
    checks = {prefix + k: v for k, v in rules.items()}
    checks["workflow_runs"] = terminal | {"succeeded"}
    for table, allowed in checks.items():
        if not {row[0] for row in db.execute("select distinct status from " + table)} <= allowed:
            raise Hold("pending " + table)
    if db.execute(
        "select 1 from projection_thread_sessions where active_turn_id is not null limit 1"
    ).fetchone():
        raise Hold("legacy turn")
    if db.execute("select 1 from pending_settle_scripts where settled_at is null limit 1").fetchone():
        raise Hold("pending script")
    for (ts,) in db.execute("select next_run_at from scheduled_tasks where enabled=1"):
        if not ts or datetime.datetime.fromisoformat(ts).timestamp() < now + 1800:
            raise Hold("scheduled work due")
    for table, field in [
        ("projection_threads", "updated_at"),
        ("projection_runs", "completed_at"),
        ("effect_outbox", "completed_at"),
    ]:
        ts = db.execute("select max(" + field + ") from " + prefix + table).fetchone()[0]
        if ts and now - datetime.datetime.fromisoformat(ts).timestamp() < IDLE:
            raise Hold("recent work")


def busy_db():
    with contextlib.closing(
        sqlite3.connect((PROFILE / "statev2.sqlite").as_uri() + "?mode=ro", uri=True, timeout=2)
    ) as db:
        db.execute("begin")
        db_idle(db, time.time())


def idle_seconds():
    info = (ctypes.c_uint32 * 2)(8, 0)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
        raise Hold("unknown input status")
    return (ctypes.windll.kernel32.GetTickCount() - info[1]) % 2**32 / 1000


def processes():
    return json.loads(
        ps(r"""$server=(Get-Content "$HOME\.t3\userdata\server-runtime.json" -Raw|ConvertFrom-Json).pid
$all=Get-CimInstance Win32_Process
$p=@($all|Where-Object ProcessId -eq $server)
$desk=@($all|Where-Object Name -eq 'T3 Code (Beta).exe')
$main=@($desk|Where-Object {$_.ParentProcessId -notin $desk.ProcessId})
$children=@($all|Where-Object {$_.ParentProcessId -eq $server -or $_.ParentProcessId -in $desk.ProcessId}|Where-Object Name -notin @('T3 Code (Beta).exe','cloudflared.exe','t3-resource-monitor.exe','crashpad_handler.exe'))
$ports=@(Get-NetTCPConnection -State Listen|Where-Object OwningProcess -in $desk.ProcessId|ForEach-Object LocalPort)
@{service=$p.Count;path=$p[0].ExecutablePath;busy=$children.Count;desktop=$main.Count;pid=$main[0].ProcessId;app=$main[0].ExecutablePath;ports=$ports}|ConvertTo-Json -Compress""")
    )


def check_local(v, allow_closed=False):
    if (ROOT / "pause").exists() or idle_seconds() < IDLE:
        raise Hold("Windows active or paused")
    s = state()
    if s["activeVersion"] != v or (s.get("update") or {}).get("status") not in (
        None,
        "committed",
        "rolled-back",
        "failed",
    ):
        raise Hold("service updating")
    if (RUNTIME / "desktop-update-in-progress").exists() and read(
        RUNTIME / "desktop-update-in-progress"
    )["expiresAt"] > time.time() * 1000:
        raise Hold("desktop updating")
    p = processes()
    if p["service"] != 1 or not p["path"] or Path(p["path"]) != VERSIONS / v / "t3.exe" or p["busy"]:
        raise Hold("terminal or child process")
    if not p["desktop"] and not allow_closed:
        raise Hold("waiting for desktop session")
    if p["desktop"] and (
        p["desktop"] != 1 or Path(p["app"]) != APP / EXE or set(p["ports"]) != {16769}
    ):
        raise Hold("desktop ports or instance changed")
    busy_db()
    if idle_seconds() < IDLE:
        raise Hold("user returned")
    return p["pid"]


def orca(env, *args):
    clean = {k: v for k, v in os.environ.items() if k not in ("ORCA_ENVIRONMENT", "ORCA_PAIRING_CODE")}
    reply = json.loads(run(ORCA, *args, "--environment", env, "--json", timeout=30, env=clean))
    require(reply.get("ok"), "Orca unreachable")
    return reply


def remote_environment():
    # Identify the paired host by its saved bridge endpoint, never by a machine-specific label.
    candidates = read(ORCADATA / "orca-environments.json")["environments"]
    matched = [
        e
        for e in candidates
        if any(
            item["id"] == e["preferredEndpointId"] and item["endpoint"] == "ws://127.0.0.1:16768"
            for item in e["endpoints"]
        )
    ]
    if len(matched) != 1:
        raise Hold("Expected one Orca host routed through the bridge")
    return matched[0]


def check_agents():
    for name in ("local", remote_environment()["name"]):
        data = orca(name, "agent", "list")["result"]
        if data.get("truncated") or any(a.get("state") != "done" for a in data["agents"]):
            raise Hold("active or waiting Orca session")


def verify_orca():
    e = remote_environment()
    routes = [item["endpoint"] for item in e["endpoints"] if item["id"] == e["preferredEndpointId"]]
    require(
        routes == ["ws://127.0.0.1:16768"]
        and e["runtimeId"] != read(ORCADATA / "orca-runtime.json")["runtimeId"],
        "Orca profile changed",
    )
    logpath = SERVICE / "bridge.log"
    offset = logpath.stat().st_size
    info = orca(e["name"], "status")["result"]["runtime"]
    require(
        info["runtimeId"] == e["runtimeId"] and info["state"] == "ready" and info["reachable"],
        "wrong remote runtime",
    )
    with logpath.open("rb") as f:
        f.seek(offset)
        lines = f.read()
    require(
        b"connected t3 " in lines
        and b"connected tailscale " not in lines
        and b"T3 unavailable" not in lines,
        "T3 route unavailable",
    )


def preflight(v, active):
    r = json.loads(
        run(
            VERSIONS / v / "t3.exe",
            "__service-preflight",
            "--database-path",
            PROFILE / "statev2.sqlite",
            "--launcher-protocol",
            str(state()["protocol"]),
            timeout=190,
        )
    )
    require(r["status"] == "ready" and r["version"] == v, "incompatible database or service launcher")


def rpc(v, activate=False):
    args = ["-Activate"] if activate else []
    return json.loads(
        run(
            PS,
            "-NoProfile",
            "-NonInteractive",
            "-File",
            ROOT / "handoff.ps1",
            "-Version",
            v,
            *args,
            timeout=145,
        )
    )


STAGE = RUNTIME / "jira-private"


def get_fork(v):
    # Use the existing authenticated downloader, separate from T3's upstream prefetch.
    home = STAGE / "incoming"
    (home / "runtime/versions").mkdir(parents=True, exist_ok=True)
    save(home / "runtime/service-state.json", {"activeVersion": v})
    env = dict(os.environ)
    env["PATH"] = read(UPDATER / "tools.json")["git"] + os.pathsep + env["PATH"]
    msg = run(
        PS,
        "-NoProfile",
        "-NonInteractive",
        "-File",
        UPDATER / "install-jira-windows.ps1",
        "-Automatic",
        "-StageHome",
        home,
        timeout=1200,
        env=env,
    ).splitlines()[-1]
    if msg == "Current " + v:
        return None
    require(msg.startswith("Ready ") and version(msg[6:]) > version(v), "private release not ready")
    return msg[6:]


def incoming(v):
    return STAGE / "incoming/runtime/versions" / v


def verify_tree(v, folder):
    archive = manifest(v)
    digest = sha(archive)
    require(
        (folder / ".jira-digest").read_text().strip().lower() == "sha256:" + digest
        and (folder / ".install-complete").read_text().strip() == v
        and (archive.parent / "SHA256SUMS").read_text().strip().lower() == digest + "  " + archive.name,
        "fork digest",
    )
    with zipfile.ZipFile(archive) as z:
        expected = set()
        for x in z.infolist():
            if x.is_dir():
                continue
            top, rel = x.filename.split("/", 1)
            file = folder / rel
            require(
                top == archive.stem
                and file.resolve().is_relative_to(folder.resolve())
                and rel not in expected,
                "runtime layout",
            )
            expected.add(rel)
            with z.open(x) as f:
                require(
                    hashlib.file_digest(f, "sha256").hexdigest() == sha(file),
                    "private runtime files changed",
                )
        require(
            {
                "desktop-addon/fixed-forward.json",
                "t3.exe",
                "client/index.html",
                "desktop-addon/bridge.py",
                "desktop-addon/peer.py",
                "desktop-addon/enroll.py",
                "desktop-addon/requirements.txt",
                "desktop-addon/auto/update.py",
            }
            <= expected,
            "missing private components",
        )
        extra = {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()} - expected
        require(extra <= {".jira-digest", ".install-complete"}, "unexpected runtime files")
        module = json.loads(z.read(archive.stem + "/" + adapter.MODULE))
    require(module["version"] == v, "incorrect desktop add-on")
    return module


def official(v):
    version(v)
    name = "T3-Code-" + v + "-x64.exe"
    for f in (LOCAL / "t3code-updater/pending" / name, STAGE / name):
        if f.is_file():
            signed(f, v)
            return f
    url = "https://github.com/pingdotgg/t3code/releases/download/v" + v + "/" + name
    tmp = STAGE / ("download-" + v + ".exe")
    run(
        Path(os.environ["SystemRoot"]) / "System32/curl.exe",
        "--fail",
        "--silent",
        "--location",
        "--retry",
        "2",
        "--proto",
        "=https",
        "--proto-redir",
        "=https",
        "--connect-timeout",
        "25",
        "--max-time",
        "900",
        "-o",
        tmp,
        url,
        timeout=1900,
    )
    signed(tmp, v)
    os.replace(tmp, f)
    return f


def appversion(directory):
    _, files, body = adapter.unpack((directory / "resources/app.asar").read_bytes())
    return adapter.version_of(files, body)


def prepare(v, folder):
    module = verify_tree(v, folder)
    setup = official(v)
    require(shutil.disk_usage(APP.parent).free > 9 * 1024**3, "insufficient disk space")
    with tempfile.TemporaryDirectory(dir=APP.parent, prefix=".t3-extract-") as scratch:
        temp = Path(scratch)
        run(SEVEN, "e", "-y", "-o" + str(temp), setup, "$PLUGINSDIR/app-64.7z", timeout=180)
        desk = temp / "desktop"
        run(SEVEN, "x", "-y", "-o" + str(desk), temp / "app-64.7z", timeout=240)
        signed(desk / EXE, v)
        asar = desk / "resources/app.asar"
        stock = asar.read_bytes()
        patched = adapter.build(stock, module)
        asar.write_bytes(patched)
        require(asar.read_bytes() == patched and appversion(desk) == v, "desktop package check")
        for name in ["resources/server.asar", "resources/app-update.yml", "icudtl.dat"]:
            require((desk / name).is_file(), "missing desktop resources")
        uninstall = "Uninstall T3 Code (Beta).exe"
        shutil.copy2(APP / uninstall, desk / uninstall)
        backup = STAGE / ("official-" + v + "-" + hashlib.sha256(stock).hexdigest()[:12] + ".asar")
        if not backup.exists():
            backup.write_bytes(stock)
        require(backup.read_bytes() == stock, "stock backup")
        ready = APP.parent / (".t3-ready-" + v + "-" + os.urandom(5).hex())
        desk.rename(ready)
        return ready


def promote(v):
    src, dst = incoming(v), VERSIONS / v
    if not src.is_dir():
        verify_tree(v, dst)
        return
    verify_tree(v, src)
    if dst.exists():
        require(
            not dst.is_symlink() and not dst.is_junction() and dst.is_dir(),
            "unexpected runtime location",
        )
        if (dst / ".jira-digest").exists():
            verify_tree(v, dst)
            return
        # Never replace a selected runtime. Preserve the unused official prefetch separately.
        require(
            state()["activeVersion"] != v
            and runtime()["serverVersion"] != v
            and (state().get("update") or {}).get("status") != "pending"
            and (dst / ".install-complete").read_text().strip() == v,
            "candidate already active or in use",
        )
        slot = STAGE / ("upstream-" + v + "-" + os.urandom(5).hex())
        dst.rename(slot)
        try:
            src.rename(dst)
        except Exception:
            if not dst.exists():
                slot.rename(dst)
            raise
    else:
        src.rename(dst)


def launch():
    ps(
        r"""Start-Process -FilePath "$env:LOCALAPPDATA\Programs\t3code\T3 Code (Beta).exe" -WindowStyle Hidden"""
    )


def close_desktop(pid):
    # Close only the main window selected earlier, never the backend, terminals or other tools.
    require(int(pid) > 0, "desktop pid")
    ps(
        "$p=Get-Process -Id "
        + str(int(pid))
        + r"""
if($p.Path -ne "$env:LOCALAPPDATA\Programs\t3code\T3 Code (Beta).exe" -or !$p.MainWindowHandle){throw 'not main window'}
if(!$p.CloseMainWindow() -or !$p.WaitForExit(30000)){throw 'desktop declined graceful close'}"""
    )
    for _ in range(20):
        if not adapter.running():
            return
        time.sleep(0.5)
    raise Hold("desktop still in use")


def await_ready(fn, seconds):
    deadline = time.monotonic() + seconds
    while True:
        try:
            return fn()
        except Exception:
            if time.monotonic() >= deadline:
                raise
            time.sleep(4)


def desktop_health(v):
    require(appversion(APP) == v, "unexpected desktop version")
    p = processes()
    require(
        p["desktop"] == 1 and Path(p["app"]) == APP / EXE and 16769 in p["ports"],
        "waiting for forwarding",
    )
    verify_orca()


def healthy(v):
    d = server_health(v)
    require((state().get("update") or {}).get("status") in (None, "committed"), "not committed")
    require(not runtime().get("connectTunnel", {}).get("unreachable", False), "connect offline")
    return d


def step(t, phase):
    t["phase"] = phase
    save(JOURNAL, t)
    log.info("%s -> %s %s", t["old"], t["new"], phase)


def swap(t):
    ready = Path(t["ready"])
    prior = Path(t["prior"])
    require(
        ready.parent == APP.parent
        and ready.name.startswith(".t3-ready-")
        and prior.parent == APP.parent
        and prior.name.startswith(".t3-prior-"),
        "unexpected swap paths",
    )
    step(t, "swapping")
    APP.rename(prior)
    try:
        ready.rename(APP)
    except Exception:
        prior.rename(APP)
        raise
    step(t, "desktop")


def unswap(t):
    prior = Path(t["prior"])
    require(prior.parent == APP.parent and prior.name.startswith(".t3-prior-"), "unexpected backup")
    if not prior.is_dir():
        return
    require(appversion(prior) == t["desk"], "previous desktop mismatch")
    if APP.exists():
        failed = APP.parent / (".t3-failed-" + t["new"] + "-" + os.urandom(5).hex())
        APP.rename(failed)
    prior.rename(APP)


def finish(t, ok, reason):
    status = "verified" if ok else "rolled-back"
    save(ROOT / "last-result.json", dict(**t, result=status, finished=stamp(), reason=reason))
    if not ok:
        save(ROOT / "quarantine.json", dict(version=t["new"], reason=reason, time=stamp()))
    JOURNAL.unlink()
    save(
        PROBE,
        {
            "active": t["new"] if ok else t["old"],
            "candidate": None if ok else t["new"],
            "checkedAt": stamp(),
            "next": time.time() + 21600,
        },
    )
    return record(status, t["new"], reason)


def rollback(t, reason):
    old, v = t["old"], t["new"]
    phase = t["phase"]
    if phase in ("handoff", "commit") and (state().get("update") or {}).get("status") == "pending":
        raise Hold("native launcher restoring or committing; recheck")
    # T3 owns the live SQLite backup and any rollback before commit. Do not restore old data over new work.
    if state()["activeVersion"] == v:
        if phase in ("handoff", "commit"):
            try:
                healthy(v)
                desktop_health(v)
                return finish(t, True, "post-check recovered")
            except Exception:
                pass
        if idle_seconds() < IDLE:
            raise Hold("recovery deferred while active")
        busy_db()
        check_agents()
        preflight(old, v)
        # Reinstall only when the old binary accepts this database; no manual database replacement.
        try:
            server_up = runtime()["serverVersion"] == v
        except FileNotFoundError:
            server_up = False
        if server_up and int(runtime()["pid"]) in json.loads(
            ps(
                "@(Get-Process -Name t3 -ErrorAction SilentlyContinue|ForEach-Object Id)|ConvertTo-Json -AsArray -Compress"
            )
            or "[]"
        ):
            check_local(v, True)
        busy_db()
        if idle_seconds() < IDLE:
            raise Hold("recovery deferred while active")
        step(t, "reverting-backend")
        run(
            VERSIONS / old / "t3.exe",
            "service",
            "install",
            "--base-dir",
            HOME,
            "--allow-downgrade",
            timeout=200,
        )
    require(state()["activeVersion"] == old, "service transition in progress")
    await_ready(lambda: server_health(old), 80)
    prior = Path(t["prior"])
    if prior.exists() and adapter.running():
        p = processes()
        if not p["desktop"] or p["busy"] or idle_seconds() < IDLE:
            raise Hold("safe rollback waiting for idle")
        busy_db()
        if p["ports"] and set(p["ports"]) != {16769}:
            raise Hold("extra desktop connections")
        if 16769 in p["ports"]:
            try:
                check_agents()
            except Hold:
                raise
            except Exception:
                # A failed tunnel must not permanently prevent restoring the previous one.
                if "T3 route unavailable" not in reason:
                    raise Hold("Orca status unknown")
        close_desktop(p["pid"])
    unswap(t)
    if t["wasOpen"] and not adapter.running():
        launch()
    if t["wasOpen"]:
        await_ready(lambda: desktop_health(t["desk"]), 90)
    if phase == "paused":
        JOURNAL.unlink()
        return record("deferred", v, "session became active; desktop restored")
    return finish(t, False, reason)


def checks(old):
    if idle_seconds() < IDLE:
        raise Hold("Windows active")
    busy_db()
    healthy(old)
    check_agents()
    return check_local(old, True)


def candidate(v):
    return incoming(v) if incoming(v).is_dir() else VERSIONS / v


def validate_plan(old, v):
    require(version(v) > version(old), "not a newer release")
    require(version(appversion(APP)) <= version(v), "desktop already newer")
    require(
        (SERVICE / "bridge.json").is_file() and (PROFILE / "fixed-forward.json").is_file(),
        "no forwarding configuration",
    )
    if (ROOT / "quarantine.json").exists() and read(ROOT / "quarantine.json")["version"] == v:
        raise Hold("quarantined after failed verification")


def verify_before_upgrade(desktop_open):
    # The dedicated peer works even with the desktop closed. An existing remote
    # outage must not quarantine a healthy new desktop build.
    if not desktop_open:
        import bridge

        if not bridge.independent(read(SERVICE / "bridge.json"), SERVICE):
            return
    try:
        verify_orca()
    except Exception as exc:
        raise Hold("remote Orca primary unavailable before upgrade") from exc


def deploy(old, v):
    validate_plan(old, v)
    initial = checks(old)
    verify_before_upgrade(initial)
    ready = prepare(v, candidate(v))
    try:
        if check_local(old, True) != initial:
            raise Hold("desktop session changed")
        promote(v)
        preflight(v, old)
        require(rpc(v).get("method") == "boot-service", "server refused preflight")
        verify_tree(v, VERSIONS / v)
        if checks(old) != initial:
            raise Hold("desktop session changed")
        t = dict(
            old=old,
            new=v,
            desk=appversion(APP),
            ready=str(ready),
            wasOpen=bool(initial),
            prior=str(APP.parent / (".t3-prior-" + old + "-" + os.urandom(5).hex())),
            started=stamp(),
        )
        step(t, "closing")
        try:
            if initial:
                close_desktop(initial)
            if check_local(old, True):
                raise Hold("desktop reopened")
            swap(t)
            launch()
            await_ready(lambda: desktop_health(v), 115)
            # Re-check all queues after the desktop restarted, including work submitted remotely.
            if not checks(old):
                raise Hold("desktop closed during verification")
            step(t, "handoff")
            try:
                reply = rpc(v, True)
                if reply.get("deferred"):
                    step(t, "paused")
                    raise Hold("work resumed before handoff")
                require(reply.get("updateId") and reply.get("targetVersion") == v, "missing handoff")
            except Hold:
                raise
            except Exception as exc:
                log.warning("handoff acknowledgement %s; checking native state", why(exc))
            await_ready(lambda: healthy(v), 180)
            step(t, "commit")
            await_ready(lambda: desktop_health(v), 90)
            if not initial:
                try:
                    pid = checks(v)
                    if pid:
                        close_desktop(pid)
                except Exception:
                    log.info("desktop left open for active session")
            return finish(t, True, "server, desktop and remote Orca verified")
        except Exception as exc:
            if not JOURNAL.exists():
                raise
            if t["phase"] == "paused":
                raise
            if isinstance(exc, Hold) and t["phase"] in ("closing", "desktop"):
                if t["phase"] == "closing":
                    if initial and not adapter.running():
                        launch()
                    JOURNAL.unlink()
                else:
                    step(t, "paused")
                raise
            log.warning("verification failed: %s", why(exc))
            return rollback(t, why(exc))
    finally:
        if (
            ready.exists()
            and not JOURNAL.exists()
            and ready.parent == APP.parent
            and ready.name.startswith(".t3-ready-")
        ):
            shutil.rmtree(ready)


def maintenance(force=False):
    if JOURNAL.exists():
        t = read(JOURNAL)
        version(t["old"])
        version(t["new"])
        return rollback(t, "interrupted at " + t["phase"])
    old = state()["activeVersion"]
    version(old)
    if (ROOT / "pause").exists():
        raise Hold("paused by owner")
    if not (VERSIONS / old / ".jira-digest").exists():
        raise Hold("unrecognized active build")
    if runtime()["serverVersion"] != old:
        raise Hold("service change pending")
    p = read(PROBE) if PROBE.exists() else {}
    if force or p.get("active") != old or time.time() >= p.get("next", 0):
        result = get_fork(old)
        p = {"active": old, "candidate": result, "checkedAt": stamp(), "next": time.time() + 6 * 3600}
        save(PROBE, p)
    v = p["candidate"]
    if not v:
        return record("current", old)
    try:
        return deploy(old, v)
    except Hold as exc:
        return record("deferred", v, why(exc))


def run_once(force=False):
    with (ROOT / "worker.lock").open("a+b") as f:
        f.seek(0)
        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return {"status": "busy"}
        try:
            return maintenance(force)
        except Exception as exc:
            reason = why(exc)
            if JOURNAL.exists():
                return record("recovery-pending", read(JOURNAL)["new"], reason)
            if isinstance(exc, Hold):
                return record("deferred", "", reason)
            log.error(
                "check failed: %s at %s",
                reason,
                ",".join(
                    str(x.lineno)
                    for x in __import__("traceback").extract_tb(exc.__traceback__)
                    if x.filename == __file__
                ),
            )
            return record("retry", "", "check failed: " + reason)


if __name__ == "__main__" and sys.argv[1:] == ["--guard"]:
    if idle_seconds() < IDLE or (ROOT / "pause").exists():
        sys.exit(24)
    busy_db()
    p = processes()
    if p["busy"] or p["desktop"] != 1 or set(p["ports"]) != {16769} or idle_seconds() < IDLE:
        sys.exit(24)
    busy_db()
    sys.exit(0)
if __name__ == "__main__":
    handler = logging.handlers.RotatingFileHandler(
        ROOT / "maintenance.log", maxBytes=524288, backupCount=3, encoding="utf8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    parser = argparse.ArgumentParser()
    parser.add_argument("--check-now", action="store_true")
    opts = parser.parse_args()
    result = run_once(opts.check_now)
    if sys.stdout:
        print(json.dumps(result))
    if result["status"] in ("retry", "recovery-pending"):
        sys.exit(1)
