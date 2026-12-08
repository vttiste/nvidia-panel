#!/usr/bin/env python3
"""NVIDIA Panel root helper.

Run as:  helper.py describe '<json>'   (as the user: prints the plan, changes nothing)
         pkexec /usr/bin/python3 -I helper.py run '<json>'   (as root: does it)

Only the actions in ACTIONS are accepted, and every argument is validated.
Files are backed up to /var/backups/nvidia-panel/<id>/ before they change,
so "undo" can put them back.
"""
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time

BACKUP_ROOT = "/var/backups/nvidia-panel"
GRUB_MAIN = "/etc/default/grub"
GRUB_D = "/etc/default/grub.d"
MODPROBE_OURS = "/etc/modprobe.d/zz-nvidia-panel.conf"
EDID_BIN = "/etc/X11/edid-internal.bin"
EDID_CONF = "/etc/X11/xorg.conf.d/20-nvidia-internal-edid.conf"
EDID_CONF_OFF = EDID_CONF + ".disabled"
POWERD_DOC = "/usr/share/doc/nvidia-kernel-common-{branch}/nvidia-powerd.service"
POWERD_UNIT = "/etc/systemd/system/nvidia-powerd.service"
POWERD_DBUS = "/etc/dbus-1/system.d/nvidia-dbus.conf"

EDID_CONF_TEXT = """# Installed by NVIDIA Panel.
# The laptop panel sometimes isn't ready when the driver reads its EDID at boot,
# which leaves it at a fallback mode and gives a half-black / flickering screen.
# Use a saved copy of the EDID (HDMI and other outputs still auto-detect).
Section "OutputClass"
    Identifier "nvidia-internal-edid"
    MatchDriver "nvidia-drm"
    Driver "nvidia"
    Option "CustomEDID" "{dfp}:/etc/X11/edid-internal.bin"
EndSection
"""

POWERD_DBUS_TEXT = """<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-BUS Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<!-- Installed by NVIDIA Panel: lets nvidia-powerd (Dynamic Boost) own its D-Bus name. -->
<busconfig>
  <policy user="root">
    <allow own_prefix="nvidia.powerd.server"/>
  </policy>
  <policy context="default">
    <allow send_destination="nvidia.powerd.server"/>
    <allow receive_sender="nvidia.powerd.server"/>
  </policy>
</busconfig>
"""

KPARAM_RE = re.compile(r"^[a-z0-9_][a-z0-9_.\-]*(=[A-Za-z0-9_.,:\-]+)?$")
KVER_RE = re.compile(r"^\d+\.\d+\.\d+-\d+-[a-z]+$")
MODKEY_RE = re.compile(r"^NVreg_[A-Za-z]+$")
MODVAL_RE = re.compile(r"^(0x[0-9a-fA-F]+|\d+)$")
DFP_RE = re.compile(r"^DFP-\d+$")
SERVICES = {"nvidia-suspend", "nvidia-resume", "nvidia-hibernate", "nvidia-suspend-then-hibernate"}


