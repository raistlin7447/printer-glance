import sys
import unittest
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
        self.assertEqual(server.pick_camera(webcams, "http://p.local"), "http://p.local/webcam/?action=snapshot")
        self.assertEqual(server.pick_camera([{"snapshot_url": "https://cam/x.jpg"}], "http://p"), "https://cam/x.jpg")
        self.assertEqual(server.pick_camera([], "http://p"), "")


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


if __name__ == "__main__":
    unittest.main()
