"""
Xiaomi / ijai Pro2 robot süpürge için düşük gecikmeli manuel sürüş sürücüsü.

Tasarım kararları
-----------------
* Tek kalıcı worker thread cihazla konuşur. HTTP istekleri asla ağ beklemez,
  sadece paylaşılan durumu günceller ve anında döner.
* Worker "polling" yapmaz; threading.Event ile uyandırılır. Tuşa basıldığı an
  komut yola çıkar (araya sabit 50 ms'lik uyku girmez).
* Yön DEĞİŞİMİ her zaman anında gönderilir. STEP_INTERVAL yalnızca aynı yönün
  tekrarı (keepalive) için geçerlidir.
* Cihaz erişimi app.py ile PAYLAŞILAN tek bir kilit üzerinden yapılır. Böylece
  durum sorgusu ile sürüş komutu aynı UDP soketine aynı anda binmez.
* Uzaktan kumanda modu (remote mode) bir kez açılınca REMOTE_ARM_TTL boyunca
  açık sayılır; her başarılı komut süreyi tazeler. Peş peşe basışlarda fazladan
  round-trip ödenmez.
"""

from __future__ import annotations

import threading
import time
from typing import Callable, Optional

try:  # miio kurulu değilse modül yine de import edilebilsin (test/lint için)
    from miio.exceptions import DeviceException
except Exception:  # pragma: no cover
    class DeviceException(Exception):
        pass


DIRECTION_VALUES = {
    "forward": 1,
    "left": 2,
    "right": 3,
    "backward": 4,
    "stop": 5,
    "exit": 10,
}

MOVE_DIRECTIONS = ("forward", "backward", "left", "right")

REMOTE_MODE_SIID_PIID = (2, 8)
REMOTE_MODE_VALUE = 5
DIRECTION_SIID_PIID = (7, 16)

STEP_INTERVAL = 0.30      # aynı yönün tekrar gönderim aralığı (keepalive)
CONTROL_TIMEOUT = 0.60    # bu süre yeni sinyal gelmezse otomatik dur
REMOTE_ARM_TTL = 12.0     # remote mode'un "hâlâ açık" kabul edildiği süre
ERROR_BACKOFF = 0.15      # cihaz yanıt vermezse tekrar denemeden önce bekleme
DRIVE_RETRIES = 1         # sürüş komutunda tek deneme: kayıp paket bizi kilitlemesin
INTERACTION_WINDOW = 8.0  # son etkileşimden sonra cihazı meşgul etmeme penceresi


class VacuumUnresponsive(Exception):
    """Cihaz komuta yanıt vermedi (dokta, şarjda veya ağ paketi düştü)."""