class Plan:
    """Collects steps. In describe mode only the text is kept; in run mode each step runs."""

    def __init__(self, dry, name):
        self.dry = dry
        self.name = name
        self.steps = []
        self.log = []
        self.backups = []
        self.post = []
        self.reboot = False
        self.undoable = True
        self.warnings = []
        self.bid = time.strftime("%Y%m%d-%H%M%S") + "-" + name

    def say(self, text):
        self.steps.append(text)

    def backup(self, path):
        if self.dry or any(b["path"] == path for b in self.backups):
            return
        d = os.path.join(BACKUP_ROOT, self.bid)
        os.makedirs(d, exist_ok=True)
        os.chmod(BACKUP_ROOT, 0o755)
        os.chmod(d, 0o755)
        entry = {"path": path, "existed": os.path.exists(path)}
        if entry["existed"]:
            dst = os.path.join(d, path.strip("/").replace("/", "__"))
            shutil.copy2(path, dst)
            entry["backup"] = dst
        self.backups.append(entry)

    def write(self, path, text, mode=0o644, why=""):
        self.say(f"Write {path}" + (f" ({why})" if why else ""))
        if self.dry:
            return
        self.backup(path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".nvpanel-tmp"
        with open(tmp, "w") as f:
            f.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)

    def copy(self, src, dst, why=""):
        self.say(f"Copy {src} → {dst}" + (f" ({why})" if why else ""))
        if self.dry:
            return
        self.backup(dst)
        shutil.copyfile(src, dst)
        os.chmod(dst, 0o644)

    def move(self, src, dst, why=""):
        self.say(f"Rename {src} → {dst}" + (f" ({why})" if why else ""))
        if self.dry:
            return
        self.backup(src)
        self.backup(dst)
        os.replace(src, dst)

    def remove(self, path, why=""):
        self.say(f"Delete {path}" + (f" ({why})" if why else ""))
        if self.dry:
            return
        self.backup(path)
        if os.path.exists(path):
            os.remove(path)

    def cmd(self, argv, timeout=600, check=True, show=None):
        self.say("Run: " + (show or " ".join(argv)))
        if self.dry:
            return 0, ""
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                           env={**os.environ, "DEBIAN_FRONTEND": "noninteractive"})
        out = (p.stdout + p.stderr).strip()
        self.log.append(f"$ {' '.join(argv)}  → exit {p.returncode}\n{out[-3000:]}")
        if check and p.returncode != 0:
            raise RuntimeError(f"{' '.join(argv)} failed (exit {p.returncode}): {out[-800:]}")
        return p.returncode, out

    def after(self, what):
        """Queue update-grub / update-initramfs once, at the end."""
        if what not in self.post:
            self.post.append(what)

    def finish(self, run_post=True):
        if run_post:
            self.run_post()
        self.save_manifest()

    def run_post(self):
        for what in self.post:
            if what == "grub":
                self.cmd(["update-grub"])
            elif what == "initramfs":
                self.cmd(["update-initramfs", "-u", "-k", "all"], timeout=1200,
                         show="update-initramfs -u -k all  (rebuilds the boot images, takes about a minute)")

    def save_manifest(self):
        if not self.dry and self.backups:
            with open(os.path.join(BACKUP_ROOT, self.bid, "manifest.json"), "w") as f:
                json.dump({"id": self.bid, "action": self.name, "time": time.time(),
                           "files": self.backups, "post": self.post,
                           "steps": self.steps}, f, indent=1)
            os.chmod(os.path.join(BACKUP_ROOT, self.bid, "manifest.json"), 0o644)


# ---------- small readers (safe as user too) ----------

def read(path, default=""):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return default


def nvidia_branch():
    p = subprocess.run(["dpkg-query", "-W", "-f=${Package} ${Status}\n", "nvidia-driver-*"],
                       capture_output=True, text=True)
    for line in p.stdout.splitlines():
        m = re.match(r"nvidia-driver-(\d+)(-open)?(-server)? install ok installed", line)
        if m:
            return m.group(1)
    v = read("/sys/module/nvidia/version").strip()
    return v.split(".")[0] if v else None


def intel_gpu_present():
    p = subprocess.run(["lspci", "-n"], capture_output=True, text=True)
    return any(re.search(r" 03(00|80|02): 8086:", l) for l in p.stdout.splitlines())


def grub_files():
    return [GRUB_MAIN] + sorted(glob.glob(os.path.join(GRUB_D, "*.cfg")))


def cmdline_tokens_in(text):
    """Tokens literally present in GRUB_CMDLINE_LINUX_DEFAULT assignments of a file."""
    toks = []
    for m in re.finditer(r'^\s*GRUB_CMDLINE_LINUX_DEFAULT=(["\'])(.*?)\1', text, re.M):
        toks += [t for t in m.group(2).split() if not t.startswith("$")]
    return toks


def edit_cmdline(text, fn):
    def rep(m):
        q, val = m.group(1), m.group(2)
        toks = val.split()
        new = fn(toks)
        return f"GRUB_CMDLINE_LINUX_DEFAULT={q}{' '.join(new)}{q}"
    return re.sub(r'^\s*GRUB_CMDLINE_LINUX_DEFAULT=(["\'])(.*?)\1', rep, text, flags=re.M)


def param_key(tok):
    return tok.split("=", 1)[0].replace("-", "_")


# ---------- actions ----------

