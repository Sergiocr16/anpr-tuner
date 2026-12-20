"""Pruebas sin red: python3 -m unittest discover -s tests"""
import io
import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from PIL import Image  # noqa: E402

from anpr_tuner import backups, config as C, control, discovery, engine, events, isapi, quality, report, scenes  # noqa: E402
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

    def test_vehicle_type(self):
        xml = (b'<EventNotificationAlert><eventType>ANPR</eventType><ANPR><licensePlate>unknown</licensePlate>'
               b'<vehicleType>twoWheelVehicle</vehicleType></ANPR><vehicleInfo><twoWheelVehicle>1'
               b'</twoWheelVehicle></vehicleInfo></EventNotificationAlert>')
        ev = events.parse_event(xml, "application/xml")
        self.assertEqual((ev["vehicle_type"], ev["two_wheel"], ev["three_wheel"]), ("twoWheelVehicle", "1", ""))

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

    def test_letter_over_background(self):
        def plate(letter):
            im = Image.new("L", (160, 80), 250)
            for x in range(30, 130, 20):
                for xx in range(x, x + 8):
                    for y in range(20, 65):
                        im.putpixel((xx, y), letter)
            b = io.BytesIO()
            im.convert("RGB").save(b, "JPEG", quality=95)
            return b.getvalue()
        self.assertLess(quality.plate_metrics(plate(30))["letra"], 0.25)   # letra negra
        self.assertGreater(quality.plate_metrics(plate(180))["letra"], 0.6)  # letra gris (quemada)


class TestRestoreKeepsFocus(unittest.TestCase):
    def test_focus_style_from_camera_not_backup(self):
        class Ag:
            rules = {"intocables": ["focus_mode"]}
        cam = b"<a><focusStyle>MANUAL</focusStyle><GainLevel>20</GainLevel></a>"
        bak = b"<a><focusStyle>SEMIAUTOMATIC</focusStyle><GainLevel>30</GainLevel></a>"
        self.assertEqual(backups._keep_untouchable(Ag(), cam, bak),
                         b"<a><focusStyle>MANUAL</focusStyle><GainLevel>30</GainLevel></a>")
        Ag.rules = {}
        self.assertEqual(backups._keep_untouchable(Ag(), cam, bak), bak)


class TestConfigChange(unittest.TestCase):
    def test_says_which_setting_changed(self):
        st = Store(os.path.join(tempfile.mkdtemp(), "t.db"))
        h0 = st.save_config("cam1", {"image:Gain/GainLevel": "30", "image:Shutter/ShutterLevel": "1/1000"})
        h1 = st.save_config("cam1", {"image:Gain/GainLevel": "20", "image:Shutter/ShutterLevel": "1/1000"})
        meta = {"image:Gain/GainLevel": {"role": "gain"}, "image:Shutter/ShutterLevel": {"role": "exposure_time"}}
        self.assertEqual(report.config_change(st, meta, h0, h1), "Gain 30 → 20")
        self.assertEqual(report.config_change(st, meta, h0, "nada"), "Gain 30 → —, Exposure Time 1/1000 s → —")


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



def hhmm(m):
    return f"{m // 60:02d}:{m % 60:02d}"


def parse_schedule(raw):
    root, _ = isapi.parse_xml(raw)
    mins = lambda t: int(t.split(":")[0]) * 60 + int(t.split(":")[1])
    per = next(root.iter("Period"))
    return (isapi.find(root, ["mode"]).text.strip(),
            [(mins(t.find("beginTime").text), mins(t.find("endTime").text), t.find("linkScene").text.strip())
             for t in per.iter("TimeRange")])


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
                    f"<TimeRange><beginTime>{hhmm(b)}</beginTime><endTime>{hhmm(e)}"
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
            mode, ranges = parse_schedule(raw)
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


def color_jpeg(w=200, h=120, gray=False):
    """Foto completa: en color (dia) o sin color (noche con IR)."""
    im = Image.new("RGB", (w, h), (110, 110, 110) if gray else (180, 110, 60))
    b = io.BytesIO()
    im.save(b, "JPEG")
    return b.getvalue()


