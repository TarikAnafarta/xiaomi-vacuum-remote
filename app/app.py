"""Süpürge kontrol paneli - Flask sunucusu."""

from __future__ import annotations

import atexit
import json
import os
import threading
import time
from datetime import timedelta

from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request

from miio.integrations.ijai.vacuum.pro2vacuum import Pro2Vacuum
from vacuum_control import MOVE_DIRECTIONS, VacuumDriver, VacuumUnresponsive

load_dotenv()

VACUUM_IP = os.getenv("VACUUM_IP")
VACUUM_TOKEN = os.getenv("VACUUM_TOKEN")
if not VACUUM_IP or not VACUUM_TOKEN:
    raise RuntimeError("VACUUM_IP ve VACUUM_TOKEN .env dosyasında tanımlı olmalı.")

DEVICE_TIMEOUT = float(os.getenv("VACUUM_TIMEOUT", "2"))
ROUTES_FILE = os.getenv("ROUTES_FILE", "routes.json")
STATUS_INTERVAL = float(os.getenv("STATUS_INTERVAL", "3"))

MIN_STEP_DURATION = 0.30
MAX_STEP_DURATION = 60.0
STEP_GAP = 0.12  # rota adımları arasında oturma payı

app = Flask(__name__)


def _make_device():
    try:
        return Pro2Vacuum(VACUUM_IP, VACUUM_TOKEN, timeout=DEVICE_TIMEOUT)
    except TypeError:  # eski python-miio sürümleri
        return Pro2Vacuum(VACUUM_IP, VACUUM_TOKEN)


# Cihaza giden HER şey bu kilitten geçer: sürücü de, durum sorgusu da.
DEVICE_LOCK = threading.RLock()
vacuum = _make_device()
driver = VacuumDriver(vacuum, DEVICE_LOCK)


# ----------------------------------------------------------------------
# Durum önbelleği: /api/state cihaza hiç dokunmaz, anında döner.
# ----------------------------------------------------------------------

def _serialize_status(s) -> dict:
    def g(name, default=None):
        try:
            return getattr(s, name)
        except Exception:
            return default

    def to_str(name):
        v = g(name)
        return None if v is None else str(v)

    clean_time = g("clean_time")
    if isinstance(clean_time, timedelta):
        total = int(clean_time.total_seconds())
        clean_time = f"{total // 3600:02d}:{total % 3600 // 60:02d}:{total % 60:02d}"
    elif clean_time is not None:
        clean_time = str(clean_time)

    return {
        "battery": g("battery"),
        "error_code": g("error_code"),
        "error": to_str("error"),
        "fan_speed": to_str("fan_speed"),
        "sweep_type": to_str("sweep_type"),
        "sweep_mode": to_str("sweep_mode"),
        "mop_attached": g("mop_state"),
        "water_level": to_str("water_level"),
        "main_brush_life": g("main_brush_life_level"),
        "side_brush_life": g("side_brush_life_level"),
        "filter_life": g("filter_life_level"),
        "mop_life": g("mop_life_level"),
        "clean_area": g("clean_area"),
        "clean_time": clean_time,
    }


class StatusCache:
    """Arka planda durum toplar. Kullanıcı sürerken cihazı hiç rahatsız etmez."""

    def __init__(self, device, lock, drv, interval=STATUS_INTERVAL):
        self._device = device
        self._lock = lock
        self._driver = drv
        self._interval = interval
        self._guard = threading.Lock()
        self._refresh = threading.Event()
        self._data = None
        self._error = None
        self._ts = 0.0
        threading.Thread(target=self._loop, name="status-cache", daemon=True).start()

    def snapshot(self) -> dict:
        with self._guard:
            age = None if self._ts == 0 else round(time.monotonic() - self._ts, 1)
            return {"status": self._data, "status_error": self._error, "status_age": age}

    def request_refresh(self):
        self._refresh.set()

    def _loop(self):
        while True:
            if self._driver.busy_recently():
                # Sürüş sırasında durum sorgusu ağ ve kilit tüketir; ertele.
                time.sleep(0.25)
                continue
            try:
                with self._lock:
                    s = self._device.status()
                data, error = _serialize_status(s), None
            except Exception as e:
                data, error = None, str(e)
            with self._guard:
                if data is not None:
                    self._data = data
                    self._ts = time.monotonic()
                self._error = error
            self._refresh.wait(self._interval)
            self._refresh.clear()


