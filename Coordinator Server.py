========================================================================================
APPENDIX LISTING 21: server/requirements.txt
========================================================================================

flask>=3.0
paho-mqtt>=2.0
gunicorn>=22.0


========================================================================================
APPENDIX LISTING 22: server/app.py
========================================================================================

"""
app.py - PRONOVOX coordinator server.

  * MQTT ingest: subscribes to reader/+/session (published by the device over 4G)
  * validates every report (learner codes only, no personal fields)
  * stores sessions in SQLite
  * REST API for the dashboard (API key required), CSV export
  * /r : results page opened from the SMS link (l, a, w, m, t parameters)

Run (development):
    export PRONOVOX_API_KEY='choose-a-long-random-key'
    export MQTT_HOST=your-broker.example.com        # optional; MQTT ingest is off if unset
    python app.py                                   # http://127.0.0.1:8080

Production: serve behind HTTPS (reverse proxy) and a WSGI server with ONE worker,
so that only one MQTT subscriber runs, for example (from the server/ folder)
    gunicorn -w 1 -b 127.0.0.1:8080 app:app
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import os
import re
import sqlite3
import sys
import time
from collections import Counter
from contextlib import contextmanager
from typing import Any

from flask import Flask, Response, abort, jsonify, render_template_string, request, send_from_directory

DB_PATH = os.environ.get("PRONOVOX_DB", os.path.join(os.path.dirname(__file__), "pronovox.db"))
API_KEY = os.environ.get("PRONOVOX_API_KEY", "")
MQTT_HOST = os.environ.get("MQTT_HOST", "")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "1883"))
MQTT_USER = os.environ.get("MQTT_USER", "")
MQTT_PASS = os.environ.get("MQTT_PASS", "")
MQTT_TOPIC = "reader/+/session"
FRUSTRATION_WRA = 89.0                       # keep equal to config.h FRUSTRATION_WRA

LEARNER_RE = re.compile(r"^[A-Z]{1,2}\d{2,4}$")
DEVICE_RE = re.compile(r"^[A-Za-z0-9-]{3,32}$")
REQUIRED = {"v", "session_id", "device_id", "learner_id", "passage_id", "ts", "rec_ok",
            "total_words", "correct_words", "miscues", "wra", "wcpm", "reading_seconds",
            "frustration", "mispronounced", "fb_latency_ms", "retries", "resolved"}
# Personal identifiers are refused outright. Only learner codes are accepted.
FORBIDDEN = {"name", "full_name", "surname", "first_name", "last_name", "birthdate",
             "address", "guardian", "phone", "email"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id     TEXT PRIMARY KEY,
    device_id      TEXT NOT NULL,
    learner_id     TEXT NOT NULL,
    passage_id     TEXT,
    ts             TEXT NOT NULL,
    received_at    REAL NOT NULL,
    rec_ok         INTEGER NOT NULL,
    total_words    INTEGER NOT NULL,
    correct_words  INTEGER NOT NULL,
    miscues        INTEGER NOT NULL,
    wra            REAL NOT NULL,
    wcpm           REAL NOT NULL,
    reading_seconds REAL,
    frustration    INTEGER NOT NULL,
    mispronounced  TEXT NOT NULL,
    fb_latency_ms  INTEGER,
    retries        INTEGER,
    resolved       INTEGER,
    channel        TEXT NOT NULL DEFAULT 'mqtt'
);
CREATE INDEX IF NOT EXISTS idx_sessions_learner ON sessions(learner_id, received_at);
"""

app = Flask(__name__, static_folder=os.path.join(os.path.dirname(__file__), "static"))


@contextmanager
def conn():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        yield con
        con.commit()
    finally:
        con.close()


def init_db() -> None:
    with conn() as c:
        c.executescript(SCHEMA)


# ---------- validation ----------

def _iso_or_none(s: Any) -> str | None:
    if not isinstance(s, str) or not s:
        return None
    try:
        dt.datetime.fromisoformat(s)
        return s
    except ValueError:
        return None