def a_kparam(p, args):
    """Add or remove one kernel boot option."""
    params = args.get("params") or [args.get("param", "")]
    on = bool(args.get("on"))
    if not all(KPARAM_RE.match(x) for x in params):
        raise ValueError("bad kernel parameter")
    p.reboot = True
    changed = False
    for param in params:
        changed |= _kparam_one(p, param, on)
    if not changed:
        p.say("Nothing to change: already set that way")
        return
    p.after("grub")


def _kparam_one(p, param, on):
    key = param_key(param)
    changed = False
    for path in grub_files():
        text = read(path)
        if "GRUB_CMDLINE_LINUX_DEFAULT" not in text:
            continue
        if path == GRUB_MAIN:
            def fn(toks):
                rest = [t for t in toks if param_key(t) != key]
                return rest + [param] if on else rest
        else:
            if on:
                continue
            def fn(toks):
                return [t for t in toks if param_key(t) != key]
        new = edit_cmdline(text, fn)
        if new != text:
            if p.dry:
                p.say(f"Edit {path} ({'add' if on else 'remove'} {param})")
            else:
                p.write(path, new, why=("add " if on else "remove ") + param)
            changed = True
    return changed


def a_kparam_cleanup(p, args):
    """Remove duplicate boot options and Intel-only options when Intel graphics is off."""
    p.reboot = True
    drop_i915 = not intel_gpu_present()
    seen = set(cmdline_tokens_in(read(GRUB_MAIN)))
    changed = False
    for path in grub_files():
        text = read(path)
        if "GRUB_CMDLINE_LINUX_DEFAULT" not in text:
            continue
        local = set()

        def fn(toks, path=path, local=local):
            out = []
            for t in toks:
                if t.startswith("$"):
                    out.append(t)
                    continue
                if drop_i915 and t.startswith("i915."):
                    continue
                if path != GRUB_MAIN and t in seen:
                    continue
                if t in local:
                    continue
                local.add(t)
                out.append(t)
            return out
        new = edit_cmdline(text, fn)
        if path != GRUB_MAIN:
            seen.update(local)
        if new != text:
            p.write(path, new, why="remove duplicate / unused boot options")
            changed = True
    if not changed:
        p.say("Nothing to clean up")
        return
    p.after("grub")


def a_modopt(p, args):
    """Set (or clear, value=None) an nvidia module option in our own modprobe file."""
    key = args.get("key", "")
    val = args.get("value")
    if not MODKEY_RE.match(key) or (val is not None and not MODVAL_RE.match(str(val))):
        raise ValueError("bad module option")
    p.reboot = True
    lines = [l for l in read(MODPROBE_OURS).splitlines()
             if l.strip() and not l.startswith("#") and f" {key}=" not in l]
    if val is not None:
        lines.append(f"options nvidia {key}={val}")
    text = "# Managed by NVIDIA Panel. Loaded last, so these override the driver's defaults.\n" + \
        "\n".join(lines) + ("\n" if lines else "")
    if lines:
        p.write(MODPROBE_OURS, text, why=f"{key}={val}" if val is not None else f"drop override of {key}")
    elif os.path.exists(MODPROBE_OURS):
        p.remove(MODPROBE_OURS, why="no overrides left")
    p.after("initramfs")


def a_services(p, args):
    names = args.get("names") or []
    on = bool(args.get("on"))
    if not names or any(n not in SERVICES for n in names):
        raise ValueError("bad service")
    p.undoable = False
    for n in names:
        if subprocess.run(["systemctl", "cat", n + ".service"], capture_output=True).returncode != 0:
            continue
        p.cmd(["systemctl", "enable" if on else "disable", n + ".service"])


def a_persistence(p, args):
    on = bool(args.get("on"))
    p.undoable = False
    p.cmd(["nvidia-smi", "-pm", "1" if on else "0"])
    p.say("Lasts until reboot")


