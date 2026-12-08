#!/usr/bin/env python3
"""NVIDIA Panel: a local control panel for NVIDIA graphics on Linux Mint.

Starts a small web server on 127.0.0.1 and opens it in the browser.
Reading needs no special rights. Changes to system files go through
helper.py with pkexec, which asks for your password every time.

  panel.py                 start (or reopen) the panel
  panel.py --apply-session apply saved per-login settings (used at login)
  panel.py --status        print the status JSON and exit (debugging)
"""
import glob
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
HELPER = os.path.join(HERE, "helper.py")
CFG_DIR = os.path.expanduser("~/.config/nvidia-panel")
SESSION_FILE = os.path.join(CFG_DIR, "session.json")
RUN_FILE = os.path.join(CFG_DIR, "run.json")
AUTOSTART = os.path.expanduser("~/.config/autostart/nvidia-panel-session.desktop")
BACKUP_ROOT = "/var/backups/nvidia-panel"
IDLE_EXIT = 90  # seconds without any request (tab closed) before the server quits

os.environ.setdefault("DISPLAY", ":0")


# ---------------------------------------------------------------- helpers

def run(argv, timeout=10):
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, str(e)


def out(argv, timeout=10):
    rc, o = run(argv, timeout)
    return o.strip() if rc == 0 else ""


def read(path, default=""):
    try:
        with open(path, errors="replace") as f:
            return f.read()
    except OSError:
        return default


def have(cmd):
    return any(os.access(os.path.join(d, cmd), os.X_OK) for d in os.environ.get("PATH", "").split(":"))


