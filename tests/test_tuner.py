"""Pruebas sin red: python3 -m unittest discover -s tests"""
import io
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import time as datetime_time
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from PIL import Image  # noqa: E402

from anpr_tuner import config as C, discovery, events, isapi, quality, scenes  # noqa: E402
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
        rect_xml = (b'<EventNotificationAlert><eventType>ANPR</eventType><ANPR><line>1</line>'
                    b'<pictureInfoList><pictureInfo><type>detectionPicture</type><plateRect><X>0</X>'
                    b'<Y>0</Y><width>0</width><height>0</height></plateRect><vehicelRect><X>512</X>'
                    b'<Y>58</Y><width>240</width><height>325</height></vehicelRect></pictureInfo>'
                    b'</pictureInfoList></ANPR></EventNotificationAlert>')
        ev2 = events.parse_event(rect_xml, "application/xml")
        self.assertEqual(ev2["vehicle_rect"]["X"], "512")
        self.assertEqual(ev2["lane"], "1")
        cam = C.Camera("c", "", "P", [], lane_x=(0.0, 450.0))
        self.assertFalse(cam.in_lane(ev2["vehicle_rect"]))
        self.assertTrue(cam.in_lane({"X": "27", "width": "290"}))
        self.assertTrue(cam.in_lane(None))

        # lectura sin esperar a juntar el bloque completo (raw.read1)
        class Raw:
            def __init__(self):
                self.pos = 0
            def read1(self, n):
                b = body[self.pos:self.pos + min(n, 300)]
                self.pos += len(b)
                return b

        class R2:
            headers = {"Content-Type": "multipart/mixed; boundary=bnd"}
            raw = Raw()
        self.assertEqual(len(list(events.iter_parts(R2()))), 2)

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


class TestExamples(unittest.TestCase):
    def test_best_typical_worst(self):
        rows = [{"crop_path": f"c{i}", "format_ok": int(i != 0), "quality": q}
                for i, q in enumerate([0.9, 0.2, 0.5, 0.7, 0.4])]
        got = dict((lab, r["crop_path"]) for lab, r in quality.pick_examples(rows))
        self.assertEqual(got, {"Mejor": "c3", "Típica": "c2", "Peor": "c0"})
        one = quality.pick_examples(rows[:1])
        self.assertEqual([lab for lab, _ in one], ["Mejor"])  # sin repetir foto
        self.assertEqual(quality.pick_examples([]), [])


class TestSplitImages(unittest.TestCase):
    def test_only_plate_crop(self):
        crop = jpeg(144, 96)
        c, sc = quality.split_images({'attachment; filename="licensePlatePicture.jpg"': crop}, [])
        self.assertIs(c, crop)
        self.assertIsNone(sc)  # la luz no se mide sobre la placa

    def test_crop_and_scene(self):
        crop, scene = jpeg(144, 96), jpeg(800, 600, 90, False)
        c, sc = quality.split_images({"img0": scene, "img1": crop}, [])
        self.assertIs(c, crop)
        self.assertIs(sc, scene)


VD_XML = b"""<VehicleDetectCfg xmlns="http://www.hikvision.com/ver20/XMLSchema"><LaneList size="2">
<Lane><laneId>1</laneId><RegionCoordinatesList><RegionCoordinates><positionX>151</positionX>
<positionY>0</positionY></RegionCoordinates><RegionCoordinates><positionX>1</positionX>
<positionY>669</positionY></RegionCoordinates></RegionCoordinatesList></Lane>
<Lane><laneId>2</laneId><RegionCoordinatesList><RegionCoordinates><positionX>855</positionX>
<positionY>17</positionY></RegionCoordinates><RegionCoordinates><positionX>169</positionX>
<positionY>870</positionY></RegionCoordinates></RegionCoordinatesList></Lane>
</LaneList></VehicleDetectCfg>"""