status_cache = StatusCache(vacuum, DEVICE_LOCK, driver)


# ----------------------------------------------------------------------
# Rota deposu
# ----------------------------------------------------------------------

_routes_lock = threading.Lock()


def load_routes() -> dict:
    with _routes_lock:
        if not os.path.exists(ROUTES_FILE):
            return {}
        try:
            with open(ROUTES_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, OSError) as e:
            print(f"[app] {ROUTES_FILE} okunamadı: {e}")
            return {}


def save_routes(routes: dict):
    with _routes_lock:
        tmp = ROUTES_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(routes, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, ROUTES_FILE)  # yarım yazılmış dosya kalmaz


def _clean_steps(steps) -> list:
    out = []
    for s in steps or []:
        if not isinstance(s, dict):
            continue
        d = s.get("direction")
        if d not in MOVE_DIRECTIONS:
            continue
        try:
            dur = float(s.get("duration", 0))
        except (TypeError, ValueError):
            continue
        out.append({"direction": d, "duration": max(MIN_STEP_DURATION, min(dur, MAX_STEP_DURATION))})
    return out


# ----------------------------------------------------------------------
# Kayıt (öğret ve tekrarla)
# ----------------------------------------------------------------------

_rec_lock = threading.Lock()
_rec = {"active": False, "buffer": []}

_press_lock = threading.Lock()
_press = {"direction": None, "t0": 0.0}


def _finish_press_locked():
    """_press_lock tutulurken çağrılır. Biten basışı süresiyle kayda ekler."""
    direction = _press["direction"]
    t0 = _press["t0"]
    _press["direction"] = None
    _press["t0"] = 0.0
    if direction is None:
        return {"duration": None}
    duration = max(MIN_STEP_DURATION, min(round(time.monotonic() - t0, 2), MAX_STEP_DURATION))
    with _rec_lock:
        if _rec["active"]:
            _rec["buffer"].append({"direction": direction, "duration": duration})
    return {"duration": duration}


def _recording_state():
    with _rec_lock:
        return {"active": _rec["active"], "steps": len(_rec["buffer"])}


# ----------------------------------------------------------------------
# Rota oynatma (iptal edilebilir)
# ----------------------------------------------------------------------

class Playback:
    def __init__(self, drv):
        self._driver = drv
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._thread = None
        self.name = None
        self.step_index = 0
        self.total = 0
        self.message = None

    def state(self) -> dict:
        with self._lock:
            playing = self._thread is not None and self._thread.is_alive()
            return {
                "playing": playing,
                "route": self.name if playing else None,
                "step": self.step_index if playing else 0,
                "total": self.total if playing else 0,
                "message": self.message,
            }

    def start(self, name, steps):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False, "Zaten bir rota oynatılıyor"
            self._cancel.clear()
            self.name = name
            self.total = len(steps)
            self.step_index = 0
            self.message = None
            self._thread = threading.Thread(
                target=self._run, args=(name, steps), name="playback", daemon=True
            )
            self._thread.start()
            return True, None

    def cancel(self, reason=None):
        with self._lock:
            running = self._thread is not None and self._thread.is_alive()
            if running:
                self.message = reason or "Durduruldu"
        self._cancel.set()
        return running

    def _run(self, name, steps):
        try:
            for i, s in enumerate(steps, start=1):
                if self._cancel.is_set():
                    break
                self.step_index = i
                duration = s["duration"]
                # hold_for: bu thread takılsa bile cihaz kendi kendine durur
                self._driver.set_direction(s["direction"], hold_for=duration + 0.3)
                if self._cancel.wait(duration):
                    break
                self._driver.stop_direction()
                if self._cancel.wait(STEP_GAP):
                    break
            else:
                self.message = f"'{name}' tamamlandı"
        except Exception as e:
            self.message = f"Oynatma hatası: {e}"
            print(f"[app] rota oynatma hatası ({name}): {e}")
        finally:
            self._driver.stop_direction()
            try:
                self._driver.exit_remote_mode()
            except Exception:
                pass
            status_cache.request_refresh()


