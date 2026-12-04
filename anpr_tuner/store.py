"""Persistencia SQLite: eventos, configuraciones, experimentos, auditoria de
cambios, configuracion estable por ventana y mejores lecturas."""
import hashlib
import json
import os
import sqlite3
import threading
import time

SCHEMA = """
create table if not exists events (
  id integer primary key autoincrement,
  camera text not null, ts real not null, local text, weekday text,
  window text, slot text, lighting text, direction text, lane text,
  plate text, confidence integer, format_ok integer,
  validated integer,            -- 1 correcta, 0 incorrecta, null sin validar
  true_plate text, config_hash text, experiment_id integer,
  metrics text, diag text, quality real,
  crop_path text, scene_path text, event_type text, plate_type text
);
create index if not exists ix_ev_cam_ts on events(camera, ts);
create index if not exists ix_ev_cfg on events(camera, config_hash);
create table if not exists configs (
  hash text primary key, camera text, params text, first_seen real
);
create table if not exists experiments (
  id integer primary key autoincrement,
  camera text, window text, slot text, lighting text, param text, role text,
  old_value text, new_value text, hypothesis text,
  base_hash text, new_hash text, started_ts real, ended_ts real,
  status text,                  -- running kept reverted inconclusive error
  result text, day text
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
create table if not exists best_reads (
  camera text, slot text, rank integer, event_id integer, reason text,
  primary key (camera, slot, rank)
);
create table if not exists state (
  camera text, key text, value text, primary key (camera, key)
);
"""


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

    # --- estadisticas de una configuracion ---
    def stats(self, cam, h, window=None, lighting=None, since=None, experiment_id=None):
        sql = ("select count(*) n, sum(plate<>'') reads, sum(format_ok) fmt,"
               " sum(validated=1) ok, sum(validated is not null) val,"
               " avg(quality) q from events where camera=? and config_hash=?")
        a = [cam, h]
        for col, v in (("window", window), ("lighting", lighting), ("experiment_id", experiment_id)):
            if v is not None:
                sql += f" and {col}=?"
                a.append(v)
        if since is not None:
            sql += " and ts>=?"
            a.append(since)
        r = self.one(sql, *a)
        d = {k: (r[k] or 0) for k in r.keys()}
        d["rate"] = d["reads"] / d["n"] if d["n"] else 0.0
        d["fmt_rate"] = d["fmt"] / d["n"] if d["n"] else 0.0
        d["accuracy"] = d["ok"] / d["val"] if d["val"] else None
        return d