class TestLaneZone(unittest.TestCase):
    def test_camera_lines(self):
        lines = quality.lane_lines(VD_XML)
        self.assertEqual(len(lines), 2)
        r = lambda x, y, w, h: {"X": str(x), "Y": str(y), "width": str(w), "height": str(h)}
        # vehiculos reales de la primera camara (2026-12-03)
        self.assertTrue(quality.in_lane_zone(lines, r(27, 54, 290, 325)))
        self.assertTrue(quality.in_lane_zone(lines, r(265, 128, 240, 325)))
        self.assertFalse(quality.in_lane_zone(lines, r(512, 58, 240, 325)))  # otro carril
        self.assertTrue(quality.in_lane_zone(None, r(512, 58, 240, 325)))
        self.assertTrue(quality.in_lane_zone(lines, None))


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
    low_traffic: off
    start_margin_minutes: 0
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
        self.sid = self.store.start_session("cam1", 24)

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

    def test_panel_without_login(self):
        import threading, urllib.request
        import tuner
        srv = tuner.start_panel(self.s, {}, self.store, [self.cam], "127.0.0.1", 0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{srv.server_address[1]}/") as r:
                self.assertEqual(r.status, 200)
        finally:
            srv.shutdown()

    def test_write_env(self):
        p = os.path.join(self.tmp, "e.env")
        with open(p, "w") as f:
            f.write("# comentario\nA=1\nCAM_X_PASS=vieja\n")
        C.write_env(p, {"CAM_X_PASS": "nueva", "CAM_X_HOST": "10.0.0.2"})
        txt = open(p).read()
        self.assertIn("# comentario", txt)
        self.assertIn("A=1", txt)
        self.assertIn("CAM_X_PASS=nueva", txt)
        self.assertNotIn("vieja", txt)
        self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)
        self.assertTrue(C.HOST_RE.match("192.168.68.100"))
        self.assertFalse(C.HOST_RE.match("1.2.3.4/../x"))

    def test_retention(self):
        exp = self.start_experiment()
        self.feed(5, lambda i: True)
        old = time.time() - 40 * 86400
        self.store.x("update events set ts=?", old)  # todo "viejo"
        crops = [r["crop_path"] for r in self.store.q("select crop_path from events")]
        self.assertTrue(all(os.path.exists(os.path.join(self.ag.dir, c)) for c in crops))
        self.ag.cleanup()
        left = [r["crop_path"] for r in self.store.q(
            "select crop_path from events where crop_path is not null")]
        # quedan los del experimento y el mejor de la linea base; el resto se borra
        self.assertLess(len(left), len(crops))
        self.assertTrue(self.store.one("select count(*) c from events where experiment_id=?"
                                       " and crop_path is not null", exp["id"])["c"] > 0)
        for c in set(crops) - set(left):
            self.assertFalse(os.path.exists(os.path.join(self.ag.dir, c)))
        self.assertFalse(any(f.endswith("-scene.jpg") for _, _, fs in
                             os.walk(os.path.join(self.ag.dir, "captures")) for f in fs))

    def test_other_lane_ignored(self):
        self.cam.lane_x = (0.0, 450.0)
        self.ag.read_current(force=True)
        base = {"received_ts": time.time(), "plate": "", "confidence": 0, "direction": "forward",
                "lane": "1", "plate_type": "", "event_type": "anpr", "pictures": [],
                "images": {"vehiclePicture": jpeg(400, 300, 100, False)}}
        self.ag.on_event(dict(base, vehicle_rect={"X": "512", "Y": "58", "width": "240", "height": "325"}))
        self.ag.on_event(dict(base, vehicle_rect={"X": "27", "Y": "54", "width": "290", "height": "325"}))
        rows = self.store.q("select ignored from events order by id")
        self.assertEqual([r["ignored"] for r in rows], ["otro carril", None])
        self.assertEqual(self.store.stats("cam1", self.ag.current_hash)["n"], 1)

    def test_other_lane_by_camera_lines(self):
        self.ag.lane_lines = quality.lane_lines(VD_XML)
        self.ag.read_current(force=True)
        base = {"received_ts": time.time(), "plate": "", "confidence": 0, "direction": "forward",
                "lane": "1", "plate_type": "", "event_type": "anpr", "pictures": [],
                "images": {"vehiclePicture": jpeg(400, 300, 100, False)}}
        self.ag.on_event(dict(base, vehicle_rect={"X": "512", "Y": "58", "width": "240", "height": "325"}))
        self.assertEqual(self.store.one("select ignored from events")["ignored"], "otro carril")

    def test_shutter_cap_and_directions(self):
        from anpr_tuner import engine
        self.ag.read_current(force=True)
        key = "image:Shutter/ShutterLevel"   # actual 1/100
        self.assertEqual(self.ag.next_value(key, -1), "1/250")
        self.cam.limits["exposure_time"] = C.Limit(0.00001, 0.004, 1)
        self.assertIsNone(self.ag.next_value(key, +1))  # 1/50 pasa el tope de 1/250
        self.assertEqual(self.ag.next_value(key, -1), "1/250")
        # fantasmas: WDR y HLC hacia apagado; quemada: ganancia abajo primero
        self.assertIn(("wdr", -1), engine.MOVES["C_motion_blur"])
        self.assertIn(("hlc", -1), engine.MOVES["C_motion_blur"])
        self.assertEqual(engine.MOVES["A_sobreexposicion"][0], ("gain", -1))
        self.assertNotIn(("wdr_level", +1), engine.MOVES["_sin_lectura"])

    def test_wdr_enum_order(self):
        self.ag.params["w"] = {"type": "enum", "role": "wdr", "options": ["close", "open", "auto"],
                               "path": "/ISAPI/Image/channels/1", "selector": ["WDR", "mode"]}
        self.ag.actual["w"] = "close"
        self.assertEqual(self.ag.next_value("w", +1), "auto")
        self.assertIsNone(self.ag.next_value("w", -1))
        self.ag.actual["w"] = "open"
        self.assertEqual(self.ag.next_value("w", -1), "auto")

    def test_delete_day(self):
        exp = self.start_experiment()
        self.feed(30, lambda i: True)
        self.ag.tick()
        self.assertEqual(self.store.stable("cam1", "todo")[0], exp["new_hash"])  # aprendio algo
        with self.assertRaises(ValueError):
            self.store.delete_session("cam1", self.sid)  # en curso: no se borra
        self.store.end_session("cam1", "stopped")
        sess, crops, n_ev, n_ex = self.store.delete_session("cam1", self.sid)
        self.assertEqual((sess["day"], n_ex), (1, 1))
        self.assertGreater(n_ev, 0)
        self.assertTrue(crops)
        self.assertEqual(self.store.one("select count(*) c from events where session_id=?", self.sid)["c"], 0)
        self.assertEqual(self.store.sessions("cam1"), [])
        self.assertEqual(self.store.stable("cam1", "todo"), (None, None))  # olvida lo aprendido
        with self.assertRaises(KeyError):
            self.store.delete_session("cam1", self.sid)

    def test_no_session_no_experiment(self):
        self.store.end_session("cam1", "stopped")
        self.ag.tick()
        self.feed(12, lambda i: i % 2 == 0)
        self.ag.tick()
        self.assertIsNone(self.ag.state("experiment"))

    def test_session_expiry_restores_initial(self):
        exp = self.start_experiment()
        self.store.x("update sessions set ends_ts=? where id=?", time.time() - 1, self.sid)
        self.ag.tick()
        self.assertIsNone(self.store.active_session("cam1"))
        self.assertIsNone(self.ag.state("experiment"))
        self.assertEqual(self.ag.read_current(force=True)[exp["key"]], exp["old"])
        st = self.store.one("select status from sessions where id=?", self.sid)["status"]
        self.assertEqual(st, "finished")

    def test_second_day_numbering(self):
        self.store.end_session("cam1", "finished")
        sid2 = self.store.start_session("cam1", 24)
        self.assertEqual(self.store.one("select day from sessions where id=?", sid2)["day"], 2)
        self.assertIsNone(self.store.start_session("cam1", 24))  # una a la vez

    def test_panel(self):
        from anpr_tuner import report
        exp = self.start_experiment()
        self.feed(30, lambda i: True)
        self.ag.tick()
        for view in ("todo", str(self.sid)):
            page = report.render(self.store, [(self.cam, self.params, {"connected": True})], view)
            self.assertIn("Cómo se ve la placa en cada mejora", page)
            self.assertIn("Mejora 1", page)
            self.assertIn("Día 1", page)
            self.assertIn("Detener prueba", page)
            self.assertIn("Típica", page)
            self.assertIn("Peor", page)
            self.assertNotIn("confirm(", page)
            self.assertNotIn("alert(", page)
            self.assertIn("<dialog id=dlg", page)
            self.assertIn("Resumen de mejora", page)

    def test_http_endpoints(self):
        import base64, threading, urllib.request, urllib.error
        import tuner
        envp = os.path.join(self.tmp, ".env")
        with open(envp, "w") as f:
            f.write("PANEL_USER=u\nPANEL_PASS=clave1234\n")
        os.chmod(envp, 0o600)
        srv = tuner.start_panel(self.s, {"PANEL_USER": "u", "PANEL_PASS": "clave1234", "__path__": envp},
                                self.store, [self.cam], "127.0.0.1", 0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]
        auth = "Basic " + base64.b64encode(b"u:clave1234").decode()

        def call(path, method="GET", headers=None):
            req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method,
                                         headers=headers or {})
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status
            except urllib.error.HTTPError as e:
                return e.code
        try:
            self.assertEqual(call("/"), 401)
            self.assertEqual(call("/", headers={"Authorization": auth}), 200)
            self.assertEqual(call("/t.db", headers={"Authorization": auth}), 404)
            req = urllib.request.Request(f"http://127.0.0.1:{port}/api/estado?camara=cam1",
                                         headers={"Authorization": auth})
            with urllib.request.urlopen(req) as r:
                st = json.loads(r.read())
            self.assertEqual(st, {"pending": False, "last": None})
            self.assertEqual(call("/api/estado?camara=x", headers={"Authorization": auth}), 404)
            hh = {"Authorization": auth, "X-Requested-With": "anpr-tuner"}
            self.assertEqual(call("/api/respaldo/borrar?camara=cam1&id=../x", "POST", hh), 404)
            self.assertEqual(call(f"/api/prueba/borrar?camara=cam1&id={self.sid}", "POST", hh), 409)  # en curso
            self.assertEqual(call("/api/prueba/borrar?camara=cam1&id=x", "POST", hh), 404)
            self.assertEqual(call("/api/respaldo/borrar?camara=cam1&id=20260101-000000", "POST", hh), 404)
            self.assertEqual(call("/api/respaldo/borrar?camara=cam1&id=20260101-000000", "POST",
                                  {"Authorization": auth}), 403)  # sin cabecera anti-CSRF
            self.assertEqual(call("/api/prueba/detener?camara=cam1", "POST",
                                  {"Authorization": auth}), 403)  # sin cabecera anti-CSRF
            h = {"Authorization": auth, "X-Requested-With": "anpr-tuner"}
            self.assertEqual(call("/api/prueba/iniciar?camara=cam1", "POST", h), 409)  # ya hay una
            self.assertEqual(call("/api/prueba/detener?camara=cam1", "POST", h), 200)
            # camara inexistente: no inicia la prueba
            real_connect = srv.connect_camera
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/prueba/iniciar?camara=cam1", method="POST",
                headers=dict(h, **{"Content-Type": "application/json"}),
                data=json.dumps({"host": "127.0.0.1:9", "user": "a", "password": "b"}).encode())
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(req)
            self.assertEqual(cm.exception.code, 400)
            self.assertIn("no responde", cm.exception.read().decode())
            self.assertIsNone(self.store.active_session("cam1"))
            # camara que responde (simulada)
            seen = {}
            srv.connect_camera = lambda cam, body: (seen.update(body) or True, "iDS-TEST")
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/prueba/iniciar?camara=cam1", method="POST",
                headers=dict(h, **{"Content-Type": "application/json"}),
                data=json.dumps({"host": "10.0.0.5", "user": "admin", "password": "x"}).encode())
            with urllib.request.urlopen(req) as r:
                self.assertEqual(r.status, 200)
            self.assertEqual(seen["host"], "10.0.0.5")
            self.assertEqual(self.store.active_session("cam1")["day"], 2)
            self.assertTrue(callable(real_connect))
        finally:
            srv.shutdown()


    def test_add_camera_from_panel(self):
        import threading, urllib.request, urllib.error
        import tuner
        cfg = os.path.join(self.tmp, "c.yaml")
        envp = os.path.join(self.tmp, ".env")
        with open(envp, "w") as f:
            f.write("")
        os.chmod(envp, 0o600)
        self.assertEqual(C.slug("Salida Principal ñ"), "salida_principal_n")
        cams = [self.cam]
        srv = tuner.start_panel(self.s, {"__path__": envp}, self.store, cams, "127.0.0.1", 0)
        added = []
        srv.add_camera, srv.config_path = (lambda c: (cams.append(c), added.append(c))), cfg
        srv.connect_camera = lambda cam, body: (body["host"] == "10.0.0.6", "iDS-TEST")
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]

        def post(body):
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/camara/agregar", method="POST",
                headers={"X-Requested-With": "anpr-tuner", "Content-Type": "application/json"},
                data=json.dumps(body).encode())
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, r.read().decode()
            except urllib.error.HTTPError as e:
                return e.code, e.read().decode()
        try:
            before = open(cfg).read()
            code, _ = post({"name": "Salida", "host": "10.0.0.9", "user": "a", "password": "b"})
            self.assertEqual(code, 400)  # no responde: no se guarda nada
            self.assertEqual(open(cfg).read(), before)
            self.assertEqual(post({"name": "cam1", "host": "10.0.0.6", "user": "a", "password": "b"})[0], 400)
            code, txt = post({"name": "Salida", "host": "10.0.0.6", "user": "a", "password": "b"})
            self.assertEqual(code, 200, txt)
            s2 = C.load(cfg)
            self.assertEqual([c.id for c in s2.cameras], ["cam1", "salida"])
            self.assertEqual(s2.cameras[1].operating_mode, "commissioning")
            self.assertEqual(added[0].id, "salida")
            self.assertTrue(os.path.exists(cfg + ".bak"))
            self.assertEqual(post({"name": "Salida", "host": "10.0.0.6", "user": "a", "password": "b"})[0], 400)
            self.assertEqual(json.loads(txt)["id"], "salida")
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/") as r:
                page = r.read().decode()
            self.assertIn("+ Agregar cámara", page)
            self.assertIn("?camara=salida", page)  # pestana de la nueva
            self.assertEqual(page.count("Afinado de imagen ANPR"), 1)  # solo la pestana activa
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/?camara=salida&dia=todo") as r:
                page = r.read().decode()
            self.assertIn("?camara=salida&dia=todo", page)
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/?camara=__nueva") as r:
                page = r.read().decode()
            self.assertIn("addCamera(event)", page)
            self.assertNotIn("Afinado de imagen ANPR", page)
        finally:
            srv.shutdown()

    def test_rename_and_remove_camera_text(self):
        cfg = os.path.join(self.tmp, "c.yaml")
        t = C.add_camera_text(cfg, "salida", "Salida")
        with open(cfg, "w") as f:
            f.write(t)
        t = C.rename_camera_text(cfg, "salida", "Salida «norte»: O'Neil")
        with open(cfg, "w") as f:
            f.write(t)
        self.assertEqual([(c.id, c.location) for c in C.load(cfg).cameras],
                         [("cam1", ""), ("salida", "Salida «norte»: O'Neil")])
        t = C.rename_camera_text(cfg, "cam1", "Entrada")  # sin location: se agrega
        with open(cfg, "w") as f:
            f.write(t)
        self.assertEqual(C.load(cfg).cameras[0].location, "Entrada")
        with self.assertRaises(C.ConfigError):
            C.rename_camera_text(cfg, "cam1", "   ")
        t = C.remove_camera_text(cfg, "salida")
        with open(cfg, "w") as f:
            f.write(t)
        self.assertEqual([c.id for c in C.load(cfg).cameras], ["cam1"])
        self.assertNotIn("agregada desde el panel", open(cfg).read())
        with self.assertRaises(C.ConfigError):
            C.remove_camera_text(cfg, "cam1")  # debe quedar al menos una
        envp = os.path.join(self.tmp, "e.env")
        C.write_env(envp, {"A_HOST": "1", "B_HOST": "2"})
        C.write_env(envp, {"A_HOST": None})
        self.assertEqual(open(envp).read(), "B_HOST=2\n")

    def test_backup_card_always_visible(self):
        from anpr_tuner import report
        html = report.backups_html(self.store, self.cam, self.params)
        self.assertIn("Respaldos de la cámara", html)  # sin verificar el horario: visible
        self.assertIn("<button disabled", html)  # sin verificar o con prueba en curso

    def test_verify_from_panel(self):
        vp = os.path.join(self.s.data_dir, "cam1", "verified_params.json")
        params = json.load(open(vp))
        for p in params.values():
            p["write_verified"] = False
        with open(vp, "w") as f:
            json.dump(params, f)
        ag = Agent(self.s, self.cam, self.store, self.fake, lambda m: None)
        self.assertEqual(ag.params, {})
        before = {k: self.fake.read_value(p["path"], p["selector"]) for k, p in params.items()}
        self.store.set_state("cam1", "verify_request", {"at": time.time()})
        ag.tick()
        res = self.store.get_state("cam1", "verify_result")
        self.assertTrue(res["ok"], res)
        self.assertIsNone(self.store.get_state("cam1", "verify_request"))
        self.assertTrue(ag.params)
        self.assertEqual({k: self.fake.read_value(p["path"], p["selector"]) for k, p in params.items()},
                         before)  # quedo como estaba