def a_edid(p, args):
    state = args.get("state")
    dfp = args.get("dfp") or ""
    if state not in ("on", "off", "recapture") or not DFP_RE.match(dfp):
        raise ValueError("bad edid args")
    p.reboot = True
    if state == "off":
        if os.path.exists(EDID_CONF):
            p.move(EDID_CONF, EDID_CONF_OFF, why="turn the saved-EDID fix off")
        else:
            p.say("Already off")
        return
    if state == "recapture" or not os.path.exists(EDID_BIN):
        src = args.get("source", "")
        if not re.match(r"^/sys/class/drm/card\d+-eDP-\d+/edid$", src):
            raise ValueError("bad EDID source")
        data = b"" if p.dry else open(src, "rb").read()
        if not p.dry:
            if len(data) < 128 or len(data) % 128 or data[:8] != bytes.fromhex("00ffffffffffff00") or \
                    any(sum(data[i:i + 128]) % 256 for i in range(0, len(data), 128)):
                raise RuntimeError("The screen's EDID right now is missing or invalid; not saving it.")
        p.say(f"Save the screen's current EDID from {src} to {EDID_BIN}")
        if not p.dry:
            p.backup(EDID_BIN)
            with open(EDID_BIN, "wb") as f:
                f.write(data)
            os.chmod(EDID_BIN, 0o644)
    if os.path.exists(EDID_CONF_OFF) and not os.path.exists(EDID_CONF):
        p.move(EDID_CONF_OFF, EDID_CONF, why="turn the saved-EDID fix back on")
    elif not os.path.exists(EDID_CONF) or state == "recapture":
        p.write(EDID_CONF, EDID_CONF_TEXT.format(dfp=dfp), why=f"use the saved EDID for {dfp}")


def a_prime(p, args):
    mode = args.get("mode")
    if mode not in ("nvidia", "on-demand", "intel"):
        raise ValueError("bad mode")
    p.reboot = True
    p.undoable = False
    if mode != "nvidia" and not intel_gpu_present():
        p.warnings.append("Intel graphics is turned off in the BIOS. Without switching the BIOS to "
                          "Hybrid / Dynamic graphics first, this mode gives a black screen at next boot.")
    p.cmd(["prime-select", mode])


def a_powerd_install(p, args):
    br = nvidia_branch()
    src = POWERD_DOC.format(branch=br) if br else ""
    if not br or not os.path.exists(src) or not os.path.exists("/usr/bin/nvidia-powerd"):
        raise RuntimeError("nvidia-powerd isn't shipped with this driver")
    p.copy(src, POWERD_UNIT, why="Ubuntu ships the service only as documentation")
    p.write(POWERD_DBUS, POWERD_DBUS_TEXT, why="D-Bus permission nvidia-powerd needs")
    p.cmd(["systemctl", "daemon-reload"])
    p.cmd(["systemctl", "reload", "dbus"], check=False)
    p.cmd(["systemctl", "enable", "--now", "nvidia-powerd.service"], check=False)
    p.say("Check it stays running; if not, undo everything above")
    if p.dry:
        return
    time.sleep(4)
    rc, _ = p.cmd(["systemctl", "is-active", "nvidia-powerd.service"], check=False)
    if rc != 0:
        _, j = p.cmd(["journalctl", "-u", "nvidia-powerd", "-b", "-n", "15", "--no-pager"], check=False)
        p.cmd(["systemctl", "disable", "--now", "nvidia-powerd.service"], check=False)
        for b in p.backups:
            if not b["existed"] and os.path.exists(b["path"]):
                os.remove(b["path"])
        p.cmd(["systemctl", "daemon-reload"], check=False)
        p.backups = []
        raise RuntimeError("nvidia-powerd didn't stay running on this laptop, so I removed it again. "
                           "Its log:\n" + j[-1500:])


def a_powerd_remove(p, args):
    p.cmd(["systemctl", "disable", "--now", "nvidia-powerd.service"], check=False)
    for f in (POWERD_UNIT, POWERD_DBUS):
        if os.path.exists(f):
            p.remove(f)
    p.cmd(["systemctl", "daemon-reload"])


def a_purge_rc(p, args):
    pk = subprocess.run(["dpkg-query", "-W", "-f=${db:Status-Abbrev} ${Package}\n"],
                        capture_output=True, text=True).stdout
    names = [l.split()[1] for l in pk.splitlines()
             if l.startswith("rc") and re.search(r"nvidia", l)]
    p.undoable = False
    if not names:
        p.say("No leftovers")
        return
    p.cmd(["dpkg", "--purge"] + names, show=f"dpkg --purge ({len(names)} leftover config packages: "
          + ", ".join(names) + ")")


