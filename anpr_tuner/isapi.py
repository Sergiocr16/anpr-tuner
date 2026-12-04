"""Cliente ISAPI con guardas de seguridad.

Lectura: cualquier GET (no cambia nada en la camara).
Escritura: SOLO PUT, SOLO a rutas registradas en verified_params.json (salen del
descubrimiento contra la camara real) y NUNCA a rutas de la lista negra, aunque
alguien las registre por error. No hay POST/DELETE en este cliente.

Hikvision bloquea el usuario tras varios intentos fallidos: con 2 respuestas 401
seguidas se escribe un candado en disco y no se vuelve a intentar hasta que una
persona lo borre (tuner.py unlock).
"""
import os
import re
import time
import xml.etree.ElementTree as ET

import requests
from requests.auth import HTTPDigestAuth

# Prohibido escribir aqui en cualquier modo (control de acceso, seguridad, red,
# firmware, reinicios, eventos/linkage, listas de placas, almacenamiento).
FORBIDDEN_WRITE = [re.compile(p, re.I) for p in (
    r"/IO/", r"/outputs?\b", r"trigger", r"alarm",
    r"licensePlateAuditData", r"allow ?list", r"block ?list", r"plateList",
    r"barrierGate", r"/Parking/", r"linkage",
    r"/Security/", r"/Users?\b", r"userCheck", r"password", r"certificate",
    r"/Network/", r"/System/Network", r"ntp", r"/System/time",
    r"firmware", r"updateFirmware", r"upgrade", r"reboot", r"factoryDefault",
    r"configurationData",  # import/export de config completa
    r"/Event/", r"/ContentMgmt/", r"/AccessControl/",
)]


class IsapiError(Exception):
    pass


class AuthLockout(IsapiError):
    pass


class WriteForbidden(IsapiError):
    pass


def strip_ns(root):
    """Quita namespaces para buscar por nombre local; devuelve el ns original."""
    ns = ""
    m = re.match(r"\{(.*)\}", root.tag)
    if m:
        ns = m.group(1)
    for el in root.iter():
        if isinstance(el.tag, str) and "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]
    return ns


def parse_xml(data):
    root = ET.fromstring(data)
    ns = strip_ns(root)
    return root, ns


def to_bytes(root, ns):
    if ns:
        root.set("xmlns", ns)
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="utf-8")


def find(root, selector):
    """selector = lista de nombres locales desde el hijo de la raiz."""
    el = root
    for name in selector:
        el = el.find(name)
        if el is None:
            return None
    return el


class Client:
    def __init__(self, host, user, password, scheme="http", lock_file=None,
                 timeout=(3, 10), verify_tls=False):
        self.base = f"{scheme}://{host}"
        self.auth = HTTPDigestAuth(user, password)
        self.lock_file = lock_file
        self.timeout = timeout
        self.verify_tls = verify_tls
        self.writable_paths = set()  # lo llena el motor desde verified_params
        self._fails = 0
        self.s = requests.Session()

    def set_credentials(self, host, user, password, scheme="http"):
        """Cambia camara/credenciales en caliente (prueba iniciada desde el panel)."""
        self.base = f"{scheme}://{host}"
        self.auth = HTTPDigestAuth(user, password)
        self._fails = 0
        self.s = requests.Session()

    def _check_lock(self):
        if self.lock_file and os.path.exists(self.lock_file):
            raise AuthLockout("candado de autenticacion activo: verificar credenciales "
                              "y ejecutar 'tuner.py unlock'")

    def _req(self, method, path, **kw):
        self._check_lock()
        kw.setdefault("timeout", self.timeout)
        try:
            r = self.s.request(method, self.base + path, auth=self.auth,
                               verify=self.verify_tls, **kw)
        except requests.RequestException as e:
            raise IsapiError(f"{method} {path}: {type(e).__name__}") from None
        if r.status_code == 401:
            self._fails += 1
            if self._fails >= 2 and self.lock_file:
                with open(self.lock_file, "w") as f:
                    f.write(time.strftime("%Y-%m-%dT%H:%M:%S") + " 401 x2\n")
                raise AuthLockout("401 dos veces seguidas: se detiene para no bloquear el usuario")
        else:
            self._fails = 0
        return r

    def get(self, path, **kw):
        return self._req("GET", path, **kw)

    def stream(self, path, read_timeout=90):
        return self._req("GET", path, stream=True, timeout=(5, read_timeout))

    def check_writable(self, path):
        bare = path.split("?", 1)[0]
        for rx in FORBIDDEN_WRITE:
            if rx.search(bare):
                raise WriteForbidden(f"ruta prohibida para escritura: {bare}")
        if bare not in self.writable_paths:
            raise WriteForbidden(f"ruta no verificada para escritura: {bare}")

    def put(self, path, body):
        self.check_writable(path)
        return self._req("PUT", path, data=body,
                         headers={"Content-Type": "application/xml"})

    # --- lectura/escritura de un valor dentro de un documento XML ---

    def get_doc(self, path):
        r = self.get(path)
        if r.status_code != 200:
            raise IsapiError(f"GET {path} -> {r.status_code}")
        return parse_xml(r.content)

    def read_value(self, path, selector):
        root, _ = self.get_doc(path)
        el = find(root, selector)
        return None if el is None else (el.text or "").strip()

    def write_value(self, path, selector, value):
        """GET doc -> cambia un elemento -> PUT doc completo -> GET y verifica.
        Devuelve (valor_anterior, valor_leido_despues)."""
        self.check_writable(path)
        root, ns = self.get_doc(path)
        el = find(root, selector)
        if el is None:
            raise IsapiError(f"{'/'.join(selector)} no existe en {path}")
        before = (el.text or "").strip()
        set_leaf(root, selector, value)
        r = self.put(path, to_bytes(root, ns))
        if r.status_code != 200:
            raise IsapiError(f"PUT {path} -> {r.status_code}: {response_status(r)}")
        after = self.read_value(path, selector)
        return before, after

    def put_document(self, path, raw):
        """Restaura un documento completo guardado (solo rutas verificadas)."""
        r = self.put(path, raw)
        if r.status_code != 200:
            raise IsapiError(f"PUT {path} -> {r.status_code}: {response_status(r)}")


def set_leaf(root, selector, value):
    """Escribe una hoja y sus copias repetidas con el mismo valor anterior
    (algunos firmwares repiten <mode> en el mismo documento)."""
    parent = find(root, selector[:-1]) if len(selector) > 1 else root
    el = find(root, selector)
    before = (el.text or "").strip()
    for sib in parent.findall(selector[-1]):
        if not len(sib) and (sib.text or "").strip() == before:
            sib.text = str(value)


def response_status(r):
    try:
        root, _ = parse_xml(r.content)
        parts = [find(root, [t]) for t in ("statusString", "subStatusCode")]
        return " ".join((p.text or "") for p in parts if p is not None) or r.text[:120]
    except Exception:
        return r.text[:120]