SW_PATH = "/ISAPI/Image/channels/1/DisplayParamSwitch"
SC_PATH = "/ISAPI/Image/channels/1/mountingScenario"
IM_PATH = "/ISAPI/Image/channels/1"
SW_CAPS = b"""<DisplayParamSwitch xmlns="http://www.hikvision.com/ver20/XMLSchema">
<mode opt="disable,month">disable</mode><Month><PeriodList><Period><id>1</id></Period>
<Period><id>2</id></Period></PeriodList></Month></DisplayParamSwitch>"""
SC_CAPS = b"""<MountingScenario xmlns="http://www.hikvision.com/ver20/XMLSchema">
<mode opt="normal,backlight,frontlight,lowIllumination,custom1,custom2">normal</mode></MountingScenario>"""
SW_FULL_CAPS = b"""<DisplayParamSwitch xmlns="http://www.hikvision.com/ver20/XMLSchema">
<mode opt="disable,month">disable</mode><Month><PeriodList size="12"><Period><id>1</id>
<TimeRangeList size="4"><TimeRange><beginTime>00:00:00</beginTime><endTime>24:00:00</endTime>
<linkScene opt="normal,backlight,frontlight,lowIllumination,custom1,custom2">normal</linkScene>
</TimeRange></TimeRangeList></Period></PeriodList></Month></DisplayParamSwitch>"""
ORIG_RANGES = [(0, 360, "frontlight"), (360, 960, "normal"), (960, 1440, "frontlight")]