def a_purge_kernels(p, args):
    vers = args.get("versions") or []
    running = os.uname().release
    if not vers or any(not KVER_RE.match(v) or v == running for v in vers):
        raise ValueError("bad kernel list")
    for v in vers:
        if glob.glob(f"/lib/modules/{v}/**/nvidia.ko*", recursive=True):
            raise ValueError(f"{v} has the NVIDIA driver; refusing to remove it")
    pk = subprocess.run(["dpkg-query", "-W", "-f=${db:Status-Abbrev} ${Package}\n"],
                        capture_output=True, text=True).stdout
    installed = {l.split()[1] for l in pk.splitlines() if l[:2] in ("ii", "iF", "iU", "rc")}
    pkgs = [f"{pre}-{v}" for v in vers
            for pre in ("linux-image", "linux-image-unsigned", "linux-modules", "linux-modules-extra",
                        "linux-headers", "linux-hwe-6.8-headers")
            if f"{pre}-{v}" in installed]
    p.undoable = False
    if not pkgs:
        p.say("No packages found for those kernels")
        return
    p.cmd(["apt-get", "purge", "-y"] + pkgs, timeout=1800,
          show=f"apt-get purge -y  ({len(vers)} old kernels: {', '.join(vers)})")


def a_install_32bit(p, args):
    br = nvidia_branch()
    if not br:
        raise RuntimeError("Can't tell which NVIDIA driver branch is installed")
    p.undoable = False
    p.cmd(["apt-get", "install", "-y", f"libnvidia-gl-{br}:i386"], timeout=1800)


def a_undo(p, args):
    bid = args.get("id", "")
    if not re.match(r"^[0-9]{8}-[0-9]{6}-[a-z_]+$", bid):
        raise ValueError("bad id")
    man = json.loads(read(os.path.join(BACKUP_ROOT, bid, "manifest.json"), "null") or "null")
    if not man:
        raise RuntimeError("No backup with that id")
    p.reboot = True
    p.undoable = False
    for f in man["files"]:
        if f["existed"]:
            p.say(f"Restore {f['path']} from backup")
            if not p.dry:
                shutil.copy2(f["backup"], f["path"])
        else:
            p.say(f"Delete {f['path']} (it didn't exist before)")
            if not p.dry and os.path.exists(f["path"]):
                os.remove(f["path"])
    for what in man.get("post", []):
        p.after(what)
    if any(f["path"] in (POWERD_UNIT, POWERD_DBUS) for f in man["files"]):
        p.cmd(["systemctl", "daemon-reload"], check=False)
    if not p.dry:
        os.rename(os.path.join(BACKUP_ROOT, bid), os.path.join(BACKUP_ROOT, "undone-" + bid))


ACTIONS = {
    "kparam": a_kparam, "kparam_cleanup": a_kparam_cleanup, "modopt": a_modopt,
    "services": a_services, "persistence": a_persistence, "edid": a_edid, "prime": a_prime,
    "powerd_install": a_powerd_install, "powerd_remove": a_powerd_remove, "purge_rc": a_purge_rc,
    "purge_kernels": a_purge_kernels, "install_32bit": a_install_32bit, "undo": a_undo,
}


def main():
    if len(sys.argv) != 3 or sys.argv[1] not in ("describe", "run"):
        print("usage: helper.py describe|run '<json>'", file=sys.stderr)
        sys.exit(2)
    dry = sys.argv[1] == "describe"
    req = json.loads(sys.argv[2])
    name = req.get("action")
    if name not in ACTIONS:
        print(json.dumps({"ok": False, "error": "unknown action"}))
        sys.exit(1)
    if not dry and os.geteuid() != 0:
        print(json.dumps({"ok": False, "error": "must run as root"}))
        sys.exit(1)
    p = Plan(dry, name)
    res = {"ok": True}
    try:
        ACTIONS[name](p, req.get("args") or {})
        p.finish()
    except Exception as e:  # report, keep whatever backups were made
        res = {"ok": False, "error": str(e)}
        if not dry:
            try:
                p.save_manifest()
            except Exception:
                pass
    res.update({"steps": p.steps, "reboot": p.reboot,
                "undoable": res["ok"] and p.undoable and bool(p.backups or dry),
                "warnings": p.warnings, "log": p.log, "id": p.bid if p.backups else None})
    print(json.dumps(res))


if __name__ == "__main__":
    main()
