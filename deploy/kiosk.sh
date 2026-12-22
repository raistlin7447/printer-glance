#!/bin/bash
# Runs inside xinit and shows printer-glance full screen.
# Set PRINTER_GLANCE_URL to show a server on another machine.
url="${PRINTER_GLANCE_URL:-http://localhost:7180/}"

# Applies the server's screen_sleep_minutes (0 keeps the display on), rechecking it every 10 s, and wakes the display
# when a print starts or pauses unless stay_on_while_printing is off; only the change wakes it, so a print sent back to
# the strip doesn't keep it on.
xset s off -dpms
applied="" was_busy=0 browser_pid=$$  # exec below turns this shell into the browser; the loop ends with it
while kill -0 "$browser_pid" 2>/dev/null; do
  reply=$(curl -fsS --max-time 2 "${url%/}/api/state" | python3 -c 'import json, sys
s = json.load(sys.stdin)
busy = s.get("stay_on_while_printing", True) and any(p.get("state") in ("printing", "paused") for p in s["printers"])
print(round(s.get("screen_sleep_minutes", 0) * 60), int(busy))') || { sleep 5; continue; }
  read -r sleep_s busy <<< "$reply"
  if [ "$sleep_s" != "$applied" ]; then
    if [ "$sleep_s" -gt 0 ]; then xset +dpms dpms "$sleep_s" "$sleep_s" "$sleep_s"; else xset -dpms; fi
    applied=$sleep_s
  fi
  if [ "$busy" = 1 ] && [ "$was_busy" = 0 ] && [ "$sleep_s" -gt 0 ] && ! xset q | grep -q "Monitor is On"; then
    xset dpms force on s reset
  fi
  was_busy=$busy
  sleep 10
done &

size=$(xrandr --current 2>/dev/null | sed -n 's/.* current \([0-9]*\) x \([0-9]*\),.*/\1,\2/p')
browser=$(command -v chromium || command -v chromium-browser) || { echo "printer-glance: Chromium is not installed" >&2; exit 1; }
exec "$browser" --kiosk --start-fullscreen --window-position=0,0 ${size:+--window-size=$size} \
  --noerrdialogs --disable-infobars --no-first-run --disable-session-crashed-bubble \
  --disable-features=Translate --check-for-update-interval=31536000 \
  --user-data-dir="$HOME/.config/printer-glance-kiosk" \
  "$url"