class TestLowTraffic(TestEngine):
    """Modo bajo transito: grupos de luz, residentes, pausa entre bloques."""
    def setUp(self):
        super().setUp()
        self.cam.low_traffic = "on"
        self.cam.light_groups = {"g1": ["a", "a2"], "g2": ["b"]}
        self.W = {n: C.Window(n, C.DAYS, datetime_time(0), datetime_time(23, 59)) for n in ("a", "a2", "b")}
        self.cam.windows = list(self.W.values())
        self.win = "a"
        self.cam.window_at = lambda dt: self.W[self.win]

    def feed_plates(self, plates):
        for pl in plates:
            self.ag.on_event({"received_ts": time.time(), "plate": pl, "confidence": 90,
                              "direction": "forward", "lane": "1", "plate_type": "", "event_type": "anpr",
                              "pictures": [], "images": {"licensePlatePicture": jpeg(96, 30),
                                                         "vehiclePicture": jpeg(400, 300, 100, False)}})

    def start_lt(self, base):
        self.ag.tick()
        self.feed_plates(base)
        self.ag.tick()
        exp = self.ag.state("experiment")
        self.assertIsNotNone(exp, "debio iniciar un experimento")
        self.assertTrue(exp["lt"])
        self.assertEqual(exp["windows"], ["a", "a2"])
        exp["warm_until"] = time.time() - 1
        self.ag.set_state("experiment", exp)
        return exp

    def status(self, exp):
        return self.store.one("select status from experiments where id=?", exp["id"])["status"]

    def test_keep_with_few_samples_whole_group(self):
        exp = self.start_lt(["ABC123", ""] * 4)  # 8 de base al 50%
        self.feed_plates(["ABC123"] * 7)
        self.ag.tick()
        self.assertEqual(self.status(exp), "running")  # 7 < 8: sigue juntando
        self.feed_plates(["ABC123"])
        self.ag.tick()
        self.assertEqual(self.status(exp), "kept")
        for w in ("a", "a2"):
            self.assertEqual(self.store.stable("cam1", w)[0], exp["new_hash"])
        self.assertNotEqual(self.store.stable("cam1", "b")[0], exp["new_hash"])

    def test_resident_misread_counts_as_failure(self):
        exp = self.start_lt(["CCO385"] * 12)
        # con formato de placa, pero CCQ385 es una mala lectura de un residente
        self.feed_plates(["CCQ385"] * 6 + ["CCO385"] * 2)
        self.ag.tick()
        self.assertEqual(self.status(exp), "reverted")
        res = json.loads(self.store.one("select result from experiments where id=?", exp["id"])["result"])
        self.assertEqual(res["candidate"]["misread"], 6)
        self.assertEqual(self.ag.read_current(force=True)[exp["key"]], exp["old"])

    def test_pause_outside_group_and_resume(self):
        exp = self.start_lt(["ABC123", ""] * 4)
        self.feed_plates(["ABC123"] * 3)
        self.win = "b"
        self.ag.tick()  # sale del grupo: pausa
        self.assertIsNone(self.ag.state("experiment"))
        self.assertIn("g1", self.ag.state("paused_experiments"))
        self.ag.tick()  # vuelve a la estable del bloque b
        self.assertEqual(self.ag.read_current(force=True)[exp["key"]], exp["old"])
        self.feed_plates(["ABC123"] * 5)  # en b: no cuentan para el experimento
        self.assertEqual(self.store.one("select count(*) c from events where experiment_id=?",
                                        exp["id"])["c"], 3)
        self.win = "a2"
        self.ag.tick()  # otra ventana del mismo grupo: se reanuda
        self.assertEqual(self.ag.state("experiment")["id"], exp["id"])
        self.assertEqual(self.ag.read_current(force=True)[exp["key"]], exp["new"])
        self.assertEqual(self.status(exp), "running")

    def test_carries_over_to_next_day(self):
        exp = self.start_lt(["ABC123", ""] * 4)
        self.ag.shutdown()
        self.assertIn("g1", self.ag.state("paused_experiments"))
        self.assertEqual(self.status(exp), "running")
        self.store.end_session("cam1", "finished")
        self.ag.tick()  # sin prueba: camara a la inicial, experimento en pausa
        self.assertEqual(self.status(exp), "running")
        self.assertEqual(self.ag.read_current(force=True)[exp["key"]], exp["old"])
        self.feed_plates(["ABC123"] * 3)  # sin prueba: no cuentan
        self.store.start_session("cam1", 24)
        self.ag.tick()  # dia siguiente: se reanuda
        self.assertEqual(self.ag.state("experiment")["id"], exp["id"])
        self.assertEqual(self.ag.read_current(force=True)[exp["key"]], exp["new"])
        e = self.ag.state("experiment")
        e["warm_until"] = 0  # saltar estabilizacion
        self.ag.set_state("experiment", e)
        self.feed_plates(["ABC123"] * 8)
        self.ag.tick()
        self.assertEqual(self.status(exp), "kept")

    def test_changed_base_drops_paused(self):
        exp = self.start_lt(["ABC123", ""] * 4)
        self.win = "b"
        self.ag.tick()
        self.store.set_stable("cam1", "a", "otro", {"x": 1})  # p.ej. respaldo restaurado
        self.win = "a"
        self.ag.tick()
        self.assertEqual(self.status(exp), "inconclusive")
        self.assertIsNone(self.ag.state("experiment"))

    def test_auto_mode_and_session_length(self):
        from anpr_tuner.engine import session_hours
        self.cam.low_traffic = "auto"
        self.assertTrue(self.ag.low_traffic())  # sin datos: bajo transito
        self.assertEqual(session_hours(self.store, self.cam), 24)  # siempre un dia
        self.ag._lt = None
        self.cam.low_traffic_per_day = 1
        self.feed_plates(["ABC123"] * 5)
        self.assertFalse(self.ag.low_traffic())
        self.assertEqual(session_hours(self.store, self.cam), 24)

    def test_compares_block_by_block(self):
        # la base del grupo mezcla un bloque facil (a) y uno dificil (a2)
        self.ag.tick()
        self.feed_plates(["ABC123"] * 8)
        self.win = "a2"
        self.feed_plates([""] * 8)
        self.ag.tick()
        exp = self.ag.state("experiment")
        self.assertIsNotNone(exp)
        exp["warm_until"] = 0
        self.ag.set_state("experiment", exp)
        # el cambio se prueba en el bloque dificil: 50% contra 0% de ese bloque
        self.feed_plates(["ABC123", ""] * 4)
        self.ag.tick()
        self.assertEqual(self.status(exp), "kept")  # contra el 50% del grupo no se veria
        res = json.loads(self.store.one("select result from experiments where id=?", exp["id"])["result"])
        self.assertEqual(res["baseline"]["rate"], 0.0)
        self.assertEqual(res["baseline"]["rate_pooled"], 0.5)

    def test_normal_mode_pauses_on_block_change(self):
        self.cam.low_traffic = "off"
        self.ag.tick()
        self.feed_plates(["ABC123", ""] * 6)
        self.ag.tick()
        exp = self.ag.state("experiment")
        self.assertIsNotNone(exp)
        self.assertFalse(exp["lt"])
        self.win = "b"
        self.ag.tick()
        self.assertEqual(self.status(exp), "running")  # en pausa, no inconcluso
        self.assertIn("a", self.ag.state("paused_experiments"))
        self.win = "a2"  # otro bloque (sin grupo en modo normal): sigue en pausa
        self.ag.tick()
        self.assertIsNone(self.ag.state("experiment"))
        self.win = "a"
        self.ag.tick()
        self.assertEqual(self.ag.state("experiment")["id"], exp["id"])
        self.assertEqual(self.ag.read_current(force=True)[exp["key"]], exp["new"])

    def test_no_start_right_before_block_ends(self):
        from datetime import datetime as dtm
        del self.cam.window_at  # ventanas reales
        x = C.Window("x", C.DAYS, datetime_time(8), datetime_time(10))
        y = C.Window("y", C.DAYS, datetime_time(10), datetime_time(12))
        self.cam.windows = [x, y]
        self.cam.start_margin_minutes = 15
        d = dtm(2026, 12, 7, 9, 50)
        self.assertTrue(self.ag._unit_ends_soon(x, d, ["x"]))
        self.assertFalse(self.ag._unit_ends_soon(x, d, ["x", "y"]))  # sigue su grupo
        self.assertFalse(self.ag._unit_ends_soon(x, d.replace(hour=9, minute=0), ["x"]))

    def test_labels(self):
        lab = quality.resident_labels({"CCO385": 3, "CCQ385": 1, "BZF683": 1, "CBP212": 2, "CBP21": 1})
        self.assertEqual(lab, {"CCO385": 1, "CCQ385": 0, "CBP212": 1, "CBP21": 0})

    # las pruebas heredadas de TestEngine asumen el modo normal
    def _normal_only(self):
        self.skipTest("prueba del modo normal")
    test_keep_when_better = test_revert_when_worse = test_delete_day = _normal_only
    test_session_expiry_restores_initial = _normal_only