def num(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


class Cache:
    """Remembers slow command output for a while."""

    def __init__(self):
        self.d = {}
        self.lock = threading.Lock()

    def get(self, key, ttl, fn):
        with self.lock:
            hit = self.d.get(key)
            if hit and time.time() - hit[0] < ttl:
                return hit[1]
        val = fn()
        with self.lock:
            self.d[key] = (time.time(), val)
        return val

    def drop(self):
        with self.lock:
            self.d.clear()


CACHE = Cache()


# ---------------------------------------------------------------- live data

SMI_FIELDS = ["name", "driver_version", "pstate", "temperature.gpu", "power.draw", "enforced.power.limit",
              "power.max_limit", "utilization.gpu", "memory.used", "memory.total", "clocks.gr",
              "clocks.max.gr", "clocks.mem", "persistence_mode", "pcie.link.gen.current", "pcie.link.gen.max",
              "pcie.link.width.current", "clocks_event_reasons.active", "pci.device_id"]

EVENT_REASONS = [(0x1, "idle"), (0x2, "app clocks"), (0x4, "power cap"), (0x8, "hw slowdown"),
                 (0x20, "sw thermal"), (0x40, "hw thermal"), (0x80, "power brake"), (0x100, "display clock")]


def live():
    rc, o = run(["nvidia-smi", "--query-gpu=" + ",".join(SMI_FIELDS), "--format=csv,noheader,nounits"], 5)
    if rc != 0:
        return {"ok": False, "error": o.strip()[:300] or "nvidia-smi failed"}
    v = [x.strip() for x in o.strip().splitlines()[0].split(",")]
    d = dict(zip(SMI_FIELDS, v))
    try:
        reasons = int(d.get("clocks_event_reasons.active", "0"), 16)
    except ValueError:
        reasons = 0
    ac = None
    for ps in glob.glob("/sys/class/power_supply/*"):
        if read(ps + "/type").strip() == "Mains":
            ac = read(ps + "/online").strip() == "1"
    bat = None
    for ps in glob.glob("/sys/class/power_supply/BAT*"):
        bat = num(read(ps + "/capacity").strip())
    return {
        "ok": True, "name": d["name"], "driver": d["driver_version"], "pstate": d["pstate"],
        "temp": num(d["temperature.gpu"]), "power": num(d["power.draw"]),
        "power_limit": num(d["enforced.power.limit"]), "power_max": num(d["power.max_limit"]),
        "util": num(d["utilization.gpu"]), "mem_used": num(d["memory.used"]), "mem_total": num(d["memory.total"]),
        "clock": num(d["clocks.gr"]), "clock_max": num(d["clocks.max.gr"]), "mem_clock": num(d["clocks.mem"]),
        "persistence": d["persistence_mode"] == "Enabled",
        "pcie": f"Gen {d['pcie.link.gen.current']} (max {d['pcie.link.gen.max']}) x{d['pcie.link.width.current']}",
        "limits": [n for bit, n in EVENT_REASONS if reasons & bit],
        "ac": ac, "battery": bat, "t": time.time(),
    }


# ---------------------------------------------------------------- displays

def split_top(s, sep=","):
    """Split on sep, ignoring separators inside {...}."""
    parts, depth, cur = [], 0, ""
    for ch in s:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        if ch == sep and depth == 0:
            parts.append(cur.strip())
            cur = ""
        else:
            cur += ch
    if cur.strip():
        parts.append(cur.strip())
    return parts


def current_metamode():
    o = out(["nvidia-settings", "-q", "CurrentMetaMode", "-t"], 5)
    return o.split("::", 1)[1].strip() if "::" in o else o


def dpy_names():
    """RandR name (DP-4) -> {'dpy': 'DPY-5', 'dfp': 'DFP-5'}"""
    o = out(["nvidia-settings", "-q", "dpys"], 5)
    res, cur = {}, None
    for line in o.splitlines():
        m = re.search(r"\[dpy:\d+\] \(([^)]+)\)", line)
        if m:
            cur = res.setdefault(m.group(1), {})
            continue
        t = line.strip()
        if cur is not None and re.match(r"^(DPY|DFP|CRT)-\d+$", t):
            cur["dpy" if t.startswith("DPY") else "dfp"] = t
    return res


def edp_sysfs():
    for p in sorted(glob.glob("/sys/class/drm/card*-eDP-*")):
        try:
            data = open(p + "/edid", "rb").read()
        except OSError:
            data = b""
        return {"path": p + "/edid", "status": read(p + "/status").strip(), "edid": data.hex()}
    return None


def displays():
    o = out(["xrandr", "--verbose"], 6)
    names = dpy_names()
    edp = edp_sysfs()
    outs, cur = [], None
    edid_buf, in_edid = "", False
    for line in o.splitlines():
        m = re.match(r"^(\S+) (connected|disconnected)( primary)? ?(\d+x\d+\+\d+\+\d+)?", line)
        if m:
            if cur is not None:
                cur["edid"] = edid_buf
            cur = {"name": m.group(1), "connected": m.group(2) == "connected", "primary": bool(m.group(3)),
                   "geometry": m.group(4), "modes": [], "current": None, "rate": None}
            outs.append(cur)
            edid_buf, in_edid = "", False
            continue
        if cur is None:
            continue
        if line.strip() == "EDID:":
            in_edid = True
            continue
        if in_edid:
            if re.match(r"^\t\t[0-9a-f]{32}$", line):
                edid_buf += line.strip()
                continue
            in_edid = False
        m = re.match(r"^\s+(\d+x\d+)\s+\(0x[0-9a-f]+\)\s+([\d.]+)MHz(.*)$", line)
        if m:
            mode = {"res": m.group(1), "current": "*current" in m.group(3), "preferred": "+preferred" in m.group(3)}
            cur["modes"].append(mode)
            cur["_last"] = mode
            continue
        m = re.match(r"^\s+v:.*clock\s+([\d.]+)Hz", line)
        if m and cur.get("_last") is not None:
            cur["_last"]["rate"] = round(float(m.group(1)), 2)
            if cur["_last"]["current"]:
                cur["current"], cur["rate"] = cur["_last"]["res"], round(float(m.group(1)), 2)
    if cur is not None:
        cur["edid"] = edid_buf
    meta = current_metamode()
    segs = split_top(meta)
    res = []
    for d in outs:
        d.pop("_last", None)
        n = names.get(d["name"], {})
        d["dpy"], d["dfp"] = n.get("dpy"), n.get("dfp")
        d["internal"] = bool(edp and d["edid"] and d["edid"] == edp["edid"])
        d["kind"] = "HDMI" if d["name"].startswith("HDMI") else ("Laptop screen" if d["internal"] else "DisplayPort / USB-C")
        rates = sorted({m["rate"] for m in d["modes"] if m["res"] == d["current"] and m.get("rate")})
        d["rates"] = [int(round(r)) for r in rates]
        seg = next((s for s in segs if d["dpy"] and s.startswith(d["dpy"] + ":")), "")
        d["metamode"] = seg
        d["fcp"] = bool(re.search(r"Force(Full)?CompositionPipeline=On", seg))
        d["scaled"] = "ViewPortIn" in seg or "Transform" in seg
        d["has_edid"] = bool(d["edid"])
        d.pop("edid", None)
        d["modes"] = sorted({m["res"] for m in d["modes"]}, key=lambda r: -int(r.split("x")[0]) * int(r.split("x")[1]))[:12]
        res.append(d)
    return {"outputs": res, "metamode": meta, "edp": {k: v for k, v in (edp or {}).items() if k != "edid"}}


def set_metamode(fn):
    meta = current_metamode()
    segs = split_top(meta)
    new = [fn(s) for s in segs]
    if new == segs:
        return True, "No change"
    rc, o = run(["nvidia-settings", "--assign", "CurrentMetaMode=" + ", ".join(new)], 15)
    ok = rc == 0 and "ERROR" not in o
    return ok, o.strip()[-500:]


def seg_set_fcp(seg, on):
    seg = re.sub(r",?\s*Force(Full)?CompositionPipeline=(On|Off)", "", seg)
    seg = seg.replace("{, ", "{").replace("{}", "").rstrip()
    if on:
        if "{" in seg:
            seg = seg.rstrip("}").rstrip() + ", ForceCompositionPipeline=On}"
        else:
            seg += " {ForceCompositionPipeline=On}"
    return seg.replace("{, ", "{")


def seg_set_rate(seg, rate):
    return re.sub(r"(\d+x\d+)(_\d+(\.\d+)?)?(?= )", lambda m: f"{m.group(1)}_{rate}", seg, count=1)


def a_fcp(args):
    on = bool(args.get("on"))
    target = args.get("dpy")
    ok, msg = set_metamode(lambda s: seg_set_fcp(s, on) if (not target or s.startswith(target + ":")) else s)
    return {"ok": ok, "message": msg}


def a_refresh(args):
    dpy, rate = args.get("dpy") or "", int(args.get("rate", 0))
    output, res = args.get("output", ""), args.get("res", "")
    if not 20 <= rate <= 600:
        return {"ok": False, "message": "bad arguments"}
    if re.match(r"^DPY-\d+$", dpy):
        ok, msg = set_metamode(lambda s: seg_set_rate(s, rate) if s.startswith(dpy + ":") else s)
        return {"ok": ok, "message": msg}
    # screen not driven by the NVIDIA X screen (e.g. laptop panel on Intel in hybrid mode)
    if not re.match(r"^[A-Za-z]+-[0-9-]+$", output) or not re.match(r"^\d+x\d+$", res):
        return {"ok": False, "message": "bad arguments"}
    rc, o = run(["xrandr", "--output", output, "--mode", res, "--rate", str(rate)], 10)
    return {"ok": rc == 0, "message": o.strip()[-300:]}


# ---------------------------------------------------------------- user-level settings

def powermizer():
    v = out(["nvidia-settings", "-q", "[gpu:0]/GPUPowerMizerMode", "-t"], 5)
    return int(v) if v.isdigit() else None


def a_powermizer(args):
    mode = int(args.get("mode", -1))
    if mode not in (0, 1, 2):
        return {"ok": False, "message": "bad mode"}
    rc, o = run(["nvidia-settings", "-a", f"[gpu:0]/GPUPowerMizerMode={mode}"], 8)
    return {"ok": rc == 0 and "ERROR" not in o, "message": o.strip()[-300:]}


def power_profile():
    if not have("powerprofilesctl"):
        return None, []
    cur = out(["powerprofilesctl", "get"], 4)
    choices = re.findall(r"^[* ] (\S+):$", run(["powerprofilesctl", "list"], 4)[1], re.M)
    return cur, choices


def a_power_profile(args):
    prof = args.get("profile")
    _, choices = power_profile()
    if prof not in choices:
        return {"ok": False, "message": "not available"}
    rc, o = run(["powerprofilesctl", "set", prof], 6)
    return {"ok": rc == 0, "message": o.strip()}


def is_cinnamon():
    return "cinnamon" in os.environ.get("XDG_CURRENT_DESKTOP", "").lower()


def unredirect():
    if not is_cinnamon():
        return None
    return out(["gsettings", "get", "org.cinnamon.muffin", "unredirect-fullscreen-windows"], 4) == "true"


def a_unredirect(args):
    rc, o = run(["gsettings", "set", "org.cinnamon.muffin", "unredirect-fullscreen-windows",
                 "true" if args.get("on") else "false"], 4)
    return {"ok": rc == 0, "message": o.strip()}


def session_cfg():
    try:
        return json.loads(read(SESSION_FILE, "{}") or "{}")
    except ValueError:
        return {}


def save_session_snapshot():
    """Store the current per-login settings so they come back after logging in."""
    d = displays()
    cfg = {"keep": True, "powermizer": powermizer(),
           "outputs": {o["name"]: {"rate": int(round(o["rate"])) if o["rate"] else None, "fcp": o["fcp"]}
                       for o in d["outputs"] if o["connected"]}}
    os.makedirs(CFG_DIR, exist_ok=True)
    with open(SESSION_FILE, "w") as f:
        json.dump(cfg, f, indent=1)
    return cfg


def a_keep(args):
    if args.get("on"):
        cfg = save_session_snapshot()
        os.makedirs(os.path.dirname(AUTOSTART), exist_ok=True)
        with open(AUTOSTART, "w") as f:
            f.write("[Desktop Entry]\nType=Application\nName=NVIDIA Panel (apply settings)\n"
                    f"Exec=/usr/bin/python3 {os.path.join(HERE, 'panel.py')} --apply-session\n"
                    "X-GNOME-Autostart-enabled=true\nX-GNOME-Autostart-Delay=8\nNoDisplay=true\n")
        return {"ok": True, "message": "Saved: " + json.dumps(cfg)}
    for f in (AUTOSTART, SESSION_FILE):
        if os.path.exists(f):
            os.remove(f)
    return {"ok": True, "message": "Settings will no longer be re-applied at login"}


def apply_session():
    cfg = session_cfg()
    if not cfg.get("keep"):
        return
    if cfg.get("powermizer") in (0, 1, 2):
        a_powermizer({"mode": cfg["powermizer"]})
    names = dpy_names()
    want = {names[n]["dpy"]: v for n, v in (cfg.get("outputs") or {}).items() if names.get(n, {}).get("dpy")}

    def fn(seg):
        for dpy, v in want.items():
            if seg.startswith(dpy + ":"):
                if v.get("rate"):
                    seg = seg_set_rate(seg, int(v["rate"]))
                seg = seg_set_fcp(seg, bool(v.get("fcp")))
        return seg
    set_metamode(fn)


def a_open(args):
    app = args.get("app")
    cmds = {"nvidia-settings": ["nvidia-settings"], "driver-manager": ["mintdrivers"],
            "display-settings": ["cinnamon-settings", "display"]}
    if app not in cmds or not have(cmds[app][0]):
        return {"ok": False, "message": "not installed"}
    subprocess.Popen(cmds[app], start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return {"ok": True, "message": f"Opened {app}"}


def a_reboot(args):
    rc, o = run(["systemctl", "reboot"], 10)
    return {"ok": rc == 0, "message": o.strip()}


USER_ACTIONS = {"fcp": a_fcp, "refresh": a_refresh, "powermizer": a_powermizer, "power_profile": a_power_profile,
                "unredirect": a_unredirect, "keep": a_keep, "open": a_open, "reboot": a_reboot}


# ---------------------------------------------------------------- platform

def platform():
    """What machine this is, and whether the panel is built for it (Lenovo + Intel CPU + NVIDIA)."""
    dmi = lambda f: read(f"/sys/class/dmi/id/{f}").strip()
    vendor, model = dmi("sys_vendor"), dmi("product_version") or dmi("product_name")
    cpu = (re.search(r"^vendor_id\s*:\s*(\S+)", read("/proc/cpuinfo"), re.M) or [None, ""])[1]
    lspci = out(["lspci", "-n"], 5)
    has_nv = bool(re.search(r" 03(00|02|80): 10de:", lspci))
    lenovo = vendor.upper() == "LENOVO"
    gaming = bool(re.search(r"Legion|LOQ|IdeaPad Gaming", model, re.I))
    reasons = []
    if not lenovo:
        reasons.append(f"made for Lenovo laptops (this is {vendor or 'unknown'})")
    if cpu != "GenuineIntel":
        reasons.append("made for Intel processors (this CPU is " + (cpu or "unknown") + ")")
    if not has_nv:
        reasons.append("no NVIDIA graphics card found")
    return {"vendor": vendor, "model": model, "cpu": cpu, "lenovo": lenovo, "gaming": gaming,
            "thinkpad": "thinkpad" in model.lower(), "supported": not reasons, "reasons": reasons}


# ---------------------------------------------------------------- system state

def pkg_status():
    o = out(["dpkg-query", "-W", "-f=${db:Status-Abbrev}\t${Package}:${Architecture}\t${Version}\n"], 15)
    d = {}
    for line in o.splitlines():
        parts = line.split("\t")
        if len(parts) == 3:
            st, name, ver = parts
            d[name] = (st.strip(), ver)
    return d


def installed(pk, name):
    for key in (name, name + ":amd64", name + ":all"):
        if key in pk and pk[key][0].startswith("ii"):
            return pk[key][1]
    return None


def configured_cmdline():
    o = out(["bash", "-c", 'source /etc/default/grub >/dev/null 2>&1; for f in /etc/default/grub.d/*.cfg; '
             'do . "$f" >/dev/null 2>&1; done; echo "$GRUB_CMDLINE_LINUX_DEFAULT"'], 5)
    return o.split()


def modprobe_options():
    vals = {}
    for line in out(["modprobe", "-c"], 8).splitlines():
        m = re.match(r"^options (nvidia|nvidia_drm|nvidia-drm) (.*)$", line)
        if m:
            mod = m.group(1).replace("-", "_")
            for kv in m.group(2).split():
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    vals[f"{mod}.{k}"] = v
    return vals


def nv_params():
    d = {}
    for line in read("/proc/driver/nvidia/params").splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            d[k.strip()] = v.strip().strip('"')
    return d


def norm_int(v):
    try:
        return int(str(v), 0)
    except (TypeError, ValueError):
        return None


def kernels():
    running = os.uname().release
    res = []
    for img in glob.glob("/boot/vmlinuz-*"):
        v = img.split("vmlinuz-", 1)[1]
        if not os.path.isdir(f"/lib/modules/{v}"):
            continue
        has = bool(glob.glob(f"/lib/modules/{v}/**/nvidia.ko*", recursive=True))
        res.append({"version": v, "nvidia": has, "running": v == running})

    def key(k):
        return [int(x) if x.isdigit() else x for x in re.split(r"[.-]", k["version"])]
    return sorted(res, key=key, reverse=True)


def available_drivers():
    o = out(["ubuntu-drivers", "list"], 30)
    names = sorted({m for m in re.findall(r"^(nvidia-driver-\d+(?:-open)?)\b", o, re.M)},
                   key=lambda n: (int(re.search(r"\d+", n).group()), n.endswith("-open")), reverse=True)
    return names


def xorg_edid_report():
    rep = []
    for path, label in (("/var/log/Xorg.0.log", "this boot"), ("/var/log/Xorg.0.log.old", "previous boot")):
        t = read(path)
        if not t:
            continue
        rep.append({"boot": label, "missing_edid": len(re.findall(r"does not have an EDID", t)),
                    "custom_edid": "CustomEDID" in t,
                    "when": time.strftime("%d %b %H:%M", time.localtime(os.path.getmtime(path)))})
    return rep


def xid_errors():
    res = {}
    for b, label in (("0", "this boot"), ("-1", "previous boot")):
        o = out(["journalctl", "-k", "-b", b, "-q", "--no-pager", "-g", "NVRM: Xid"], 10)
        lines = [l for l in o.splitlines() if "Xid" in l]
        res[label] = {"count": len(lines), "last": lines[-3:]}
    return res


def history():
    items = []
    for man in sorted(glob.glob(os.path.join(BACKUP_ROOT, "*", "manifest.json")), reverse=True)[:30]:
        try:
            m = json.loads(read(man))
        except ValueError:
            continue
        items.append({"id": m["id"], "action": m["action"], "time": m["time"], "steps": m.get("steps", []),
                      "undone": os.path.basename(os.path.dirname(man)).startswith("undone-")})
    return items


def unit_state(name):
    en = out(["systemctl", "is-enabled", name], 4) or "not-found"
    act = out(["systemctl", "is-active", name], 4) or "inactive"
    if "No such file" in en or en == "":
        en = "not-found"
    return {"enabled": en, "active": act}


def status():
    t0 = time.time()
    lv = live()
    pk = CACHE.get("pk", 60, pkg_status)
    lspci = out(["lspci", "-nn"], 5)
    gpus = [l for l in lspci.splitlines() if re.search(r"\[03(00|02|80)\]", l)]
    intel = [g for g in gpus if "[8086:" in g]
    nvidia = [g for g in gpus if "[10de:" in g]
    prime = out(["prime-select", "query"], 5) if have("prime-select") else ""
    glx = CACHE.get("glx", 60, lambda: out(["glxinfo", "-B"], 8))
    renderer = (re.search(r"OpenGL renderer string: (.*)", glx) or [None, ""])[1]
    vk = CACHE.get("vk", 120, lambda: out(["vulkaninfo", "--summary"], 15))
    vk_devs = re.findall(r"deviceName\s*=\s*(.*)", vk)
    disp = displays()
    branch = None
    drv_pkg = None
    for name, (st, ver) in pk.items():
        m = re.match(r"nvidia-driver-(\d+)(-open)?(-server)?:amd64$", name)
        if m and st.startswith("ii"):
            branch, drv_pkg = m.group(1), name.split(":")[0]
    kver = os.uname().release
    ks = kernels()
    params = nv_params()
    modopts = modprobe_options()
    cmd_run = read("/proc/cmdline").split()
    cmd_cfg = configured_cmdline()
    pp, pp_choices = power_profile()
    sess = session_cfg()
    secure = out(["mokutil", "--sb-state"], 5) if have("mokutil") else ""
    edid_conf = "/etc/X11/xorg.conf.d/20-nvidia-internal-edid.conf"
    hdmi_audio = [l for l in read("/proc/asound/cards").splitlines() if "NVidia" in l or "NVIDIA" in l]
    eld = []
    for f in glob.glob("/proc/asound/card*/eld#*"):
        e = read(f)
        if "monitor_present\t\t1" in e or re.search(r"monitor_present\s+1", e):
            mn = re.search(r"monitor_name\s+(.*)", e)
            eld.append(mn.group(1).strip() if mn else "display")
    drivers_avail = CACHE.get("ud", 1800, available_drivers)
    internal = next((o for o in disp["outputs"] if o["internal"]), None)

    st = {
        "time": time.time(),
        "platform": CACHE.get("platform", 3600, platform),
        "cinnamon": is_cinnamon(),
        "live": lv,
        "gpus": {"list": gpus, "intel_present": bool(intel), "nvidia_present": bool(nvidia),
                 "renderer": renderer, "vulkan": vk_devs, "prime": prime,
                 "mode": ("NVIDIA only (BIOS: discrete)" if nvidia and not intel else
                          "Hybrid (Intel + NVIDIA)" if nvidia and intel else "Intel only" if intel else "Unknown")},
        "displays": disp,
        "session": os.environ.get("XDG_SESSION_TYPE", "x11"),
        "desktop": os.environ.get("XDG_CURRENT_DESKTOP", ""),
        "driver": {"branch": branch, "package": drv_pkg, "version": lv.get("driver") if lv.get("ok") else
                   read("/sys/module/nvidia/version").strip(),
                   "open": out(["modinfo", "-F", "license", "nvidia"], 4) == "Dual MIT/GPL",
                   "loaded": os.path.isdir("/sys/module/nvidia"),
                   "nouveau_loaded": os.path.isdir("/sys/module/nouveau"),
                   "available": drivers_avail, "secure_boot": secure,
                   "fbdev": read("/sys/class/graphics/fb0/name").strip()},
        "kernel": {"running": kver, "list": ks, "cmdline_running": cmd_run, "cmdline_config": cmd_cfg},
        "modules": {"current": {k: params.get(k) for k in ("PreserveVideoMemoryAllocations",
                                                           "DynamicPowerManagement", "EnableGpuFirmware",
                                                           "TemporaryFilePath")},
                    "configured": modopts},
        "services": {n: unit_state(n) for n in ("nvidia-suspend", "nvidia-resume", "nvidia-hibernate",
                                                "nvidia-persistenced", "nvidia-powerd")},
        "edid_fix": {"enabled": os.path.exists(edid_conf), "disabled_file": os.path.exists(edid_conf + ".disabled"),
                     "saved": os.path.exists("/etc/X11/edid-internal.bin"),
                     "dfp": (re.search(r'CustomEDID" "(DFP-\d+)', read(edid_conf)) or [None, None])[1],
                     "internal_dfp": internal["dfp"] if internal else None,
                     "logs": xorg_edid_report()},
        "xid": CACHE.get("xid", 30, xid_errors),
        "user": {"powermizer": powermizer(), "power_profile": pp, "power_profiles": pp_choices,
                 "unredirect": unredirect(), "keep": bool(sess.get("keep")) and os.path.exists(AUTOSTART),
                 "session": sess},
        "gaming": {"steam": have("steam"), "gamemode": have("gamemoderun"), "mangohud": have("mangohud"),
                   "lutris": have("lutris"), "heroic": have("heroic"),
                   "gl32": bool(branch) and pk.get(f"libnvidia-gl-{branch}:i386", ("",))[0].startswith("ii"),
                   "vk32": pk.get("libvulkan1:i386", ("",))[0].startswith("ii")},
        "hdmi": {"outputs": [o for o in disp["outputs"] if o["name"].startswith("HDMI")],
                 "audio": hdmi_audio, "audio_sinks": eld},
        "rc_leftovers": sorted(n.split(":")[0] for n, (s, _) in pk.items() if s.startswith("rc") and "nvidia" in n),
        "history": history(),
        "backlight": [os.path.basename(p) for p in glob.glob("/sys/class/backlight/*")],
        "tools": {t: have(t) for t in ("nvidia-settings", "mintdrivers", "prime-select", "powerprofilesctl")},
    }
    st["issues"] = checks(st)
    st["pending"] = pending(st)
    st["took"] = round(time.time() - t0, 2)
    return st


# ---------------------------------------------------------------- health checks

def kp_has(tokens, key):
    key = key.replace("-", "_")
    return [t for t in tokens if t.split("=", 1)[0].replace("-", "_") == key]


def pending(st):
    """Things configured that only take effect after a reboot."""
    p = []
    run_, cfg = st["kernel"]["cmdline_running"], st["kernel"]["cmdline_config"]
    a = {t for t in run_ if not t.startswith(("BOOT_IMAGE=", "root=")) and t not in ("ro", "rw")}
    b = set(cfg)
    if a != b:
        added, removed = sorted(b - a), sorted(a - b)
        p.append("Boot options: " + ", ".join(["+" + t for t in added] + ["−" + t for t in removed]))
    cur, conf = st["modules"]["current"], st["modules"]["configured"]
    for k in ("PreserveVideoMemoryAllocations", "DynamicPowerManagement"):
        c, w = norm_int(cur.get(k)), norm_int(conf.get(f"nvidia.NVreg_{k}"))
        if c is not None and w is not None and c != w:
            p.append(f"Driver option {k}: now {c}, after reboot {w}")
    logs = st["edid_fix"]["logs"]
    this = next((l for l in logs if l["boot"] == "this boot"), None)
    if this and st["edid_fix"]["enabled"] != this["custom_edid"]:
        p.append("Saved-EDID fix turned " + ("on" if st["edid_fix"]["enabled"] else "off"))
    prime = st["gpus"]["prime"]
    if prime and prime != "nvidia" and not st["gpus"]["intel_present"]:
        p.append(f"GPU mode set to '{prime}' (needs Intel graphics enabled in BIOS!)")
    return p


def checks(st):
    I = []

    def add(id, level, title, detail, fix=None, tab=None):
        I.append({"id": id, "level": level, "title": title, "detail": detail, "fix": fix, "tab": tab})

    lv, drv, g = st["live"], st["driver"], st["gpus"]
    pf = st["platform"]
    if not pf["supported"]:
        add("platform", "warn", "This computer isn't one the panel was made for",
            "The panel is " + "; ".join(pf["reasons"]) + ". Status pages still work, but some advice and "
            "switches may not fit this machine.")
    # driver
    if g["prime"] == "intel" and not drv["loaded"]:
        add("driver", "info", "NVIDIA card is switched off (Intel mode)",
            "Choose NVIDIA or On-demand in the GPU Mode tab to use it.", tab="mode")
    elif not drv["loaded"] or not lv.get("ok"):
        add("driver", "bad", "NVIDIA driver isn't working",
            "The nvidia module isn't loaded or nvidia-smi fails: " + (lv.get("error") or ""), tab="boot")
    else:
        add("driver", "ok", "NVIDIA driver loaded",
            f"{drv['package'] or 'nvidia'} {drv['version']} ({'open' if drv['open'] else 'proprietary'} kernel modules)")
    if drv["nouveau_loaded"]:
        add("nouveau", "bad", "The open-source nouveau driver is loaded",
            "It fights with the NVIDIA driver. It should be blacklisted.")
    run_k = next((k for k in st["kernel"]["list"] if k["running"]), None)
    if run_k and not run_k["nvidia"]:
        add("dkms", "bad", "No NVIDIA driver built for the running kernel", st["kernel"]["running"])
    bad_k = [k["version"] for k in st["kernel"]["list"] if not k["nvidia"] and not k["running"]]
    if bad_k:
        add("old_kernels", "warn", f"{len(bad_k)} installed kernels have no NVIDIA driver",
            "If one of these gets picked in the boot menu (Advanced options), you get a black screen or a "
            "fallback 1024×768 desktop. They also take ~" + str(len(bad_k) * 300) + " MB. "
            "Removing them keeps only the kernels that work with your driver: " + ", ".join(bad_k),
            fix={"action": "purge_kernels", "args": {"versions": bad_k}, "label": "Remove them", "root": True})
    if "enabled" in drv["secure_boot"]:
        add("secureboot", "warn", "Secure Boot is on",
            "The NVIDIA module must be signed with an enrolled key (MOK) or it won't load after updates.")
    newest = drv["available"][0] if drv["available"] else None
    if newest and drv["branch"] and int(re.search(r"\d+", newest).group()) > int(drv["branch"]):
        add("newer_driver", "info", f"Newer driver available: {newest}",
            f"You run {drv['branch']}. Newer isn't always better on laptops: update only if a game needs it "
            "or for a known fix. Use Driver Manager, not a .run installer.",
            fix={"action": "open", "args": {"app": "driver-manager"}, "label": "Open Driver Manager"})
    # display/EDID
    ef = st["edid_fix"]
    miss = [l for l in ef["logs"] if l["missing_edid"]]
    if ef["enabled"]:
        hit = next((l for l in ef["logs"] if l["boot"] == "this boot"), None)
        add("edid", "ok" if hit and hit["custom_edid"] else "info", "Laptop screen uses the saved EDID",
            "Protects against the half-black, blinking screen at boot"
            + ("" if hit and hit["custom_edid"] else " (active after next reboot)")
            + (". Note: the screen didn't answer in " + ", ".join(l["boot"] for l in miss) + ", but the saved copy covered it." if miss else "."),
            tab="boot")
        if ef["internal_dfp"] and ef["dfp"] and ef["internal_dfp"] != ef["dfp"]:
            add("edid_dfp", "bad", "Saved-EDID fix points at the wrong screen",
                f"Config uses {ef['dfp']} but the laptop screen is {ef['internal_dfp']}.",
                fix={"action": "edid", "args": {"state": "recapture", "dfp": ef["internal_dfp"],
                                                "source": st["displays"]["edp"].get("path", "")},
                     "label": "Fix", "root": True})
    elif miss and ef["internal_dfp"]:
        add("edid", "bad", "Laptop screen failed to identify itself at boot",
            "Seen in " + ", ".join(l["boot"] for l in miss) + ". That's what causes the half-black, blinking screen.",
            fix={"action": "edid", "args": {"state": "on", "dfp": ef["internal_dfp"],
                                            "source": st["displays"]["edp"].get("path", "")},
                 "label": "Turn on saved-EDID fix", "root": True})
    elif not ef["internal_dfp"]:
        add("edid", "info", "Laptop screen is on the Intel graphics",
            "In this mode the NVIDIA driver doesn't drive the laptop screen, so the saved-EDID fix doesn't apply.")
    else:
        add("edid", "info", "Saved-EDID fix is off", "No boot without screen identification in the logs.", tab="boot")
    xid = st["xid"]
    xc = sum(v["count"] for v in xid.values())
    add("xid", "warn" if xc else "ok", f"{xc} GPU errors (Xid) in the last two boots" if xc else "No GPU errors (Xid) in the last two boots",
        " / ".join(l for v in xid.values() for l in v["last"])[-500:] if xc else
        "Xid errors are what the driver logs when the GPU crashes or hangs.")
    # boot options
    cfg = st["kernel"]["cmdline_config"]
    dups = sorted({t for t in cfg if cfg.count(t) > 1})
    i915 = [t for t in cfg if t.startswith("i915.")] if not g["intel_present"] else []
    if dups or i915:
        add("cmdline", "info", "Boot options can be tidied",
            ("Listed twice: " + ", ".join(dups) + ". " if dups else "") +
            ("Intel-only options do nothing while Intel graphics is off: " + ", ".join(i915) + "." if i915 else "")
            + " Harmless, but confusing when troubleshooting.",
            fix={"action": "kparam_cleanup", "args": {}, "label": "Clean up", "root": True})
    if not kp_has(cfg + st["modules"]["configured"].get("nvidia_drm.modeset", "").split(), "nvidia-drm.modeset") \
            and st["modules"]["configured"].get("nvidia_drm.modeset") != "1":
        add("modeset", "bad", "nvidia-drm.modeset isn't enabled",
            "Needed for a tear-free desktop, Wayland and PRIME.",
            fix={"action": "kparam", "args": {"param": "nvidia-drm.modeset=1", "on": True}, "label": "Enable", "root": True})
    # suspend
    pv = norm_int(st["modules"]["current"].get("PreserveVideoMemoryAllocations"))
    sv = st["services"]
    svc_on = all(sv[n]["enabled"] == "enabled" for n in ("nvidia-suspend", "nvidia-resume", "nvidia-hibernate"))
    if pv == 1 and not svc_on:
        add("suspend", "warn", "Sleep can wake up to a garbled or black screen",
            "Video memory saving is on, but the NVIDIA sleep services are off.",
            fix={"action": "services", "args": {"names": ["nvidia-suspend", "nvidia-resume", "nvidia-hibernate"], "on": True},
                 "label": "Enable services", "root": True})
    elif pv == 1:
        add("suspend", "ok", "Sleep / wake set up correctly", "Video memory is saved to /var across sleep, and the services are on.")
    else:
        add("suspend", "info", "Video memory isn't saved during sleep",
            "Games or apps using the GPU can lose their graphics after waking up.", tab="boot")
    # power / gaming
    pd = sv["nvidia-powerd"]
    if pd["active"] != "active":
        add("powerd", "warn", "Dynamic Boost is off (nvidia-powerd not running)",
            f"The GPU is limited to {lv.get('power_limit')} W of a possible {lv.get('power_max')} W. "
            "nvidia-powerd lets the laptop shift power from CPU to GPU in games. Ubuntu ships it but doesn't install "
            "the service. If your laptop doesn't support it, the setup removes itself again.",
            fix={"action": "powerd_install", "args": {}, "label": "Set up Dynamic Boost", "root": True})
    else:
        add("powerd", "ok", "Dynamic Boost running", "nvidia-powerd is active.")
    if lv.get("ok") and lv.get("ac") is False:
        add("battery", "info", "Running on battery", "The GPU is power-limited on battery. Plug in for gaming.")
    gm = st["gaming"]
    if not gm["gl32"] and drv["branch"]:
        add("gl32", "warn", "32-bit NVIDIA libraries missing",
            "Steam and many Windows games through Proton need them.",
            fix={"action": "install_32bit", "args": {}, "label": "Install", "root": True})
    if not gm["vk32"]:
        add("vk32", "info", "32-bit Vulkan loader missing", "Install libvulkan1:i386 (Steam usually pulls it in).")
    if not any("NVIDIA" in d for d in g["vulkan"]):
        add("vulkan", "bad", "Vulkan doesn't see the NVIDIA card", "DXVK/Proton games won't run on the GPU. Devices: " + ", ".join(g["vulkan"]))
    if "NVIDIA" not in st["gpus"]["renderer"] and g["prime"] not in ("on-demand", "intel"):
        add("renderer", "warn", "Desktop isn't drawn by the NVIDIA card", "OpenGL renderer: " + st["gpus"]["renderer"])
    if st["session"] == "wayland":
        add("wayland", "info", "Wayland session", "Cinnamon on Wayland is still experimental; X11 is more reliable with NVIDIA.")
    if st["rc_leftovers"]:
        add("rc", "info", f"{len(st['rc_leftovers'])} leftover config packages from old drivers",
            "Removed drivers left their settings behind: " + ", ".join(st["rc_leftovers"]),
            fix={"action": "purge_rc", "args": {}, "label": "Remove leftovers", "root": True})
    if not st["backlight"]:
        add("backlight", "warn", "No brightness control found", "Brightness keys won't work.")
    # GPU mode guard
    prime = g["prime"]
    if prime and prime != "nvidia" and not g["intel_present"]:
        add("prime", "bad", f"GPU mode is '{prime}' but Intel graphics is off in BIOS",
            "Next boot may give a black screen.", fix={"action": "prime", "args": {"mode": "nvidia"}, "label": "Set back to NVIDIA", "root": True})
    if any(o["connected"] and not o["has_edid"] for o in st["displays"]["outputs"]):
        add("noedid_now", "warn", "A connected screen has no identification right now", "It may run at a wrong resolution.")
    order = {"bad": 0, "warn": 1, "info": 2, "ok": 3}
    I.sort(key=lambda x: order[x["level"]])
    return I


# ---------------------------------------------------------------- root actions

def helper(mode, action, args):
    req = json.dumps({"action": action, "args": args})
    if mode == "describe":
        argv = [sys.executable, "-I", HELPER, "describe", req]
    else:
        argv = ["pkexec", "/usr/bin/python3", "-I", HELPER, "run", req]
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=2400)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Timed out"}
    if mode == "run" and p.returncode in (126, 127) and not p.stdout.strip():
        return {"ok": False, "cancelled": True, "error": "Password prompt was cancelled; nothing changed."}
    try:
        return json.loads(p.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"ok": False, "error": (p.stdout + p.stderr).strip()[-1500:] or f"helper exit {p.returncode}"}


# ---------------------------------------------------------------- web server

TOKEN = secrets.token_urlsafe(24)
LAST_HIT = [time.time()]
BUSY = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    server_version = "nvidia-panel"

    def log_message(self, *a):
        pass

    def _host_ok(self):
        host = self.headers.get("Host", "")
        return host in (f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}")

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else (json.dumps(body) if ctype == "application/json" else body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(data)

    def _auth(self):
        return self._host_ok() and secrets.compare_digest(self.headers.get("X-Token", ""), TOKEN)

    def do_GET(self):
        LAST_HIT[0] = time.time()
        u = urlparse(self.path)
        if not self._host_ok():
            return self._send(403, {"error": "forbidden"})
        if u.path == "/":
            if parse_qs(u.query).get("t", [""])[0] != TOKEN:
                return self._send(403, "Open the panel from the menu (NVIDIA Panel).", "text/plain")
            html = read(os.path.join(HERE, "index.html")).replace("__TOKEN__", TOKEN)
            return self._send(200, html, "text/html")
        if not self._auth():
            return self._send(403, {"error": "forbidden"})
        if u.path == "/api/live":
            return self._send(200, live())
        if u.path == "/api/status":
            if parse_qs(u.query).get("fresh"):
                CACHE.drop()
            return self._send(200, status())
        if u.path == "/api/ping":
            return self._send(200, {"ok": True})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        LAST_HIT[0] = time.time()
        if not self._auth() or self.headers.get("Content-Type", "").split(";")[0] != "application/json":
            return self._send(403, {"error": "forbidden"})
        n = int(self.headers.get("Content-Length", "0") or 0)
        try:
            req = json.loads(self.rfile.read(min(n, 65536)) or b"{}")
        except ValueError:
            return self._send(400, {"error": "bad json"})
        u = urlparse(self.path)
        action, args = req.get("action"), req.get("args") or {}
        if u.path == "/api/describe":
            return self._send(200, helper("describe", action, args))
        if u.path == "/api/action":
            if action in USER_ACTIONS:
                try:
                    res = USER_ACTIONS[action](args)
                except Exception as e:
                    res = {"ok": False, "message": str(e)}
                if res.get("ok") and action in ("fcp", "refresh", "powermizer") and session_cfg().get("keep"):
                    save_session_snapshot()
                CACHE.drop()
                return self._send(200, res)
            if not BUSY.acquire(blocking=False):
                return self._send(200, {"ok": False, "error": "Another change is still running."})
            try:
                res = helper("run", action, args)
            finally:
                BUSY.release()
            CACHE.drop()
            return self._send(200, res)
        self._send(404, {"error": "not found"})


def open_url(url):
    """Open the browser detached, with its console chatter kept out of this terminal."""
    try:
        subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         stdin=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        webbrowser.open(url)


def existing_instance():
    try:
        info = json.loads(read(RUN_FILE, "{}"))
        import urllib.request
        r = urllib.request.Request(f"http://127.0.0.1:{info['port']}/api/ping", headers={"X-Token": info["token"]})
        with urllib.request.urlopen(r, timeout=1.5) as resp:
            if resp.status == 200:
                return info
    except Exception:
        return None


def serve(open_browser=True):
    inst = existing_instance()
    if inst:
        url = f"http://127.0.0.1:{inst['port']}/?t={inst['token']}"
        print(url)
        if open_browser:
            open_url(url)
        return
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_port
    os.makedirs(CFG_DIR, exist_ok=True)
    fd = os.open(RUN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"port": port, "token": TOKEN, "pid": os.getpid()}, f)
    url = f"http://127.0.0.1:{port}/?t={TOKEN}"
    print(f"NVIDIA Panel is running at {url}\n(close the browser tab and it stops by itself; Ctrl+C stops it now)", flush=True)
    threading.Thread(target=lambda: CACHE.get("ud", 1800, available_drivers), daemon=True).start()

    def watchdog():
        while True:
            time.sleep(10)
            if time.time() - LAST_HIT[0] > IDLE_EXIT and not BUSY.locked():
                srv.shutdown()
                return
    threading.Thread(target=watchdog, daemon=True).start()
    if open_browser:
        threading.Timer(0.3, lambda: open_url(url)).start()
    try:
        srv.serve_forever()
    finally:
        try:
            os.remove(RUN_FILE)
        except OSError:
            pass


if __name__ == "__main__":
    if "--apply-session" in sys.argv:
        apply_session()
    elif "--status" in sys.argv:
        print(json.dumps(status(), indent=1))
    else:
        serve(open_browser="--no-browser" not in sys.argv)
