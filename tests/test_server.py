import io
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server  # noqa: E402

PRINTER = {"id": "p", "name": "P"}


class Config(unittest.TestCase):
    def test_defaults_and_derived_urls(self):
        cfg = server.load_config('[[printer]]\nname = "My Voron"\nmoonraker = "voron.local"\n')
        p = cfg["printers"][0]
        self.assertEqual(cfg["port"], 7180)
        self.assertEqual(p["id"], "my-voron")
        self.assertEqual(p["moonraker"], "http://voron.local:7125")
        self.assertEqual(p["web"], "http://voron.local")
        self.assertIsNone(p["camera"])

    def test_explicit_port_and_empty_camera_are_kept(self):
        cfg = server.load_config('[[printer]]\nname = "A"\nmoonraker = "http://10.0.0.5:7126/"\ncamera = ""\n')
        p = cfg["printers"][0]
        self.assertEqual(p["moonraker"], "http://10.0.0.5:7126")
        self.assertEqual(p["camera"], "")

    def test_video_is_live_unless_turned_off_globally_or_per_printer(self):
        cfg = server.load_config('[[printer]]\nname = "A"\nmoonraker = "a"\n[[printer]]\nname = "B"\nmoonraker = "b"\nvideo = "snapshot"\n')
        self.assertEqual([p["video"] for p in cfg["printers"]], ["live", "snapshot"])
        self.assertEqual((cfg["fps"], cfg["snapshot_seconds"]), (10.0, 2.0))
        cfg = server.load_config('video = "snapshot"\n[[printer]]\nname = "A"\nmoonraker = "a"\n')
        self.assertEqual(cfg["printers"][0]["video"], "snapshot")

    def test_errors_name_the_problem(self):
        cases = {
            'port = "80"\n[[printer]]\nname = "A"\nmoonraker = "a"\n': "port must be a whole number",
            'colour = 1\n[[printer]]\nname = "A"\nmoonraker = "a"\n': "unknown setting: colour",
            'port = 80\n': "add at least one",
            '[[printer]]\nname = "A"\n': "name and moonraker are required",
            '[[printer]]\nname = "A"\nmoonraker = "a"\n[[printer]]\nname = "A"\nmoonraker = "b"\n': "two printers have the id 'a'",
            '[[printer]]\nname = "A"\nmoonraker = "a"\ncamera_keepalive = "x"\n': "camera_keepalive must be one of",
            '[[printer]\n': "not valid TOML",
            'port = 70000\n[[printer]]\nname = "A"\nmoonraker = "a"\n': "port must be between",
            '[[printer]]\nname = "A"\nmoonraker = "https://a"\ncamera_keepalive = "snapmaker-monitor"\n': "needs an http://",
            'printer = [1]\n': "printer 1 must be a",
            '[[printer]]\nname = 5\nmoonraker = "a"\n': "name must be text",
            '[[printer]]\nname = "A"\nmoonraker = "a"\ncamera = 0\n': "camera must be text",
            '[[printer]]\nname = "A"\nmoonraker = "a"\nid = "My Printer"\n': "id may use only",
            'video = "on"\n[[printer]]\nname = "A"\nmoonraker = "a"\n': "video must be one of",
            '[[printer]]\nname = "A"\nmoonraker = "a"\nvideo = "off"\n': "printer 1: video must be one of",
            'fps = 0\n[[printer]]\nname = "A"\nmoonraker = "a"\n': "fps must be more than 0",
            'snapshot_seconds = 0.1\n[[printer]]\nname = "A"\nmoonraker = "a"\n': "snapshot_seconds must be at least",
            'screen_sleep_minutes = inf\n[[printer]]\nname = "A"\nmoonraker = "a"\n': "screen_sleep_minutes must be a finite",
            'done_minutes = nan\n[[printer]]\nname = "A"\nmoonraker = "a"\n': "done_minutes must be a finite",
            'poll_seconds = 0\n[[printer]]\nname = "A"\nmoonraker = "a"\n': "poll_seconds must be at least",
            'screen_sleep_minutes = -1\n[[printer]]\nname = "A"\nmoonraker = "a"\n': "screen_sleep_minutes must be 0",
        }
        for text, expected in cases.items():
            with self.subTest(expected=expected), self.assertRaisesRegex(ValueError, expected):
                server.load_config(text)


