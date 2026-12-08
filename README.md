# NVIDIA Panel

A local control panel for **Lenovo laptops with an Intel processor and an NVIDIA graphics card** running Linux Mint (or Ubuntu).
It shows what your graphics setup is doing, finds common problems, and fixes them with one click.

> Not affiliated with, endorsed by or supported by NVIDIA or Lenovo. "NVIDIA" names the hardware this tool is for.

![Overview](docs/overview.png)

## What it does

| Tab | What you get |
|---|---|
| **Overview** | Which card draws the desktop, whether HDMI is ready, a "game ready" checklist, live temperature, power, load and video memory |
| **Display & Power** | Refresh rate per screen, tear-free mode (ForceCompositionPipeline), PowerMizer mode, Dynamic Boost (`nvidia-powerd`), persistence mode, system power profile, unredirect fullscreen games, keep settings after login |
| **Boot & Driver** | Driver and kernel status, saved-EDID fix for screens that fail to identify at boot, boot splash, sleep/wake settings, runtime power management, boot option clean-up |
| **GPU Mode** | `prime-select` NVIDIA / on-demand / Intel, with a guard against choosing a mode the BIOS can't run, and BIOS instructions for Lenovo models |
| **Health check** | Problems it found, each with a fix button where one exists |
| **History** | Every system change it made, with undo |

### Problems it detects

- The NVIDIA driver isn't loaded, or `nouveau` is loaded
- Installed kernels with no NVIDIA module (black or low-res screen if picked in the boot menu), with one-click removal
- **Dynamic Boost off:** Ubuntu ships `nvidia-powerd` but not its service, so the GPU stays at its base power limit. On the laptop this was built on, setting it up raised the limit from 55 W to 80 W at idle.
- Laptop screen failing to send its EDID at boot (half-black or blinking screen), fixed by pinning a saved copy
- GPU crashes (Xid errors) in the last two boots
- Sleep/wake misconfigured (video memory preservation vs. NVIDIA sleep services)
- Duplicate or useless boot options (e.g. `i915.*` while Intel graphics is off)
- Missing 32-bit libraries or Vulkan support for Steam/Proton
- Leftover config packages from removed drivers, newer drivers available
- `prime-select` set to a mode the BIOS can't run (black screen on next boot)

## Requirements

- Lenovo laptop, Intel CPU, NVIDIA GPU (RTX/GTX), driver installed with Driver Manager
- Linux Mint 21/22 or Ubuntu 22.04/24.04, **X11 session**. On Wayland, the status pages work but the display switches don't.
- Cinnamon for the "unredirect fullscreen" switch (hidden on other desktops)
- Python 3 (standard library only, nothing to `pip install`)

It runs on other machines too, with a notice that it wasn't made for them.

## Install

```bash
git clone https://github.com/vttiste/nvidia-panel.git ~/nvidia-panel
~/nvidia-panel/install.sh
```

Then open the menu, type **nvidia**, and click **NVIDIA Panel**. To remove it, run `~/nvidia-panel/uninstall.sh`.

## How it works, and safety

- `panel.py` starts a small web server on **127.0.0.1 only**, on a random port, protected by a random token, and opens it in your browser. It stops by itself about 90 seconds after you close the tab.
- Reading status needs no special rights. Settings that last until logout (refresh rate, tear-free, PowerMizer, power profile) are applied as your user.
- Anything that changes system files goes through `helper.py` with **pkexec**, which asks for your password **every time**. The helper only accepts a fixed list of actions and validates every argument.
- Before running, every system change shows **exactly what it will do**. Files are backed up to `/var/backups/nvidia-panel/` first, and the History tab can undo them.
- Switching to on-demand or Intel mode while the BIOS has Intel graphics turned off shows a warning and needs an extra confirmation.

If the desktop doesn't come back after a change: press **Ctrl+Alt+F3**, log in, and undo it (for example `sudo prime-select nvidia`, or restore the file from `/var/backups/nvidia-panel/`).

## Tested on

Lenovo Legion Pro 5 16IRX8 (i7-13700HX, RTX 4070 Laptop), Linux Mint 22.3 Cinnamon, driver 580 (open kernel modules), BIOS set to discrete GPU.
Reports from other Lenovo models are very welcome: open an issue with your model and what worked.

## License

MIT, see [LICENSE](LICENSE).