def validate(p: Any) -> dict:
    """Return a clean record or raise ValueError. Learner codes only."""
    if not isinstance(p, dict):
        raise ValueError("payload must be a JSON object")
    personal = FORBIDDEN & set(p)
    if personal:
        raise ValueError(f"personal fields are not accepted: {sorted(personal)}")
    missing = REQUIRED - set(p)
    if missing:
        raise ValueError(f"missing fields: {sorted(missing)}")
    if p["v"] != 1:
        raise ValueError("unsupported payload version")
    if not LEARNER_RE.match(str(p["learner_id"])):
        raise ValueError("learner_id must look like S01")
    if not DEVICE_RE.match(str(p["device_id"])):
        raise ValueError("bad device_id")
    for key in ("rec_ok", "frustration"):
        if not isinstance(p[key], bool):
            raise ValueError(f"{key} must be true or false")
    total = int(p["total_words"])
    correct = int(p["correct_words"])
    miscues = int(p["miscues"])
    if total < 1 or total > 500:
        raise ValueError("total_words out of range")
    if correct + miscues != total or not 0 <= miscues <= total:
        raise ValueError("correct_words + miscues must equal total_words")
    wra = float(p["wra"])
    wcpm = float(p["wcpm"])
    if not (0.0 <= wra <= 100.0):
        raise ValueError("wra out of range")
    if not (0.0 <= wcpm <= 400.0):
        raise ValueError("wcpm out of range")
    mispronounced = p["mispronounced"]
    if not isinstance(mispronounced, list) or len(mispronounced) > total:
        raise ValueError("mispronounced must be a list of words")
    words = [str(w)[:40] for w in mispronounced]
    session_id = str(p["session_id"])[:64]
    if not session_id:
        raise ValueError("empty session_id")

    received = time.time()
    ts = _iso_or_none(p["ts"]) or dt.datetime.fromtimestamp(received).astimezone().isoformat(timespec="seconds")
    # Frustration is decided here too, so the rule lives on the server as well.
    return {
        "session_id": session_id,
        "device_id": str(p["device_id"]),
        "learner_id": str(p["learner_id"]),
        "passage_id": str(p.get("passage_id", ""))[:24],
        "ts": ts,
        "received_at": received,
        "rec_ok": 1 if p["rec_ok"] else 0,
        "total_words": total,
        "correct_words": correct,
        "miscues": miscues,
        "wra": round(wra, 1),
        "wcpm": round(wcpm, 1),
        "reading_seconds": float(p.get("reading_seconds") or 0.0),
        "frustration": 1 if wra <= FRUSTRATION_WRA else 0,
        "mispronounced": json.dumps(words),
        "fb_latency_ms": int(p.get("fb_latency_ms") or 0),
        "retries": int(p.get("retries") or 0),
        "resolved": int(p.get("resolved") or 0),
    }


def ingest(payload: Any, channel: str = "mqtt") -> bool:
    """Store one session. Returns False if it was already stored (duplicate)."""
    rec = validate(payload)
    rec["channel"] = channel
    cols = ", ".join(rec)
    marks = ", ".join("?" for _ in rec)
    with conn() as c:
        cur = c.execute(f"INSERT OR IGNORE INTO sessions ({cols}) VALUES ({marks})",
                        tuple(rec.values()))
        return cur.rowcount == 1


def row_to_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["mispronounced"] = json.loads(d["mispronounced"])
    d["rec_ok"] = bool(d["rec_ok"])
    d["frustration"] = bool(d["frustration"])
    return d


# ---------- MQTT ingest ----------

def handle_mqtt_message(topic: str, body: bytes) -> bool:
    """Called for every device message. Returns True if stored."""
    try:
        payload = json.loads(body.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("payload must be a JSON object")
        topic_device = topic.split("/")[1]
        if payload.get("device_id") != topic_device:
            raise ValueError("device_id does not match topic")
        stored = ingest(payload, "mqtt")
        print(f"[mqtt] {'stored' if stored else 'duplicate'} {payload.get('session_id')}", file=sys.stderr)
        return stored
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, UnicodeDecodeError) as exc:
        print(f"[mqtt] rejected message on {topic}: {exc}", file=sys.stderr)
        return False