class FakeSceneCamera:
    """Simula el firmware V5.8.61: cada escena guarda su propia imagen; con el
    horario activo la camara elige la escena por hora y rechaza PUT de imagen."""
    def __init__(self):
        self.schedule = "month"
        self.hour_scene = "frontlight"   # escena que el horario elige "ahora"
        self.fixed_scene = "frontlight"  # escena con el horario desactivado
        self.images = {"frontlight": IMAGE_XML,
                       "normal": IMAGE_XML.replace(b"<GainLevel>50", b"<GainLevel>30"),
                       "custom1": IMAGE_XML.replace(b"<GainLevel>50", b"<GainLevel>70"),
                       "custom2": IMAGE_XML.replace(b"<GainLevel>50", b"<GainLevel>70"),
                       "backlight": IMAGE_XML.replace(b"<GainLevel>50", b"<GainLevel>40"),
                       "lowIllumination": IMAGE_XML.replace(b"<GainLevel>50", b"<GainLevel>60")}
        self.ranges = list(ORIG_RANGES)
        self.writable_paths = set()
        self.puts = []

    def scene(self):
        return self.hour_scene if self.schedule != "disable" else self.fixed_scene

    def _doc(self, path):
        if path == IM_PATH:
            return self.images[self.scene()]
        if path == SW_PATH + "/capabilities":
            return SW_FULL_CAPS
        if path == SW_PATH:
            per = "".join(
                f"<Period><id>{i}</id><TimeRangeList size='4'>" + "".join(
                    f"<TimeRange><beginTime>{scenes.hhmm(b)}</beginTime><endTime>{scenes.hhmm(e)}"
                    f"</endTime><linkScene>{sc}</linkScene></TimeRange>" for b, e, sc in self.ranges)
                + "</TimeRangeList></Period>" for i in (1, 2))
            return (b'<DisplayParamSwitch xmlns="http://www.hikvision.com/ver20/XMLSchema">'
                    b"<mode>" + self.schedule.encode() + b"</mode><Month><PeriodList>"
                    + per.encode() + b"</PeriodList></Month></DisplayParamSwitch>")
        if path == SC_PATH:
            return (b'<MountingScenario xmlns="http://www.hikvision.com/ver20/XMLSchema"><mode>'
                    + self.scene().encode() + b"</mode></MountingScenario>")
        return None

    def get(self, path, **kw):
        r = type("R", (), {})()
        r.content = self._doc(path) or b""
        r.status_code = 200 if r.content else 404
        return r

    def get_doc(self, path):
        return isapi.parse_xml(self._doc(path))

    def read_value(self, path, selector):
        el = isapi.find(self.get_doc(path)[0], selector)
        return None if el is None else el.text

    def write_value(self, path, selector, value):
        isapi.Client.check_writable(self, path)
        before = self.read_value(path, selector)
        self.puts.append((path, selector[-1], value))
        if path == SW_PATH:
            if value == "disable" and self.schedule != "disable":
                self.fixed_scene = self.hour_scene
            self.schedule = value
        elif self.schedule != "disable":
            raise isapi.IsapiError(f"PUT {path} -> 403: Invalid Operation invalidDisplayParameterSwitch")
        elif path == SC_PATH:
            self.fixed_scene = value
        else:
            root, ns = self.get_doc(path)
            isapi.find(root, selector).text = str(value)
            self.images[self.scene()] = isapi.to_bytes(root, ns)
        return before, self.read_value(path, selector)


    def put_document(self, path, raw):
        isapi.Client.check_writable(self, path)
        self.puts.append((path, "documento", None))
        if path == SW_PATH:
            mode, ranges, _ = scenes.parse_schedule(raw)
            if mode == "disable" and self.schedule != "disable":
                self.fixed_scene = self.hour_scene
            self.schedule, self.ranges = mode, ranges
        elif self.schedule != "disable":
            raise isapi.IsapiError(f"PUT {path} -> 403: Invalid Operation invalidDisplayParameterSwitch")
        else:
            self.images[self.scene()] = raw