playback = Playback(driver)


# ----------------------------------------------------------------------
# Rotalar
# ----------------------------------------------------------------------

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/state")
def api_state():
    """Tek istekte her şey: durum + kayıt + oynatma. Cihaza dokunmaz."""
    return jsonify({
        "ok": True,
        "driving": driver.is_driving(),
        "driver_error": driver.last_error,
        "recording": _recording_state(),
        "playback": playback.state(),
        **status_cache.snapshot(),
    })


@app.route("/api/status")
def api_status():
    snap = status_cache.snapshot()
    if snap["status"] is None:
        return jsonify({"ok": False, "error": snap["status_error"] or "Durum henüz alınmadı"}), 503
    return jsonify({"ok": True, "data": snap["status"], "age": snap["status_age"]})


def _device_command(fn, *args):
    try:
        with DEVICE_LOCK:
            fn(*args)
        status_cache.request_refresh()
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/start", methods=["POST"])
def api_start():
    return _device_command(vacuum.start)


@app.route("/api/stop", methods=["POST"])
def api_stop():
    playback.cancel("Durduruldu")
    driver.stop_direction()
    return _device_command(vacuum.stop)


@app.route("/api/home", methods=["POST"])
def api_home():
    playback.cancel("Eve dönülüyor")
    driver.stop_direction()
    return _device_command(vacuum.home)


# ---------------- Manuel sürüş ----------------

@app.route("/api/arm", methods=["POST"])
def api_arm():
    """Kullanıcı joystick'e yaklaştığında çağrılır: remote mode önden açılır."""
    driver.arm()
    return jsonify({"ok": True})


@app.route("/api/drive", methods=["POST"])
def api_drive():
    """direction: 'forward'|'backward'|'left'|'right' -> bas / basılı tut
       direction: null -> bırak"""
    payload = request.get_json(silent=True) or {}
    direction = payload.get("direction")

    if direction is None:
        driver.stop_direction()  # önce cihazı durdur, muhasebe sonra
        with _press_lock:
            result = _finish_press_locked()
        return jsonify({"ok": True, **result})

    if direction not in MOVE_DIRECTIONS:
        return jsonify({"ok": False, "error": "Geçersiz yön"}), 400

    playback.cancel("Manuel kontrol devraldı")

    with _press_lock:
        if _press["direction"] != direction:
            _finish_press_locked()
            _press["direction"] = direction
            _press["t0"] = time.monotonic()
    driver.set_direction(direction)
    return jsonify({"ok": True})


@app.route("/api/pause", methods=["POST"])
def api_pause():
    playback.cancel("Duraklatıldı")
    driver.stop_direction()
    with _press_lock:
        _finish_press_locked()
    return jsonify({"ok": True})


@app.route("/api/estop", methods=["POST"])
def api_estop():
    playback.cancel("Acil dur")
    with _press_lock:
        _press["direction"] = None
        _press["t0"] = 0.0
    errors = driver.emergency_stop()
    try:
        with DEVICE_LOCK:
            vacuum.stop()
    except Exception as e:
        errors.append(str(e))
    status_cache.request_refresh()
    return jsonify({"ok": True, "errors": errors})


