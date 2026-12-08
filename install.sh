#!/bin/bash
# Adds "NVIDIA Panel" to your applications menu. Run it from the folder you downloaded.
# No root needed: nothing is copied outside your home folder.
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
APPS="$HOME/.local/share/applications"

missing=()
for pair in python3:python3 nvidia-smi:nvidia-driver-XXX nvidia-settings:nvidia-settings \
            prime-select:nvidia-prime lspci:pciutils xrandr:x11-xserver-utils pkexec:pkexec \
            glxinfo:mesa-utils vulkaninfo:vulkan-tools; do
  cmd=${pair%%:*}; pkg=${pair#*:}
  command -v "$cmd" >/dev/null 2>&1 || missing+=("$pkg ($cmd)")
done
if [ ${#missing[@]} -gt 0 ]; then
  echo "Missing tools (the panel works without some of them, but shows less):"
  printf '  - %s\n' "${missing[@]}"
  echo "Install the NVIDIA driver with Driver Manager; for the rest:"
  echo "  sudo apt install mesa-utils vulkan-tools pciutils x11-xserver-utils"
  echo
fi

chmod +x "$DIR/panel.py" "$DIR/helper.py"
mkdir -p "$APPS"
cat > "$APPS/nvidia-panel.desktop" <<DESKTOP
[Desktop Entry]
Type=Application
Name=NVIDIA Panel
Comment=Status and settings for NVIDIA graphics
Exec=/usr/bin/python3 "$DIR/panel.py"
Icon=$DIR/icon.svg
Terminal=false
Categories=System;Settings;
Keywords=nvidia;gpu;graphics;hdmi;driver;
DESKTOP
update-desktop-database "$APPS" 2>/dev/null || true
echo "Installed. Open it from the menu: type \"nvidia\" and click NVIDIA Panel."
echo "(Keep this folder where it is: the menu entry runs the panel from here.)"