def scene_params():
    cam = FakeSceneCamera()
    p = discovery.derive_params("image", IM_PATH, IMAGE_XML, IMAGE_CAPS)
    p.update(discovery.derive_params("displayParamSwitch", SW_PATH, cam._doc(SW_PATH), SW_CAPS))
    p.update(discovery.derive_params("mountingScenario", SC_PATH, cam._doc(SC_PATH), SC_CAPS))
    return p


class TestSceneSchedule(unittest.TestCase):
    def test_roles(self):
        p = scene_params()
        self.assertEqual(p["displayParamSwitch:mode"]["role"], "scene_schedule")
        self.assertEqual(p["mountingScenario:mode"]["role"], "scene")

    def test_verify_writes_disables_and_restores(self):
        cam, p = FakeSceneCamera(), scene_params()
        keys = [k for k, v in p.items() if v.get("role")]
        discovery.time.sleep, real = (lambda s: None), discovery.time.sleep
        try:
            discovery.verify_writes(cam, p, keys, lambda m: None)
        finally:
            discovery.time.sleep = real
        self.assertTrue(all(p[k]["write_verified"] for k in keys), {k: p[k].get("verify_note") for k in keys})
        self.assertEqual(cam.schedule, "month")
        self.assertEqual(cam.images["frontlight"], IMAGE_XML)