class Discovery(unittest.TestCase):
    def test_extruders_in_tool_order(self):
        objects = ["extruder10", "extruder", "extruder2", "extruder1", "extruder_stepper belt", "extruders"]
        self.assertEqual(server.find_extruders(objects), ["extruder", "extruder1", "extruder2", "extruder10"])

    def test_chamber_prefers_a_heater(self):
        objects = ["temperature_sensor chamber", "heater_generic chamber_heater", "temperature_sensor mcu"]
        self.assertEqual(server.find_chamber(objects), "heater_generic chamber_heater")
        self.assertEqual(server.find_chamber(["temperature_sensor Cavity"]), "temperature_sensor Cavity")
        self.assertEqual(server.find_chamber(["temperature_sensor mcu"]), "")

    def test_camera_skips_disabled_placeholder_and_script_urls(self):
        webcams = [
            {"enabled": False, "snapshot_url": "/off.jpg"},
            {"enabled": True, "snapshot_url": "http://your_IP:8080/?action=snapshot"},
            {"enabled": True, "snapshot_url": "javascript:(function(){})()"},
            {"enabled": True, "snapshot_url": "/webcam/?action=snapshot"},
        ]
        self.assertEqual(server.pick_camera(webcams, "http://p.local"), ("http://p.local/webcam/?action=snapshot", None))
        self.assertEqual(server.pick_camera([{"snapshot_url": "https://cam/x.jpg"}], "http://p"), ("https://cam/x.jpg", None))
        self.assertEqual(server.pick_camera([], "http://p"), ("", None))

    def test_camera_live_stream_by_service(self):
        def cam(service, stream):
            return [{"snapshot_url": "/webcam/snapshot.jpg", "service": service, "stream_url": stream}]
        web = "http://p"
        self.assertEqual(server.pick_camera(cam("webrtc-camerastreamer", "/webcam/webrtc"), web)[1], ("webrtc", "http://p/webcam/webrtc"))
        self.assertEqual(server.pick_camera(cam("mjpegstreamer", "/webcam/?action=stream"), web)[1],
                         ("mjpeg", "http://p/webcam/?action=stream"))
        self.assertIsNone(server.pick_camera(cam("mjpegstreamer-adaptive", "/webcam/?action=stream"), web)[1])
        self.assertIsNone(server.pick_camera(cam("iframe", "javascript:(function(){})()"), web)[1])
        self.assertIsNone(server.pick_camera(cam("mjpegstreamer", "http://your_IP:8080/?action=stream"), web)[1])


class Thumbnails(unittest.TestCase):
    def thumb(self, w, h, ext="png"):
        return {"width": w, "height": h, "size": 1, "relative_path": f".thumbs/a-{w}x{h}.{ext}"}

    def test_smallest_at_least_200_wins(self):
        thumbs = [self.thumb(48, 48), self.thumb(300, 300), self.thumb(220, 220), self.thumb(96, 96)]
        self.assertEqual(server.pick_thumbnail(thumbs), ".thumbs/a-220x220.png")

    def test_largest_when_none_is_big_enough(self):
        self.assertEqual(server.pick_thumbnail([self.thumb(48, 48), self.thumb(160, 120)]), ".thumbs/a-160x120.png")

    def test_skips_formats_a_browser_cannot_show(self):
        self.assertEqual(server.pick_thumbnail([self.thumb(300, 300, "qoi"), self.thumb(96, 96)]), ".thumbs/a-96x96.png")
        self.assertEqual(server.pick_thumbnail([self.thumb(300, 300, "qoi")]), "")
        self.assertEqual(server.pick_thumbnail(None), "")


