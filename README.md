# printer-glance

All your Klipper printers on one screen. It's built for a small touchscreen next to the printers, such as a Raspberry Pi with a 1024×600 display, and works in any browser.

Printers that are printing fill the screen, with their camera, the slicer's preview of the print, progress, time left, layer, temperatures and loaded filament. Until a print's first layer starts, it shows Preparing and what it's heating. Its time left is the slicer's estimate plus the rest of the printer's usual preparation, learned from its last five prints and kept in `printer-glance-state.json` next to the config. A finished print stays on screen for 15 minutes with how long it took. Idle and offline printers wait in a strip along the bottom. Tap one to bring it forward, or tap the arrow on a card to send it back. A printer you moved stays where you put it until it starts or finishes a print.

Every state is shown with a word and an icon, so you never have to tell states apart by colour.

![One printer printing: a large camera view with the slicer's preview in the corner, its four loaded spools, progress, time left and temperatures, with the other printers in the strip below](docs/one-printing.png)

| Two printing | Three printing |
|---|---|
| ![Two printers printing side by side](docs/two-printing.png) | ![Three printers printing in three columns](docs/three-printing.png) |
| **Preparing, before the first layer** | **A paused print** |
| ![A print preparing: it says Preparing and what it's heating, with the time left and finish time](docs/preparing.png) | ![The second printer paused on a filament runout, with an orange border and the word Paused](docs/paused.png) |
| **A finished print** | **The settings panel** |
| ![A finished print showing how long it took and when it finished](docs/done.png) | ![The settings panel with large touch controls for the screen, cameras, time estimates and each printer](docs/settings.png) |

Nothing printing:

![Nothing printing: every printer waits in the strip along the bottom, next to the settings button and the clock](docs/nothing-printing.png)

These were taken on a 1024×600 Raspberry Pi touchscreen. The cameras are live; the print jobs and their previews come from the demo mode described below.

## What it reads

printer-glance talks to each printer's [Moonraker](https://github.com/Arksine/moonraker) and needs nothing installed on the printers. It works out what each printer has by itself:

- **Tools:** every `extruder`, `extruder1`, ... in Klipper.
- **Chamber temperature:** the first `heater_generic`, `temperature_fan` or `temperature_sensor` with "chamber" or "cavity" in its name.
- **Camera:** the first enabled webcam in Moonraker's webcam list.
- **Filament colours**, from the first source the printer has:
  1. Snapmaker U1 firmware's `print_task_config`
  2. [Armored Turtle AFC](https://github.com/ArmoredTurtle/AFC-Klipper-Add-On) lanes, with the loaded lane marked
  3. the spool Moonraker's Spoolman integration has active, for single-tool printers

  With none of these, the colour swatches are hidden.

Run `python3 server.py --check` to see what it found on each printer.

## Install

Needs Python 3.11 or newer and nothing else.

```sh
git clone https://github.com/raistlin7447/printer-glance.git
cd printer-glance
cp config.example.toml config.toml   # then list your printers in it
python3 server.py --check
python3 server.py
```

Then open `http://<this machine>:7180/`.

If a printer shows "No access", add this machine to `trusted_clients` in that printer's `moonraker.conf`.

### Start it at boot

Edit `User` and the paths in `deploy/printer-glance.service`, then:

```sh
sudo cp deploy/printer-glance.service /etc/systemd/system/
sudo systemctl enable --now printer-glance
```

### Show it on an attached screen

`deploy/printer-glance-kiosk.service` starts X with Chromium in kiosk mode. It replaces KlipperScreen while it runs. When no printer needs watching, the display sleeps after `screen_sleep_minutes` without a touch. A tap wakes it without pressing anything on the page, and a print starting turns it back on. Set `stay_on_while_printing = false` to let it sleep during prints too.

```sh
sudo cp deploy/printer-glance-kiosk.service /etc/systemd/system/
sudo systemctl disable --now KlipperScreen     # only if KlipperScreen is installed
sudo systemctl enable --now printer-glance-kiosk
```

To switch back, run `sudo systemctl disable --now printer-glance-kiosk`, then `sudo systemctl enable --now KlipperScreen`.

## Configuration

See `config.example.toml`. Each printer needs a `name` and a `moonraker` address. Everything else is optional: an `id`, the camera URL, the chamber sensor, and `camera_keepalive = "snapmaker-monitor"`. Stock Snapmaker firmware stops writing camera frames a few minutes after the camera is opened; the keepalive option keeps them coming.

## Settings on the screen

The gear button next to the clock opens a settings panel with large touch controls. It covers:
- how long until the screen sleeps, and whether it stays on during prints;
- how long a finished print stays up;
- how often still pictures refresh, and the MJPEG frame-rate cap;
- whether to learn preparation times;
- each printer's camera (live video or still pictures) and slicer preview.

Changes apply at once and are saved in `printer-glance-settings.json` next to `config.toml`, where they win over the file's values. Printers, addresses and everything else stay in `config.toml`. Anyone who can open the page can change these settings.

## Live video

Printers on screen play their camera live when Moonraker lists a stream the page can play:

- **WebRTC from camera-streamer**, such as paxx's Snapmaker U1 firmware or Crowsnest. This is full motion at the camera's own rate. The server passes the WebRTC handshake to the camera, and the video then goes straight from the printer to the browser on your local network.
- **MJPEG from mjpg-streamer**, which the server passes on, dropping frames above the `fps` setting.

Every other camera shows a still picture every `snapshot_seconds`. So does a stream that fails, until it's tried again 15 seconds later. Set `video = "snapshot"` for a printer to turn its live video off.

A Raspberry Pi 5 decodes the video in software. Three 1080p 30 fps streams used about a third of its CPU in testing.

Each open page is one more WebRTC viewer of the camera, and Fluidd or Mainsail count too. A Snapmaker U1 running paxx's firmware froze when three viewers watched at once.

## Trying layouts

Add `?demo=1`, `?demo=2` or `?demo=3` to the address to fake that many printers printing. `?demo=paused` fakes two printers printing, with the second one paused, and `?demo=preparing` fakes one heating up before its first extrusion, and `?demo=done` fakes one that just finished. Demo prints show a sample slicer preview.

## Security

The page and its JSON have no login, and anyone who can reach the port can see the printers' cameras. Run it on a trusted network, or set `bind = "127.0.0.1"` and put it behind a proxy that asks for a password. printer-glance only reads from Moonraker, except for the Snapmaker camera keepalive.

## Tests

```sh
python3 -m unittest discover -s tests
```

## License

MIT. See `LICENSE`.