class TestVerifyJournal(unittest.TestCase):
    def test_recover_interrupted(self):
        cam, p = FakeSceneCamera(), scene_params()
        j = os.path.join(tempfile.mkdtemp(), discovery.JOURNAL)
        key = "image:Gain/GainLevel"
        # estado como si el proceso muriera a mitad de la prueba de ganancia
        cam.writable_paths |= {SW_PATH, IM_PATH}
        cam.write_value(SW_PATH, ["mode"], "disable")
        cam.write_value(IM_PATH, p[key]["selector"], "55")
        discovery._journal(j, {"__schedule__": "month"})
        discovery._journal(j, {key: {"path": IM_PATH, "selector": p[key]["selector"], "orig": "50"}})
        n = discovery.recover(cam, p, j, lambda m: None)
        self.assertEqual(n, 2)
        self.assertEqual(cam.schedule, "month")
        self.assertEqual(cam.images["frontlight"], IMAGE_XML)
        self.assertFalse(os.path.exists(j))

    def test_journal_removed_after_success(self):
        from unittest import mock
        cam, p = FakeSceneCamera(), scene_params()
        j = os.path.join(tempfile.mkdtemp(), discovery.JOURNAL)
        with mock.patch.object(discovery.time, "sleep", lambda s: None):
            discovery.verify_writes(cam, p, ["image:Gain/GainLevel"], lambda m: None, j)
        self.assertFalse(os.path.exists(j))
        self.assertEqual(cam.schedule, "month")


class TestEngineScenes(TestEngine):
    """Mismo motor, camara con horario de escenas activo."""
    def setUp(self):
        super().setUp()
        params = scene_params()
        for v in params.values():
            v["write_verified"] = True
        with open(os.path.join(self.s.data_dir, "cam1", "verified_params.json"), "w") as f:
            json.dump(params, f)
        self.params = params
        self.fake = FakeSceneCamera()
        self.orig_images = dict(self.fake.images)
        self.ag = Agent(self.s, self.cam, self.store, self.fake, lambda m: None)

    def test_schedule_values_camera_managed(self):
        cur = self.ag.read_current(force=True)
        self.assertEqual(cur["displayParamSwitch:mode"], "month")
        self.assertIsNone(cur["image:Gain/GainLevel"])
        h = self.ag.current_hash
        self.fake.hour_scene = "normal"  # la camara cambia de escena sola
        self.ag.read_current(force=True)
        self.assertEqual(self.ag.current_hash, h)

    def test_experiment_disables_then_revert_reenables(self):
        exp = self.start_experiment()
        self.assertEqual(self.fake.schedule, "disable")
        self.assertIsNotNone(self.ag.state("scene_pin"))
        self.fake.hour_scene = "normal"  # pasa la hora: no debe afectar la escena fijada
        self.feed(12, lambda i: False)
        self.ag.tick()
        self.assertEqual(self.store.one("select status from experiments where id=?", exp["id"])["status"],
                         "reverted")
        self.assertEqual(self.fake.schedule, "month")
        self.assertIsNone(self.ag.state("scene_pin"))
        self.assertEqual(self.fake.images, self.orig_images)

    def test_session_expiry_restores_initial(self):
        self.start_experiment()
        self.store.x("update sessions set ends_ts=? where id=?", time.time() - 1, self.sid)
        self.ag.tick()
        self.assertEqual(self.fake.schedule, "month")
        self.assertEqual(self.fake.images, self.orig_images)

    def test_revert_when_worse(self):
        pass  # cubierto por test_experiment_disables_then_revert_reenables

    def test_never_experiments_with_control(self):
        exp = self.start_experiment()
        self.assertNotIn(self.params[exp["key"]]["role"], discovery.CONTROL_ROLES)



WINDOWS = [("amanecer", 300, 390), ("manana_temprano", 390, 510), ("manana", 510, 630),
           ("mediodia", 630, 780), ("tarde", 780, 930), ("tarde_baja", 930, 1020),
           ("atardecer", 1020, 1110), ("noche", 1110, 1260), ("madrugada", 1260, 300)]
SCENES = ["normal", "backlight", "frontlight", "lowIllumination", "custom1", "custom2"]


class TestScenePlan(unittest.TestCase):
    def test_untuned_keeps_original(self):
        p = scenes.build_plan(WINDOWS, {}, ORIG_RANGES, 4, SCENES)
        self.assertEqual([(r["begin"], r["end"], r["scene"]) for r in p["ranges"]], ORIG_RANGES)
        self.assertEqual(p["notes"], [])

    def test_tuned_block_gets_free_scene_and_fits(self):
        p = scenes.build_plan(WINDOWS, {"noche": "h1"}, ORIG_RANGES, 4, SCENES)
        got = [(r["begin"], r["end"], r["scene"]) for r in p["ranges"]]
        # 5 franjas -> 4: sin datos de transito se une la mas corta (16:00-18:30)
        # a su vecina mas larga (normal) y queda anotado
        self.assertEqual(got, [(0, 360, "frontlight"), (360, 1110, "normal"),
                               (1110, 1260, "custom1"), (1260, 1440, "frontlight")])
        self.assertEqual(len(p["notes"]), 1)

    def test_traffic_decides_what_is_merged(self):
        traffic = [0] * 1440
        for m in range(1110, 1260):
            traffic[m] = 5  # la noche tiene mucho transito: no debe perderse
        p = scenes.build_plan(WINDOWS, {"noche": "h1"}, ORIG_RANGES, 4, SCENES, traffic)
        noche = [r for r in p["ranges"] if r["begin"] <= 1110 < r["end"]][0]
        self.assertEqual(noche["scene"], "custom1")

    def test_schedule_doc_roundtrip(self):
        raw = FakeSceneCamera()._doc(SW_PATH)
        new = scenes.build_schedule_doc(raw, [(0, 300, "custom1"), (300, 1440, "normal")])
        mode, ranges, same = scenes.parse_schedule(new)
        self.assertEqual((mode, ranges, same), ("month", [(0, 300, "custom1"), (300, 1440, "normal")], True))
        self.assertEqual(scenes.caps_limits(SW_FULL_CAPS)[0], 4)