class Metadata(unittest.TestCase):
    def printer(self, replies):
        def fake_moonraker(url, timeout=3, body=None):
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply
        original, server.moonraker = server.moonraker, fake_moonraker
        self.addCleanup(setattr, server, "moonraker", original)
        cfg = server.load_config('[[printer]]\nname = "A"\nmoonraker = "a"\n')
        return server.Printer(cfg["printers"][0], cfg)

    def meta(self, modified):
        return {"estimated_time": 600, "modified": modified,
                "thumbnails": [{"width": 300, "height": 300, "relative_path": ".thumbs/c-300x300.png"}]}

    def test_a_failed_request_is_retried(self):
        p = self.printer([TimeoutError("slow"), self.meta(1.0)])
        self.assertEqual(p.metadata("c.gcode"), {})
        self.assertEqual(p.metadata("c.gcode"), {})  # too soon to ask again
        p.meta_retry_at = 0
        self.assertEqual(p.metadata("c.gcode")["estimated_time"], 600)
        self.assertTrue(p.thumb_key())

    def test_a_new_print_of_the_same_name_fetches_again_and_gets_a_new_thumbnail_key(self):
        p = self.printer([self.meta(1.0), self.meta(2.0)])
        p.metadata("c.gcode")
        first = p.thumb_key()
        p.metadata("c.gcode")  # same print: no request
        p.metadata("c.gcode", refresh=True)
        self.assertNotEqual(p.thumb_key(), first)


class Hosts(unittest.TestCase):
    def test_only_addresses_and_this_machine_may_change_settings(self):
        me = server.socket.gethostname().split(".")[0]
        for host in ("192.168.2.24:7180", "[::1]:7180", "localhost:7180", f"{me}:7180", f"{me}.local"):
            self.assertTrue(server.known_host(host), host)
        for host in ("evil.example:7180", "printers.attacker.test", ""):
            self.assertFalse(server.known_host(host), host)


class ThumbnailKey(unittest.TestCase):
    def test_a_stale_key_gets_no_thumbnail(self):
        cfg = server.load_config('[[printer]]\nname = "A"\nmoonraker = "a"\n')
        p = server.Printer(cfg["printers"][0], cfg)
        p.thumb_url, p.thumb_id = "http://a:7125/server/files/gcodes/.thumbs/new-300x300.png", "0a1b2c3d4e"
        p.thumb_bytes = (p.thumb_id, b"png")
        self.assertEqual(p.thumbnail(p.thumb_key()), (b"png", "image/png"))
        with self.assertRaises(FileNotFoundError):
            p.thumbnail("0123456789")


