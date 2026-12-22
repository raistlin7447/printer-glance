#!/bin/bash
# Runs inside xinit and shows printer-glance full screen.
# Set PRINTER_GLANCE_URL to show a server on another machine.
url="${PRINTER_GLANCE_URL:-http://localhost:7180/}"

# The display sleeps after the server's screen_sleep_minutes without a touch (0 keeps it on); the page's wake lock
# keeps it on during prints.
sleep_s=""
for _ in $(seq 30); do
  sleep_s=$(curl -fsS --max-time 2 "${url%/}/api/state" |
    python3 -c 'import json, sys; print(round(json.load(sys.stdin).get("screen_sleep_minutes", 0) * 60))') && break
  sleep 1
done
xset s off
if [ "${sleep_s:-0}" -gt 0 ]; then
  xset +dpms dpms "$sleep_s" "$sleep_s" "$sleep_s"
  # Turn the display back on when a print starts or pauses while it sleeps.
  while sleep 10; do
    ! xset q | grep -q "Monitor is On" &&
      curl -fsS --max-time 2 "${url%/}/api/state" | python3 -c 'import json, sys
sys.exit(0 if any(p.get("state") in ("printing", "paused") for p in json.load(sys.stdin)["printers"]) else 1)' &&
      xset dpms force on s reset
  done &
else
  xset -dpms
fi

size=$(xrandr --current 2>/dev/null | sed -n 's/.* current \([0-9]*\) x \([0-9]*\),.*/\1,\2/p')
browser=$(command -v chromium || command -v chromium-browser) || { echo "printer-glance: Chromium is not installed" >&2; exit 1; }
exec "$browser" --kiosk --start-fullscreen --window-position=0,0 ${size:+--window-size=$size} \
  --noerrdialogs --disable-infobars --no-first-run --disable-session-crashed-bubble \
  --disable-features=Translate --check-for-update-interval=31536000 \
  --user-data-dir="$HOME/.config/printer-glance-kiosk" \
  "$url"