class TestSceneApply(TestEngineScenes):
    def _tuned(self):
        exp = self.start_experiment()
        self.feed(30, lambda i: True)
        self.ag.tick()
        self.assertEqual(self.store.one("select status from experiments where id=?", exp["id"])["status"], "kept")
        self.store.end_session("cam1", "finished")
        return exp

    def test_apply_and_revert(self):
        from unittest import mock
        exp = self._tuned()
        with mock.patch.object(scenes.time, "sleep", lambda s: None):
            self.ag.tick()  # sin prueba: vuelve al horario original y lee el horario
            self.assertEqual(self.fake.schedule, "month")
            self.assertEqual(self.fake.images, self.orig_images)
            self.store.set_state("cam1", "scene_request", {"action": "apply", "at": 1})
            self.ag.tick()
            res = self.store.get_state("cam1", "scene_result")
            self.assertTrue(res["ok"], res["text"])
            self.assertEqual(self.fake.schedule, "month")
            self.assertIn("custom1", [sc for _, _, sc in self.fake.ranges])
            # custom1 = copia de la escena donde se probo + el valor ganador
            root, _ = isapi.parse_xml(self.fake.images["custom1"])
            self.assertEqual(isapi.find(root, self.params[exp["key"]]["selector"]).text, exp["new"])
            self.assertEqual(self.fake.images["frontlight"], self.orig_images["frontlight"])
            self.ag.tick()  # el motor no pelea con el horario aplicado
            self.assertEqual(self.fake.schedule, "month")
            self.store.set_state("cam1", "scene_request", {"action": "revert", "at": 2})
            self.ag.tick()
            res = self.store.get_state("cam1", "scene_result")
            self.assertTrue(res["ok"], res["text"])
        self.assertEqual(self.fake.ranges, ORIG_RANGES)
        self.assertEqual(self.fake.schedule, "month")
        for sc, doc in self.orig_images.items():
            self.assertEqual(scenes._leaves(self.fake.images[sc]), scenes._leaves(doc), sc)

    def test_manual_backup_restore(self):
        from unittest import mock
        from anpr_tuner import backups
        self.store.end_session("cam1", "stopped")
        with mock.patch.object(scenes.time, "sleep", lambda s: None):
            bid = backups.create(self.ag)
            self.assertEqual(self.fake.schedule, "month")
            self.assertEqual(self.fake.images, self.orig_images)
            self.assertEqual(len(backups.list_backups(self.ag.dir)[0]["scenes"]), 6)
            # cambios que "no convencen": horario y dos escenas
            self.fake.ranges = [(0, 1440, "custom1")]
            self.fake.images["custom1"] = IMAGE_XML
            self.fake.images["normal"] = IMAGE_XML.replace(b"<GainLevel>50", b"<GainLevel>10")
            self.assertIn("restaurada", backups.restore(self.ag, bid))
        self.assertEqual(self.fake.ranges, ORIG_RANGES)
        self.assertEqual(self.fake.schedule, "month")
        for sc, doc in self.orig_images.items():
            self.assertEqual(scenes._leaves(self.fake.images[sc]), scenes._leaves(doc), sc)
        with self.assertRaises(scenes.SceneError):
            backups.restore(self.ag, "../../x")
        backups.delete(self.ag.dir, bid)
        self.assertEqual(backups.list_backups(self.ag.dir), [])
        for bad in ("../../x", bid, ""):
            with self.assertRaises(scenes.SceneError):
                backups.delete(self.ag.dir, bad)

    def test_request_pending_until_done(self):
        from unittest import mock
        from anpr_tuner import backups
        self.store.end_session("cam1", "stopped")
        seen = {}
        real = backups.create
        def spy(ag, note=""):
            seen["pending"] = self.store.get_state("cam1", "backup_request")
            return real(ag, note)
        with mock.patch.object(scenes.time, "sleep", lambda s: None), \
                mock.patch.object(backups, "create", spy):
            self.store.set_state("cam1", "backup_request", {"action": "create", "at": 1})
            self.ag.tick()
        self.assertTrue(seen["pending"]["running"])        # en curso mientras trabaja
        self.assertIsNone(self.store.get_state("cam1", "backup_request"))
        self.assertTrue(self.store.get_state("cam1", "backup_result")["ok"])
        # reinicio a mitad de un pedido: no se reintenta, queda como interrumpido
        self.store.set_state("cam1", "backup_request", {"action": "create", "at": 2, "running": True})
        self.ag.tick()
        self.assertIsNone(self.store.get_state("cam1", "backup_request"))
        self.assertIn("interrumpió", self.store.get_state("cam1", "backup_result")["text"])

    def test_backup_refused_during_session(self):
        from anpr_tuner import backups
        with self.assertRaises(scenes.SceneError):
            backups.create(self.ag)

    def test_apply_refused_during_session(self):
        self.start_experiment()
        self.store.set_state("cam1", "scene_request", {"action": "apply", "at": 1})
        self.ag.tick()
        res = self.store.get_state("cam1", "scene_result")
        self.assertFalse(res["ok"])

    def test_panel_card(self):
        from anpr_tuner import report
        self._tuned()
        from unittest import mock
        with mock.patch.object(scenes.time, "sleep", lambda s: None):
            self.ag.tick()
        page = report.render(self.store, [(self.cam, self.params, {"connected": True})], "todo")
        self.assertIn("Horario de la cámara", page)
        self.assertIn("Aplicar horario en la cámara", page)


if __name__ == "__main__":
    unittest.main()