class Settings(unittest.TestCase):
    TOML = '[[printer]]\nname = "A"\nmoonraker = "a"\n[[printer]]\nname = "B"\nmoonraker = "b"\nthumbnail = false\n'

    def editor(self, d):
        cfg = server.load_config(self.TOML)
        printers = [server.Printer(c, cfg) for c in cfg["printers"]]
        return server.SettingsEditor(self.TOML, Path(d) / "changes.json", cfg, printers, {}), cfg, printers

    def test_new_settings_have_defaults_and_types(self):
        cfg = server.load_config(self.TOML)
        self.assertEqual((cfg["done_minutes"], cfg["thumbnail"], cfg["learn_prep"], cfg["stay_on_while_printing"]),
                         (15.0, True, True, True))
        self.assertEqual([p["thumbnail"] for p in cfg["printers"]], [True, False])
        for text, expected in {'thumbnail = 1\n' + self.TOML: "thumbnail must be true or false",
                               'port = true\n' + self.TOML: "port must be a whole number",
                               'done_minutes = -1\n' + self.TOML: "done_minutes must be 0 or more"}.items():
            with self.subTest(expected=expected), self.assertRaisesRegex(ValueError, expected):
                server.load_config(text)

    def test_a_change_applies_at_once_and_is_saved(self):
        with tempfile.TemporaryDirectory() as d:
            editor, cfg, printers = self.editor(d)
            result = editor.change({"settings": {"fps": 5, "learn_prep": False}, "printers": {"a": {"video": "snapshot"}}})
            self.assertEqual((cfg["fps"], cfg["learn_prep"], printers[0].cfg["video"]), (5, False, "snapshot"))
            self.assertEqual(result["settings"]["fps"], 5)
            saved = json.loads((Path(d) / "changes.json").read_text(encoding="utf-8"))
            again = server.load_config(self.TOML, saved)
            self.assertEqual((again["fps"], again["printers"][0]["video"], again["printers"][1]["video"]), (5, "snapshot", "live"))

    def test_bad_changes_are_refused_and_change_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            editor, cfg, printers = self.editor(d)
            for body, expected in [({"settings": {"fps": 0}}, "fps must be"),
                                   ({"settings": {"port": 80}}, "port can't be changed here"),
                                   ({"printers": {"zz": {"video": "live"}}}, "no printer 'zz'"),
                                   ({"printers": {"a": {"moonraker": "x"}}}, "moonraker can't be changed here"),
                                   ({"printers": {"a": {"thumbnail": "no"}}}, "thumbnail must be true or false"),
                                   ([], "expected")]:
                with self.subTest(expected=expected), self.assertRaisesRegex(ValueError, expected):
                    editor.change(body)
            self.assertEqual(cfg["fps"], 10.0)
            self.assertFalse((Path(d) / "changes.json").exists())


class SettingsApi(unittest.TestCase):
    def test_only_json_posts_change_settings(self):
        toml = '[[printer]]\nname = "A"\nmoonraker = "a"\ncamera = ""\n'
        cfg = server.load_config(toml)
        printers = [server.Printer(c, cfg) for c in cfg["printers"]]
        with tempfile.TemporaryDirectory() as d:
            editor = server.SettingsEditor(toml, Path(d) / "c.json", cfg, printers, {})
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(printers, cfg, editor))
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            self.addCleanup(httpd.shutdown)
            url = f"http://127.0.0.1:{httpd.server_address[1]}/api/settings"
            body = json.dumps({"settings": {"fps": 5}}).encode()
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(urllib.request.Request(url, data=body, headers={"Content-Type": "text/plain"}), timeout=5)
            self.assertEqual(caught.exception.code, 400)
            self.assertEqual(cfg["fps"], 10.0)
            with urllib.request.urlopen(urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}), timeout=5) as r:
                self.assertEqual(json.load(r)["settings"]["fps"], 5)
            with urllib.request.urlopen(url, timeout=5) as r:
                self.assertEqual(json.load(r)["printers"][0]["id"], "a")