class VacuumDriver:
    def __init__(self, vacuum_device, device_lock: Optional[threading.RLock] = None):
        self.vac = vacuum_device
        # app.py ile AYNI kilit paylaşılmalı, yoksa status() ile sürüş çakışır.
        self.device_lock = device_lock or threading.RLock()

        self._state = threading.Lock()
        self._wake = threading.Event()
        self._shutdown = threading.Event()
        self._idle = threading.Event()
        self._idle.set()

        self._direction: Optional[str] = None
        self._expires_at = 0.0
        self._arm_request = False

        self._active_direction: Optional[str] = None
        self._armed_until = 0.0

        self.last_error: Optional[str] = None
        self.last_command_ts = 0.0
        self.last_interaction = 0.0

        self._worker = threading.Thread(
            target=self._worker_loop, name="vacuum-driver", daemon=True
        )
        self._worker.start()

    # ------------------------------------------------------------------
    # düşük seviye
    # ------------------------------------------------------------------

    def _set_property(self, siid: int, piid: int, value: int, retries: int = DRIVE_RETRIES):
        payload = [{"did": f"set-{siid}-{piid}", "siid": siid, "piid": piid, "value": value}]
        try:
            with self.device_lock:
                try:
                    result = self.vac.send("set_properties", payload, retry_count=retries)
                except TypeError:
                    # python-miio sürümü retry_count kabul etmiyorsa klasik yol
                    result = self.vac.set_property_by(siid, piid, value)
            self.last_command_ts = time.monotonic()
            self.last_error = None
            return result
        except Exception as e:  # DeviceException, socket.timeout, OSError...
            self.last_error = f"({siid},{piid},{value}): {e}"
            raise VacuumUnresponsive(self.last_error) from e

    def enter_remote_mode(self):
        siid, piid = REMOTE_MODE_SIID_PIID
        result = self._set_property(siid, piid, REMOTE_MODE_VALUE, retries=2)
        self._armed_until = time.monotonic() + REMOTE_ARM_TTL
        return result

    def step(self, direction: str):
        if direction not in DIRECTION_VALUES:
            raise ValueError(f"Bilinmeyen yön: {direction}")
        siid, piid = DIRECTION_SIID_PIID
        result = self._set_property(siid, piid, DIRECTION_VALUES[direction])
        if direction == "exit":
            self._armed_until = 0.0
        else:
            self._armed_until = time.monotonic() + REMOTE_ARM_TTL
        return result

    # ------------------------------------------------------------------
    # dışarıya açılan arayüz (hepsi anında döner, ağ beklemez)
    # ------------------------------------------------------------------

    def touch(self):
        """Kullanıcı panelle ilgileniyor: durum sorgusu cihazı meşgul etmesin."""
        self.last_interaction = time.monotonic()

    def arm(self):
        """Tuşa basılmadan remote mode'u önden açar. İlk basıştaki gecikmeyi siler."""
        self.touch()
        with self._state:
            self._arm_request = True
        self._wake.set()

    def set_direction(self, direction: str, hold_for: Optional[float] = None):
        """Basılı tutulurken çağrılır. hold_for verilirse o süre boyunca
        heartbeat gerekmeden yön korunur (rota oynatma bunu kullanır)."""
        if direction not in MOVE_DIRECTIONS:
            raise ValueError(f"Sürülemez yön: {direction}")
        self.touch()
        ttl = CONTROL_TIMEOUT if hold_for is None else float(hold_for)
        with self._state:
            self._direction = direction
            self._expires_at = time.monotonic() + ttl
        self._idle.clear()
        self._wake.set()

    def stop_direction(self):
        """Tuş bırakılınca / duraklatınca. Anında döner, 'stop' komutunu worker atar."""
        with self._state:
            self._direction = None
            self._expires_at = 0.0
        self._wake.set()

    def is_driving(self) -> bool:
        return not self._idle.is_set()

    def busy_recently(self, window: float = INTERACTION_WINDOW) -> bool:
        return self.is_driving() or (time.monotonic() - self.last_interaction) < window

    def wait_idle(self, timeout: float = 1.5) -> bool:
        return self._idle.wait(timeout)

    def exit_remote_mode(self):
        """Manuel sürüşü tamamen bitirir ve moddan çıkar."""
        self.stop_direction()
        self.wait_idle(1.5)
        siid, piid = DIRECTION_SIID_PIID
        try:
            return self._set_property(siid, piid, DIRECTION_VALUES["exit"], retries=2)
        finally:
            self._armed_until = 0.0

    def emergency_stop(self) -> list:
        """Acil dur: önce hareketi kes, sonra moddan çık. Hata olsa da devam eder."""
        self.stop_direction()
        self.wait_idle(1.0)
        errors = []
        try:
            self.step("stop")
        except Exception as e:
            errors.append(str(e))
        try:
            self.exit_remote_mode()
        except Exception as e:
            errors.append(str(e))
        return errors

    def close(self):
        self._shutdown.set()
        self._wake.set()
        self._worker.join(timeout=2.0)

    # ------------------------------------------------------------------
    # worker
    # ------------------------------------------------------------------

    def _safe(self, fn: Callable, *args) -> bool:
        try:
            fn(*args)
            return True
        except VacuumUnresponsive as e:
            print(f"[vacuum] cihaz yanıt vermedi: {e}")
            return False
        except Exception as e:  # beklenmeyen hata worker'ı öldürmesin
            self.last_error = str(e)
            print(f"[vacuum] beklenmeyen hata: {e}")
            return False

    def _worker_loop(self):
        last_step = 0.0

        while not self._shutdown.is_set():
            self._wake.clear()
            now = time.monotonic()

            with self._state:
                direction = self._direction
                expires = self._expires_at
                arm_request = self._arm_request
                self._arm_request = False
                # GÜVENLİK AĞI: heartbeat kesildiyse (sekme kapandı, ağ gitti)
                # yön otomatik temizlenir.
                if direction is not None and now >= expires:
                    self._direction = None
                    direction = None

            # ---- boşta ----
            if direction is None:
                if self._active_direction is not None:
                    self._safe(self.step, "stop")
                    self._active_direction = None
                    last_step = 0.0
                self._idle.set()
                if arm_request and time.monotonic() >= self._armed_until:
                    self._safe(self.enter_remote_mode)
                self._wake.wait(1.0)
                continue

            self._idle.clear()

            # ---- gerekiyorsa remote mode ----
            if time.monotonic() >= self._armed_until:
                if not self._safe(self.enter_remote_mode):
                    self._wake.wait(ERROR_BACKOFF)
                    continue

            # ---- komut ----
            same_direction = direction == self._active_direction
            due = (last_step + STEP_INTERVAL) if same_direction else 0.0
            if time.monotonic() >= due:
                if self._safe(self.step, direction):
                    self._active_direction = direction
                    last_step = time.monotonic()
                else:
                    self._active_direction = None  # sıradaki tur anında yeniden dener
                    self._wake.wait(ERROR_BACKOFF)
                    continue

            # bir sonraki iş ne zaman? (tekrar zamanı veya zaman aşımı)
            wait = min(last_step + STEP_INTERVAL, expires) - time.monotonic()
            self._wake.wait(max(0.005, wait))
