"""Persistencia SQLite: lecturas (solo numeros), configuraciones, bitacora de
pasos del control, auditoria de escrituras y perfiles por contexto."""
import hashlib
import json
import os
import sqlite3
import threading
import time

SCHEMA = """
create table if not exists readings (
  id integer primary key autoincrement,
  camera text not null, ts real not null,
  ctx text,                     -- dia | noche (segun la imagen)
  config_hash text,
  read integer, format_ok integer,
  suspect integer,              -- 1 = a un caracter de otra lectura mas vista
  metrics text, diag text,
  ignored text                  -- motivo por el que no cuenta (otro carril)
);
create index if not exists ix_rd_cam_ts on readings(camera, ts);
create table if not exists configs (
  hash text primary key, camera text, params text, first_seen real
);
create table if not exists steps (
  id integer primary key autoincrement,
  camera text, ts real, ended_ts real, ctx text,
  problem text,                 -- quemada | oscura | sin_lectura | manual
  actor text,                   -- regla | agente
  param text, role text, old_value text, new_value text,
  before text, after text,      -- json: n, ok, defecto, medianas
  status text,                  -- running kept reverted
  note text
);
create table if not exists changes (
  id integer primary key autoincrement,
  camera text, ts real, param text, old_value text, new_value text,
  read_back text, actor text, experiment_id integer, ok integer, note text
);
create table if not exists stable (
  camera text, window text, hash text, params text, since real,
  primary key (camera, window)
);
create table if not exists state (
  camera text, key text, value text, primary key (camera, key)
);
"""

OLD_TABLES = ("events", "experiments", "sessions", "best_reads")  # modo de pruebas (retirado)


def config_hash(params):
    s = json.dumps(params, sort_keys=True)
    return hashlib.sha256(s.encode()).hexdigest()[:12]


class Store:
    def __init__(self, path):
        self.data_dir = os.path.dirname(path)
        os.makedirs(self.data_dir, mode=0o700, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("pragma journal_mode=wal")
        self.db.executescript(SCHEMA)
        os.chmod(path, 0o600)
        self.lock = threading.RLock()  # hilo de eventos + hilo principal

    def q(self, sql, *a):
        with self.lock:
            return self.db.execute(sql, a).fetchall()

    def one(self, sql, *a):
        with self.lock:
            return self.db.execute(sql, a).fetchone()

    def x(self, sql, *a):
        with self.lock:
            return self.db.execute(sql, a).lastrowid

    # --- estado clave/valor por camara ---
    def get_state(self, cam, key, default=None):
        r = self.one("select value from state where camera=? and key=?", cam, key)
        return json.loads(r["value"]) if r else default

    def set_state(self, cam, key, value):
        self.x("insert or replace into state values (?,?,?)", cam, key, json.dumps(value))

    # --- configuraciones ---
    def save_config(self, cam, params):
        h = config_hash(params)
        self.x("insert or ignore into configs values (?,?,?,?)", h, cam,
               json.dumps(params, sort_keys=True), time.time())
        return h

    def config(self, h):
        r = self.one("select params from configs where hash=?", h)
        return json.loads(r["params"]) if r else None

    def audit(self, cam, param, old, new, read_back, actor, exp_id, ok, note=""):
        self.x("insert into changes (camera, ts, param, old_value, new_value, read_back,"
               " actor, experiment_id, ok, note) values (?,?,?,?,?,?,?,?,?,?)",
               cam, time.time(), param, str(old), str(new), str(read_back), actor,
               exp_id, int(bool(ok)), note)

    def set_stable(self, cam, window, h, params):
        self.x("insert or replace into stable values (?,?,?,?,?)", cam, window, h,
               json.dumps(params, sort_keys=True), time.time())

    def stable(self, cam, window):
        r = self.one("select * from stable where camera=? and window=?", cam, window)
        return (r["hash"], json.loads(r["params"])) if r else (None, None)

    # --- lecturas (solo numeros: nunca el texto de la placa) ---
    def add_reading(self, cam, ts, ctx, h, read, fmt, suspect, metrics, diag, ignored):
        return self.x("insert into readings (camera, ts, ctx, config_hash, read, format_ok, suspect,"
                      " metrics, diag, ignored) values (?,?,?,?,?,?,?,?,?,?)", cam, ts, ctx, h,
                      int(bool(read)), int(bool(fmt)), int(bool(suspect)), json.dumps(metrics),
                      diag, ignored)

    def update_reading(self, rid, ctx, h, read, fmt, suspect, metrics, diag):
        """La misma pasada se leyo mejor en un evento posterior."""
        self.x("update readings set ctx=?, config_hash=?, read=?, format_ok=?, suspect=?, metrics=?,"
               " diag=? where id=?", ctx, h, int(bool(read)), int(bool(fmt)), int(bool(suspect)),
               json.dumps(metrics), diag, rid)

    def dedupe(self, cam, gap):
        """Lecturas viejas (un evento por segundo) -> una por pasada: eventos
        seguidos a menos de gap segundos son el mismo vehiculo; vale la buena."""
        first, last, n = None, 0, 0
        for r in self.q("select id, ts, format_ok, read, metrics, diag from readings where camera=?"
                        " and ignored is null order by ts", cam):
            if first is not None and r["ts"] - last <= gap:
                if r["format_ok"] and not first["format_ok"]:
                    self.x("update readings set read=?, format_ok=1, metrics=?, diag=? where id=?",
                           r["read"], r["metrics"], r["diag"], first["id"])
                    first = dict(first, format_ok=1)
                self.x("delete from readings where id=?", r["id"])
                n += 1
            else:
                first = dict(r)
            last = r["ts"]
        return n

    def readings(self, cam, since=0, ctx=None, h=None, limit=None):
        """Lecturas que cuentan (en carril), de la mas vieja a la mas nueva."""
        sql = "select * from readings where camera=? and ts>=? and ignored is null"
        a = [cam, since]
        for col, v in (("ctx", ctx), ("config_hash", h)):
            if v is not None:
                sql += f" and {col}=?"
                a.append(v)
        sql += " order by ts desc"
        if limit:
            sql += f" limit {int(limit)}"
        out = []
        for r in reversed(self.q(sql, *a)):
            d = dict(r)
            d["m"] = json.loads(d.pop("metrics") or "{}")
            out.append(d)
        return out

    def has_table(self, name):
        return bool(self.one("select 1 from sqlite_master where type='table' and name=?", name))

    def delete_camera(self, cam):
        """Borra los datos de una camara eliminada del panel. La bitacora
        (steps) y el registro de escrituras (changes) se conservan."""
        with self.lock:
            for t in ("readings", "stable", "state", "configs"):
                self.x(f"delete from {t} where camera=?", cam)
