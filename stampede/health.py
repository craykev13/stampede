"""Turns a status snapshot into a short list of problems, worst first."""

from __future__ import annotations

ORDER = {"bad": 0, "warn": 1, "ok": 2}


def evaluate(st: dict, th: dict, now: float | None = None) -> list[dict]:
    out: list[dict] = []
    maint = st.get("maintenance")
    now = now or st.get("ts") or 0

    def add(level, area, text):
        # In maintenance mode the share being gone and Nextcloud being stopped are on purpose.
        # Only those are hidden: the LinkStation itself not answering still shows.
        if maint and (area == "nextcloud" or (area == "nas" and text.startswith("NAS share"))):
            return
        out.append({"level": level, "area": area, "text": text})

    if maint:
        hours = max(0.0, (now - maint.get("since", now)) / 3600)
        kind = "before an upgrade" if maint.get("mode") == "upgrade" else "after an emergency detach"
        if hours >= th.get("maintenance_nag_hours", 3.0):
            add("warn", "maintenance",
                f"Maintenance mode has been on for {hours:.0f} h ({kind}). Bring it back online?")
        else:
            add("warn", "maintenance", f"Maintenance mode ({kind}): share unmounted"
                + (", Nextcloud stopped" if maint.get("mode") == "upgrade" else ""))

    nas = st.get("nas") or {}
    state = nas.get("state")
    if state == "stale":
        add("bad", "nas", "NAS share is stuck (mounted, but not answering)")
    elif state == "not mounted":
        add("bad", "nas", "NAS share is not mounted")
    if nas.get("reachable") is False:
        add("bad", "nas", f"LinkStation at {nas.get('host')} isn't answering")
    elif nas.get("reachable") and nas.get("smb_open") is False:
        add("warn", "nas", "LinkStation answers, but file sharing (SMB) is closed")
    elif nas.get("ping_ms") is not None and nas["ping_ms"] >= th["nas_ping_warn_ms"]:
        add("warn", "nas", f"NAS is slow to answer ({nas['ping_ms']:.0f} ms)")

    nc = st.get("nextcloud") or {}
    cstate = (nc.get("container") or {}).get("state")
    http = nc.get("http") or {}
    if nc.get("error"):
        add("bad", "nextcloud", f"Can't check Nextcloud: {nc['error']}")
    elif cstate and cstate != "running":
        add("bad", "nextcloud", f"Nextcloud container is {cstate}")
    elif cstate == "running" and not http.get("answering"):
        add("bad", "nextcloud", "Nextcloud container is running but the web page isn't answering")
    if http.get("maintenance"):
        add("warn", "nextcloud", "Nextcloud is in maintenance mode")
    upd = nc.get("updates") or {}
    if upd.get("server"):
        add("warn", "nextcloud", f"Nextcloud {upd['server']} is available")

    pi = st.get("pi") or {}
    temp = pi.get("temp")
    if temp is not None:
        if temp >= th["temp_bad"]:
            add("bad", "pi", f"CPU is hot ({temp:.0f}°C)")
        elif temp >= th["temp_warn"]:
            add("warn", "pi", f"CPU is warm ({temp:.0f}°C)")
    for key, name in (("disk", "SSD"), ("mem", "Memory")):
        pct = (pi.get(key) or {}).get("percent")
        if pct is None:
            continue
        if pct >= th[f"{key}_bad"]:
            add("bad", "pi", f"{name} is {pct:.0f}% full")
        elif pct >= th[f"{key}_warn"]:
            add("warn", "pi", f"{name} is {pct:.0f}% full")
    thr = pi.get("throttled") or {}
    if thr.get("value") is not None:
        if thr["value"] & 0x1:
            add("bad", "power", "Power supply voltage is too low right now")
        elif thr["value"] & 0x10000:
            add("warn", "power", "Power dipped too low at some point since boot")

    net = st.get("network") or {}
    wifi = net.get("wifi")
    if net.get("kind") == "wifi" and wifi is not None:
        if not wifi.get("connected"):
            add("bad", "network", "WiFi is disconnected")
        else:
            dbm = wifi.get("signal_dbm")
            if dbm is not None and dbm <= th["wifi_bad_dbm"]:
                add("bad", "network", f"WiFi signal is very weak ({dbm:.0f} dBm)")
            elif dbm is not None and dbm <= th["wifi_warn_dbm"]:
                add("warn", "network", f"WiFi signal is weak ({dbm:.0f} dBm)")
    ts = (net.get("tailscale") or {}).get("state")
    if ts and ts not in ("connected", "not installed"):
        add("warn", "network", f"Tailscale is {ts}, so remote access won't work")

    boot = st.get("boot") or {}
    # Only nag for the first day after a power cut; the Boot card keeps the full count.
    if boot.get("last_boot_clean") is False and (pi.get("uptime") or 0) < 86400:
        add("warn", "power", "Last restart was a power cut, not a clean shutdown")

    out.sort(key=lambda p: ORDER[p["level"]])
    return out


def overall(problems: list[dict]) -> str:
    return problems[0]["level"] if problems else "ok"