def start_mqtt():
    if not MQTT_HOST:
        print("MQTT_HOST not set: MQTT ingest disabled (SMS links still work)", file=sys.stderr)
        return None
    try:
        import paho.mqtt.client as mqtt
    except ImportError:
        print("paho-mqtt not installed: pip install paho-mqtt", file=sys.stderr)
        return None

    def on_connect(client, userdata, flags, reason_code, properties):
        client.subscribe(MQTT_TOPIC, qos=1)

    def on_message(client, userdata, msg):
        handle_mqtt_message(msg.topic, msg.payload)

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    if MQTT_USER:
        client.username_pw_set(MQTT_USER, MQTT_PASS)
    client.on_connect = on_connect
    client.on_message = on_message
    client.connect(MQTT_HOST, MQTT_PORT, keepalive=60)
    client.loop_start()
    return client


# ---------- HTTP ----------

def require_key() -> None:
    if not API_KEY or request.headers.get("X-API-Key") != API_KEY:
        abort(401)


@app.get("/")
def dashboard():
    return send_from_directory(app.static_folder, "dashboard.html")


@app.get("/api/health")
def health():
    return jsonify({"ok": True, "time": dt.datetime.now().isoformat(timespec="seconds")})


@app.get("/api/learners")
def latest_per_learner():
    require_key()
    with conn() as c:
        rows = c.execute("""
            SELECT s.* FROM sessions s
            JOIN (SELECT learner_id, MAX(received_at) AS mx FROM sessions GROUP BY learner_id) t
              ON s.learner_id = t.learner_id AND s.received_at = t.mx
            ORDER BY s.learner_id""").fetchall()
    return jsonify([row_to_dict(r) for r in rows])


@app.get("/api/sessions")
def sessions():
    require_key()
    learner = request.args.get("learner")
    with conn() as c:
        if learner:
            if not LEARNER_RE.match(learner):
                abort(400)
            rows = c.execute("SELECT * FROM sessions WHERE learner_id=? ORDER BY received_at DESC",
                             (learner,)).fetchall()
        else:
            rows = c.execute("SELECT * FROM sessions ORDER BY received_at DESC LIMIT 500").fetchall()
    return jsonify([row_to_dict(r) for r in rows])


@app.get("/api/summary")
def summary():
    require_key()
    with conn() as c:
        rows = c.execute("SELECT * FROM sessions").fetchall()
    learners = {r["learner_id"] for r in rows}
    latest = {}
    for r in rows:
        if r["learner_id"] not in latest or r["received_at"] > latest[r["learner_id"]]["received_at"]:
            latest[r["learner_id"]] = r
    recent = [r for r in latest.values()]
    words = Counter()
    for r in rows:
        words.update(json.loads(r["mispronounced"]))
    n = len(rows) or 1
    return jsonify({
        "learners": len(learners),
        "sessions": len(rows),
        "frustration_learners": sum(1 for r in recent if r["frustration"]),
        "avg_wra": round(sum(r["wra"] for r in rows) / n, 1),
        "avg_wcpm": round(sum(r["wcpm"] for r in rows) / n, 1),
        "top_mispronounced": words.most_common(10),
    })


@app.get("/api/export.csv")
def export_csv():
    require_key()
    with conn() as c:
        rows = c.execute("SELECT * FROM sessions ORDER BY received_at").fetchall()
    buf = io.StringIO()
    if rows:
        cols = list(rows[0].keys())
        wr = csv.writer(buf)
        wr.writerow(cols + ["delivered"])
        for r in rows:
            wr.writerow([r[c] for c in cols] + [1])
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=sessions.csv"})


