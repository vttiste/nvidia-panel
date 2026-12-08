#!/bin/bash
# Removes the menu entry and the panel's own settings. System changes you made with the
# panel stay; undo them first from its History tab if you want them gone.
rm -f "$HOME/.local/share/applications/nvidia-panel.desktop" \
      "$HOME/.config/autostart/nvidia-panel-session.desktop"
rm -rf "$HOME/.config/nvidia-panel"
echo "Removed the menu entry and settings. Backups of system files stay in /var/backups/nvidia-panel."