@app.route("/api/exit_remote", methods=["POST"])
def api_exit_remote():
    playback.cancel("Uzaktan sürüş kapatıldı")
    try:
        driver.exit_remote_mode()
        return jsonify({"ok": True})
    except VacuumUnresponsive:
        return jsonify({
            "ok": False,
            "error": "Cihaz yanıt vermiyor. Dokta veya şarjda olabilir, birkaç saniye sonra dene.",
        }), 503
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


# ---------------- Kayıt ----------------

@app.route("/api/record/start", methods=["POST"])
def api_record_start():
    with _rec_lock:
        _rec["active"] = True
        _rec["buffer"] = []
    return jsonify({"ok": True})


@app.route("/api/record/stop", methods=["POST"])
def api_record_stop():
    """Kaydı durdurur ama adımları tutar; kullanıcı isim verip kaydedebilir."""
    with _rec_lock:
        _rec["active"] = False
        steps = len(_rec["buffer"])
    return jsonify({"ok": True, "steps": steps})


@app.route("/api/record/cancel", methods=["POST"])
def api_record_cancel():
    with _rec_lock:
        _rec["active"] = False
        _rec["buffer"] = []
    return jsonify({"ok": True})


@app.route("/api/record/save", methods=["POST"])
def api_record_save():
    payload = request.get_json(silent=True) or {}
    name = str(payload.get("name", "")).strip()
    if not name:
        return jsonify({"ok": False, "error": "Rota adı boş olamaz"}), 400
    if len(name) > 60:
        return jsonify({"ok": False, "error": "Rota adı en fazla 60 karakter"}), 400

    with _rec_lock:
        steps = _clean_steps(_rec["buffer"])
        if not steps:
            return jsonify({"ok": False, "error": "Kayıtta hiç adım yok"}), 400
        _rec["active"] = False
        _rec["buffer"] = []

    routes = load_routes()
    routes[name] = steps
    save_routes(routes)
    return jsonify({"ok": True, "steps": len(steps)})


@app.route("/api/record/status")
def api_record_status():
    state = _recording_state()
    return jsonify({"ok": True, "recording": state["active"], "steps_so_far": state["steps"]})


# ---------------- Kayıtlı rotalar ----------------

@app.route("/api/routes")
def api_routes():
    routes = load_routes()
    return jsonify({
        "ok": True,
        "routes": {name: len(steps) for name, steps in routes.items()},
    })


@app.route("/api/routes/<name>", methods=["DELETE"])
def api_routes_delete(name):
    routes = load_routes()
    if name in routes:
        del routes[name]
        save_routes(routes)
        return jsonify({"ok": True})
    return jsonify({"ok": False, "error": "Rota bulunamadı"}), 404


@app.route("/api/routes/play/<name>", methods=["POST"])
def api_routes_play(name):
    routes = load_routes()
    if name not in routes:
        return jsonify({"ok": False, "error": "Rota bulunamadı"}), 404
    steps = _clean_steps(routes[name])
    if not steps:
        return jsonify({"ok": False, "error": "Rotada geçerli adım yok"}), 400

    ok, err = playback.start(name, steps)
    if not ok:
        return jsonify({"ok": False, "error": err}), 409
    return jsonify({"ok": True, "steps": len(steps)})


@app.route("/api/playback/stop", methods=["POST"])
def api_playback_stop():
    running = playback.cancel("Durduruldu")
    driver.stop_direction()
    return jsonify({"ok": True, "was_playing": running})


@app.route("/api/playback/status")
def api_playback_status():
    return jsonify({"ok": True, **playback.state()})


# ----------------------------------------------------------------------

@atexit.register
def _cleanup():
    try:
        playback.cancel("Sunucu kapanıyor")
        driver.exit_remote_mode()
    except Exception:
        pass


if __name__ == "__main__":
    # debug=True + reloader iki ayrı süreç açar -> iki VacuumDriver, iki worker,
    # aynı cihaza iki soket. Reloader kapalı olmalı.
    app.run(host="0.0.0.0", port=5000, threaded=True, debug=False, use_reloader=False)
