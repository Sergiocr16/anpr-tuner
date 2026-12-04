"""Pruebas sin red: python3 -m unittest discover -s tests"""
import io
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from PIL import Image  # noqa: E402

from anpr_tuner import config as C, discovery, events, isapi, quality  # noqa: E402
from anpr_tuner.engine import Agent  # noqa: E402
from anpr_tuner.store import Store  # noqa: E402

IMAGE_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<ImageChannel xmlns="http://www.hikvision.com/ver20/XMLSchema">
<id>1</id><enabled>true</enabled>
<Shutter><ShutterLevel>1/100</ShutterLevel></Shutter>
<Gain><GainLevel>50</GainLevel></Gain>
<Color><brightnessLevel>50</brightnessLevel><contrastLevel>50</contrastLevel></Color>
</ImageChannel>"""
IMAGE_CAPS = b"""<?xml version="1.0" encoding="UTF-8"?>
<ImageChannel xmlns="http://www.hikvision.com/ver20/XMLSchema">
<id>1</id><enabled opt="true,false">true</enabled>
<Shutter><ShutterLevel opt="1/25,1/50,1/100,1/250,1/500,1/1000">1/100</ShutterLevel></Shutter>
<Gain><GainLevel min="0" max="100">50</GainLevel></Gain>
<Color><brightnessLevel min="0" max="100"/><contrastLevel min="0" max="100"/></Color>
</ImageChannel>"""


def jpeg(w, h, val=128, stripes=True):
    im = Image.new("L", (w, h), val)
    if stripes:
        for x in range(0, w, 6):
            for y in range(h):
                im.putpixel((x, y), 20)
    b = io.BytesIO()
    im.convert("RGB").save(b, "JPEG")
    return b.getvalue()


class FakeCamera:
    """Simula /ISAPI/Image/channels/1 con GET/PUT."""
    def __init__(self):
        self.doc = IMAGE_XML
        self.writable_paths = set()
        self.puts = []

    def get(self, path, **kw):
        r = type("R", (), {})()
        r.status_code = 200 if path == "/ISAPI/Image/channels/1" else 404
        r.content = self.doc
        return r

    def get_doc(self, path):
        return isapi.parse_xml(self.doc)

    def read_value(self, path, selector):
        root, _ = self.get_doc(path)
        return isapi.find(root, selector).text

    def write_value(self, path, selector, value):
        isapi.Client.check_writable(self, path)
        root, ns = self.get_doc(path)
        el = isapi.find(root, selector)
        before = el.text
        el.text = str(value)
        self.doc = isapi.to_bytes(root, ns)
        self.puts.append((selector[-1], value))
        return before, self.read_value(path, selector)


class TestGuards(unittest.TestCase):
    def test_forbidden_paths(self):
        c = isapi.Client("h", "u", "p")
        for bad in ("/ISAPI/System/IO/outputs/1/trigger",
                    "/ISAPI/Traffic/channels/1/licensePlateAuditData",
                    "/ISAPI/Security/users/1", "/ISAPI/System/Network/interfaces/1",
                    "/ISAPI/System/reboot", "/ISAPI/System/factoryDefault",
                    "/ISAPI/System/updateFirmware", "/ISAPI/Event/triggers/ANPR-1"):
            c.writable_paths.add(bad)  # aunque se registre por error
            with self.assertRaises(isapi.WriteForbidden):
                c.check_writable(bad)

    def test_unverified_path(self):
        c = isapi.Client("h", "u", "p")
        with self.assertRaises(isapi.WriteForbidden):
            c.check_writable("/ISAPI/Image/channels/1")
        c.writable_paths.add("/ISAPI/Image/channels/1")
        c.check_writable("/ISAPI/Image/channels/1")


class TestWindows(unittest.TestCase):
    def test_contains(self):
        w = C.Window("m", ["monday"], C._hhmm("06:00"), C._hhmm("09:00"))
        self.assertTrue(w.contains(datetime(2026, 12, 7, 6, 0)))   # lunes
        self.assertFalse(w.contains(datetime(2026, 12, 7, 9, 0)))
        self.assertFalse(w.contains(datetime(2026, 12, 8, 7, 0)))  # martes

    def test_midnight(self):
        w = C.Window("n", ["monday"], C._hhmm("22:00"), C._hhmm("02:00"))
        self.assertTrue(w.contains(datetime(2026, 12, 7, 23, 0)))
        self.assertTrue(w.contains(datetime(2026, 12, 8, 1, 0)))   # martes madrugada
        self.assertFalse(w.contains(datetime(2026, 12, 7, 1, 0)))


class TestDiscovery(unittest.TestCase):
    def test_derive(self):
        p = discovery.derive_params("image", "/ISAPI/Image/channels/1", IMAGE_XML, IMAGE_CAPS)
        roles = {v["role"] for v in p.values()}
        self.assertIn("exposure_time", roles)
        self.assertIn("gain", roles)
        self.assertNotIn("image:id", p)


class TestEvents(unittest.TestCase):
    def test_multipart(self):
        xml = (b'<EventNotificationAlert><eventType>ANPR</eventType><dateTime>x</dateTime>'
               b'<ANPR><licensePlate>ABC123</licensePlate><confidenceLevel>97</confidenceLevel>'
               b'<direction>forward</direction></ANPR></EventNotificationAlert>')
        img = jpeg(100, 30)
        body = (b"--bnd\r\nContent-Type: application/xml\r\nContent-Length: %d\r\n\r\n" % len(xml) + xml +
                b"\r\n--bnd\r\nContent-Type: image/jpeg\r\nContent-ID: licensePlatePicture.jpg\r\n"
                b"Content-Length: %d\r\n\r\n" % len(img) + img + b"\r\n")

        class R:
            headers = {"Content-Type": "multipart/mixed; boundary=bnd"}
            def iter_content(self, n):
                for i in range(0, len(body), 7):
                    yield body[i:i + 7]
        parts = list(events.iter_parts(R()))
        self.assertEqual(len(parts), 2)
        ev = events.parse_event(parts[0][1], parts[0][0]["content-type"])
        self.assertEqual(ev["plate"], "ABC123")
        self.assertEqual(ev["confidence"], 97)
        self.assertEqual(parts[1][1], img)

    def test_unknown_plate(self):
        xml = b'<a><eventType>ANPR</eventType><licensePlate>unknown</licensePlate></a>'
        self.assertEqual(events.parse_event(xml, "application/xml")["plate"], "")


class TestQuality(unittest.TestCase):
    def test_metrics(self):
        m = quality.plate_metrics(jpeg(96, 30))
        self.assertEqual(m["plate_w"], 96)
        self.assertIn("F_placa_pequena", quality.diagnose(m))
        self.assertTrue(quality.plate_format_ok("ABC123"))
        self.assertTrue(quality.plate_format_ok("CL387765"))
        self.assertFalse(quality.plate_format_ok("A1"))


class TestEngine(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        cfg = os.path.join(self.tmp, "c.yaml")
        with open(cfg, "w") as f:
            f.write("""
