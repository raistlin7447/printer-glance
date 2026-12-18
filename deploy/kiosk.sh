#!/bin/bash
# Runs inside xinit: keep the screen on and show printer-glance full screen.
# Set PRINTER_GLANCE_URL to show a server on another machine.
xset s off -dpms
size=$(xrandr --current 2>/dev/null | sed -n 's/.* current \([0-9]*\) x \([0-9]*\),.*/\1,\2/p')
browser=$(command -v chromium || command -v chromium-browser) || { echo "printer-glance: Chromium is not installed" >&2; exit 1; }
exec "$browser" --kiosk --start-fullscreen --window-position=0,0 ${size:+--window-size=$size} \
  --noerrdialogs --disable-infobars --no-first-run --disable-session-crashed-bubble \
  --disable-features=Translate --check-for-update-interval=31536000 \
  --user-data-dir="$HOME/.config/printer-glance-kiosk" \
  "${PRINTER_GLANCE_URL:-http://localhost:7180/}"