RESULT_PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>PRONOVOX result</title>
<style>body{font-family:system-ui,sans-serif;max-width:520px;margin:2rem auto;padding:0 1rem;color:#1f2a33}
h1{font-size:1.3rem}dt{color:#5b6670;font-size:.85rem}dd{margin:0 0 .8rem;font-size:1.1rem}
.note{color:#8a5a00;background:#fff6e0;padding:.6rem;border-radius:6px;font-size:.9rem}</style>
<h1>Reading result: learner {{ d.learner_id }}</h1>
{% if d.note %}<p class="note">{{ d.note }}</p>{% endif %}
<dl>
<dt>Word reading accuracy</dt><dd>{{ d.wra }}%</dd>
<dt>Words correct per minute</dt><dd>{{ d.wcpm }}</dd>
<dt>Miscues</dt><dd>{{ d.miscues }}</dd>
<dt>Time</dt><dd>{{ d.ts or d.time_code or '-' }}</dd>
{% if d.mispronounced %}<dt>Words to practise</dt><dd>{{ d.mispronounced|join(', ') }}</dd>{% endif %}
</dl>
<p style="font-size:.8rem;color:#5b6670">Shown for the tutor who received this link. Do not share.</p>
"""


@app.get("/r")
def sms_results():
    """Opened from the SMS link: /r?l=S01&a=82&w=45&m=9&t=1109.

    In this prototype the page is not authenticated. Add a signed token before
    real use (see README, security section)."""
    learner = request.args.get("l", "")
    if not LEARNER_RE.match(learner):
        abort(400)
    with conn() as c:
        row = c.execute("SELECT * FROM sessions WHERE learner_id=? ORDER BY received_at DESC LIMIT 1",
                        (learner,)).fetchone()
    if row:
        d = row_to_dict(row)
        d["note"] = None
    else:
        d = {"learner_id": learner, "wra": request.args.get("a", "-"),
             "wcpm": request.args.get("w", "-"), "miscues": request.args.get("m", "-"),
             "time_code": request.args.get("t", ""), "mispronounced": [],
             "note": "Shown from the SMS link. The full report has not arrived over data yet."}
    return render_template_string(RESULT_PAGE, d=d)


# Startup. The database is created on import so any WSGI server works.
# MQTT ingest starts once per process: run gunicorn with ONE worker (-w 1),
# otherwise every worker subscribes and handles every message.
init_db()
_mqtt_client = None
if __name__ != "__main__":
    _mqtt_client = start_mqtt()          # gunicorn / tests import the module

if __name__ == "__main__":
    _mqtt_client = start_mqtt()
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", "8080")))


========================================================================================
APPENDIX LISTING 23: server/static/dashboard.html
========================================================================================

<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>PRONOVOX Reading Coordinator Dashboard</title>
<style>
  :root { --ink:#1f2a33; --muted:#5b6670; --teal:#1f7a8c; --red:#c0392b; --green:#2e8b57; --amber:#d68910; --line:#e3e8ec; }
  body { font-family: system-ui, -apple-system, Segoe UI, sans-serif; margin: 0; color: var(--ink); background: #f7f9fb; }
  header { background: #fff; border-bottom: 1px solid var(--line); padding: 1rem 1.5rem; display: flex; gap: 1rem; align-items: center; flex-wrap: wrap; }
  header h1 { font-size: 1.15rem; margin: 0; flex: 1; }
  main { padding: 1.25rem 1.5rem; max-width: 1100px; margin: 0 auto; }
  .cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: .8rem; margin-bottom: 1.2rem; }
  .card { background: #fff; border: 1px solid var(--line); border-radius: 10px; padding: .9rem; text-align: center; }
  .card .num { font-size: 1.8rem; font-weight: 700; }
  .card .lbl { color: var(--muted); font-size: .85rem; }
  table { width: 100%; border-collapse: collapse; background: #fff; border: 1px solid var(--line); border-radius: 10px; overflow: hidden; }
  th, td { text-align: left; padding: .55rem .7rem; border-bottom: 1px solid var(--line); font-size: .92rem; }
  th { background: #f1f5f8; font-weight: 600; }
  .frus { color: var(--red); font-weight: 600; }
  .ok { color: var(--green); }
  .bar { height: 10px; background: #e6edf2; border-radius: 6px; overflow: hidden; }
  .bar > span { display: block; height: 100%; background: var(--teal); }
  .muted { color: var(--muted); font-size: .85rem; }
  input { padding: .45rem .6rem; border: 1px solid #c9d3da; border-radius: 6px; width: 260px; }
  button { padding: .45rem .9rem; border: 0; border-radius: 6px; background: var(--teal); color: #fff; cursor: pointer; }
  #status { font-size: .85rem; color: var(--muted); }
  section { margin-top: 1.4rem; }
</style>
</head>
<body>
<header>
  <h1>PRONOVOX &middot; Reading Coordinator Dashboard</h1>
  <input id="key" type="password" placeholder="API key">
  <button id="load">Load</button>
  <a class="muted" href="/api/export.csv" onclick="return exportCsv()">Export CSV</a>
  <span id="status"></span>
</header>

<main>
  <div class="cards">
    <div class="card"><div class="num" id="c-frus">&ndash;</div><div class="lbl">Frustration-level learners</div></div>
    <div class="card"><div class="num" id="c-wra">&ndash;</div><div class="lbl">Average word reading accuracy</div></div>
    <div class="card"><div class="num" id="c-wcpm">&ndash;</div><div class="lbl">Average WCPM</div></div>
    <div class="card"><div class="num" id="c-sess">&ndash;</div><div class="lbl">Sessions received</div></div>
  </div>

  <table>
    <thead><tr>
      <th>Learner</th><th>Last session</th><th>Word accuracy</th><th>WCPM</th>
      <th>Miscues</th><th>Retries</th><th>Status</th>
    </tr></thead>
    <tbody id="rows"><tr><td colspan="7" class="muted">Enter the API key and press Load.</td></tr></tbody>
  </table>

  <section>
    <h3>Most mispronounced words (all sessions)</h3>
    <div id="words" class="muted">&ndash;</div>
  </section>
</main>

<script>
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

  async function api(path) {
    const r = await fetch(path, { headers: { 'X-API-Key': $('key').value } });
    if (r.status === 401) throw new Error('Wrong API key');
    if (!r.ok) throw new Error('Server error ' + r.status);
    return r.json();
  }

  async function load() {
    $('status').textContent = 'Loading...';
    try {
      const [summary, learners] = await Promise.all([api('/api/summary'), api('/api/learners')]);
      $('c-frus').textContent = summary.frustration_learners;
      $('c-wra').textContent = summary.avg_wra + '%';
      $('c-wcpm').textContent = summary.avg_wcpm;
      $('c-sess').textContent = summary.sessions;

      $('rows').innerHTML = learners.length ? learners.map(l => `
        <tr>
          <td>${esc(l.learner_id)}</td>
          <td class="muted">${esc(l.ts)}</td>
          <td><div class="bar" title="${l.wra}%"><span style="width:${Math.min(100, l.wra)}%"></span></div>${l.wra}%</td>
          <td>${l.wcpm}</td>
          <td>${l.miscues}</td>
          <td>${l.retries}</td>
          <td class="${l.frustration ? 'frus' : 'ok'}">${l.frustration ? 'Frustration level' : 'Above frustration'}</td>
        </tr>`).join('')
        : '<tr><td colspan="7" class="muted">No sessions yet.</td></tr>';

      $('words').innerHTML = summary.top_mispronounced.length
        ? summary.top_mispronounced.map(([w, n]) => `${esc(w)} <span class="muted">(${n})</span>`).join(' &middot; ')
        : 'No mispronounced words recorded.';
      $('status').textContent = 'Updated ' + new Date().toLocaleTimeString();
    } catch (e) {
      $('status').textContent = e.message;
    }
  }

  function exportCsv() {
    fetch('/api/export.csv', { headers: { 'X-API-Key': $('key').value } })
      .then(r => r.blob()).then(b => {
        const a = document.createElement('a');
        a.href = URL.createObjectURL(b); a.download = 'sessions.csv'; a.click();
      });
    return false;
  }

  $('load').addEventListener('click', load);
  $('key').addEventListener('keydown', e => { if (e.key === 'Enter') load(); });
</script>
</body>
</html>