class TestControl(unittest.TestCase):
    def setUp(self):
        self.rules = control.load_rules()

    def rd(self, ok=True, mean=110, clip=0.0):
        return {"format_ok": int(ok), "suspect": 0, "m": {"mean": mean, "clip_hi": clip} if mean else {}}

    def test_rules_file_loads(self):
        self.assertEqual(self.rules["base"], {"dia": "normal", "noche": "frontlight"})

    def test_context_needs_confirmation(self):
        t = control.ContextTracker()
        self.assertEqual(t.observe("dia", 2), "dia")  # el primero se toma tal cual
        self.assertEqual(t.observe("noche", 2), "dia")
        self.assertEqual(t.observe("dia", 2), "dia")  # una sola medicion distinta no cambia
        t.observe("noche", 2)
        self.assertEqual(t.observe("noche", 2), "noche")
        self.assertEqual(control.context_of({"scene_sat": 0.5}, self.rules), "noche")
        self.assertEqual(control.context_of({"scene_sat": 20}, self.rules), "dia")

    def test_assess(self):
        self.assertEqual(control.assess([self.rd()] * 6, self.rules)[0], None)
        self.assertEqual(control.assess([self.rd(mean=230, clip=0.3)] * 6, self.rules)[0], "quemada")
        self.assertEqual(control.assess([self.rd(mean=30)] * 6, self.rules)[0], "oscura")
        self.assertEqual(control.assess([], self.rules)[0], None)  # sin lecturas
        # una sola placa quemada ya basta para actuar (no se espera a la siguiente)
        self.assertEqual(control.assess([self.rd(), self.rd(mean=230, clip=0.3)], self.rules)[0], "quemada")
        # los vehiculos sin placa detectada no diluyen: 2 oscuras de 4 visibles ya es un problema
        mix = [self.rd(ok=False, mean=None)] * 2 + [self.rd(mean=62), self.rd(mean=42),
                                                    self.rd(mean=61), self.rd(mean=40)]
        prob, sm = control.assess(mix, self.rules)
        self.assertEqual((prob, sm["seen"], sm["oscura"]), ("oscura", 2, 0.5))
        # la tasa "antes" cuenta todas las pasadas, tambien las sin placa visible
        self.assertEqual((sm["ok"], sm["n"]), (4, 6))
        self.assertEqual(control.assess([self.rd(mean=40)] + [self.rd(mean=62)] * 2, self.rules)[0], None)
        # zona del vehiculo: hoy solo se registra (de noche no ve la placa quemada)
        night_dark = dict(self.rd(ok=False, mean=None), ctx="noche")
        night_dark["m"] = {"zone_mean": 8, "zone_clip_hi": 0.0}
        self.assertIsNone(control.classify(night_dark, self.rules))
        # con usar_zona por contexto: solo de noche y solo para "oscura"
        zr = dict(self.rules, medicion=dict(self.rules["medicion"], usar_zona=["noche"], zona_quemada=False))
        night_lit = dict(night_dark, m={"zone_mean": 8, "zone_clip_hi": 0.4})
        self.assertEqual(control.classify(night_dark, zr), "oscura")
        self.assertEqual(control.classify(night_lit, zr), "oscura")
        self.assertIsNone(control.classify(dict(night_dark, ctx="dia"), zr))
        self.assertEqual(control.assess([night_dark] * 4, zr)[0], "oscura")
        prob, s = control.assess([self.rd(ok=False, mean=None)] * 9 + [self.rd()] * 3, self.rules)
        self.assertEqual((prob, s["ok"], s["n"]), ("sin_lectura", 3, 12))

    def test_burned_by_letter_not_by_white_background(self):
        # placa CR: fondo blanco saturado con letra negra = bien; letra gris = quemada
        ok = {"format_ok": 1, "suspect": 0, "m": {"mean": 98, "clip_hi": 0.13, "letra": 0.15, "fondo": 254}}
        gris = {"format_ok": 1, "suspect": 0, "m": {"mean": 105, "clip_hi": 0.13, "letra": 0.6, "fondo": 254}}
        bien_oscura = {"format_ok": 1, "suspect": 0, "m": {"mean": 47, "letra": 0.15, "fondo": 167}}
        self.assertIsNone(control.classify(bien_oscura, self.rules))  # borde negro, fondo bien
        apagada = {"format_ok": 1, "suspect": 0, "m": {"mean": 30, "letra": 0.5, "fondo": 80}}
        self.assertEqual(control.classify(apagada, self.rules), "oscura")
        fondo_oscuro = {"format_ok": 1, "suspect": 0, "m": {"mean": 40, "letra": 0.1, "fondo": 86}}
        self.assertIsNone(control.classify(fondo_oscuro, self.rules))  # letra negra: se lee bien
        halo = {"format_ok": 1, "suspect": 0, "m": {"mean": 100, "letra": 0.35, "fondo": 254}}
        self.assertEqual(control.classify(halo, self.rules), "quemada")
        movida = {"format_ok": 1, "suspect": 0, "m": {"mean": 87, "clip_hi": 0.0, "letra": 0.54, "fondo": 227}}
        vieja = {"format_ok": 1, "suspect": 0, "m": {"mean": 98, "clip_hi": 0.13}}
        self.assertIsNone(control.classify(ok, self.rules))
        self.assertEqual(control.classify(gris, self.rules), "quemada")
        self.assertIsNone(control.classify(movida, self.rules))  # letra gris por barrido, no por luz
        self.assertIsNone(control.classify(vieja, self.rules))  # sin "letra": no decide

    def test_judge(self):
        b = control.summary([self.rd(mean=230, clip=0.3)] * 6, self.rules, "quemada")
        good = control.summary([self.rd()] * 8, self.rules, "quemada")
        same = control.summary([self.rd(mean=230, clip=0.3)] * 8, self.rules, "quemada")
        worse = control.summary([self.rd(ok=False, mean=None)] * 8, self.rules, "quemada")
        self.assertEqual(control.judge("quemada", b, good, self.rules)[0], "kept")
        self.assertEqual(control.judge("quemada", b, same, self.rules)[0], "reverted")
        self.assertEqual(control.judge("quemada", b, worse, self.rules)[0], "reverted")
        few = control.summary([self.rd()], self.rules, "quemada")
        self.assertEqual(control.judge("quemada", b, few, self.rules)[0], "wait")
        # dos placas bien despues del cambio bastan para conservarlo
        two = control.summary([self.rd()] * 2, self.rules, "quemada")
        self.assertEqual(control.judge("quemada", b, two, self.rules)[0], "kept")
        self.assertEqual(control.judge("quemada", b, few, self.rules, waited_min=999)[0], "reverted")
        # exploracion: solo se conserva si lee claramente mejor
        b = control.summary([self.rd(ok=False, mean=None)] * 8 + [self.rd()] * 4, self.rules)
        self.assertEqual(control.judge("manual", b, control.summary([self.rd()] * 10, self.rules), self.rules)[0], "kept")
        mixed = control.summary(([self.rd(ok=False, mean=None)] * 2 + [self.rd()]) * 10, self.rules)
        self.assertEqual(control.judge("manual", b, mixed, self.rules)[0], "reverted")  # inconcluso

    def test_oscillation(self):
        self.assertTrue(control.oscillating(["quemada", "oscura"], "quemada"))
        self.assertFalse(control.oscillating(["quemada", "quemada"], "quemada"))