class PrepLearning(unittest.TestCase):
    def test_median_of_the_last_five_and_kept_across_restarts(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "state.json"
            times = server.PrepTimes(path)
            self.assertEqual(times.typical("u1"), 0.0)
            for s in (900, 100, 200, 300, 400, 500):
                times.add("u1", s)
            self.assertEqual(times.typical("u1"), 300)  # 900 fell out of the last five
            self.assertEqual(server.PrepTimes(path).typical("u1"), 300)

    def test_an_unreadable_file_starts_empty(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "state.json"
            path.write_text("not json", encoding="utf-8")
            self.assertEqual(server.PrepTimes(path).typical("u1"), 0.0)

    def test_poll_learns_the_time_to_the_first_layer(self):
        layers = {"layer": 0, "total": 100.0}

        def fake_moonraker(url, timeout=3, body=None):
            if "/printer/objects/list" in url:
                return {"objects": ["print_stats", "toolhead", "extruder", "heater_bed"]}
            if "/printer/objects/query" in url:
                return {"status": {"print_stats": {"state": "printing", "filename": "a.gcode", "print_duration": 50.0,
                                                   "total_duration": layers["total"],
                                                   "info": {"current_layer": layers["layer"], "total_layer": 10}},
                                   "display_status": {"progress": 0.01}, "webhooks": {"state": "ready"},
                                   "toolhead": {"extruder": "extruder"}, "extruder": {"temperature": 200, "target": 200}}}
            if "/history/list" in url:
                return {"jobs": []}
            if "/server/files/metadata" in url:
                return {"estimated_time": 1000}
            raise OSError("not faked")

        cfg = server.load_config('[[printer]]\nname = "A"\nmoonraker = "a"\ncamera = ""\n')
        times = server.PrepTimes()
        printer = server.Printer(cfg["printers"][0], cfg, times)
        original, server.moonraker = server.moonraker, fake_moonraker
        self.addCleanup(setattr, server, "moonraker", original)
        printer.poll()
        self.assertTrue(printer.snapshot()["preparing"])
        layers.update(layer=1, total=280.0)
        printer.poll()
        self.assertFalse(printer.snapshot()["preparing"])
        self.assertEqual(times.typical("a"), 280.0)
        printer.poll()  # later polls of the same print learn nothing more
        self.assertEqual(times.data["a"], [280.0])

    def test_a_pause_while_preparing_teaches_nothing(self):
        state = {"state": "printing", "layer": 0, "duration": 0.0}

        def fake_moonraker(url, timeout=3, body=None):
            if "/printer/objects/list" in url:
                return {"objects": ["print_stats", "toolhead", "extruder"]}
            if "/printer/objects/query" in url:
                return {"status": {"print_stats": {"state": state["state"], "filename": "b.gcode", "print_duration": state["duration"],
                                                   "total_duration": 900.0,
                                                   "info": {"current_layer": state["layer"], "total_layer": 10}},
                                   "display_status": {"progress": 0.01}, "webhooks": {"state": "ready"},
                                   "toolhead": {"extruder": "extruder"}, "extruder": {"temperature": 200, "target": 200}}}
            if "/history/list" in url:
                return {"jobs": []}
            return {}

        cfg = server.load_config('[[printer]]\nname = "A"\nmoonraker = "a"\ncamera = ""\n')
        times = server.PrepTimes()
        printer = server.Printer(cfg["printers"][0], cfg, times)
        original, server.moonraker = server.moonraker, fake_moonraker
        self.addCleanup(setattr, server, "moonraker", original)
        for step in ({}, {"state": "paused"}, {"state": "printing"}, {"layer": 1, "duration": 50.0}):
            state.update(step)
            printer.poll()
        self.assertFalse(printer.snapshot()["preparing"])
        self.assertEqual(times.typical("a"), 0.0)


class Formatting(unittest.TestCase):
    def test_pretty_file(self):
        self.assertEqual(server.pretty_file("sub/Benchy_PLA_1h2m.gcode"), "Benchy_PLA_1h2m")
        self.assertEqual(server.pretty_file("3mf/model/Cube.gcode/Metadata/plate_2.gcode"), "Cube (plate 2)")
        self.assertEqual(server.pretty_file("Cube.gcode.3mf"), "Cube")
        self.assertEqual(server.pretty_file(""), "")

    def test_time_left(self):
        self.assertIsNone(server.time_left(0.0, 0.0, None))
        self.assertEqual(server.time_left(0.0, 0.0, 3600), 3600)
        self.assertAlmostEqual(server.time_left(0.5, 1800, None), 1800)
        # halfway between the slicer's 1200 s left and the measured 1800 s left
        self.assertAlmostEqual(server.time_left(0.5, 1800, 3000), 1500)

    def test_time_left_from_m73_counts_from_the_first_layer(self):
        # M73 said 4% at the first layer and says 52% now, 600 s later: half of the printing is done
        left = server.time_left(0.52, 600, 1000, start=0.04, timed=True)
        self.assertAlmostEqual(left, 480 * 0.5 + 600 * 0.5)
        self.assertAlmostEqual(server.time_left(0.04, 0, 1000, start=0.04, timed=True), 960)


class Tools(unittest.TestCase):
    def test_hex_color_accepts_only_plain_hex(self):
        self.assertEqual(server.hex_color("e72f1dff"), "#E72F1D")
        self.assertEqual(server.hex_color("#00ff00"), "#00FF00")
        for bad in ("red;position:fixed", "#12345", None, 5):
            self.assertIsNone(server.hex_color(bad))

    EXTRUDERS = ["extruder", "extruder1"]

    def test_snapmaker_task_config(self):
        status = {"print_task_config": {"filament_exist": [True, False], "filament_color_rgba": ["E72F1DFF", "FFFFFFFF"],
                                        "filament_type": ["PLA", "NONE"]}}
        self.assertEqual(server.tool_list(status, self.EXTRUDERS, None), [
            {"color": "#E72F1D", "type": "PLA", "name": ""}, {"color": None, "type": "", "name": ""}])

    def test_afc_lists_every_lane_and_marks_the_loaded_one(self):
        status = {"AFC_lane lane2": {"unit": "Turtle_1", "lane": 2, "map": "T1", "prep": True, "tool_loaded": True,
                                     "color": "#00FF00", "material": "PETG"},
                  "AFC_lane lane1": {"unit": "Turtle_1", "lane": 1, "map": "T0", "prep": False, "load": False,
                                     "color": "#FFFFFF", "material": "NONE"}}
        self.assertEqual(server.tool_list(status, ["extruder"], None), [
            {"color": None, "type": "", "name": "", "label": "T0", "active": False},
            {"color": "#00FF00", "type": "PETG", "name": "", "label": "T1", "active": True}])

    def test_spoolman_only_for_a_single_tool(self):
        spool = {"color": "#775C97", "type": "PLA", "name": "Purple"}
        self.assertEqual(server.tool_list({}, ["extruder"], spool), [spool])
        self.assertIsNone(server.tool_list({}, self.EXTRUDERS, spool))
        self.assertIsNone(server.tool_list({}, ["extruder"], None))


class View(unittest.TestCase):
    def status(self, **print_stats):
        return {
            "print_stats": {"state": "printing", "filename": "a/Cube.gcode", "print_duration": 600,
                            "info": {"current_layer": 5, "total_layer": 50}, **print_stats},
            "display_status": {"progress": 0.25}, "webhooks": {"state": "ready"},
            "toolhead": {"extruder": "extruder1"},
            "extruder": {"temperature": 30, "target": 0}, "extruder1": {"temperature": 215, "target": 215},
            "heater_bed": {"temperature": 60, "target": 60},
            "temperature_sensor cavity": {"temperature": 35},
        }

    def test_printing_view_uses_active_tool_and_chamber(self):
        tools = [{"color": "#111111", "type": "PLA", "name": ""}, {"color": "#222222", "type": "PLA", "name": ""}]
        v = server.make_view(PRINTER, self.status(), ["extruder", "extruder1"], "temperature_sensor cavity", {}, tools)
        self.assertEqual((v["state"], v["file"], v["tool"], v["layer"], v["layers"]), ("printing", "Cube", 1, 5, 50))
        self.assertEqual([t["label"] for t in v["temps"]], ["Nozzle", "Bed", "Chamber"])
        self.assertEqual(v["temps"][0]["t"], 215)
        self.assertEqual([(t["label"], t["active"]) for t in v["tools"]], [("T0", False), ("T1", True)])
        self.assertAlmostEqual(v["left"], 1800)

    def test_preparing_until_the_first_extrusion(self):
        v = server.make_view(PRINTER, self.status(print_duration=0.0), ["extruder"], "", {"estimated_time": 3600}, None)
        self.assertEqual((v["state"], v["preparing"]), ("printing", True))
        v = server.make_view(PRINTER, self.status(), ["extruder"], "", {"estimated_time": 3600}, None)
        self.assertFalse(v["preparing"])
        self.assertIsNotNone(v["left"])

    def test_early_extrusion_still_prepares_until_the_first_layer(self):
        st = self.status(print_duration=150.0, info={"current_layer": 0, "total_layer": 45})
        st["display_status"]["progress"] = 0.01
        v = server.make_view(PRINTER, st, ["extruder"], "", {"estimated_time": 3600}, None)
        self.assertTrue(v["preparing"])
        st = self.status(print_duration=150.0, info={"current_layer": None, "total_layer": None})
        self.assertFalse(server.make_view(PRINTER, st, ["extruder"], "", {}, None)["preparing"])
        st = self.status(print_duration=150.0, info={"current_layer": None, "total_layer": 45})  # never reports a layer
        self.assertFalse(server.make_view(PRINTER, st, ["extruder"], "", {}, None)["preparing"])

    def test_preparing_time_left_adds_the_rest_of_the_usual_preparation(self):
        st = self.status(print_duration=0.0, total_duration=120.0)
        v = server.make_view(PRINTER, st, ["extruder"], "", {"estimated_time": 3600}, None, typical_prep=300.0)
        self.assertAlmostEqual(v["left"], 3600 + 180)
        st = self.status(print_duration=0.0, total_duration=500.0)  # longer than usual: only the print is left
        v = server.make_view(PRINTER, st, ["extruder"], "", {"estimated_time": 3600}, None, typical_prep=300.0)
        self.assertAlmostEqual(v["left"], 3600)
        self.assertIsNone(server.make_view(PRINTER, st, ["extruder"], "", {}, None, typical_prep=300.0)["left"])

    def test_m73_progress_is_told_apart_from_the_file_position(self):
        st = self.status(print_duration=600.0)
        st["display_status"]["progress"], st["virtual_sdcard"] = 0.52, {"progress": 0.4}  # M73 P52
        v = server.make_view(PRINTER, st, ["extruder"], "", {"estimated_time": 1000}, None, prep_s=0.0, prep_progress=0.04)
        self.assertAlmostEqual(v["left"], 480 * 0.5 + 600 * 0.5)
        st["virtual_sdcard"] = {"progress": 0.52}  # no M73: Klipper shows the file position
        v = server.make_view(PRINTER, st, ["extruder"], "", {"estimated_time": 1000}, None, prep_s=0.0, prep_progress=0.04)
        self.assertAlmostEqual(v["left"], 400 * 0.5 + 600 * 0.5)

    def test_time_left_leaves_out_the_preparation(self):
        st = self.status(print_duration=900.0)  # 25% done, of which 300 s were before the first layer
        v = server.make_view(PRINTER, st, ["extruder"], "", {}, None, prep_s=300.0)
        self.assertAlmostEqual(v["left"], 1800)

    def test_idle_has_no_time_left_and_klipper_errors_win(self):
        v = server.make_view(PRINTER, self.status(state="standby"), ["extruder"], "", {}, None)
        self.assertIsNone(v["left"])
        self.assertIsNone(v["tools"])
        st = self.status()
        st["webhooks"] = {"state": "shutdown", "state_message": "MCU shutdown"}
        v = server.make_view(PRINTER, st, ["extruder"], "", {}, None)
        self.assertEqual((v["state"], v["message"]), ("klippy", "MCU shutdown"))

    def test_lane_labels_and_active_flag_win_over_the_extruder(self):
        lanes = [{"color": None, "type": "", "name": "", "label": "T0", "active": False},
                 {"color": "#2", "type": "", "name": "", "label": "T1", "active": True}]
        v = server.make_view(PRINTER, self.status(), ["extruder"], "", {}, lanes)
        self.assertEqual([(t["label"], t["active"]) for t in v["tools"]], [("T0", False), ("T1", True)])

    def test_single_tool_is_labelled_spool(self):
        v = server.make_view(PRINTER, self.status(), ["extruder"], "", {}, [{"color": "#1", "type": "", "name": ""}])
        self.assertEqual(v["tools"][0]["label"], "Spool")


class FakeCamera(BaseHTTPRequestHandler):
    """An MJPEG stream of ten tiny frames sent at once, then the end of the stream."""

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=boundarydonotcross")
        self.end_headers()
        self.wfile.write(b"".join(b"--boundarydonotcross\r\nContent-Type: image/jpeg\r\nContent-Length: 5\r\n"
                                  b"X-Timestamp: 1.0\r\n\r\njpeg%d\r\n" % n for n in range(10)))

    def log_message(self, *args):
        pass


class NoLengthCamera(BaseHTTPRequestHandler):
    """An MJPEG stream whose parts carry no Content-Length."""

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=b")
        self.end_headers()
        self.wfile.write(b"--b\r\nContent-Type: image/jpeg\r\n\r\njpeg\r\n")

    def log_message(self, *args):
        pass


class StubPrinter:
    def __init__(self, url):
        self.cfg, self.url = {"id": "p"}, url

    def snapshot(self):
        return {"cam": True}

    def live(self, kind):
        return self.url if kind == "mjpeg" else ""


class Relay(unittest.TestCase):
    def serve(self, server_):
        threading.Thread(target=server_.serve_forever, daemon=True).start()
        self.addCleanup(server_.shutdown)
        return f"http://127.0.0.1:{server_.server_address[1]}"

    def test_relay_reframes_and_reconnects_the_camera_stream(self):
        camera = self.serve(ThreadingHTTPServer(("127.0.0.1", 0), FakeCamera))
        handler = server.make_handler([StubPrinter(camera + "/stream")], {"locale": "", "snapshot_seconds": 2.0, "fps": 1.0})
        glance = self.serve(ThreadingHTTPServer(("127.0.0.1", 0), handler))
        first = b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: 5\r\n\r\njpeg0\r\n"
        with urllib.request.urlopen(glance + "/live/p", timeout=5) as r:
            self.assertIn("boundary=frame", r.headers["Content-Type"])
            self.assertEqual(r.read(len(first)), first)
            # the fake camera's stream ends after ten frames, so the next frame comes from a reconnection
            self.assertEqual(r.read(len(first)), first)

    def test_relay_answers_502_when_the_stream_has_no_usable_frame(self):
        camera = self.serve(ThreadingHTTPServer(("127.0.0.1", 0), NoLengthCamera))
        handler = server.make_handler([StubPrinter(camera + "/stream")], {"locale": "", "snapshot_seconds": 2.0, "fps": 1.0})
        glance = self.serve(ThreadingHTTPServer(("127.0.0.1", 0), handler))
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(glance + "/live/p", timeout=10)
        self.assertEqual(caught.exception.code, 502)

    def test_relay_answers_502_when_the_camera_is_down(self):
        handler = server.make_handler([StubPrinter("http://127.0.0.1:9/none")], {"locale": "", "snapshot_seconds": 2.0, "fps": 1.0})
        glance = self.serve(ThreadingHTTPServer(("127.0.0.1", 0), handler))
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(glance + "/live/p", timeout=5)
        self.assertEqual(caught.exception.code, 502)


class Pacing(unittest.TestCase):
    def test_frames_parse_by_content_length(self):
        data = (b"--b\r\nContent-Type: image/jpeg\r\nContent-Length: 3\r\n\r\nabc\r\n"
                b"--b\r\ncontent-length: 2\r\n\r\nde\r\n--b\r\nContent-Type: image/jpeg\r\n\r\nxyz")
        self.assertEqual(list(server.mjpeg_frames(io.BytesIO(data))), [b"abc", b"de"])

    def test_pace_averages_the_fps_setting(self):
        due, sent = 0.0, 0
        for n in range(150):  # 10 seconds of a 15 fps camera, capped at 10 fps
            due_next = server.pace(due, n / 15, 0.1)
            if due_next is not None:
                due, sent = due_next, sent + 1
        self.assertAlmostEqual(sent, 100, delta=2)

    def test_pace_does_not_burst_after_a_gap(self):
        due = server.pace(0.0, 100.0, 0.1)
        self.assertAlmostEqual(due, 100.1)
        self.assertIsNone(server.pace(due, 100.01, 0.1))

if __name__ == "__main__":
    unittest.main()
