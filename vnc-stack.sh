#!/bin/bash
# DeepSeek VNC desktop stack: Xvfb :98 + openbox + x11vnc + noVNC (websockify).
#
# Runs under systemd (systemd/deepseek-vnc.service) so it survives reboot,
# and can also be started by hand. Kills any previous instance first.
# noVNC is bound to the Tailscale IP only; x11vnc listens on localhost.
# The 6h DeepSeek token refresher cron needs only Xvfb :98 (its wrapper
# restarts Xvfb if missing) — this stack additionally provides the desktop.
set -u

export LD_LIBRARY_PATH="$HOME/.local/opt/vnc/usr/lib/x86_64-linux-gnu"
export XDG_DATA_DIRS="$HOME/.local/opt/vnc/usr/share:$HOME/.local/share:/usr/local/share:/usr/share"
VNC_BIN="$HOME/.local/opt/vnc/usr/bin"
NOVNC_WEB="$HOME/.local/opt/vnc/usr/share/novnc"
WEBSOCKIFY="$HOME/.local/opt/websockify-venv/bin/websockify"
TAILSCALE_IP="100.70.21.66"

# Install the openbox root menu on first run.
mkdir -p "$HOME/.config/openbox"
if [ ! -f "$HOME/.config/openbox/menu.xml" ]; then
  cp "$HOME/workspace/9router-cli/vnc/openbox-menu.xml" "$HOME/.config/openbox/menu.xml"
fi

# Stop any previous instance.
pkill -f "websockify.*60898" 2>/dev/null
pkill -f "x11vnc -display :98" 2>/dev/null
pkill -x openbox 2>/dev/null
pkill -f "Xvfb :98" 2>/dev/null
sleep 1
rm -f /tmp/.X98-lock /tmp/.X11-unix/X98

Xvfb :98 -screen 0 1280x800x24 -nolisten tcp &
sleep 1
DISPLAY=:98 "$VNC_BIN/openbox" &
"$VNC_BIN/x11vnc" -display :98 -nopw -forever -shared -quiet -listen 127.0.0.1 -rfbport 59098 -xkb &
"$WEBSOCKIFY" --web="$NOVNC_WEB" "$TAILSCALE_IP:60898" 127.0.0.1:59098 &
wait