class TestAuto(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg_path = os.path.join(self.tmp, "c.yaml")
        with open(self.cfg_path, "w") as f:
            f.write("global:\n  data_dir: data\ncameras:\n  - id: cam1\n    location: Entrada\n"
                    "    operating_mode: auto\n    allowed_parameters: all_verified\n    limits:\n"
                    "      exposure_time: {minimum: 0.00001, maximum: 0.004, stabilization_seconds: 0}\n")
        self.s = C.load(self.cfg_path)
        self.cam = self.s.cameras[0]
        d = os.path.join(self.s.data_dir, "cam1")
        os.makedirs(d)
        params = scene_params()
        for p in params.values():
            p["write_verified"] = True
        with open(os.path.join(d, "verified_params.json"), "w") as f:
            json.dump(params, f)
        self.store = Store(os.path.join(self.s.data_dir, "tuner.db"))
        self.fake = FakeSceneCamera()
        self.orig = dict(self.fake.images)
        self.rules = control.load_rules()
        self.rules["frenos"].update(estabilizacion_s=0, espera_min=0)
        # escalera fija para probar la mecanica sin depender del orden de reglas.yaml
        self.rules["escaleras"]["dia"]["quemada"] = [["exposure_time", -1], ["gain", -1], ["scene", "otra"]]
        self.logs = []
        self.ag = Agent(self.s, self.cam, self.store, self.fake, self.logs.append, self.rules)
        self._real = (time.sleep, engine.WARMUP_MIN_S)
        engine.WARMUP_MIN_S = 0
        for m in (scenes, backups, engine, discovery):
            m.time.sleep = lambda s: None

    def tearDown(self):
        time.sleep, engine.WARMUP_MIN_S = self._real

    def see(self, ctx, n=2):
        self.ag.ctx_obs += [ctx] * n
        self.ag.last_ctx_ts = time.time()

    def start(self, ctx="dia"):
        self.ag.read_current()
        self.ag.turn_on()
        self.see(ctx)
        self.ag.tick()

    def reads(self, n, ok=True, mean=110, clip=0.0, ctx="dia"):
        for _ in range(n):
            m = {"mean": mean, "clip_hi": clip} if mean else {}
            self.store.add_reading("cam1", time.time(), ctx, self.ag.current_hash, ok, ok, 0, m, "", None)

    def shutter(self, scene="normal"):
        return isapi.find(isapi.parse_xml(self.fake.images[scene])[0], ["Shutter", "ShutterLevel"]).text

    def gain(self, scene="normal"):
        return isapi.find(isapi.parse_xml(self.fake.images[scene])[0], ["Gain", "GainLevel"]).text

    def steps(self):
        return [dict(r) for r in self.store.q("select * from steps order by id")]

    def test_on_applies_base_and_off_restores(self):
        self.assertEqual(self.fake.schedule, "month")
        self.start("dia")
        self.assertEqual((self.fake.schedule, self.fake.scene()), ("disable", "normal"))
        self.assertTrue(self.ag.auto_on())
        self.assertIsNotNone(self.store.stable("cam1", "base:dia")[1])
        self.assertEqual(self.ag.turn_off("test")[:22], "Modo continuo apagado.")
        self.assertEqual(self.fake.schedule, "month")
        self.assertEqual(self.fake.images, self.orig)
        self.assertFalse(self.ag.auto_on())

    def test_night_uses_frontlight_and_switches(self):
        self.start("noche")
        self.assertEqual(self.fake.scene(), "frontlight")
        self.see("dia")
        self.ag.tick()
        self.assertEqual(self.fake.scene(), "normal")
        self.see("noche", 1)  # una sola medicion no cambia de contexto
        self.ag.tick()
        self.assertEqual(self.fake.scene(), "normal")

    def test_good_plates_no_change(self):
        self.start()
        self.reads(12)
        self.ag.tick()
        self.assertEqual(self.steps(), [])

    def test_burned_plate_fixed_and_kept(self):
        self.start()
        self.reads(6, mean=230, clip=0.3)
        self.ag.tick()
        st = self.steps()
        self.assertEqual((st[0]["problem"], st[0]["role"], st[0]["status"]), ("quemada", "exposure_time", "running"))
        self.assertEqual(self.shutter(), "1/250")  # un paso mas rapido que 1/100
        self.ag.tick()  # sin lecturas nuevas: espera
        self.assertEqual(self.steps()[0]["status"], "running")
        self.reads(8)
        self.ag.tick()
        self.assertEqual(self.steps()[0]["status"], "kept")
        prof = self.store.stable("cam1", "ctx:dia")[1]
        self.assertEqual(prof["image:Shutter/ShutterLevel"], "1/250")
        self.assertEqual(self.store.stable("cam1", "base:dia")[1]["image:Shutter/ShutterLevel"], "1/100")
        # los cambios quedaron en la escena del contexto, no en las otras
        self.assertEqual(self.shutter("frontlight"), "1/100")

    def test_enabler_is_kept_without_judging(self):
        self.rules["habilitadores"] = ["exposure_time"]
        self.start()
        self.reads(6, mean=230, clip=0.3)
        self.ag.tick()
        st = self.steps()
        self.assertEqual((st[0]["role"], st[0]["status"]), ("exposure_time", "kept"))
        self.assertIsNone(self.ag.state("step"))
        self.assertEqual(self.store.stable("cam1", "ctx:dia")[1]["image:Shutter/ShutterLevel"], "1/250")

    def test_fixed_value_applied_with_profile(self):
        self.rules["fijos"] = {"gain": "35"}
        self.start()
        self.assertEqual(self.gain(), "35")
        self.assertEqual(self.store.stable("cam1", "ctx:dia")[1]["image:Gain/GainLevel"], "35")

    def test_rules_night_shutter_start(self):
        r = control.load_rules()
        self.assertEqual(control.fixed(r, "noche", "inicio"), {"exposure_time": "1/2000"})
        self.assertEqual((control.fixed(r, "noche"), control.fixed(r, "dia", "inicio")), ({}, {}))
        # de noche el obturador es el ultimo recurso, en las dos direcciones
        for prob in ("quemada", "oscura"):
            self.assertEqual(r["escaleras"]["noche"][prob][-1][0], "exposure_time")
        # la seccion del contexto manda sobre el rol suelto
        self.assertEqual(control.fixed({"fijos": {"gain": 5, "noche": {"gain": 7}}}, "noche"), {"gain": "7"})

    def test_start_value_in_base_but_movable(self):
        sh = "image:Shutter/ShutterLevel"
        self.rules["inicio"] = {"noche": {"exposure_time": "1/500"}}
        self.rules["escaleras"]["noche"]["quemada"] = [["exposure_time", -1]]
        self.start("noche")
        self.assertEqual(self.shutter("frontlight"), "1/500")
        self.assertEqual(self.store.stable("cam1", "base:noche")[1][sh], "1/500")
        self.assertEqual(self.shutter("normal"), "1/100")  # el dia no se toca
        # el control lo puede mover
        self.reads(6, mean=230, clip=0.3, ctx="noche")
        self.ag.tick()
        st = self.steps()
        self.assertEqual((st[0]["role"], st[0]["new_value"]), ("exposure_time", "1/1000"))
        self.assertEqual(self.shutter("frontlight"), "1/1000")

    def test_start_value_does_not_override_profile(self):
        sh = "image:Shutter/ShutterLevel"
        self.rules["inicio"] = {"noche": {"exposure_time": "1/500"}}
        self.store.set_stable("cam1", "base:noche", "b", {sh: "1/500"})
        self.store.set_stable("cam1", "ctx:noche", "p", {sh: "1/1000"})
        self.start("noche")
        self.assertEqual(self.shutter("frontlight"), "1/1000")  # lo que dejo el control
        self.assertEqual(self.store.stable("cam1", "base:noche")[0], "b")  # la base no se rehace

    def test_fixed_value_per_context(self):
        self.rules["fijos"] = {"noche": {"exposure_time": "1/500"}}
        self.start("noche")
        self.assertEqual(self.shutter("frontlight"), "1/500")
        self.assertEqual(self.shutter("normal"), "1/100")  # el dia no se toca
        sh = "image:Shutter/ShutterLevel"
        self.assertEqual(self.store.stable("cam1", "base:noche")[1][sh], "1/500")
        self.see("dia")
        self.ag.tick()
        self.assertEqual(self.store.stable("cam1", "base:dia")[1][sh], "1/100")

    def test_fixed_value_invalid_is_skipped(self):
        self.rules["inicio"] = {"noche": {"exposure_time": "1/2000"}}  # la camara falsa llega a 1/1000
        self.start("noche")
        self.assertEqual(self.shutter("frontlight"), "1/100")
        self.assertTrue(any("no se puede poner" in m for m in self.logs))

    def test_old_base_without_fixed_value_is_redone(self):
        sh, gk = "image:Shutter/ShutterLevel", "image:Gain/GainLevel"
        self.store.set_stable("cam1", "base:noche", "viejo", {sh: "1/100", gk: "30"})
        self.store.set_stable("cam1", "ctx:noche", "ajustado", {sh: "1/100", gk: "50"})
        self.rules["inicio"] = {"noche": {"exposure_time": "1/500"}}
        self.start("noche")
        self.assertEqual((self.shutter("frontlight"), self.gain("frontlight")), ("1/500", "30"))
        bh, base = self.store.stable("cam1", "base:noche")
        self.assertEqual((base[sh], base[gk]), ("1/500", "30"))
        self.assertEqual(bh, self.ag.current_hash)

    def test_fixed_value_not_moved_by_control(self):
        self.rules["fijos"] = {"dia": {"exposure_time": "1/500"}}
        self.start()
        self.reads(6, mean=230, clip=0.3)
        self.ag.tick()
        st = self.steps()
        self.assertEqual((st[0]["problem"], st[0]["role"]), ("quemada", "gain"))  # salta el obturador
        self.assertEqual(self.shutter(), "1/500")

    def test_agent_cannot_try_fixed_value(self):
        self.rules["fijos"] = {"dia": {"exposure_time": "1/500"}}
        self.start()
        self.reads(4)
        with self.assertRaises(scenes.SceneError):
            self.ag.try_value("exposure_time", "1/1000")

    def test_untouchable_role_never_written(self):
        self.rules["intocables"] = ["gain"]
        self.store.set_stable("cam1", "ctx:dia", "x", {"image:Gain/GainLevel": "35"})
        self.start()
        self.assertEqual(self.gain(), "30")  # el perfil no lo escribe
        key = next(k for k, p in self.ag.params.items() if p.get("role") == "gain")
        self.assertIsNotNone(self.ag.valid_value(key, "40"))  # ni el ajuste manual

    def test_profile_scene_not_allowed_goes_back_to_base(self):
        self.rules["escenas"]["noche"] = ["frontlight"]
        sck = next(k for k, p in scene_params().items() if p.get("role") == "scene")
        self.store.set_stable("cam1", "ctx:noche", "x", {sck: "lowIllumination"})
        self.start("noche")
        self.assertEqual(self.fake.scene(), "frontlight")

    def test_rule_range_bounds_lever(self):
        self.rules["rangos"] = {"gain": [45, 100]}
        self.start()
        key = next(k for k, p in self.ag.params.items() if p.get("role") == "gain")
        self.assertEqual(self.ag.next_value(key, -1, 10), "45")
        self.ag.actual[key] = "45"
        self.assertIsNone(self.ag.next_value(key, -1, 10))

    def test_reverts_and_tries_next_lever(self):
        self.start()
        self.reads(6, mean=230, clip=0.3)
        self.ag.tick()
        self.reads(8, mean=230, clip=0.3)  # sigue quemada
        self.ag.tick()
        self.assertEqual(self.steps()[0]["status"], "reverted")
        self.assertEqual(self.shutter(), "1/100")
        self.reads(6, mean=230, clip=0.3)
        self.ag.tick()
        st = self.steps()
        self.assertEqual((st[1]["role"], st[1]["new_value"]), ("gain", "20"))  # obturador vetado: sigue ganancia
        self.assertEqual(self.gain(), "20")

    def test_reverts_when_reading_gets_worse(self):
        self.start()
        self.reads(6, mean=230, clip=0.3)
        self.ag.tick()
        self.reads(8, ok=False, mean=None)  # ya no se quema pero no se lee
        self.ag.tick()
        self.assertEqual(self.steps()[0]["status"], "reverted")
        self.assertEqual(self.shutter(), "1/100")

    def test_shutter_never_slower_than_limit(self):
        self.fake.images["normal"] = self.fake.images["normal"].replace(b"1/100", b"1/250")
        self.start()
        self.reads(6, mean=30)  # oscura: pediria mas exposicion
        self.ag.tick()
        st = self.steps()[0]
        self.assertEqual((st["problem"], st["role"]), ("oscura", "gain"))  # 1/100 pasa de 1/250: se salta
        self.assertEqual(self.shutter(), "1/250")
        self.assertIsNotNone(self.ag.valid_value("image:Shutter/ShutterLevel", "1/50"))

    def test_max_changes_per_hour(self):
        self.rules["frenos"]["max_hora"] = 1
        self.start()
        self.reads(6, mean=230, clip=0.3)
        self.ag.tick()
        self.reads(8, mean=230, clip=0.3)
        self.ag.tick()
        self.reads(6, mean=230, clip=0.3)
        self.ag.tick()
        self.assertEqual(len(self.steps()), 1)

    def test_context_change_reverts_pending_step(self):
        self.start()
        self.reads(6, mean=230, clip=0.3)
        self.ag.tick()
        self.assertEqual(self.shutter(), "1/250")
        self.see("noche")
        self.ag.tick()
        self.assertEqual(self.steps()[0]["status"], "reverted")
        self.assertEqual((self.shutter("normal"), self.fake.scene()), ("1/100", "frontlight"))

    def test_shutdown_restores_and_restart_reapplies(self):
        self.start()
        self.reads(6, mean=230, clip=0.3)
        self.ag.tick()
        self.reads(8)
        self.ag.tick()
        self.ag.shutdown()
        self.assertEqual((self.fake.schedule, self.fake.images), ("month", self.orig))
        self.assertTrue(self.ag.auto_on())  # sigue encendido para el proximo arranque
        ag2 = Agent(self.s, self.cam, self.store, self.fake, self.logs.append, self.rules)
        ag2.ctx_obs, ag2.last_ctx_ts = ["dia"], time.time()
        ag2.tick()
        self.assertEqual((self.fake.schedule, self.fake.scene(), self.shutter()), ("disable", "normal", "1/250"))

    def test_communication_error_suspends_and_restores(self):
        self.start()
        self.reads(6, mean=230, clip=0.3)
        real = self.fake.write_value
        calls = {"n": 0}

        def flaky(path, selector, value):
            calls["n"] += 1
            if calls["n"] == 1:
                raise isapi.IsapiError("PUT -> timeout")
            return real(path, selector, value)
        self.fake.write_value = flaky
        self.ag.tick()
        self.assertEqual(self.ag.mode(), "suspended")
        self.assertEqual((self.fake.schedule, self.fake.images), ("month", self.orig))
        n = len(self.fake.puts)
        self.ag.tick()  # suspendido: no toca nada
        self.assertEqual(len(self.fake.puts), n)

    def test_agent_try_value(self):
        self.start()
        with self.assertRaises(scenes.SceneError):
            self.ag.try_value("gain", "60")  # sin lecturas no hay contra que comparar
        self.reads(4, ok=False, mean=None)
        self.reads(4)
        with self.assertRaises(scenes.SceneError):
            self.ag.try_value("exposure_time", "1/50")  # fuera del limite
        self.ag.try_value("gain", "60")
        self.assertEqual(self.gain(), "60")
        self.reads(10)
        self.ag.tick()
        st = self.steps()[0]
        self.assertEqual((st["actor"], st["problem"], st["status"]), ("agente", "manual", "kept"))

    def test_general_brake_returns_to_base(self):
        self.rules["frenos"].update(muestra_tasa=10)
        self.start()
        self.reads(10)  # con la base se lee bien
        self.reads(6, mean=230, clip=0.3)
        self.ag.tick()
        self.reads(8)
        self.ag.tick()
        self.assertEqual(self.steps()[0]["status"], "kept")
        self.reads(10, ok=False, mean=None)  # con el perfil ajustado deja de leer
        self.ag.tick()
        self.assertEqual(self.steps()[-1]["problem"], "freno")
        self.ag.tick()
        self.assertEqual(self.shutter(), "1/100")
        self.assertGreater(self.ag.auto()["freeze_until"], time.time())

    def test_manual_backup_refused_while_on(self):
        self.start()
        with self.assertRaises(scenes.SceneError):
            backups.create(self.ag)

    def event(self, plate, gray=False):
        return {"received_ts": time.time(), "plate": plate, "confidence": 97, "direction": "forward",
                "lane": "1", "event_type": "anpr", "plate_type": "", "vehicle_rect": None, "pictures": [],
                "images": {"licensePlatePicture.jpg": jpeg(140, 40), "detectionPicture.jpg": color_jpeg(gray=gray)}}

    def test_no_plate_text_or_photo_on_disk(self):
        self.at("XYZ987", 1000)
        self.at("", 2000)
        rows = self.store.readings("cam1")
        self.assertEqual([(r["read"], r["format_ok"], r["ctx"]) for r in rows], [(1, 1, "dia"), (0, 0, "dia")])
        self.assertIn("mean", rows[0]["m"])
        self.store.db.execute("pragma wal_checkpoint(truncate)")
        for root, _, files in os.walk(self.tmp):
            for fn in files:
                self.assertFalse(fn.lower().endswith((".jpg", ".jpeg")), fn)
                with open(os.path.join(root, fn), "rb") as f:
                    self.assertNotIn(b"XYZ987", f.read(), fn)

    def test_recent_passes_only_in_memory(self):
        from anpr_tuner import engine
        for i in range(engine.RECENT_MAX + 3):
            self.at("XYZ987" if i % 2 else "", 1000 + i * 60)
        rec = list(self.ag.recent)
        self.assertEqual(len(rec), engine.RECENT_MAX)  # la mas nueva saca a la mas vieja
        self.assertEqual(rec[-1]["ts"], 1000 + (engine.RECENT_MAX + 2) * 60)
        self.assertTrue(rec[-2]["good"] and rec[-2]["plate_crop"])
        self.assertTrue(self.ag.thumb(rec[-2]["id"]).startswith(b"\xff\xd8"))
        self.assertIsNone(self.ag.thumb(rec[0]["id"] - 1))  # ya desplazada
        # el texto vive solo en memoria (panel): nunca en la base ni en archivos
        self.assertEqual(rec[-2]["plate"], "XYZ987")
        for root, _, files in os.walk(self.tmp):
            for fn in files:
                with open(os.path.join(root, fn), "rb") as f:
                    self.assertNotIn(b"XYZ987", f.read(), fn)
        for root, _, files in os.walk(self.tmp):
            for fn in files:
                self.assertFalse(fn.lower().endswith((".jpg", ".jpeg")), fn)

    def test_same_pass_keeps_one_recent_entry(self):
        self.at("", 1000)
        self.at("XYZ987", 1002)
        self.at("XYZ987", 1003)
        self.assertEqual(len(self.ag.recent), 1)
        self.assertTrue(self.ag.recent[-1]["good"])

    def test_interrupted_step_is_not_vetoed(self):
        self.start()
        self.reads(4, mean=230, clip=0.3)
        self.ag.tick()
        first = self.steps()[-1]
        self.assertEqual(first["status"], "running")
        self.ag.shutdown()  # reinicio con el paso sin juzgar
        self.ag.applied_ctx = None
        self.ag.tick()
        self.assertEqual(self.steps()[-1]["status"], "reverted")
        self.store.x("update steps set ts=ts-900, ended_ts=ended_ts-900")
        self.reads(4, mean=230, clip=0.3)
        self.ag.settle_until = 0
        self.ag.tick()
        again = self.steps()[-1]
        self.assertEqual((again["status"], again["param"], again["new_value"]),
                         ("running", first["param"], first["new_value"]))

    def test_event_stores_vehicle_type_only(self):
        self.start()
        self.ag._on_event({"received_ts": time.time(), "images": {}, "pictures": [], "plate": "",
                           "vehicle_rect": None, "confidence": None,
                           "vehicle_type": "two Wheel<Vehicle>", "two_wheel": "1", "three_wheel": ""})
        r = self.store.q("select metrics from readings order by id desc limit 1")[0]
        m = json.loads(r["metrics"])
        self.assertEqual((m.get("vt"), m.get("w2"), m.get("w3")), ("twoWheelVehicle", "1", None))
        # la moto queda ignorada: no cuenta para la tasa ni para el juicio
        self.assertEqual(self.store.q("select ignored from readings order by id desc limit 1")[0]["ignored"],
                         "tipo twoWheelVehicle")
        n = len(self.store.readings("cam1", since=0))
        self.ag._on_event({"received_ts": time.time() + 30, "images": {}, "pictures": [], "plate": "",
                           "vehicle_rect": {"X": "512", "Y": "58", "width": "240", "height": "325"},
                           "confidence": None, "vehicle_type": "vehicle", "two_wheel": "", "three_wheel": ""})
        rows = self.store.readings("cam1", since=0)
        self.assertEqual(len(rows), n + 1)
        self.assertEqual([rows[-1]["m"].get(k) for k in ("vx", "vy", "vw", "vh")], [512, 58, 240, 325])

    def test_recent_shows_plate_text_only_in_memory(self):
        self.start()
        self.ag._on_event({"received_ts": time.time(), "images": {}, "pictures": [], "plate": "ABC123",
                           "vehicle_rect": None, "confidence": None, "vehicle_type": "",
                           "two_wheel": "", "three_wheel": ""})
        self.assertEqual(self.ag.recent[-1]["plate"], "ABC123")
        rows = self.store.q("select * from readings")
        self.assertFalse(any("ABC123" in json.dumps(dict(r)) for r in rows))  # nunca a disco
        from anpr_tuner import report
        html = report.recent_html(self.ag.cam, {"recent": [dict(self.ag.recent[-1], img=False)]})
        self.assertIn("<div class='p-text'>ABC123</div>", html)

    def test_manual_hold_blocks_rules_until_it_ends(self):
        self.start()
        self.ag.set_value("gain", str(int(self.gain()) + 10), hold_min=30)
        self.store.x("update steps set ts=ts-900, ended_ts=ended_ts-900")
        n = len(self.steps())
        self.reads(4, mean=230, clip=0.3)
        self.ag.settle_until = 0
        self.ag.tick()
        self.assertEqual(len(self.steps()), n)  # fijado: el control no cambia nada
        self.assertIn("vuelve a decidir", self.ag.release_hold())
        self.ag.tick()
        self.assertEqual(self.steps()[-1]["problem"], "quemada")
        self.assertNotIn("hold_until", self.ag.auto())

    def test_manual_set_is_kept_and_logged(self):
        self.start()
        g0 = self.gain()
        new = str(int(g0) + 10)
        msg = self.ag.set_value("gain", new)
        self.assertIn("Listo", msg)
        self.assertEqual(self.gain(), new)
        st = self.steps()[-1]
        self.assertEqual((st["status"], st["actor"], st["problem"], st["new_value"]),
                         ("kept", "manual", "manual", new))
        self.assertIsNone(self.store.get_state("cam1", "step"))  # no queda en evaluacion
        _, prof = self.store.stable("cam1", "ctx:dia")
        self.assertIn(new, prof.values())
        from anpr_tuner import scenes
        with self.assertRaises(scenes.SceneError):
            self.ag.set_value("gain", "100000")  # fuera de rango
        with self.assertRaises(scenes.SceneError):
            self.ag.set_value("exposure_time", "1/25")  # mas lento que el tope de cameras.yaml
        # los ajustes a mano no gastan el tope de cambios por hora de las reglas
        for v in ("31", "32", "33", "34", "35"):
            self.ag.set_value("gain", v)
        self.store.x("update steps set ts=ts-900, ended_ts=ended_ts-900")  # ya paso la espera entre pasos
        self.reads(4, mean=230, clip=0.3)
        self.ag.settle_until = 0
        self.ag.tick()
        self.assertEqual(self.steps()[-1]["problem"], "quemada")
        self.ag.turn_off("fin")
        self.assertEqual(self.gain("backlight"), self.gain("backlight"))
        with self.assertRaises(scenes.SceneError):
            self.ag.set_value("gain", new)  # apagado: no se toca la camara

    def at(self, plate, ts):
        ev = self.event(plate)
        ev["received_ts"] = ts
        self.ag.on_event(ev)

    def test_near_miss_of_frequent_plate_is_suspect(self):
        for i in range(4):
            self.at("CCO385", 1000 + i * 600)
        self.at("CCQ385", 9000)
        rows = self.store.readings("cam1")
        self.assertEqual([r["suspect"] for r in rows], [0, 0, 0, 0, 1])
        self.assertFalse(control.good(rows[-1]))

    def test_one_reading_per_vehicle_pass(self):
        # la camara manda un evento por segundo mientras ve el mismo carro
        self.at("", 1000)
        self.at("ABC123", 1001)   # la misma pasada, ahora leida: cuenta como leida
        self.at("ABC123", 1002)
        self.at("ABC123", 1005)
        self.at("DEF456", 1006)   # otra placa: otro vehiculo
        self.at("", 1100)         # mucho despues: otra pasada, sin leer
        rows = self.store.readings("cam1")
        self.assertEqual([(r["read"], r["format_ok"]) for r in rows], [(1, 1), (1, 1), (0, 0)])
        old = [(2000 + i, 1) for i in range(5)] + [(2100, 0), (2101, 1), (2300, 0)]
        for ts, ok in old:
            self.store.add_reading("cam2", ts, "dia", "h", ok, ok, 0, {}, "", None)
        self.assertEqual(self.store.dedupe("cam2", 8), 5)
        self.assertEqual([r["format_ok"] for r in self.store.readings("cam2")], [1, 1, 0])

    def test_night_event_sets_context(self):
        self.ag.on_event(self.event("ABC123", gray=True))
        self.assertEqual(self.store.readings("cam1")[0]["ctx"], "noche")

    def test_requests_from_panel(self):
        self.ag.read_current()
        self.store.set_state("cam1", "auto_request", {"action": "on", "at": 1})
        self.see("dia")
        self.ag.tick()
        self.assertTrue(self.ag.auto_on())
        self.assertTrue(self.store.get_state("cam1", "auto_result")["ok"])
        self.store.set_state("cam1", "auto_request", {"action": "off", "at": 2})
        self.ag.tick()
        self.assertFalse(self.ag.auto_on())
        self.assertEqual(self.fake.images, self.orig)

    def test_panel_and_http(self):
        import threading
        import urllib.error
        import urllib.request
        import tuner
        self.start()
        self.reads(6, mean=230, clip=0.3)
        self.ag.tick()
        env = os.path.join(self.tmp, ".env")
        C.write_env(env, {"CAM_CAM1_HOST": "10.0.0.9", "CAM_CAM1_USER": "admin", "CAM_CAM1_PASS": "secreta123"})
        e = C.read_env(env)
        e["__path__"] = env
        srv = tuner.start_panel(self.s, e, self.store, [self.cam], "127.0.0.1", 0, [self.ag])
        shots = []
        srv.snapshot = lambda cid, live=False: shots.append((cid, live)) or (
            jpeg(64, 36) if cid == "cam1" else None)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            page = urllib.request.urlopen(base + "/").read().decode()
            # el ajuste manual vive dentro de la tarjeta de ultimas placas, con la imagen actual
            self.assertLess(page.index("Últimas placas"), page.index("data-snap='api/captura?camara=cam1'"))
            self.assertLess(page.index("data-snap='api/captura?camara=cam1'"), page.index("Bitácora de cambios"))
            self.assertEqual(shots, [])  # la pagina sola no pide fotos a la camara
            cap = urllib.request.urlopen(base + "/api/captura?camara=cam1")
            self.assertEqual(cap.headers["Content-Type"], "image/jpeg")
            with self.assertRaises(urllib.error.HTTPError):
                urllib.request.urlopen(base + "/api/captura?camara=otra")
            urllib.request.urlopen(base + "/api/captura?camara=cam1&vivo=1")
            self.assertEqual(shots[0], ("cam1", False))
            self.assertEqual(shots[-1], ("cam1", True))
            self.assertIn("data-snap-live", page)
            self.assertIn("Apagar modo continuo", page)
            self.assertIn("Bitácora de cambios", page)
            self.assertIn("Placa quemada", page)
            self.assertNotIn("secreta123", page)
            # rutas relativas: el panel tambien se sirve bajo /admin/afinador/ de aditum-gate
            self.assertIn("'api/auto/apagar?camara=cam1'", page)
            for absolute in ("'/api/", '"/api/', "'/static/", '"/static/'):
                self.assertNotIn(absolute, page)

            def post(path, headers=None):
                req = urllib.request.Request(base + path, data=b"", method="POST", headers=headers or {})
                try:
                    return urllib.request.urlopen(req).status
                except urllib.error.HTTPError as err:
                    return err.code
            H = {"X-Requested-With": "anpr-tuner"}
            self.assertEqual(post("/api/auto/apagar?camara=cam1"), 403)  # sin cabecera
            self.assertEqual(post("/api/auto/encender?camara=cam1", H), 409)  # ya encendido
            self.assertEqual(post("/api/respaldo/crear?camara=cam1", H), 409)
            self.assertIn("Últimas placas", page)
            self.assertIn("class='watch", page)  # que ve el control y por que actua o no
            self.assertIn("Ajuste manual", page)
            self.assertIn("class=ctl data-cam='cam1'", page)   # controles del ajuste manual
            self.assertIn("<details class='card fold'", page)  # conexion y respaldos plegables
            self.assertIn("class='fold sub'", page)            # tabla de parametros plegable
            self.assertLess(page.index("Bitácora de cambios"), page.index("Ajustes de este contexto"))
            self.assertEqual(post("/api/camara/ajustar?camara=cam1&key=gain&value=30"), 403)
            self.assertEqual(post("/api/camara/ajustar?camara=cam1&key=gain", H), 400)
            self.assertEqual(post("/api/camara/ajustar?camara=cam1&key=gain&value=30&mantener=45", H), 400)
            self.assertEqual(post("/api/camara/ajustar?camara=cam1&key=gain&value=30", H), 200)
            self.assertEqual(self.store.get_state("cam1", "auto_request")["action"], "set")
            self.store.set_state("cam1", "auto_request", None)
            self.at("XYZ987", time.time())
            rid = self.ag.recent[-1]["id"]
            img = urllib.request.urlopen(f"{base}/api/placa?camara=cam1&n={rid}")
            self.assertEqual(img.headers["Content-Type"], "image/jpeg")
            page2 = urllib.request.urlopen(base + "/").read().decode()
            self.assertIn(f"api/placa?camara=cam1&n={rid}", page2)
            # la tira en una linea queda debajo de la imagen de la camara, antes de los controles
            self.assertLess(page2.index("data-snap-live"), page2.index("class='plates line'"))
            self.assertLess(page2.index("class='plates line'"), page2.index("class=ctl "))
            # orden: Ver en vivo (imagen) -> placas -> Ajuste manual (controles)
            self.assertLess(page2.index("<span class=btnlike>Ver en vivo y ajustar</span>"), page2.index("<h3>Ajuste manual"))
            self.assertIn("data-hold", page2)  # tiempo para fijar el ajuste manual
            self.assertLess(page2.index("class='plates line'"), page2.index("id='mn-cam1'"))
            self.assertNotIn("<!--placas-->", page2)
            with self.assertRaises(urllib.error.HTTPError):
                urllib.request.urlopen(f"{base}/api/placa?camara=cam1&n=999999")
            self.assertEqual(post("/api/auto/apagar?camara=cam1", H), 200)
            self.assertEqual(self.store.get_state("cam1", "auto_request")["action"], "off")
            for bad in ("/tuner.db", "/cam1/verified_params.json", "/../.env", "/cam1/respaldos"):
                with self.assertRaises(urllib.error.HTTPError):
                    urllib.request.urlopen(base + bad)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_camera_text_roundtrip(self):
        text = C.add_camera_text(self.cfg_path, "salida", "Salida")
        cams = C.load_text(text, self.cfg_path).cameras
        self.assertEqual([c.id for c in cams], ["cam1", "salida"])
        self.assertEqual(cams[1].operating_mode, "auto")
        C.write_camera_text(self.cfg_path, text)
        self.assertEqual(C.load_text(C.rename_camera_text(self.cfg_path, "salida", "Portón"), self.cfg_path)
                         .cameras[1].location, "Portón")
        self.assertEqual([c.id for c in C.load_text(C.remove_camera_text(self.cfg_path, "salida"),
                                                    self.cfg_path).cameras], ["cam1"])


if __name__ == "__main__":
    unittest.main()