global: {data_dir: data, utc_offset_hours: -6}
cameras:
  - id: cam1
    operating_mode: commissioning
    tuning_windows: [{name: todo, start: "00:00", end: "23:59"}]
    minimum_vehicle_samples: 10
    baseline_samples: 10
    change_cooldown_minutes: 0
    allowed_parameters: all_verified
""")
        self.s = C.load(cfg)
        self.cam = self.s.cameras[0]
        d = os.path.join(self.s.data_dir, "cam1")
        os.makedirs(d)
        params = discovery.derive_params("image", "/ISAPI/Image/channels/1", IMAGE_XML, IMAGE_CAPS)
        for p in params.values():
            p["write_verified"] = True
        with open(os.path.join(d, "verified_params.json"), "w") as f:
            json.dump(params, f)
        self.params = params
        self.store = Store(os.path.join(self.s.data_dir, "t.db"))
        self.fake = FakeCamera()
        self.ag = Agent(self.s, self.cam, self.store, self.fake, lambda m: None)

    def feed(self, n, read_ok):
        for i in range(n):
            self.ag.on_event({"received_ts": time.time(), "plate": "ABC123" if read_ok(i) else "",
                              "confidence": 90, "direction": "forward", "lane": "1",
                              "plate_type": "", "event_type": "anpr", "pictures": [],
                              "images": {"licensePlatePicture": jpeg(96, 30),
                                         "vehiclePicture": jpeg(400, 300, 100, False)}})

    def start_experiment(self):
        self.ag.tick()
        self.feed(12, lambda i: i % 2 == 0)  # linea base 50%
        self.ag.tick()
        exp = self.ag.state("experiment")
        self.assertIsNotNone(exp, "debio iniciar un experimento")
        exp["warm_until"] = time.time() - 1  # saltar estabilizacion
        self.ag.set_state("experiment", exp)
        return exp

    def test_keep_when_better(self):
        exp = self.start_experiment()
        self.feed(30, lambda i: True)
        self.ag.tick()
        r = self.store.one("select status from experiments where id=?", exp["id"])
        self.assertEqual(r["status"], "kept")
        h, _ = self.store.stable("cam1", "todo")
        self.assertEqual(h, exp["new_hash"])

    def test_revert_when_worse(self):
        exp = self.start_experiment()
        self.feed(12, lambda i: False)
        self.ag.tick()
        r = self.store.one("select status from experiments where id=?", exp["id"])
        self.assertEqual(r["status"], "reverted")
        self.assertEqual(self.ag.read_current(force=True)[exp["key"]], exp["old"])

    def test_report(self):
        from anpr_tuner import report
        self.start_experiment()
        self.feed(30, lambda i: True)
        self.ag.tick()
        p = report.build(self.s, self.store, [(self.cam, self.params, {"mode": "commissioning"})])
        html = open(p).read()
        self.assertIn("Horario recomendado", html)
        self.assertIn("ABC123", html)
        self.assertIn("kept", html)


if __name__ == "__main__":
    unittest.main()
