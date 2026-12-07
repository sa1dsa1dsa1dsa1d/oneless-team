"""
BLACKBONE - modular audio visualizer.

Run:           python app/Blackbone.py
Demo signal:   python app/Blackbone.py --demo
Requirements:  pip install pyaudiowpatch pygame-ce numpy requests
  Player:        pip install winrt-runtime winrt-Windows.Foundation winrt-Windows.Foundation.Collections
                 pip install winrt-Windows.Media winrt-Windows.Media.Control winrt-Windows.Storage.Streams
  Optional:      pip install pycaw yandex-music

Controls (F1 inside the app):
  Right click a module for its settings, M for the Blackbone menu, mouse wheel for speed / gain,
  drag a divider to resize, drag a title to reorder, double click to maximize.
"""

import asyncio
import base64
import ctypes
import hashlib
import io
import json
import math
import queue
import re
import secrets
import sys
import threading
import time
import traceback
import webbrowser
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import numpy as np
import pygame

try:
    import pyaudiowpatch as pyaudio
except ImportError:
    pyaudio = None

IS_WINDOWS = sys.platform == "win32"
CONFIG_PATH = Path(__file__).with_name("blackbone_settings.json")
SHOTS_DIR = Path(__file__).with_name("screenshots")
RING_SIZE = 1 << 17
EPS = 1e-12
NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]

# Ring buffer columns: L, R, low L/R, mid L/R, high L/R
CH_L, CH_R = 0, 1
CH_LOW, CH_MID, CH_HIGH = slice(2, 4), slice(4, 6), slice(6, 8)


def db(x):
    return 20.0 * np.log10(np.maximum(x, EPS))


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


def note_of(freq):
    """Frequency -> (note name, offset in cents)."""
    if freq <= 0:
        return "-", 0.0
    midi = 69 + 12 * math.log2(freq / 440.0)
    near = int(round(midi))
    return f"{NOTE_NAMES[near % 12]}{near // 12 - 1}", (midi - near) * 100.0


def fmt_hz(f):
    return f"{f / 1000:.2f} kHz" if f >= 1000 else f"{f:.0f} Hz"


# ============================================================ DSP
class BlockIIR:
    """Biquad cascade processed in blocks with state-space matrices (fast, no scipy)."""
    BLOCK = 64

    def __init__(self, sections, channels):
        A = np.zeros((0, 0))
        B = np.zeros(0)
        C = np.zeros(0)
        D = 1.0
        for b0, b1, b2, a1, a2 in sections:
            a = np.array([[-a1, 1.0], [-a2, 0.0]])
            b = np.array([b1 - a1 * b0, b2 - a2 * b0])
            c = np.array([1.0, 0.0])
            n = len(B)
            A2 = np.zeros((n + 2, n + 2))
            A2[:n, :n] = A
            A2[n:, :n] = np.outer(b, C)
            A2[n:, n:] = a
            B = np.concatenate([B, b * D])
            C = np.concatenate([b0 * C, c])
            D = b0 * D
            A = A2
        m, n = self.BLOCK, len(B)
        self.pow = [np.eye(n)]
        for _ in range(m):
            self.pow.append(A @ self.pow[-1])
        self.akb = np.array([p @ B for p in self.pow[:m]])          # (m, n)
        self.obs = np.array([C @ p for p in self.pow[:m]])          # (m, n)
        imp = np.concatenate([[D], self.akb @ C])[:m]
        i = np.arange(m)
        self.toep = np.where(i[:, None] >= i[None, :], imp[np.clip(i[:, None] - i[None, :], 0, m - 1)], 0.0)
        self.state = np.zeros((n, channels))

    def process(self, x):
        y = np.empty_like(x, dtype=np.float64)
        for s in range(0, len(x), self.BLOCK):
            u = x[s:s + self.BLOCK]
            k = len(u)
            y[s:s + k] = self.obs[:k] @ self.state + self.toep[:k, :k] @ u
            self.state = self.pow[k] @ self.state + self.akb[k - 1::-1].T @ u
        self.state[np.abs(self.state) < 1e-20] = 0.0
        return y


def biquad_lp_hp(freq, rate, high=False, q=0.7071):
    w = 2 * math.pi * min(freq, rate * 0.45) / rate
    cw, alpha = math.cos(w), math.sin(w) / (2 * q)
    a0 = 1 + alpha
    if high:
        b0, b1 = (1 + cw) / 2, -(1 + cw)
    else:
        b0, b1 = (1 - cw) / 2, 1 - cw
    return (b0 / a0, b1 / a0, b0 / a0, -2 * cw / a0, (1 - alpha) / a0)


def k_weighting(rate):
    """ITU-R BS.1770 filters for any sample rate."""
    f0, gain, q = 1681.974450955533, 3.999843853973347, 0.7071752369554196
    k = math.tan(math.pi * f0 / rate)
    vh = 10 ** (gain / 20)
    vb = vh ** 0.4996667741545416
    a0 = 1 + k / q + k * k
    shelf = ((vh + vb * k / q + k * k) / a0, 2 * (k * k - vh) / a0, (vh - vb * k / q + k * k) / a0,
             2 * (k * k - 1) / a0, (1 - k / q + k * k) / a0)
    f0, q = 38.13547087602444, 0.5003270373238773
    k = math.tan(math.pi * f0 / rate)
    a0 = 1 + k / q + k * k
    hp = (1.0, -2.0, 1.0, 2 * (k * k - 1) / a0, (1 - k / q + k * k) / a0)
    return [shelf, hp]


class Loudness:
    """Momentary / Short-term / Integrated / LRA (EBU R128) + True Peak (4x)."""
    HIST_BINS = 900  # -70 to +20 LUFS in 0.1 steps

    def __init__(self, rate):
        self.rate = rate
        self.sub = int(round(rate * 0.1))
        n = np.arange(48) - 23.5
        proto = np.sinc(n / 4.0) * np.kaiser(48, 7.0)
        self.phases = [proto[p::4] / proto[p::4].sum() for p in range(4)]
        self.reset()

    def reset(self):
        self.filter = BlockIIR(k_weighting(self.rate), 2)
        self.acc = 0.0
        self.acc_n = 0
        self.blocks = deque(maxlen=30)
        self.momentary = self.short = self.integrated = -math.inf
        self.max_m = self.max_s = -math.inf
        self.lra = 0.0
        self.int_cnt = np.zeros(self.HIST_BINS)
        self.int_en = np.zeros(self.HIST_BINS)
        self.st_cnt = np.zeros(self.HIST_BINS)
        self.st_en = np.zeros(self.HIST_BINS)
        self.tail = np.zeros((11, 2))
        self.tp_max = 0.0
        self.tp_pending = np.zeros(2)
        self.sp_pending = np.zeros(2)
        self.history = deque(maxlen=1800)  # 3 minutes, 100 ms step
        self.seconds = 0.0

    @staticmethod
    def lufs(energy):
        return -0.691 + 10 * math.log10(energy) if energy > 1e-12 else -math.inf

    def process(self, x):
        self.seconds += len(x) / self.rate
        ext = np.concatenate([self.tail, x])
        self.tail = ext[-11:]
        for ch in range(2):
            tp = max(np.abs(np.convolve(ext[:, ch], h, "valid")).max() for h in self.phases)
            sp = np.abs(x[:, ch]).max()
            tp = max(tp, sp)
            self.tp_pending[ch] = max(self.tp_pending[ch], tp)
            self.sp_pending[ch] = max(self.sp_pending[ch], sp)
            self.tp_max = max(self.tp_max, tp)
        sq = (self.filter.process(x) ** 2).sum(axis=1)
        pos = 0
        while pos < len(sq):
            take = min(self.sub - self.acc_n, len(sq) - pos)
            self.acc += float(sq[pos:pos + take].sum())
            self.acc_n += take
            pos += take
            if self.acc_n == self.sub:
                self.blocks.append(self.acc / self.sub)
                self.acc, self.acc_n = 0.0, 0
                self._on_block()

    def _add(self, cnt, en, level, energy):
        if level >= -70:
            i = min(self.HIST_BINS - 1, int((level + 70) * 10))
            cnt[i] += 1
            en[i] += energy

    def _gate(self, cnt, en, rel):
        total = cnt.sum()
        if total == 0:
            return None
        thr = self.lufs(en.sum() / total) + rel
        return max(0, int(math.floor((thr + 70) * 10)))

    def _on_block(self):
        b = list(self.blocks)
        if len(b) >= 4:
            e = sum(b[-4:]) / 4
            self.momentary = self.lufs(e)
            self.max_m = max(self.max_m, self.momentary)
            self._add(self.int_cnt, self.int_en, self.momentary, e)
            i = self._gate(self.int_cnt, self.int_en, -10)
            if i is not None:
                c = self.int_cnt[i:].sum()
                if c:
                    self.integrated = self.lufs(self.int_en[i:].sum() / c)
        if len(b) >= 30:
            e = sum(b) / 30
            self.short = self.lufs(e)
            self.max_s = max(self.max_s, self.short)
            self._add(self.st_cnt, self.st_en, self.short, e)
            i = self._gate(self.st_cnt, self.st_en, -20)
            if i is not None:
                cum = np.cumsum(self.st_cnt[i:])
                if len(cum) and cum[-1] > 0:
                    lo = np.searchsorted(cum, 0.10 * cum[-1])
                    hi = np.searchsorted(cum, 0.95 * cum[-1])
                    self.lra = (hi - lo) / 10.0
        self.history.append((self.momentary, self.short))

    def take_peaks(self):
        tp, sp = self.tp_pending.copy(), self.sp_pending.copy()
        self.tp_pending[:] = 0
        self.sp_pending[:] = 0
        return tp, sp


def detect_pitch(x, rate, fmin=30.0, fmax=2000.0):
    """McLeod Pitch Method. Returns (frequency, confidence 0..1)."""
    x = x - x.mean()
    n = len(x)
    if np.sqrt(np.mean(x * x)) < 0.002:
        return 0.0, 0.0
    spec = np.fft.rfft(x, 2 * n)
    r = np.fft.irfft(np.abs(spec) ** 2)[:n]
    sq = np.concatenate([[0.0], np.cumsum(x * x)])
    tau = np.arange(n)
    m = sq[n - tau] + (sq[n] - sq[tau])
    nsdf = 2 * r / np.maximum(m, EPS)
    max_tau = min(n // 2, int(rate / fmin) + 2)
    min_tau = max(2, int(rate / fmax))
    seg = nsdf[:max_tau]
    neg = np.nonzero(seg < 0)[0]
    if len(neg) == 0:
        return 0.0, 0.0
    start = max(neg[0], min_tau)
    s = seg[start:]
    if len(s) < 3:
        return 0.0, 0.0
    peaks = np.nonzero((s[1:-1] > s[:-2]) & (s[1:-1] >= s[2:]) & (s[1:-1] > 0))[0] + 1 + start
    if len(peaks) == 0:
        return 0.0, 0.0
    best = seg[peaks].max()
    p = peaks[np.nonzero(seg[peaks] >= 0.9 * best)[0][0]]
    a, b, c = nsdf[p - 1], nsdf[p], nsdf[p + 1]
    den = a - 2 * b + c
    shift = 0.5 * (a - c) / den if den != 0 else 0.0
    return rate / (p + shift), float(clamp(b, 0, 1))


class Engine:
    def __init__(self, rate):
        self.set_rate(rate)

    def set_rate(self, rate):
        self.rate = rate
        self.ring = np.zeros((RING_SIZE, 8), np.float32)
        self.total = 0
        self.loud = Loudness(rate)
        self.f_low = BlockIIR([biquad_lp_hp(250, rate)] * 2, 2)
        self.f_mid = BlockIIR([biquad_lp_hp(250, rate, True), biquad_lp_hp(4000, rate)], 2)
        self.f_high = BlockIIR([biquad_lp_hp(4000, rate, True)] * 2, 2)
        self._pitch = (-1, 0.0, 0.0)

    def push(self, x):
        x = np.nan_to_num(x.astype(np.float64))
        self.loud.process(x)
        block = np.concatenate([x, self.f_low.process(x), self.f_mid.process(x), self.f_high.process(x)], axis=1)
        block = block[-RING_SIZE:]
        n = len(block)
        w = self.total % RING_SIZE
        first = min(n, RING_SIZE - w)
        self.ring[w:w + first] = block[:first]
        self.ring[:n - first] = block[first:]
        self.total += n

    def get(self, n, end=None):
        """n samples ending at position end (newest by default)."""
        end = self.total if end is None else end
        start = (end - n) % RING_SIZE
        if start + n <= RING_SIZE:
            return self.ring[start:start + n]
        return np.concatenate([self.ring[start:], self.ring[:start + n - RING_SIZE]])

    def mono(self, n, end=None):
        d = self.get(n, end)
        return (d[:, CH_L] + d[:, CH_R]) * 0.5

    def pitch(self):
        if self.total - self._pitch[0] >= self.rate // 30:
            f, c = detect_pitch(self.mono(4096).astype(np.float64), self.rate)
            self._pitch = (self.total, f, c)
        return self._pitch[1], self._pitch[2]


# ============================================================ AUDIO SOURCES
class DemoSource:
    name = "Demo signal (124 BPM, A minor)"
    rate = 48000

    def __init__(self):
        self.pos = 0
        self.t0 = time.perf_counter()
        self.rng = np.random.default_rng(7)

    def generate(self, n):
        t = (self.pos + np.arange(n)) / self.rate
        self.pos += n
        beat = t * 124 / 60
        ph = np.mod(beat, 1.0) * 60 / 124
        kick = np.sin(2 * np.pi * (48 * ph + 3.2 * (1 - np.exp(-ph * 30)))) * np.exp(-ph * 11) * 0.55
        bar = (beat // 4).astype(int) % 4
        roots = np.array([55.0, 43.65, 65.41, 49.0])[bar]        # A F C G
        bass = np.sin(2 * np.pi * roots * t) * 0.22 * (0.35 + 0.65 * np.clip(ph * 6, 0, 1))
        chords = np.array([[220, 261.63, 329.63], [174.61, 220, 261.63],
                           [261.63, 329.63, 392], [196, 246.94, 293.66]])[bar]
        left = kick + bass
        right = kick + bass
        for i, pan in enumerate((0.25, 0.5, 0.8)):
            f = chords[:, i]
            left = left + 0.09 * (1 - pan) * np.sin(2 * np.pi * f * t) + 0.02 * np.sin(2 * np.pi * f * 2.003 * t)
            right = right + 0.09 * pan * np.sin(2 * np.pi * f * 1.002 * t) + 0.02 * np.sin(2 * np.pi * f * 3.001 * t)
        hat_ph = np.mod(beat * 2 + 0.0, 1.0)
        env = np.exp(-hat_ph * 22) * (np.mod(beat * 2, 2) >= 1)
        noise = np.diff(self.rng.standard_normal((n + 1, 2)), axis=0)
        return np.stack([left, right], 1) + noise * (env * 0.09)[:, None]

    def read(self):
        want = int((time.perf_counter() - self.t0) * self.rate) - self.pos
        if want <= 0:
            return []
        if want > self.rate // 2:
            self.pos += want - self.rate // 10
            want = self.rate // 10
        return [self.generate(want)]

    def alive(self):
        return True

    def close(self):
        pass


class WasapiSource:
    def __init__(self, pa, info):
        self.name = info["name"]
        self.rate = int(info["defaultSampleRate"])
        self.channels = max(1, int(info["maxInputChannels"]))
        self.queue = deque(maxlen=400)
        self.lock = threading.Lock()
        error = None
        for fmt, dtype, scale in ((pyaudio.paFloat32, np.float32, 1.0), (pyaudio.paInt16, np.int16, 1 / 32768.0)):
            try:
                self.dtype, self.scale = dtype, scale
                self.stream = pa.open(format=fmt, channels=self.channels, rate=self.rate, input=True,
                                      input_device_index=info["index"], frames_per_buffer=512,
                                      stream_callback=self._callback)
                return
            except Exception as exc:
                error = exc
        raise RuntimeError(f"could not open the device: {error}")

    def _callback(self, data, frames, time_info, status):
        a = np.frombuffer(data, dtype=self.dtype).reshape(-1, self.channels).astype(np.float64) * self.scale
        a = a[:, :2] if self.channels >= 2 else np.repeat(a, 2, axis=1)
        with self.lock:
            self.queue.append(a)
        return (None, pyaudio.paContinue)

    def read(self):
        with self.lock:
            out = list(self.queue)
            self.queue.clear()
        return out

    def alive(self):
        try:
            return self.stream.is_active()
        except Exception:
            return False

    def close(self):
        try:
            self.stream.stop_stream()
            self.stream.close()
        except Exception:
            pass


class AudioManager:
    def __init__(self, demo=False, preferred=None):
        self.pa = None
        self.devices = []
        self.source = None
        self.error = ""
        self.force_demo = demo
        self.refresh(preferred)

    def refresh(self, preferred=None):
        self.close()
        self.devices = []
        default = None
        if pyaudio and not self.force_demo:
            try:
                self.pa = pyaudio.PyAudio()
                wasapi = self.pa.get_host_api_info_by_type(pyaudio.paWASAPI)
                speakers = self.pa.get_device_info_by_index(wasapi["defaultOutputDevice"])
                loopbacks = list(self.pa.get_loopback_device_info_generator())
                for d in loopbacks:
                    self.devices.append(d)
                    if speakers["name"] in d["name"] and default is None:
                        default = d["name"]
                for i in range(self.pa.get_device_count()):
                    d = self.pa.get_device_info_by_index(i)
                    if d["hostApi"] == wasapi["index"] and d["maxInputChannels"] > 0 and not d.get("isLoopbackDevice"):
                        self.devices.append(d)
            except Exception as exc:
                self.error = f"WASAPI unavailable: {exc}"
        names = [d["name"] for d in self.devices]
        if preferred == "demo" or preferred in names:
            self.open(preferred)
        else:
            self.open(default or (names[0] if names else None))

    def options(self):
        return [(None, "Auto (speakers)")] + [(d["name"], d["name"]) for d in self.devices] + [("demo", "Demo signal")]

    def open(self, name):
        if self.source:
            self.source.close()
            self.source = None
        self.error = ""
        info = next((d for d in self.devices if d["name"] == name), None)
        if info is not None:
            try:
                self.source = WasapiSource(self.pa, info)
                return
            except Exception as exc:
                self.error = str(exc)
        elif name != "demo" and not self.force_demo:
            self.error = "pip install pyaudiowpatch" if pyaudio is None else (self.error or "device not found")
        self.source = DemoSource()

    def close(self):
        if self.source:
            self.source.close()
            self.source = None
        if self.pa:
            self.pa.terminate()
            self.pa = None


# ============================================================ THEMES
def make_lut(stops, n=256):
    pos = np.array([s[0] for s in stops])
    col = np.array([s[1] for s in stops], float)
    t = np.linspace(0, 1, n)
    return np.stack([np.interp(t, pos, col[:, i]) for i in range(3)], 1).astype(np.uint8)


def theme(name, bg, panel, grid, text, dim, accent, accent2, bands, cmap, meter, mgrid):
    return dict(meter=meter, mgrid=mgrid, name=name, bg=bg, panel=panel, grid=grid, text=text, dim=dim, accent=accent, accent2=accent2,
                bands=np.array(bands, float), lut=make_lut(cmap), warn=(255, 190, 40), bad=(255, 60, 80),
                good=(60, 215, 140))


THEMES = {
    "violet": theme("Violet", (5, 5, 9), (22, 22, 31), (38, 40, 54), (222, 220, 235), (120, 118, 142),
                    (165, 95, 255), (255, 255, 255), [(255, 50, 110), (150, 90, 255), (60, 220, 255)],
                    [(0, (5, 5, 9)), (.2, (40, 0, 85)), (.42, (125, 0, 180)), (.62, (225, 25, 145)),
                     (.8, (255, 95, 40)), (1, (255, 242, 150))], (172, 190, 222), (72, 73, 86)),
    "light": theme("Light", (248, 248, 251), (228, 228, 236), (206, 206, 218), (30, 28, 45), (105, 102, 125),
                   (100, 45, 200), (25, 20, 40), [(215, 30, 75), (95, 55, 200), (0, 125, 190)],
                   [(0, (248, 248, 251)), (.3, (190, 175, 250)), (.55, (125, 70, 215)),
                    (.75, (170, 20, 130)), (1, (25, 0, 35))], (82, 98, 150), (178, 178, 192)),
    "mint": theme("Mint", (6, 12, 13), (16, 30, 31), (29, 50, 50), (214, 240, 232), (105, 142, 135),
                  (50, 225, 170), (235, 255, 248), [(255, 120, 90), (80, 235, 150), (90, 170, 255)],
                  [(0, (6, 12, 13)), (.3, (5, 62, 72)), (.55, (0, 140, 120)), (.78, (80, 225, 150)),
                   (1, (245, 255, 205))], (160, 226, 208), (52, 80, 78)),
    "amber": theme("Amber", (12, 8, 3), (31, 21, 9), (55, 39, 18), (255, 226, 180), (160, 125, 80),
                   (255, 160, 30), (255, 238, 200), [(255, 65, 30), (255, 165, 30), (255, 240, 170)],
                   [(0, (12, 8, 3)), (.3, (80, 25, 0)), (.6, (200, 75, 0)), (.82, (255, 170, 30)),
                    (1, (255, 250, 220))], (255, 196, 110), (90, 68, 36)),
    "black": theme("Black", (0, 0, 0), (17, 18, 21), (38, 40, 45), (226, 230, 238), (118, 124, 138),
                   (172, 190, 222), (255, 255, 255), [(255, 40, 45), (255, 200, 40), (90, 255, 90)],
                   [(0, (0, 0, 0)), (.25, (45, 0, 80)), (.5, (160, 0, 110)), (.72, (255, 45, 25)),
                    (.88, (255, 160, 0)), (1, (255, 250, 180))], (172, 190, 222), (78, 80, 86)),
}


def mix(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


# ============================================================ DRAWING
class Gfx:
    def __init__(self, screen, theme_dict, scale):
        self.screen = screen
        self.t = theme_dict
        self.fonts = {}
        self.cache = {}
        self.set_scale(scale)

    def set_scale(self, scale):
        self.s = scale
        ui = "segoeui,dejavusans,arial"
        logo = "bahnschrift,segoeui,dejavusans,arial"
        mono = "consolas,dejavusansmono,couriernew"
        self.fonts = {
            "xs": pygame.font.SysFont(mono, self.px(10)),
            "s": pygame.font.SysFont(mono, self.px(12)),
            "ui": pygame.font.SysFont(ui, self.px(12)),
            "b": pygame.font.SysFont(mono, self.px(15), bold=True),
            "xl": pygame.font.SysFont(mono, self.px(26), bold=True),
            "lg": pygame.font.SysFont(mono, self.px(19), bold=True),
            "logo_s": pygame.font.SysFont(logo, self.px(21), bold=True),
            "logo": pygame.font.SysFont(logo, self.px(36), bold=True),
            "splash": pygame.font.SysFont(logo, self.px(56), bold=True),
        }
        self.cache.clear()

    def px(self, v):
        return max(1, int(round(v * self.s)))

    def render(self, text, font, color):
        color = tuple(int(v) for v in color)
        key = (text, font, color)
        surf = self.cache.get(key)
        if surf is None:
            if len(self.cache) > 1500:
                self.cache.clear()
            surf = self.cache[key] = self.fonts[font].render(text, True, color)
        return surf

    def text(self, text, x, y, color=None, font="xs", anchor="tl", bg=False):
        surf = self.render(str(text), font, color or self.t["text"])
        w, h = surf.get_width(), surf.get_height()
        if "r" in anchor:
            x -= w
        elif "c" in anchor:
            x -= w // 2
        if anchor[0] == "b":
            y -= h
        elif anchor[0] == "m":
            y -= h // 2
        if bg:
            pygame.draw.rect(self.screen, self.t["panel"], (x - 3, y, w + 6, h))
        self.screen.blit(surf, (int(x), int(y)))
        return pygame.Rect(int(x), int(y), w, h)

    def image(self, arr, x, y):
        arr = np.ascontiguousarray(arr, dtype=np.uint8)
        surf = pygame.image.frombuffer(arr.tobytes(), (arr.shape[1], arr.shape[0]), "RGB")
        self.screen.blit(surf, (x, y))

    def canvas(self, w, h):
        img = np.empty((h, w, 3), np.uint8)
        img[:] = self.t["bg"]
        return img


# ============================================================ MODULES
def opt(key, label, choices, default=None):
    return (key, label, choices, choices[0][0] if default is None else default)


def named(*values, suffix=""):
    return [(v, f"{v}{suffix}") for v in values]


class Module:
    id = ""
    title = ""
    weight = 1.0
    options = []
    wheel_key = None

    def __init__(self, cfg):
        self.cfg = cfg
        for key, _, choices, default in self.options:
            if cfg.get(key) not in [c[0] for c in choices]:
                cfg[key] = default
        self.pos = None

    def new_samples(self, engine, limit):
        """How many samples arrived since the previous call."""
        if self.pos is None or engine.total < self.pos:
            self.pos = engine.total
        n = engine.total - self.pos
        self.pos = engine.total
        return min(n, limit)

    def wheel(self, direction):
        if self.wheel_key:
            for key, label, choices, _ in self.options:
                if key == self.wheel_key:
                    values = [c[0] for c in choices]
                    i = clamp(values.index(self.cfg[key]) + direction, 0, len(values) - 1)
                    self.cfg[key] = values[i]
                    return f"{label}: {choices[i][1]}"
        return None

    def reset(self):
        self.pos = None

    def draw(self, g, rect, engine, dt, mouse):
        raise NotImplementedError


class FreqMap:
    """Maps FFT bins to pixels on a log / mel / linear scale."""

    def __init__(self, size, nfft, rate, scale="log", fmin=25.0, fmax=20000.0):
        fmax = min(fmax, rate / 2 * 0.99)
        self.size, self.fmin, self.fmax, self.scale = size, fmin, fmax, scale
        edges = self.freq(np.arange(size + 1) / size)
        centers = self.freq((np.arange(size) + 0.5) / size)
        n = nfft // 2 + 1
        self.pos = centers * nfft / rate
        lo = np.clip(np.ceil(edges[:-1] * nfft / rate).astype(int), 0, n - 2)
        hi = np.clip(np.floor(edges[1:] * nfft / rate).astype(int) + 1, lo + 1, n - 1)
        self.wide = hi - lo >= 2
        self.idx = np.stack([lo, hi], 1).ravel()
        self.bins = np.arange(n)
        self.centers = centers

    def _warp(self, f):
        if self.scale == "log":
            return np.log(f)
        if self.scale == "mel":
            return np.log1p(f / 700.0)
        return f

    def freq(self, t):
        a, b = self._warp(self.fmin), self._warp(self.fmax)
        v = a + (b - a) * np.asarray(t, float)
        if self.scale == "log":
            return np.exp(v)
        if self.scale == "mel":
            return np.expm1(v) * 700.0
        return v

    def position(self, f):
        a, b = self._warp(self.fmin), self._warp(self.fmax)
        return (self._warp(f) - a) / (b - a)

    def apply(self, mag):
        out = np.interp(self.pos, self.bins, mag)
        peaks = np.maximum.reduceat(mag, self.idx)[::2]
        return np.where(self.wide, peaks, out)


class Spectrum(Module):
    id, title, weight = "spectrum", "SPECTRUM", 1.6
    wheel_key = "slope"
    options = [
        opt("mode", "View", [("both", "Fill + line"), ("bars", "Bars"), ("line", "Line")]),
        opt("channels", "Channels", [("mono", "Mono"), ("lr", "L / R"), ("ms", "Mid / Side")]),
        opt("fft", "FFT size", named(2048, 4096, 8192, 16384), 8192),
        opt("slope", "Slope", named(0.0, 1.5, 3.0, 4.5, 6.0, suffix=" dB/oct"), 3.0),
        opt("release", "Release", [(0.08, "Fast"), (0.22, "Medium"), (0.7, "Slow")], 0.22),
        opt("floor", "Range", [(-60, "60 dB"), (-80, "80 dB"), (-100, "100 dB")], -80),
        opt("hold", "Peak hold", [(True, "On"), (False, "Off")]),
    ]

    def __init__(self, cfg):
        super().__init__(cfg)
        self.reset()

    def reset(self):
        super().reset()
        self.key = None
        self.curves = None
        self.peaks = None
        self.reference = None
        self.peak_text = ""

    def capture_reference(self):
        if self.reference is None and self.curves is not None:
            self.reference = self.curves[0].copy()
            return "Spectrum reference captured (A to clear)"
        self.reference = None
        return "Reference cleared"

    def draw(self, g, rect, engine, dt, mouse):
        c, t = self.cfg, g.t
        w, h = rect.w, rect.h
        nfft = c["fft"]
        key = (w, nfft, c["channels"], engine.rate)
        if key != self.key:
            if self.key and self.key[1:] == key[1:] and self.curves is not None:
                old = np.linspace(0, 1, self.key[0])
                new_axis = np.linspace(0, 1, w)

                def stretch(a):
                    return np.array([np.interp(new_axis, old, row) for row in a])

                self.curves, self.peaks, self.peak_age = map(stretch, (self.curves, self.peaks, self.peak_age))
                if self.reference is not None:
                    self.reference = np.interp(new_axis, old, self.reference)
            else:
                self.curves = self.peaks = self.reference = None
            self.key = key
            self.map = FreqMap(w, nfft, engine.rate)
            self.window = np.hanning(nfft)
        data = engine.get(nfft)
        left, right = data[:, CH_L], data[:, CH_R]
        if c["channels"] == "mono":
            signals = [(left + right) * 0.5]
        elif c["channels"] == "lr":
            signals = [left, right]
        else:
            signals = [(left + right) * 0.5, (left - right) * 0.5]
        slope = c["slope"] * np.log2(self.map.centers / 1000.0)
        new = []
        norm = 2.0 / self.window.sum()
        for i, sig in enumerate(signals):
            mag = np.abs(np.fft.rfft(sig * self.window)) * norm
            if i == 0:
                k = int(np.argmax(mag[2:-1])) + 2
                if mag[k] > 1e-4:
                    a, b, d = db(mag[k - 1:k + 2])
                    den = a - 2 * b + d
                    f = (k + (0.5 * (a - d) / den if den else 0)) * engine.rate / nfft
                    name, cents = note_of(f)
                    self.peak_text = f"{fmt_hz(f)}  {name} {cents:+.0f} ct  {b:.1f} dB"
                else:
                    self.peak_text = ""
            new.append(db(self.map.apply(mag)) + slope)
        new = np.array(new)
        if self.curves is None:
            self.curves = new.copy()
            self.peaks = new.copy()
            self.peak_age = np.zeros_like(new)
        up = 1 - math.exp(-dt / 0.012)
        down = 1 - math.exp(-dt / c["release"])
        self.curves += (new - self.curves) * np.where(new > self.curves, up, down)
        np.maximum(self.curves, -160, out=self.curves)
        hit = self.curves >= self.peaks
        self.peaks[hit] = self.curves[hit]
        self.peak_age[hit] = 0
        self.peak_age[~hit] += dt
        self.peaks[self.peak_age > 1.2] -= 18 * dt

        floor = c["floor"]

        def to_y(v):
            return np.clip((v / floor) * (h - 1), 0, h - 1)

        img = g.canvas(w, h)
        for f in (50, 100, 200, 500, 1000, 2000, 5000, 10000):
            img[:, int(clamp(self.map.position(f), 0, 0.999) * w)] = t["grid"]
        for level in range(-20, floor, -20):
            img[int(level / floor * (h - 1))] = t["grid"]
        y0 = to_y(self.curves[0])
        if c["mode"] != "line":
            rows = np.arange(h)[:, None]
            grad = t["lut"][(np.linspace(0.92, 0.22, h) * 255).astype(int)]
            if c["mode"] == "bars":
                bw = g.px(5)
                starts = np.arange(0, w, bw)
                tops = np.minimum.reduceat(y0, starts)
                col_y = np.repeat(tops, bw)[:w]
                mask = (rows >= col_y) & ((np.arange(w) % bw) < bw - 1)
                ys, xs = np.nonzero(mask)
                img[ys, xs] = grad[ys]
            else:
                ys, xs = np.nonzero(rows >= y0)
                img[ys, xs] = (grad[ys] * 0.62 + np.array(t["bg"]) * 0.38).astype(np.uint8)
        g.image(img, rect.x, rect.y)

        xs = np.arange(w) + rect.x

        def line(values, color):
            pts = np.stack([xs, to_y(values) + rect.y], 1).tolist()
            pygame.draw.aalines(g.screen, color, False, pts)

        if self.reference is not None:
            line(self.reference, t["warn"])
        if c["hold"]:
            line(self.peaks[0], t["dim"])
        if len(self.curves) > 1:
            line(self.curves[1], t["bands"][2].astype(int).tolist())
        if c["mode"] != "bars" or len(self.curves) > 1:
            line(self.curves[0], mix(t["accent"], t["accent2"], 0.55))

        for f, label in ((100, "100"), (1000, "1k"), (10000, "10k")):
            g.text(label, rect.x + self.map.position(f) * w + 2, rect.bottom - 1, t["dim"], anchor="bl")
        if mouse:
            mx, my = mouse
            f = float(self.map.freq((mx - rect.x + 0.5) / w))
            level = (my - rect.y) / max(1, h - 1) * floor
            pygame.draw.line(g.screen, t["dim"], (mx, rect.y), (mx, rect.bottom))
            pygame.draw.line(g.screen, t["dim"], (rect.x, my), (rect.right, my))
            name, cents = note_of(f)
            g.text(f"{fmt_hz(f)} {name} {cents:+.0f} ct | {level:.0f} dB", rect.right - 4,
                   rect.bottom - g.px(15), anchor="br", bg=True)
        if self.peak_text:
            g.text(self.peak_text, rect.right - 4, rect.y + g.px(15), anchor="tr", bg=True)


class Spectrogram(Module):
    id, title, weight = "spectrogram", "SPECTROGRAM", 1.4
    wheel_key = "floor"
    HISTORY = 2048
    BINS = 480
    options = [
        opt("sharp", "Detail", [(True, "Sharp (reassigned)"), (False, "Classic")]),
        opt("scale", "Scale", [("log", "Log"), ("mel", "Mel"), ("lin", "Linear")]),
        opt("speed", "Speed", named(40, 80, 160, suffix=" px/s"), 80),
        opt("floor", "Floor", named(-110, -100, -90, -80, -70, -60, -50, suffix=" dB"), -80),
        opt("direction", "Direction", [("h", "Horizontal"), ("v", "Vertical")]),
        opt("fft", "FFT size", named(2048, 4096, 8192), 4096),
    ]

    def __init__(self, cfg):
        super().__init__(cfg)
        self.reset()

    def reset(self):
        super().reset()
        self.key = None
        self.buf = None

    def _setup(self, engine):
        c = self.cfg
        nfft = c["fft"]
        key = (nfft, c["scale"], c["sharp"], engine.rate)
        if key == self.key:
            return
        self.key = key
        self.map = FreqMap(self.BINS, nfft, engine.rate, c["scale"])
        self.window = np.hanning(nfft)
        self.dwindow = np.gradient(self.window)
        if self.buf is None:
            self.buf = np.full((self.BINS, self.HISTORY), -160.0, np.float32)
            self.head = 0
            self.next_end = engine.total

    def column(self, engine, end):
        nfft = self.cfg["fft"]
        sig = engine.mono(nfft, end)
        norm = 2.0 / self.window.sum()
        spec = np.fft.rfft(sig * self.window)
        mag = np.abs(spec) * norm
        if not self.cfg["sharp"]:
            return db(self.map.apply(mag))
        # Frequency reassignment: each bin moves its energy to its true frequency.
        dspec = np.fft.rfft(sig * self.dwindow)
        power = mag ** 2
        valid = power > 1e-13
        k = np.arange(len(spec))
        shift = np.zeros(len(spec))
        shift[valid] = -np.imag(dspec[valid] / spec[valid]) * nfft / (2 * np.pi)
        valid &= np.abs(shift) < 2.5
        freq = (k + shift) * engine.rate / nfft
        valid &= (freq >= self.map.fmin) & (freq < self.map.fmax)
        bins = self.map.size
        row = np.clip((self.map.position(freq[valid]) * bins).astype(int), 0, bins - 1)
        acc = np.bincount(row, weights=power[valid] / 1.5, minlength=bins)
        # Slight spread to the neighbour row so thin lines do not break up
        acc[1:] = np.maximum(acc[1:], acc[:-1] * 0.25)
        return 10 * np.log10(acc + 1e-16)

    def draw(self, g, rect, engine, dt, mouse):
        c, t = self.cfg, g.t
        w, h = rect.w, rect.h
        vertical = c["direction"] == "v"
        bins, span = (w, h) if vertical else (h, w)
        self._setup(engine)
        hop = max(1, engine.rate // c["speed"])
        if engine.total - self.next_end > hop * 24 or self.next_end > engine.total + hop:
            self.next_end = engine.total - hop * 4
        while self.next_end + hop <= engine.total:
            self.next_end += hop
            self.buf[:, self.head] = self.column(engine, self.next_end)
            self.head = (self.head + 1) % self.HISTORY
        span_v = min(span, self.HISTORY)
        cols = (self.head - span_v + np.arange(span_v)) % self.HISTORY
        view = self.buf[:, cols]
        rows = np.arange(bins) * self.BINS // bins
        # shrinking keeps the loudest value of each group so thin lines survive
        view = np.maximum.reduceat(view, rows, axis=0) if bins < self.BINS else view[rows]
        floor = c["floor"]
        idx = np.clip((view - floor) / (-6 - floor) * 255, 0, 255).astype(np.uint8)
        colored = t["lut"][idx]                     # (frequency, time, 3)
        img = g.canvas(w, h)
        if vertical:
            img[h - span_v:] = colored.transpose(1, 0, 2)[::-1]
        else:
            img[:, w - span_v:] = colored[::-1]
        g.image(img, rect.x, rect.y)
        for f, label in ((100, "100"), (1000, "1k"), (10000, "10k")):
            p = self.map.position(f)
            if 0 < p < 1:
                if vertical:
                    g.text(label, rect.x + p * w, rect.bottom - 1, t["dim"], anchor="bc")
                else:
                    g.text(label, rect.right - 3, rect.bottom - p * h, t["dim"], anchor="mr")
        if mouse:
            mx, my = mouse
            if vertical:
                p, ago = (mx - rect.x) / w, (my - rect.y) / c["speed"]
                pygame.draw.line(g.screen, t["text"], (mx, rect.y), (mx, rect.bottom))
            else:
                p, ago = (rect.bottom - my) / h, (rect.right - mx) / c["speed"]
                pygame.draw.line(g.screen, t["text"], (rect.x, my), (rect.right, my))
            f = float(self.map.freq(p))
            name, cents = note_of(f)
            g.text(f"{fmt_hz(f)} {name} {cents:+.0f} ct | −{ago:.1f} s", rect.right - 4, rect.y + g.px(15),
                   anchor="tr", bg=True)


class Waveform(Module):
    id, title, weight = "waveform", "WAVEFORM", 1.4
    wheel_key = "speed"
    HISTORY = 4096
    options = [
        opt("color", "Color", [("multi", "3-band (DJ)"), ("level", "By level"), ("flat", "Single")]),
        opt("channels", "Channels", [("mono", "Mono"), ("lr", "L / R"), ("ms", "Mid / Side")]),
        opt("speed", "Speed", named(30, 60, 120, 240, 480, suffix=" px/s"), 120),
        opt("history", "Overlay", [("off", "Off"), ("lufs", "LUFS"), ("bands", "Low / Mid / High")]),
    ]

    def __init__(self, cfg):
        super().__init__(cfg)
        self.reset()

    def reset(self):
        super().reset()
        n = self.HISTORY
        self.mins = np.zeros((n, 4), np.float32)   # L R M S
        self.maxs = np.zeros((n, 4), np.float32)
        self.bands = np.zeros((n, 3), np.float32)
        self.lufs = np.full(n, -120.0, np.float32)
        self.head = 0
        self.next = None
        self.speed = None

    def update(self, engine):
        hop = max(1, engine.rate // self.cfg["speed"])
        if self.next is None or self.speed != self.cfg["speed"] or engine.total < self.next:
            self.next = engine.total
            self.speed = self.cfg["speed"]
        n = (engine.total - self.next) // hop
        limit = (RING_SIZE // 2) // hop
        if n > limit:
            self.next = engine.total - limit * hop
            n = limit
        if n <= 0:
            return
        self.next += n * hop
        d = engine.get(n * hop, self.next).reshape(n, hop, 8)
        left, right = d[:, :, CH_L], d[:, :, CH_R]
        chans = np.stack([left, right, (left + right) * 0.5, (left - right) * 0.5], 2)
        idx = (self.head + np.arange(n)) % self.HISTORY
        self.mins[idx] = chans.min(1)
        self.maxs[idx] = chans.max(1)
        for b, sl in enumerate((CH_LOW, CH_MID, CH_HIGH)):
            self.bands[idx, b] = np.sqrt((d[:, :, sl] ** 2).mean((1, 2)))
        m = engine.loud.momentary
        self.lufs[idx] = m if math.isfinite(m) else -120
        self.head = (self.head + n) % self.HISTORY

    def draw(self, g, rect, engine, dt, mouse):
        c, t = self.cfg, g.t
        w, h = rect.w, rect.h
        self.update(engine)
        span = min(w, self.HISTORY)
        cols = (self.head - span + np.arange(span)) % self.HISTORY
        mins, maxs, bands = self.mins[cols], self.maxs[cols], self.bands[cols]
        img = g.canvas(w, h)
        if c["channels"] == "mono":
            lanes = [(2, 0, h)]
        else:
            a, b = (0, 1) if c["channels"] == "lr" else (2, 3)
            lanes = [(a, 0, h // 2), (b, h // 2, h - h // 2)]
        rows = np.arange(h)[:, None]
        for ch, top, lh in lanes:
            mid = top + lh / 2
            half = max(1.0, lh / 2 - 1)
            img[min(h - 1, int(mid))] = t["grid"]
            peak = np.maximum(np.abs(mins[:, ch]), np.abs(maxs[:, ch]))
            if c["color"] == "multi":
                weight = (bands * np.array([1.0, 2.0, 4.0])) ** 2
                weight /= np.maximum(weight.sum(1, keepdims=True), EPS)
                color = weight @ t["bands"]
                color *= (t["bands"].max() / np.maximum(color.max(1, keepdims=True), 1)) if t["bg"][0] < 128 else 1
            elif c["color"] == "level":
                color = t["lut"][np.clip(60 + peak * 195, 0, 255).astype(int)]
            else:
                color = np.tile(t["accent"], (span, 1))
            color = np.clip(color, 0, 255).astype(np.uint8)
            y1 = np.floor(mid - np.clip(maxs[:, ch], -1, 1) * half)
            y2 = np.maximum(np.ceil(mid - np.clip(mins[:, ch], -1, 1) * half), y1 + 1)
            mask = (rows >= y1) & (rows < y2)
            ys, xs = np.nonzero(mask)
            img[ys, xs + w - span] = color[xs]
            clip_cols = np.nonzero(peak >= 0.999)[0] + w - span
            img[top:top + g.px(3), clip_cols] = t["bad"]
            img[top + lh - g.px(3):top + lh, clip_cols] = t["bad"]
        g.image(img, rect.x, rect.y)
        xs = np.arange(span) + rect.x + w - span
        if c["history"] == "lufs":
            y = rect.y + np.clip(-self.lufs[cols] / 48.0, 0, 1) * (h - 1)
            pygame.draw.aalines(g.screen, t["warn"], False, np.stack([xs, y], 1).tolist())
            g.text(f"M {engine.loud.momentary:.1f}", rect.right - 4, rect.y + 2, t["warn"], anchor="tr", bg=True)
        elif c["history"] == "bands":
            for b in range(3):
                y = rect.y + np.clip(-db(bands[:, b]) / 60.0, 0, 1) * (h - 1)
                pygame.draw.aalines(g.screen, t["bands"][b].astype(int).tolist(), False,
                                    np.stack([xs, y], 1).tolist())
        if len(lanes) > 1:
            for (ch, top, _), name in zip(lanes, ("L", "R") if c["channels"] == "lr" else ("M", "S")):
                g.text(name, rect.x + 3, rect.y + top + (g.px(15) if top == 0 else 2), t["dim"])
        if mouse:
            i = mouse[0] - rect.x - (w - span)
            if 0 <= i < span:
                ch = lanes[0][0] if mouse[1] - rect.y < lanes[-1][1] or len(lanes) == 1 else lanes[1][0]
                peak = max(abs(mins[i, ch]), abs(maxs[i, ch]))
                pygame.draw.line(g.screen, t["text"], (mouse[0], rect.y), (mouse[0], rect.bottom))
                g.text(f"{db(peak):.1f} dB | −{(span - 1 - i) / c['speed']:.2f} s", rect.right - 4,
                       rect.bottom - 2, anchor="br", bg=True)


class Oscilloscope(Module):
    id, title, weight = "scope", "SCOPE", 1.0
    wheel_key = "zoom"
    options = [
        opt("sync", "Sync", [("pitch", "Pitch"), ("edge", "Rising edge"), ("free", "Free run")]),
        opt("channels", "Channels", [("mono", "Mono"), ("lr", "L + R"), ("ms", "Mid + Side")]),
        opt("zoom", "Window", named(1, 2, 4, 8, 16, suffix="x"), 4),
        opt("gain", "Gain", [("auto", "Auto"), (1.0, "x1"), (2.0, "x2"), (4.0, "x4")]),
    ]

    def __init__(self, cfg):
        super().__init__(cfg)
        self.level = 0.5
        self.period = 0.0

    def draw(self, g, rect, engine, dt, mouse):
        c, t = self.cfg, g.t
        w, h, rate = rect.w, rect.h, engine.rate
        img = g.canvas(w, h)
        for i in range(1, 4):
            img[i * h // 4] = t["grid"]
            img[:, i * w // 4] = t["grid"]
        g.image(img, rect.x, rect.y)
        N = 16384
        data = engine.get(N)
        left, right = data[:, CH_L].astype(float), data[:, CH_R].astype(float)
        mono = (left + right) * 0.5
        length = int(rate * 0.005 * c["zoom"])
        start = float(N - length - 1)
        label = f"{length / rate * 1000:.0f} ms"
        found = False
        if c["sync"] == "pitch":
            f, conf = engine.pitch()
            if f > 0 and conf > 0.55:
                found = True
                period = rate / f
                cycles = c["zoom"]
                length = int(min(N // 2, period * cycles))
                m = int(min(N // 2, max(2048, period * 4)))
                seg = mono[N - m:]
                n = np.arange(m)
                phase = np.angle(np.sum(seg * np.hanning(m) * np.exp(-2j * np.pi * n / period)))
                # last rising zero of the fundamental that still leaves room for the window
                first = ((-math.pi / 2 - phase) / (2 * math.pi) * period) % period
                limit = m - length - 2
                start = N - m + first + math.floor((limit - first) / period) * period
                name, cents = note_of(f)
                label = f"{fmt_hz(f)} {name} {cents:+.0f} ct · {cycles} cyc"
            else:
                label += " · no pitch"
        if c["sync"] == "edge" or (c["sync"] == "pitch" and not found):
            # trigger on the smoothed signal: rising zero crossing
            k = max(1, rate // 1200)
            smooth = np.convolve(mono, np.ones(k) / k, "same")
            area = smooth[N - length * 3 if length * 3 < N else 0:N - length - 1]
            base = N - length * 3 if length * 3 < N else 0
            cross = np.nonzero((area[:-1] < 0) & (area[1:] >= 0))[0]
            if len(cross):
                start = float(base + cross[-1])
        pos = start + np.linspace(0, length, w * 2)
        axis = np.arange(N)
        if c["channels"] == "mono":
            sigs = [(mono, t["accent2"])]
        elif c["channels"] == "lr":
            sigs = [(right, t["bands"][2].astype(int).tolist()), (left, t["accent"])]
        else:
            sigs = [((left - right) * 0.5, t["bands"][0].astype(int).tolist()), (mono, t["accent2"])]
        if c["gain"] == "auto":
            peak = max(float(np.abs(s[int(start):int(start) + length]).max(initial=0)) for s, _ in sigs)
            tau = 0.05 if peak > self.level else 0.8
            self.level += (peak - self.level) * (1 - math.exp(-dt / tau))
            gain = min(20.0, 0.9 / max(self.level, 0.045))
        else:
            gain = c["gain"]
        xs = rect.x + np.linspace(0, w - 1, w * 2)
        for sig, color in sigs:
            y = rect.centery - np.clip(np.interp(pos, axis, sig) * gain, -1, 1) * (h / 2 - 2)
            pts = np.stack([xs, y], 1).tolist()
            pygame.draw.aalines(g.screen, color, False, pts)
        g.text(label, rect.right - 4, rect.bottom - 2, t["dim"], anchor="br", bg=True)
        g.text(f"x{gain:.1f}", rect.x + 3, rect.bottom - 2, t["dim"], anchor="bl")
        if mouse:
            value = (rect.centery - mouse[1]) / (h / 2 - 2) / gain
            ms = (mouse[0] - rect.x) / w * length / rate * 1000
            g.text(f"{ms:.2f} ms | {db(abs(value)):.1f} dB", rect.right - 4, rect.y + g.px(15), anchor="tr", bg=True)


class Stereometer(Module):
    """Goniometer with a diamond grid, frequency-colored dots and a multiband correlation meter."""
    id, title, weight = "stereo", "STEREOMETER", 2.0
    wheel_key = "gain"
    options = [
        opt("mode", "Mode", [("scaled", "Scaled"), ("lissajous", "Lissajous"), ("linear", "Linear")]),
        opt("color", "Color", [("rgb", "RGB"), ("multi", "Multi-band"), ("single", "Single")]),
        opt("style", "Trace", [("auto", "Auto"), ("dots", "Dots"), ("lines", "Lines")]),
        opt("dot", "Dot size", [(1, "1 px"), (2, "2 px"), (3, "3 px"), (4, "4 px")], 3),
        opt("gain", "Gain", [(0.7, "x0.7"), (1.0, "x1"), (1.5, "x1.5"), (2.0, "x2"), (3.0, "x3")], 1.0),
        opt("persist", "Persistence", [(0.05, "Short"), (0.12, "Medium"), (0.35, "Long")], 0.12),
        opt("corr", "Correlation", [("bands", "Multi-band"), ("single", "Overall"), ("off", "Off")]),
    ]
    # low, mid, high
    DOTS_DARK = np.array([(255, 22, 30), (30, 255, 40), (62, 66, 255)], float)
    DOTS_LIGHT = np.array([(220, 0, 20), (0, 150, 40), (35, 40, 215)], float)
    TRAIL = 200

    def __init__(self, cfg):
        super().__init__(cfg)
        self.reset()

    def reset(self):
        super().reset()
        self.alpha = None
        self.color = None
        self.grid_key = None
        self.corr = np.zeros(4)               # overall, low, mid, high
        self.trail = np.zeros((4, self.TRAIL), np.float32)
        self.balance = 0.0

    def clear(self):
        self.alpha = self.color = self.grid_key = None

    # ------------------------------------------------ geometry
    def grid_image(self, g, bw, bh, R, ox, oy, linear):
        """Anti-aliased thick grid drawn from a distance field. (ox, oy) is the center."""
        key = (bw, bh, R, ox, oy, linear, g.t["name"])
        if key == self.grid_key:
            return self.grid
        self.grid_key = key
        yy, xx = np.mgrid[0:bh, 0:bw].astype(np.float32)
        img = g.canvas(bw, bh).astype(np.float32)
        color = np.array(g.t["mgrid"], np.float32)
        thick = max(1.4, R / 85.0)

        def segment(a, b, width, strength):
            ax, ay = ox + a[0] * R, oy - a[1] * R
            bx, by = ox + b[0] * R, oy - b[1] * R
            dx, dy = bx - ax, by - ay
            k = np.clip(((xx - ax) * dx + (yy - ay) * dy) / max(dx * dx + dy * dy, 1e-6), 0, 1)
            d = np.hypot(xx - ax - k * dx, yy - ay - k * dy)
            cover = (np.clip(width / 2 + 0.5 - d, 0, 1) * strength)[:, :, None]
            img[:] = img * (1 - cover) + color * cover

        T, B, Lf, Rt, O = (0, 1), (0, -1), (-1, 0), (1, 0), (0, 0)
        for size, width, strength in ((0.5, thick * 0.75, 0.75), (0.14, thick * 0.6, 0.55)):
            pts = [(0, size), (size, 0), (0, -size), (-size, 0)]
            for i in range(4):
                a, b = pts[i], pts[(i + 1) % 4]
                if not linear or (a[1] >= 0 and b[1] >= 0):
                    segment(a, b, width, strength)
        segment(O, T, thick, 0.85)
        segment(Lf, Rt, thick, 1.0 if linear else 0.85)
        segment(O, (-0.5, 0.5), thick * 0.75, 0.7)
        segment(O, (0.5, 0.5), thick * 0.75, 0.7)
        segment(Lf, T, thick * 1.35, 1.0)
        segment(T, Rt, thick * 1.35, 1.0)
        if not linear:
            segment(O, B, thick, 0.85)
            segment(O, (-0.5, -0.5), thick * 0.75, 0.7)
            segment(O, (0.5, -0.5), thick * 0.75, 0.7)
            segment(Rt, B, thick * 1.35, 1.0)
            segment(B, Lf, thick * 1.35, 1.0)
        self.grid = img
        return img

    def transform(self, left, right):
        gain = self.cfg["gain"]
        x = (right - left) * 0.5 * gain
        y = (right + left) * 0.5 * gain
        mode = self.cfg["mode"]
        if mode != "lissajous":
            # square-root zoom measured along the diamond, so full scale stays on its edge
            d = np.abs(x) + np.abs(y)
            k = np.sqrt(np.minimum(d, 1.0)) / np.maximum(d, 1e-9)
            x, y = x * k, y * k
        if mode == "linear":
            flip = np.where(y < 0, -1.0, 1.0)
            x, y = x * flip, y * flip
        return x, y

    def paint(self, px, py, colors, size):
        bh, bw = self.alpha.shape
        ok = (px >= 0) & (py >= 0) & (px < bw - size) & (py < bh - size)
        px, py = px[ok], py[ok]
        if colors.ndim == 2:
            colors = colors[ok]
        for dy in range(size):
            for dx in range(size):
                self.alpha[py + dy, px + dx] = 1.0
                self.color[py + dy, px + dx] = colors

    def add_trace(self, data, colors, lines, R, ox, oy, count):
        n = len(data)
        size = self.size_px
        if lines:
            x, y = self.transform(data[:, 0].astype(float), data[:, 1].astype(float))
            px, py = ox + x * R, oy - y * R
            if n < 2:
                return
            dist = np.maximum(np.abs(np.diff(px)), np.abs(np.diff(py)))
            steps = np.clip(np.ceil(dist / 0.9), 1, 40).astype(int)
            if steps.sum() > 24000:
                steps = np.maximum(1, steps * 24000 // steps.sum())
            seg = np.repeat(np.arange(n - 1), steps)
            frac = (np.arange(len(seg)) - np.repeat(np.cumsum(steps) - steps, steps)) / steps[seg]
            fx = px[seg] + (px[seg + 1] - px[seg]) * frac
            fy = py[seg] + (py[seg + 1] - py[seg]) * frac
            if colors.ndim == 2:
                colors = colors[seg]
            size = max(1, size - 1)
        else:
            pick = np.arange(0, n, max(1, n // count))
            x, y = self.transform(data[pick, 0].astype(float), data[pick, 1].astype(float))
            fx, fy = ox + x * R, oy - y * R
            if colors.ndim == 2:
                colors = colors[pick]
        half = (size - 1) / 2
        self.paint(np.rint(fx - half).astype(int), np.rint(fy - half).astype(int), colors, size)

    def band_colors(self, data, palette):
        """Color of every sample: a mix of red / green / blue by the energy of low / mid / high."""
        n = len(data)
        k = min(384, n)
        env = np.empty((n, 3))
        for b, sl in enumerate((CH_LOW, CH_MID, CH_HIGH)):
            mag = np.abs(data[:, sl]).sum(1, dtype=np.float64)
            total = np.concatenate([[0.0], np.cumsum(mag)])
            lo = np.maximum(np.arange(n) - k + 1, 0)
            env[:, b] = (total[1:] - total[lo]) / (np.arange(n) + 1 - lo)
        weight = (env * np.array([1.0, 1.35, 1.7])) ** 2.2
        weight /= np.maximum(weight.max(1, keepdims=True), 1e-18)
        color = weight @ palette
        color *= palette.max() / np.maximum(color.max(1, keepdims=True), 1)
        return np.clip(color, 0, 255)

    def measure(self, engine, dt):
        recent = engine.get(int(engine.rate * 0.1))
        a = 1 - math.exp(-dt / 0.12)
        for i, sl in enumerate((slice(0, 2), CH_LOW, CH_MID, CH_HIGH)):
            pair = recent[:, sl].astype(np.float64)
            l, r = pair[:, 0], pair[:, 1]
            den = math.sqrt(float(np.dot(l, l)) * float(np.dot(r, r)))
            value = float(np.dot(l, r)) / den if den > 1e-4 else 0.0
            previous = self.corr[i]
            self.corr[i] += (value - previous) * a
            rows = sorted(int((1 - clamp(v, -1, 1)) * 0.5 * (self.TRAIL - 1)) for v in (previous, self.corr[i]))
            self.trail[i] *= math.exp(-dt / 0.55)
            if den > 1e-4:
                self.trail[i, rows[0]:rows[1] + 3] = 1.0
        el = float(np.mean(recent[:, 0] ** 2))
        er = float(np.mean(recent[:, 1] ** 2))
        bal = (er - el) / (er + el) if er + el > 1e-9 else 0.0
        self.balance += (bal - self.balance) * a

    # ------------------------------------------------ drawing
    def draw(self, g, rect, engine, dt, mouse):
        c, t = self.cfg, g.t
        dark = sum(t["bg"]) < 384
        palette = self.DOTS_DARK if dark else self.DOTS_LIGHT
        corr_w = g.px(50) if c["corr"] != "off" and rect.w >= g.px(140) else 0
        area_w = rect.w - corr_w
        linear = c["mode"] == "linear"
        pad = g.px(7)
        R = min(area_w // 2 - pad, rect.h - 3 * pad if linear else rect.h // 2 - pad)
        R = max(8, R)
        self.size_px = max(1, int(round(c["dot"] * self.scale_dot(g, R))))
        margin = self.size_px + 3
        bw = 2 * R + 2 * margin
        bh = (R if linear else 2 * R) + 2 * margin
        ox, oy = R + margin, R + margin
        x0 = rect.x + (area_w - bw) // 2
        y0 = rect.y + (rect.h - bh) // 2
        if self.alpha is None:
            self.alpha = np.zeros((bh, bw), np.float32)
            self.color = np.zeros((bh, bw, 3), np.float32)
        elif self.alpha.shape != (bh, bw):
            old_h, old_w = self.alpha.shape
            iy = np.arange(bh) * old_h // bh
            ix = np.arange(bw) * old_w // bw
            self.alpha = self.alpha[iy[:, None], ix]
            self.color = self.color[iy[:, None], ix]
        self.alpha *= math.exp(-dt / c["persist"])
        n = self.new_samples(engine, engine.rate // 12)
        if n > 1:
            context = 384
            full = engine.get(n + context)
            data = full[context:]
            count = int(clamp(11000 * dt, 40, 900))
            style = c["style"]
            if c["color"] == "rgb":
                colors = self.band_colors(full, palette)[context:]
                self.add_trace(data[:, :2], colors, style == "lines", R, ox, oy, count)
            elif c["color"] == "multi":
                # high first, low last: the bass trace stays on top
                for band, sl in ((2, CH_HIGH), (1, CH_MID), (0, CH_LOW)):
                    lines = style == "lines" or (style == "auto" and band == 0)
                    self.add_trace(data[:, sl], palette[band], lines, R, ox, oy, count * 2 // 3)
            else:
                color = np.array(t["accent"], float)
                self.add_trace(data[:, :2], color, style in ("auto", "lines"), R, ox, oy, count)
            self.measure(engine, dt)

        grid = self.grid_image(g, bw, bh, R, ox, oy, linear)
        a = np.minimum(self.alpha * 1.35, 1.0)
        a[a < 0.02] = 0
        img = grid + (self.color - grid) * a[:, :, None]
        # crop to the module, the image can be slightly larger than a tiny rect
        g.image(np.clip(img, 0, 255), x0, y0)
        if R > g.px(45):
            ly = y0 + oy - R * 0.74
            g.text("L", x0 + ox - R * 0.66, ly, t["dim"], "s", "mc")
            g.text("R", x0 + ox + R * 0.66, ly, t["dim"], "s", "mc")
        if corr_w:
            self.draw_correlation(g, pygame.Rect(rect.right - corr_w, rect.y, corr_w, rect.h), palette)
        if c["corr"] != "off" and self.corr[1] < -0.1:
            g.text("LOW PHASE!", x0 + bw // 2, rect.y + g.px(16), t["bad"], "s", "tc", bg=True)
        if mouse:
            names = f"L {self.corr[1]:+.2f}  M {self.corr[2]:+.2f}  H {self.corr[3]:+.2f}"
            bal = f"bal {'L' if self.balance < 0 else 'R'} {abs(self.balance) * 100:.0f}%"
            g.text(f"corr {self.corr[0]:+.2f} | {bal}", rect.x + 4, rect.bottom - g.px(15), anchor="bl", bg=True)
            g.text(names, rect.x + 4, rect.bottom - 2, anchor="bl", bg=True)

    @staticmethod
    def scale_dot(g, R):
        return g.s * clamp(R / (95.0 * g.s), 0.55, 1.5)

    def draw_correlation(self, g, area, palette):
        t = g.t
        pad = g.px(9)
        bar = pygame.Rect(area.x + g.px(20), area.y + pad, area.w - g.px(27), area.h - 2 * pad)
        if bar.h < 20 or bar.w < 6:
            return
        columns = [1, 2, 3] if self.cfg["corr"] == "bands" else [0]
        img = np.empty((bar.h, bar.w, 3), np.float32)
        img[:] = t["panel"]
        rows = np.arange(bar.h) * self.TRAIL // bar.h
        mark = max(3, g.px(4))
        for k, i in enumerate(columns):
            x1 = k * bar.w // len(columns)
            x2 = (k + 1) * bar.w // len(columns)
            color = palette[i - 1] if i else np.array(t["meter"], float)
            trail = (self.trail[i][rows] * 0.42)[:, None, None]
            img[:, x1:x2] += (color - img[:, x1:x2]) * trail
        for y in (0, bar.h // 2, bar.h - 2):
            img[y:y + 2] = t["mgrid"]
        for k, i in enumerate(columns):
            x1 = k * bar.w // len(columns)
            x2 = (k + 1) * bar.w // len(columns)
            y = int((1 - clamp(self.corr[i], -1, 1)) * 0.5 * (bar.h - mark))
            img[y:y + mark, x1:x2] = palette[i - 1] if i else t["meter"]
        g.image(np.clip(img, 0, 255), bar.x, bar.y)
        for label, y, anchor in (("+1", bar.y - 1, "tr"), ("0", bar.centery, "mr"), ("-1", bar.bottom + 1, "br")):
            g.text(label, bar.x - g.px(4), y, t["meter"], "s", anchor)


class LoudnessModule(Module):
    id, title, weight = "loudness", "LOUDNESS", 1.4
    wheel_key = "target"
    options = [
        opt("style", "Style", [("classic", "Classic"), ("detailed", "Detailed")]),
        opt("readout", "Classic readout", [("short", "Short-term"), ("momentary", "Momentary"),
                                           ("integrated", "Integrated")]),
        opt("target", "Target", [(-23, "−23 EBU R128"), (-16, "−16 Apple"), (-14, "−14 Spotify/YT"),
                               (-9, "−9 Club"), (-6, "−6 Loud")], -14),
        opt("range", "Detailed range", [(-60, "60 dB"), (-48, "48 dB"), (-36, "36 dB")], -48),
    ]

    def __init__(self, cfg):
        super().__init__(cfg)
        self.reset()

    def reset(self):
        super().reset()
        self.bar = np.full(2, -120.0)
        self.hold = np.full(2, -120.0)
        self.hold_age = np.zeros(2)
        self.smooth = -60.0

    def draw_classic(self, g, rect, engine, dt):
        c, t = self.cfg, g.t
        loud = engine.loud
        floor = -60.0
        top, bottom = rect.y + g.px(24), rect.bottom - g.px(6)
        height = max(1, bottom - top)

        def yy(v):
            return bottom - int(clamp((v - floor) / -floor, 0, 1) * height)

        meter = t["meter"]
        axis = rect.x + g.px(30)
        font = "b" if height > g.px(120) else "s"
        marks = (0, -6, -12, -24, -36, -50)
        if height < g.px(90):
            marks = (0, -24, -50)
        elif height < g.px(150):
            marks = (0, -12, -24, -36, -50)
        for v in marks:
            y = yy(v)
            g.text(str(-v), axis - g.px(11), y, meter, font, "mr")
            pygame.draw.rect(g.screen, meter, (axis - g.px(7), y - 1, g.px(6), max(1, g.px(2))))
        bar_top = rect.y + g.px(18)
        thin, gap, wide = g.px(6), g.px(2), g.px(17)
        x = axis + g.px(8)
        value = {"momentary": loud.momentary, "short": loud.short, "integrated": loud.integrated}[c["readout"]]
        if c["readout"] != "momentary" and not math.isfinite(value):
            value = loud.momentary
        target_level = value if math.isfinite(value) else floor
        self.smooth += (max(target_level, floor) - self.smooth) * (1 - math.exp(-dt / 0.09))
        bars = [(x, thin, self.bar[0], self.hold[0]), (x + thin + gap, thin, self.bar[1], self.hold[1]),
                (x + 2 * thin + gap + g.px(9), wide, self.smooth, c["target"])]
        for i, (bx, bw, level, line) in enumerate(bars):
            pygame.draw.rect(g.screen, t["panel"], (bx, bar_top, bw, bottom - bar_top))
            if level > floor + 0.05:
                y = yy(level)
                pygame.draw.rect(g.screen, meter, (bx, y, bw, bottom - y))
            if line > floor:
                hot = i < 2 and line > -1.0
                color = t["bad"] if hot else (t["good"] if i == 2 else t["dim"])
                pygame.draw.rect(g.screen, color, (bx, yy(line) - 1, bw, max(1, g.px(2))))
        wx = bars[2][0] + wide
        text = f"{value:.1f}LUFS" if math.isfinite(value) else "-∞LUFS"
        room = rect.right - wx - g.px(6)
        size = next((f for f in ("lg", "b", "s", "xs") if g.fonts[f].size(text)[0] + g.px(12) <= room), None)
        if size is None:
            text = text.replace("LUFS", "")
            size = "s"
        tw, th = g.fonts[size].size(text)
        box_h = th + g.px(10)
        by = int(clamp(yy(self.smooth) - box_h // 2, bar_top, bottom - box_h))
        box = pygame.Rect(wx, by, tw + g.px(12), box_h)
        pygame.draw.rect(g.screen, meter, box)
        g.text(text, box.x + g.px(6), box.centery, t["bg"], size, "ml")
        # extra numbers if there is room to the right of the readout
        sx = wx + g.fonts["lg"].size("-88.8LUFS")[0] + g.px(26)
        if rect.right - sx > g.px(76):
            def val(v):
                return f"{v:.1f}" if math.isfinite(v) and v > -100 else "-"
            tp = float(db(loud.tp_max)) if loud.tp_max > 0 else -math.inf
            rows = [("I", val(loud.integrated)), ("S", val(loud.short)), ("M", val(loud.momentary)),
                    ("TP", val(tp)), ("LRA", f"{loud.lra:.1f}")]
            for i, (name, number) in enumerate(rows):
                y = top + i * g.px(17)
                if y + g.px(14) > rect.bottom:
                    break
                g.text(name, sx, y, t["dim"], "s")
                g.text(number, sx + g.px(76), y, t["bad"] if name == "TP" and tp > -1 else t["text"], "s", "tr")

    def draw(self, g, rect, engine, dt, mouse):
        c, t = self.cfg, g.t
        loud = engine.loud
        floor, target = c["range"], c["target"]
        tp, sp = loud.take_peaks()
        sp_db, tp_db = db(sp), db(tp)
        self.bar = np.maximum(sp_db, self.bar - 24 * dt)
        up = tp_db >= self.hold
        self.hold = np.where(up, tp_db, self.hold)
        self.hold_age = np.where(up, 0, self.hold_age + dt)
        self.hold = np.where(self.hold_age > 2.0, self.hold - 20 * dt, self.hold)
        if c["style"] == "classic":
            self.draw_classic(g, rect, engine, dt)
            return

        top, bottom = rect.y + g.px(18), rect.bottom - g.px(13)
        height = max(1, bottom - top)

        def yy(v):
            return bottom - int(clamp((v - floor) / (0 - floor), 0, 1) * height)

        bw = g.px(7)
        x = rect.x + g.px(24)
        step = 6 if height > g.px(160) else 12
        if height < g.px(80):
            step = 24
        for v in range(0, floor - 1, -step):
            g.text(str(v), x - 3, yy(v), t["dim"], anchor="mr")
        meters = [("L", self.bar[0], self.hold[0]), ("R", self.bar[1], self.hold[1]),
                  ("M", loud.momentary, None), ("S", loud.short, None)]
        for i, (name, value, hold) in enumerate(meters):
            bx = x + i * (bw + g.px(2)) + (g.px(5) if i >= 2 else 0)
            pygame.draw.rect(g.screen, t["panel"], (bx, top, bw, height))
            if math.isfinite(value) and value > floor:
                y = yy(value)
                limit = -1.0 if hold is not None else target + 1
                pygame.draw.rect(g.screen, t["accent"], (bx, y, bw, bottom - y))
                if value > limit:
                    ly = yy(limit)
                    pygame.draw.rect(g.screen, t["bad"] if hold is not None else t["warn"], (bx, y, bw, ly - y))
            if hold is not None and hold > floor:
                pygame.draw.line(g.screen, t["bad"] if hold > -1 else t["accent2"], (bx, yy(hold)),
                                 (bx + bw - 1, yy(hold)))
            if i >= 2:
                pygame.draw.line(g.screen, t["good"], (bx - 1, yy(target)), (bx + bw, yy(target)))
            g.text(name, bx + bw // 2, rect.bottom - 1, t["dim"], anchor="bc")
        nx = x + 4 * (bw + g.px(2)) + g.px(14)

        def val(v):
            return f"{v:.1f}" if math.isfinite(v) and v > -100 else "—"

        I = loud.integrated
        color = t["text"]
        if math.isfinite(I):
            color = t["good"] if abs(I - target) <= 1 else (t["warn"] if I < target else t["bad"])
        r = g.text(val(I), nx, rect.y + g.px(15), color, "xl")
        delta = f"{I - target:+.1f} LU" if math.isfinite(I) else f"target {target}"
        g.text(f"LUFS-I  {delta}", nx, r.bottom - g.px(2), t["dim"])
        tp_max = float(db(loud.tp_max)) if loud.tp_max > 0 else -math.inf
        plr = tp_max - I if math.isfinite(I) and math.isfinite(tp_max) else -math.inf
        rows = [("M", val(loud.momentary), t["text"]), ("S", val(loud.short), t["text"]),
                ("TP", val(tp_max), t["bad"] if tp_max > -1 else t["text"]), ("LRA", f"{loud.lra:.1f}", t["text"]),
                ("PLR", val(plr), t["text"]), ("Mmax", val(loud.max_m), t["dim"]),
                ("Smax", val(loud.max_s), t["dim"])]
        y0 = r.bottom + g.px(11)
        lh = g.px(13)
        per_col = max(1, (rect.bottom - y0) // lh)
        colw = g.px(74)
        used = nx + r.w
        for i, (name, value, col) in enumerate(rows):
            cx, cy = nx + (i // per_col) * colw, y0 + (i % per_col) * lh
            if cx + colw - g.px(8) > rect.right:
                break
            g.text(name, cx, cy, t["dim"])
            g.text(value, cx + g.px(64), cy, col, anchor="tr")
            used = max(used, cx + colw)
        # loudness history when there is room
        hx = used + g.px(8)
        hw = rect.right - hx - g.px(3)
        if hw > g.px(70) and len(loud.history) > 2:
            hist = np.array(list(loud.history)[-hw:])
            pygame.draw.rect(g.screen, t["panel"], (hx, top, hw, height), 1)
            ty = yy(target)
            pygame.draw.line(g.screen, t["good"], (hx, ty), (hx + hw - 1, ty))
            xs = hx + hw - len(hist) + np.arange(len(hist))
            for k, col in ((0, t["dim"]), (1, t["accent"])):
                ok = np.isfinite(hist[:, k])
                if ok.sum() > 1:
                    ys = bottom - np.clip((hist[ok, k] - floor) / -floor, 0, 1) * height
                    pygame.draw.aalines(g.screen, col, False, np.stack([xs[ok], ys], 1).tolist())
        secs = int(loud.seconds)
        g.text(f"{secs // 60}:{secs % 60:02d}", rect.right - 3, rect.y + 2, t["dim"], anchor="tr")


class VUMeter(Module):
    id, title, weight = "vu", "VU", 1.0
    wheel_key = "ref"
    options = [opt("ref", "0 VU =", named(-23, -20, -18, -14, -12, -9, suffix=" dBFS"), -14)]

    def __init__(self, cfg):
        super().__init__(cfg)
        self.reset()

    def reset(self):
        super().reset()
        self.value = np.zeros(2)
        self.led = np.zeros(2)

    def draw(self, g, rect, engine, dt, mouse):
        t = g.t
        ref = self.cfg["ref"]
        n = self.new_samples(engine, engine.rate // 4)
        if n:
            d = engine.get(n)[:, :2]
            step = max(1, engine.rate // 200)
            for s in range(0, n, step):
                chunk = d[s:s + step]
                # average rectified, sine calibrated; 99% in 300 ms
                target = np.abs(chunk).mean(0) * (math.pi / 2)
                self.value += (target - self.value) * (1 - math.exp(-len(chunk) / engine.rate / 0.065))
            self.led = np.where(np.abs(d).max(0) > 10 ** (-1 / 20), 1.0, self.led)
        self.led = np.maximum(self.led - dt, 0)
        side = rect.w >= rect.h * 1.7
        for ch, name in enumerate("LR"):
            if side:
                r = pygame.Rect(rect.x + ch * rect.w // 2, rect.y, rect.w // 2, rect.h)
            else:
                r = pygame.Rect(rect.x, rect.y + ch * rect.h // 2, rect.w, rect.h // 2)
            self.dial(g, r, name, float(db(self.value[ch])) - ref, self.led[ch] > 0)

    def dial(self, g, r, name, vu, led):
        t = g.t
        spread = math.radians(48)
        radius = min((r.w / 2 - g.px(18)) / math.sin(spread), (r.h - g.px(30)) * 1.15)
        radius = max(10, radius)
        cx = r.centerx
        cy = r.y + radius + g.px(14) + max(0, (r.h - radius - g.px(14)) * 0.15)

        def point(value, k):
            pos = clamp(10 ** (value / 20) / 10 ** (3 / 20), 0, 1.03)
            a = -spread + 2 * spread * pos
            return cx + math.sin(a) * radius * k, cy - math.cos(a) * radius * k

        for lo, hi, col in ((-40, 0, t["dim"]), (0, 3, t["bad"])):
            ends = [10 ** ((v - 3) / 20) for v in (lo, hi)]
            pts = [point(20 * math.log10(p) + 3, 0.9) for p in np.linspace(*ends, 32)]
            pygame.draw.lines(g.screen, col, False, pts, g.px(2))
        for v in (-20, -10, -7, -5, -3, -1, 0, 1, 3):
            col = t["bad"] if v > 0 else t["text"]
            pygame.draw.aaline(g.screen, col, point(v, 0.9), point(v, 0.97))
            if radius > g.px(75) or v in (-20, -7, 0, 3):
                x, y = point(v, 1.05)
                g.text(str(abs(v)), x, y, col, anchor="mc")
        needle = point(max(vu, -60), 0.98)
        k = min(0.92, max(0.0, (cy - r.bottom + 2) / radius))
        root = point(max(vu, -60), k)
        pygame.draw.aaline(g.screen, t["accent2"], root, needle)
        pygame.draw.aaline(g.screen, t["accent2"], (root[0] + 1, root[1]), (needle[0] + 1, needle[1]))
        g.text(f"{name}  {max(vu, -60):+.1f} VU", cx, r.bottom - 2, t["dim"], anchor="bc", bg=True)
        pygame.draw.circle(g.screen, t["bad"] if led else t["panel"], (r.right - g.px(9), r.bottom - g.px(9)), g.px(4))


class ToneModule(Module):
    """Tuner, tempo (BPM) and musical key."""
    id, title, weight = "tone", "BPM / KEY", 1.0
    options = [
        opt("a4", "A4 tuning", named(432, 440, 442, suffix=" Hz"), 440),
        opt("bpm_range", "BPM range", [((1), "70–180"), ((2), "50–140"), ((3), "110–220")]),
    ]
    RANGES = {1: (70, 180), 2: (50, 140), 3: (110, 220)}
    MAJOR = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
    MINOR = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])
    HOP, NFFT = 512, 1024

    def __init__(self, cfg):
        super().__init__(cfg)
        self.reset()

    def reset(self):
        super().reset()
        self.flux = deque(maxlen=1100)
        self.prev = None
        self.next = None
        self.chroma = np.zeros(12)
        self.bpm = 0.0
        self.bpm_conf = 0.0
        self.since_bpm = 0.0
        self.since_chroma = 0.0
        self.key = None
        self.beat = 0.0

    def update(self, engine, dt):
        rate = engine.rate
        if self.next is None or engine.total - self.next > rate or engine.total < self.next:
            self.next = engine.total
        window = np.hanning(self.NFFT)
        while self.next + self.HOP <= engine.total:
            self.next += self.HOP
            mag = np.log1p(np.abs(np.fft.rfft(engine.mono(self.NFFT, self.next) * window)) * 4)
            if self.prev is not None:
                value = float(np.maximum(mag - self.prev, 0).sum())
                recent = list(self.flux)[-90:]
                if recent and value > np.mean(recent) + 1.8 * np.std(recent) and value > 3:
                    self.beat = 1.0
                self.flux.append(value)
            self.prev = mag
        self.beat *= math.exp(-dt / 0.12)

        self.since_bpm += dt
        fps = rate / self.HOP
        if self.since_bpm > 0.5 and len(self.flux) > fps * 4:
            self.since_bpm = 0.0
            self._estimate_bpm(fps)

        self.since_chroma += dt
        if self.since_chroma > 0.15:
            self._estimate_key(engine, self.since_chroma)
            self.since_chroma = 0.0

    def _estimate_bpm(self, fps):
        x = np.array(self.flux)
        k = int(fps * 0.5)
        x = np.maximum(x - np.convolve(x, np.ones(k) / k, "same"), 0)
        x = np.convolve(x, [0.25, 0.5, 1.0, 0.5, 0.25], "same")
        x -= x.mean()
        n = len(x)
        ac = np.fft.irfft(np.abs(np.fft.rfft(x, 2 * n)) ** 2)[:n]
        if ac[0] < 1e-6:
            self.bpm_conf = 0.0
            return
        ac = ac / ac[0] * n / np.maximum(n - np.arange(n), 1)
        lo, hi = self.RANGES[self.cfg["bpm_range"]]
        bpms = np.arange(lo, hi + 0.25, 0.25)
        lags = 60 * fps / bpms
        axis = np.arange(n)
        score = sum(np.interp(lags * m, axis, ac) for m in (1, 2, 4)) / 3
        center = math.sqrt(lo * hi) * 1.1
        score *= np.exp(-0.5 * (np.log2(bpms / center) / 0.9) ** 2)
        i = int(np.argmax(score))
        self.bpm_conf = float(clamp(score[i], 0, 1))
        if self.bpm_conf > 0.08:
            best = float(bpms[i])
            self.bpm = best if abs(best - self.bpm) > 4 else self.bpm * 0.7 + best * 0.3

    def _estimate_key(self, engine, elapsed):
        n = 8192
        mag = np.abs(np.fft.rfft(engine.mono(n) * np.hanning(n))) * 4 / n
        freqs = np.arange(len(mag)) * engine.rate / n
        peak = np.zeros(len(mag), bool)
        peak[1:-1] = (mag[1:-1] > mag[:-2]) & (mag[1:-1] >= mag[2:])
        sel = np.nonzero(peak & (freqs > 55) & (freqs < 2000) & (mag > 0.002))[0]
        if len(sel) == 0:
            return
        a, b, c = np.log(mag[sel - 1] + EPS), np.log(mag[sel] + EPS), np.log(mag[sel + 1] + EPS)
        den = a - 2 * b + c
        f = (sel + 0.5 * (a - c) / np.where(den == 0, 1, den)) * engine.rate / n
        midi = 69 + 12 * np.log2(f / self.cfg["a4"])
        pc = np.mod(np.rint(midi).astype(int), 12)
        frame = np.bincount(pc, weights=np.sqrt(mag[sel]), minlength=12)
        frame /= max(frame.sum(), EPS)
        a = 1 - math.exp(-elapsed / 8.0)
        self.chroma += (frame - self.chroma) * (a if self.chroma.any() else 1.0)
        scores = []
        for root in range(12):
            for profile, minor in ((self.MAJOR, False), (self.MINOR, True)):
                scores.append((np.corrcoef(self.chroma, np.roll(profile, root))[0, 1], root, minor))
        best = max(scores)
        if best[0] > 0.4:
            self.key = best[1], best[2], float(best[0])

    def draw(self, g, rect, engine, dt, mouse):
        t = g.t
        self.update(engine, dt)
        half = rect.w // 2
        y = rect.y + g.px(15)
        bpm = f"{self.bpm:.0f}" if self.bpm and self.bpm_conf > 0.08 else "—"
        r = g.text(bpm, rect.x + 5, y, t["text"], "xl")
        g.text("BPM", r.right + 5, r.bottom - g.px(4), t["dim"], anchor="bl")
        pygame.draw.circle(g.screen, mix(t["panel"], t["accent"], clamp(self.beat, 0, 1)),
                           (r.right + g.px(14), r.y + g.px(9)), g.px(3) + int(self.beat * g.px(3)))
        if self.key:
            root, minor, score = self.key
            name = NOTE_NAMES[root] + ("m" if minor else "")
            camelot = f"{(root * 7 + (4 if minor else 7)) % 12 + 1}{'A' if minor else 'B'}"
            r2 = g.text(name, rect.x + half + 3, y, t["accent"], "xl")
            g.text(camelot, r2.right + 5, r2.bottom - g.px(4), t["dim"], anchor="bl")
        else:
            g.text("—", rect.x + half + 3, y, t["dim"], "xl")
        y = r.bottom + 1
        # tuner
        f, conf = engine.pitch()
        tuned = f * 440.0 / self.cfg["a4"]
        x0, x1 = rect.x + g.px(8), rect.right - g.px(8)
        mid = (x0 + x1) // 2
        if f > 0 and conf > 0.6:
            name, cents = note_of(tuned)
            col = t["good"] if abs(cents) < 5 else (t["warn"] if abs(cents) < 20 else t["bad"])
            g.text(f"{name}  {cents:+.0f} ct  {f:.1f} Hz", mid, y, col, "s", "tc")
        else:
            cents, col = None, t["dim"]
            g.text("tuner: no pitch", mid, y, t["dim"], "s", "tc")
        y += g.px(18)
        pygame.draw.line(g.screen, t["grid"], (x0, y), (x1, y))
        for k in range(-50, 51, 10):
            x = mid + int(k / 50 * (x1 - x0) / 2)
            s = g.px(5 if k == 0 else 2)
            pygame.draw.line(g.screen, t["dim"], (x, y - s), (x, y + s))
        if cents is not None:
            x = mid + int(cents / 50 * (x1 - x0) / 2)
            pygame.draw.polygon(g.screen, col, [(x, y - 1), (x - g.px(4), y - g.px(7)), (x + g.px(4), y - g.px(7))])
        # chroma
        top = y + g.px(7)
        ch = rect.bottom - top - g.px(11)
        if ch > 6:
            cw = (rect.w - 6) / 12
            peak = max(self.chroma.max(), EPS)
            for i in range(12):
                v = self.chroma[i] / peak
                x = int(rect.x + 3 + i * cw)
                bh = max(1, int(v * ch))
                active = self.key and self.key[0] == i
                pygame.draw.rect(g.screen, t["accent"] if active else mix(t["panel"], t["accent"], v * 0.7),
                                 (x, top + ch - bh, max(1, int(cw) - 2), bh))
                g.text(NOTE_NAMES[i], x + cw / 2 - 1, rect.bottom - 1, t["dim"], anchor="bc")


class Cube(Module):
    """The cube from the first version, now driven by the bass."""
    id, title, weight = "cube", "CUBE", 0.8
    wheel_key = "react"
    options = [
        opt("style", "Style", [("solid", "Solid"), ("wire", "Wireframe")]),
        opt("react", "Reaction", [(0.0, "None"), (0.5, "Soft"), (1.0, "Medium"), (2.0, "Strong")], 1.0),
    ]
    VERTS = np.array([[x, y, z] for x in (-1, 1) for y in (-1, 1) for z in (-1, 1)], float)
    FACES = [(0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1), (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3)]

    def __init__(self, cfg):
        super().__init__(cfg)
        self.angle = 0.0
        self.bass = 0.0

    def draw(self, g, rect, engine, dt, mouse):
        t = g.t
        d = engine.get(2048)
        low = float(np.sqrt(np.mean(d[:, CH_LOW] ** 2)))
        level = float(np.sqrt(np.mean(d[:, :2] ** 2)))
        self.bass += (low - self.bass) * (1 - math.exp(-dt / (0.02 if low > self.bass else 0.2)))
        react = self.cfg["react"]
        self.angle += dt * (0.5 + level * 6 * react)
        a, b, c = self.angle, self.angle * 1.37, self.angle * 0.61
        rx = np.array([[1, 0, 0], [0, math.cos(a), -math.sin(a)], [0, math.sin(a), math.cos(a)]])
        ry = np.array([[math.cos(b), 0, math.sin(b)], [0, 1, 0], [-math.sin(b), 0, math.cos(b)]])
        rz = np.array([[math.cos(c), -math.sin(c), 0], [math.sin(c), math.cos(c), 0], [0, 0, 1]])
        v = self.VERTS @ (rx @ ry @ rz).T
        size = min(rect.w, rect.h) * 0.17 * (1 + min(1.0, self.bass * 2.5) * 0.55 * react)
        scale = size * 4.5 / (v[:, 2] + 4.5)
        pts = np.stack([rect.centerx + v[:, 0] * scale, rect.centery + v[:, 1] * scale], 1)
        light = np.array([0.3, -0.5, -0.8])
        light /= np.linalg.norm(light)
        for face in sorted(self.FACES, key=lambda f: -v[list(f), 2].mean()):
            poly = pts[list(face)].tolist()
            if self.cfg["style"] == "solid":
                normal = v[list(face)].mean(0)
                shade = clamp(float(normal @ light) * 0.6 + 0.5, 0.12, 1.0)
                pygame.draw.polygon(g.screen, mix(t["bg"], t["accent"], shade), poly)
            pygame.draw.aalines(g.screen, mix(t["accent"], t["accent2"], 0.5), True, poly)


# ============================================================ MEDIA PLAYER: BACKEND
try:
    import requests
except ImportError:
    requests = None

ACCOUNTS_PATH = Path(__file__).with_name("blackbone_accounts.json")
FAVORITES_PATH = Path(__file__).with_name("blackbone_favorites.json")

PLATFORMS = (("spotify", "Spotify"), ("yandex", "Яндекс Музыка"), ("яндекс", "Яндекс Музыка"),
             ("soundcloud", "SoundCloud"), ("youtube music", "YouTube Music"), ("youtube", "YouTube"),
             ("vk", "VK Музыка"), ("apple", "Apple Music"), ("itunes", "Apple Music"), ("deezer", "Deezer"),
             ("tidal", "TIDAL"), ("aimp", "AIMP"), ("foobar", "foobar2000"), ("vlc", "VLC"))
BROWSERS = ("chrome", "msedge", "firefox", "opera", "browser", "brave", "vivaldi", "308046b0af4a39cb")


# ------------------------------------------------------------ helpers
def read_json(path, default):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, type(default)) else default
    except (OSError, ValueError):
        return default


def write_json(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def norm(text):
    text = re.sub(r"[\(\[].*?[\)\]]", " ", (text or "").lower().replace("ё", "е"))
    return " ".join(re.findall(r"\w+", text))


def same_track(title, artist, found_title, found_artists):
    """Guards against liking a random first search result."""
    a, b = norm(title), norm(found_title)
    x, y = norm(artist), norm(found_artists)
    if not a or not b:
        return False
    title_ok = a == b or f" {a} " in f" {b} " or f" {b} " in f" {a} "
    artist_ok = not x or bool(set(x.split()) & set((y + " " + b).split()))
    return title_ok and artist_ok


def parse_lrc(text):
    out = []
    for line in (text or "").splitlines():
        stamps = re.findall(r"\[(\d+):(\d+(?:\.\d+)?)\]", line)
        words = re.sub(r"\[[^\]]*\]", "", line).strip()
        out += [(int(m) * 60 + float(s), words or "♪") for m, s in stamps]
    return sorted(out)


def platform_of(app_id):
    low = (app_id or "").lower()
    for key, name in PLATFORMS:
        if key in low:
            return name
    if not any(b in low for b in BROWSERS):
        return app_id.split("!")[0].replace(".exe", "") if app_id else "Плеер"
    return platform_from_windows() or "Браузер"


def platform_from_windows():
    """A browser session does not name the site, so look at window titles."""
    if sys.platform != "win32":
        return None
    titles = []
    proc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def collect(hwnd, _):
        buf = ctypes.create_unicode_buffer(300)
        ctypes.windll.user32.GetWindowTextW(ctypes.c_void_p(hwnd), buf, 300)
        titles.append(buf.value.lower())
        return True

    ctypes.windll.user32.EnumWindows(proc(collect), 0)
    for key, name in PLATFORMS[:7]:
        if any(key in t for t in titles):
            return name
    return None


class Track:
    def __init__(self, title="", artist="", source="", duration=0.0):
        self.title, self.artist, self.source, self.duration = title, artist, source, duration
        self.position, self.stamp = 0.0, time.monotonic()
        self.playing, self.loop, self.cover = False, False, None

    @property
    def key(self):
        return (self.title, self.artist)

    def now(self):
        pos = self.position + (time.monotonic() - self.stamp if self.playing else 0.0)
        return min(pos, self.duration) if self.duration else pos


# ------------------------------------------------------------ system volume
class Volume:
    def __init__(self):
        self.api = None
        try:
            from pycaw.pycaw import AudioUtilities
            device = AudioUtilities.GetSpeakers()
            self.api = getattr(device, "EndpointVolume", None)
            if self.api is None:
                from comtypes import CLSCTX_ALL
                from pycaw.pycaw import IAudioEndpointVolume
                raw = device.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
                self.api = raw.QueryInterface(IAudioEndpointVolume)
        except Exception:
            self.api = None

    def get(self):
        try:
            return self.api.GetMasterVolumeLevelScalar() if self.api else None
        except Exception:
            return None

    def set(self, value):
        if self.api:
            try:
                self.api.SetMasterVolumeLevelScalar(max(0.0, min(1.0, value)), None)
            except Exception:
                pass


# ------------------------------------------------------------ likes
class Likes:
    """Local favorites always; Spotify / Yandex / SoundCloud through their APIs."""

    OAUTH = {
        "spotify": ("https://accounts.spotify.com/authorize", "https://accounts.spotify.com/api/token",
                    "user-library-modify user-library-read"),
        "soundcloud": ("https://secure.soundcloud.com/authorize", "https://secure.soundcloud.com/oauth/token", ""),
    }
    REDIRECT = "http://127.0.0.1:8888/callback"

    def __init__(self):
        if not ACCOUNTS_PATH.exists():
            try:
                write_json(ACCOUNTS_PATH, {"spotify": {"client_id": ""}, "yandex": {"token": ""},
                                           "soundcloud": {"client_id": "", "client_secret": ""}})
            except OSError:
                pass
        self.favorites = read_json(FAVORITES_PATH, [])
        self.lock = threading.Lock()

    def has(self, track):
        return any((f.get("title"), f.get("artist")) == track.key for f in self.favorites)

    def yandex_connected(self):
        return bool(read_json(ACCOUNTS_PATH, {}).get("yandex", {}).get("token"))

    def _save_yandex(self, token):
        accounts = read_json(ACCOUNTS_PATH, {})
        accounts["yandex"] = {"token": token}
        write_json(ACCOUNTS_PATH, accounts)

    def yandex_disconnect(self, report):
        try:
            self._save_yandex("")
            report("Яндекс Музыка отключена")
        except OSError as exc:
            report(f"Не удалось сохранить: {exc}")

    def yandex_connect(self, report):
        """Sign in on Yandex's own page with a one-time code (device flow)."""
        if getattr(self, "connecting", False):
            report("Вход уже ожидает подтверждения")
            return
        self.connecting = True

        def show(code):
            print(f"Яндекс: {code.verification_url}  код: {code.user_code}")
            report(f"Введите на странице Яндекса код: {code.user_code}", 120)
            webbrowser.open(code.verification_url)

        def work():
            try:
                from yandex_music import Client
                client = Client()
                if not hasattr(client, "device_auth"):
                    report("Обновите библиотеку: pip install -U yandex-music", 10)
                    return
                self._save_yandex(client.device_auth(on_code=show).access_token)
                report("Яндекс Музыка подключена", 5)
            except ImportError:
                report("Сначала: pip install -U yandex-music", 10)
            except Exception as exc:
                report(f"Вход не удался: {str(exc)[:90]}", 8)
            finally:
                self.connecting = False

        report("Получаю код входа...")
        threading.Thread(target=work, daemon=True).start()

    def toggle(self, track, report, yandex_all=False):
        """Returns at once; the network part runs in a thread."""
        liked = not self.has(track)
        self.favorites = [f for f in self.favorites if (f.get("title"), f.get("artist")) != track.key]
        if liked:
            self.favorites.append({"title": track.title, "artist": track.artist, "source": track.source,
                                   "added": time.strftime("%Y-%m-%d %H:%M")})
        try:
            write_json(FAVORITES_PATH, self.favorites)
        except OSError as exc:
            report(f"Не удалось сохранить: {exc}")
            return
        remote = {"Spotify": self._spotify, "Яндекс Музыка": self._yandex, "SoundCloud": self._soundcloud}
        fn, service = remote.get(track.source), track.source
        # a connected Yandex account also takes likes from players that have no API here
        if not fn and yandex_all and self.yandex_connected():
            fn, service = self._yandex, "Яндекс Музыка"
        if not fn:
            report("Лайк сохранён локально" if liked else "Лайк убран")
            return

        def work():
            try:
                with self.lock:
                    fn(track.title, track.artist, liked)
                report(f"{service}: {'добавлено' if liked else 'удалено'}")
            except Exception as exc:
                # request errors may contain URLs; keep the message short
                report(f"{service}: {str(exc)[:90]} (локально сохранено)")

        threading.Thread(target=work, daemon=True).start()

    # --- OAuth 2 with PKCE
    def _token(self, name):
        accounts = read_json(ACCOUNTS_PATH, {})
        acc = accounts.get(name, {})
        if not acc.get("client_id"):
            raise RuntimeError("впишите client_id в blackbone_accounts.json")
        if acc.get("access_token") and acc.get("expires", 0) > time.time() + 30:
            return acc["access_token"]
        _, token_url, _ = self.OAUTH[name]
        data = {"client_id": acc["client_id"]}
        if acc.get("client_secret"):
            data["client_secret"] = acc["client_secret"]
        reply = None
        if acc.get("refresh_token"):
            reply = requests.post(token_url, data={**data, "grant_type": "refresh_token",
                                                   "refresh_token": acc["refresh_token"]}, timeout=15)
        if reply is None or not reply.ok:
            code, verifier = self._authorize(name, acc["client_id"])
            reply = requests.post(token_url, data={**data, "grant_type": "authorization_code", "code": code,
                                                   "code_verifier": verifier, "redirect_uri": self.REDIRECT},
                                  timeout=15)
        if not reply.ok:
            raise RuntimeError(f"вход не удался, код {reply.status_code}")
        got = reply.json()
        acc["access_token"] = got["access_token"]
        acc["refresh_token"] = got.get("refresh_token", acc.get("refresh_token", ""))
        acc["expires"] = time.time() + got.get("expires_in", 3600)
        accounts[name] = acc
        write_json(ACCOUNTS_PATH, accounts)
        return acc["access_token"]

    def _authorize(self, name, client_id):
        auth_url, _, scope = self.OAUTH[name]
        verifier, state = secrets.token_urlsafe(64), secrets.token_urlsafe(16)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        result = {}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                query = parse_qs(urlparse(self.path).query)
                if query.get("state") == [state] and "code" in query:
                    result["code"] = query["code"][0]
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write("BLACKBONE: можно закрыть вкладку".encode())

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 8888), Handler)
        server.timeout = 2
        params = {"client_id": client_id, "response_type": "code", "redirect_uri": self.REDIRECT,
                  "state": state, "code_challenge": challenge, "code_challenge_method": "S256"}
        if scope:
            params["scope"] = scope
        webbrowser.open(f"{auth_url}?{urlencode(params)}")
        end = time.time() + 120
        try:
            while "code" not in result and time.time() < end:
                server.handle_request()
        finally:
            server.server_close()
        if "code" not in result:
            raise RuntimeError("вход не подтверждён")
        return result["code"], verifier

    def _spotify(self, title, artist, liked):
        head = {"Authorization": f"Bearer {self._token('spotify')}"}
        r = requests.get("https://api.spotify.com/v1/search", headers=head, timeout=15,
                         params={"q": f"{title} {artist}", "type": "track", "limit": 5})
        r.raise_for_status()
        for item in r.json()["tracks"]["items"]:
            if same_track(title, artist, item["name"], " ".join(a["name"] for a in item["artists"])):
                requests.request("PUT" if liked else "DELETE", "https://api.spotify.com/v1/me/library",
                                 headers=head, params={"uris": item["uri"]}, timeout=15).raise_for_status()
                return
        raise RuntimeError("трек не найден")

    def _soundcloud(self, title, artist, liked):
        head = {"Authorization": f"OAuth {self._token('soundcloud')}"}
        r = requests.get("https://api.soundcloud.com/tracks", headers=head, timeout=15,
                         params={"q": f"{artist} {title}", "limit": 5})
        r.raise_for_status()
        found = r.json()
        for item in found.get("collection", []) if isinstance(found, dict) else found:
            if same_track(title, artist, item["title"], item["user"]["username"]):
                urn = item.get("urn") or f"soundcloud:tracks:{item['id']}"
                requests.request("POST" if liked else "DELETE", f"https://api.soundcloud.com/likes/tracks/{urn}",
                                 headers=head, timeout=15).raise_for_status()
                return
        raise RuntimeError("трек не найден")

    def _yandex(self, title, artist, liked):
        token = read_json(ACCOUNTS_PATH, {}).get("yandex", {}).get("token")
        if not token:
            raise RuntimeError("подключите аккаунт в настройках плеера")
        try:
            from yandex_music import Client
        except ImportError:
            raise RuntimeError("pip install yandex-music")
        client = Client(token).init()
        found = client.search(f"{artist} {title}", type_="track")
        for item in (found.tracks.results if found and found.tracks else [])[:5]:
            if same_track(title, artist, item.title, " ".join(a.name for a in item.artists)):
                action = client.users_likes_tracks_add if liked else client.users_likes_tracks_remove
                action(item.track_id)
                return
        raise RuntimeError("трек не найден")


# ------------------------------------------------------------ media session
class Media:
    """Reads and controls whatever Windows shows in its media overlay."""

    def __init__(self, demo=False):
        self.track = Track()
        self.error = None
        self.demo = demo
        self.commands = queue.Queue()
        self.lyrics, self.synced, self.lyrics_key = [], False, None
        self.running = True
        if demo:
            self.track = Track("Demo Track", "BLACKBONE", "Demo", 90.0)
            self.track.playing = True
            self.lyrics = [(i * 4.0, f"Демо-строка номер {i + 1}") for i in range(22)]
            self.synced, self.lyrics_key = True, self.track.key
        elif sys.platform != "win32":
            self.error = "Плеер работает только в Windows"
        else:
            threading.Thread(target=self._thread, daemon=True).start()

    def send(self, command, value=None):
        if self.demo:
            t = self.track
            t.position, t.stamp = t.now(), time.monotonic()
            if command == "toggle":
                t.playing = not t.playing
            elif command == "loop":
                t.loop = not t.loop
            elif command == "seek":
                t.position = value
            elif command in ("next", "prev"):
                t.position = 0.0
        elif not self.error:
            self.commands.put((command, value))

    def close(self):
        self.running = False

    def _thread(self):
        try:
            asyncio.run(self._loop())
        except ImportError:
            self.error = "Установите пакеты winrt (см. инструкцию)"
        except Exception as exc:
            self.error = f"Плеер: {exc}"

    async def _loop(self):
        from winrt.windows.media import MediaPlaybackAutoRepeatMode as Repeat
        from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as Manager
        from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionPlaybackStatus as Status

        manager = await Manager.request_async()
        source_key, source, ticks = None, "", 0
        while self.running:
            try:
                session = manager.get_current_session()
                if session is None:
                    self.track = Track()
                    while not self.commands.empty():
                        self.commands.get()
                    await asyncio.sleep(0.5)
                    continue
                while not self.commands.empty():
                    command, value = self.commands.get()
                    if command == "toggle":
                        await session.try_toggle_play_pause_async()
                    elif command == "next":
                        await session.try_skip_next_async()
                    elif command == "prev":
                        await session.try_skip_previous_async()
                    elif command == "seek":
                        await session.try_change_playback_position_async(int(value * 10_000_000))
                    elif command == "loop":
                        mode = Repeat.NONE if self.track.loop else Repeat.TRACK
                        await session.try_change_auto_repeat_mode_async(mode)
                props = await session.try_get_media_properties_async()
                info = session.get_playback_info()
                line = session.get_timeline_properties()
                key = (session.source_app_user_model_id, props.title, props.artist)
                ticks += 1
                if key != source_key or ticks % 12 == 0:
                    source = platform_of(session.source_app_user_model_id)
                track = Track(props.title, props.artist, source, line.end_time.total_seconds())
                track.playing = info.playback_status == Status.PLAYING
                track.loop = info.auto_repeat_mode == Repeat.TRACK
                track.position = line.position.total_seconds()
                if track.playing and line.last_updated_time.year > 2000:
                    age = (datetime.now(timezone.utc) - line.last_updated_time).total_seconds()
                    track.position += max(0.0, age)
                # the artwork often arrives a bit after the title
                if key == source_key and self.track.cover and ticks % 8:
                    track.cover = self.track.cover
                else:
                    track.cover = await self._cover(props.thumbnail)
                source_key = key
                self.track = track
                if track.title and track.key != self.lyrics_key:
                    self.lyrics_key, self.lyrics, self.synced = track.key, [], False
                    threading.Thread(target=self._lyrics, args=(track,), daemon=True).start()
            except Exception as exc:
                print("Media session:", exc)
                await asyncio.sleep(1.0)
            await asyncio.sleep(0.25)

    async def _cover(self, reference):
        if reference is None:
            return None
        try:
            from winrt.windows.storage.streams import Buffer, InputStreamOptions
            stream = await reference.open_read_async()
            buf = Buffer(stream.size)
            await stream.read_async(buf, buf.capacity, InputStreamOptions.READ_AHEAD)
            return bytes(memoryview(buf)[:buf.length])
        except Exception:
            return None

    def _lyrics(self, track):
        """lrclib.net: free, no key. Sends only title and artist."""
        if requests is None:
            return
        try:
            r = requests.get("https://lrclib.net/api/search", timeout=15,
                             params={"track_name": track.title, "artist_name": track.artist},
                             headers={"User-Agent": "BLACKBONE player"})
            r.raise_for_status()
            found = [x for x in r.json()
                     if same_track(track.title, track.artist, x.get("trackName"), x.get("artistName"))]
            found.sort(key=lambda x: (not x.get("syncedLyrics"),
                                      abs((x.get("duration") or 0) - track.duration)))
            if not found or self.lyrics_key != track.key:
                return
            best = found[0]
            synced = parse_lrc(best.get("syncedLyrics"))
            # timing from a different edit of the song would drift
            if synced and (not track.duration or abs((best.get("duration") or 0) - track.duration) < 5):
                self.lyrics, self.synced = synced, True
            else:
                plain = [s.strip() for s in (best.get("plainLyrics") or "").splitlines() if s.strip()]
                self.lyrics, self.synced = [(0.0, s) for s in plain], False
        except Exception as exc:
            print("Lyrics:", exc)


# ============================================================ MEDIA PLAYER: MODULE
class Player(Module):
    """Cover on the left, track info or lyrics on the right."""
    id, title, weight = "player", "PLAYER", 2.2
    options = [
        opt("lyrics", "Lyrics", [(True, "On"), (False, "Off")]),
        opt("yandex_all", "Лайки в Яндекс", [(True, "Из всех плееров"), (False, "Только из Яндекса")]),
        opt("offset", "Lyrics offset", [(v, f"{v:+.1f} s") for v in (-1.0, -0.5, 0.0, 0.5, 1.0)], 0.0),
    ]

    def __init__(self, cfg):
        super().__init__(cfg)
        self.media = None
        self.likes = None
        self.volume = None
        self.message, self.message_time = None, 3
        self.hits = []
        self.cover_data, self.cover, self.scaled = None, None, None
        self.scroll = 0
        # smooth lyrics animation state
        self.ly_key, self.ly_rows = None, []
        self.ly_current, self.ly_pos, self.ly_speed = 0, None, 0.0
        self.ly_glow, self.ly_scaled = [], {}

    def start(self, demo):
        self.media = Media(demo)
        self.likes = Likes()
        self.volume = Volume()

    def report(self, text, seconds=3):
        self.message, self.message_time = text, seconds

    def action(self, name, value=None):
        track = self.media.track
        if name == "like":
            if track.title:
                self.likes.toggle(track, self.report, self.cfg["yandex_all"])
        elif name == "lyrics":
            self.cfg["lyrics"] = not self.cfg["lyrics"]
        elif name in ("volup", "voldown", "volume"):
            level = self.volume.get()
            if level is not None:
                self.volume.set(value if name == "volume" else level + (0.05 if name == "volup" else -0.05))
        else:
            self.media.send(name, value)

    def click(self, pos):
        for rect, name, value in self.hits:
            if rect.collidepoint(pos):
                if name in ("seek", "volume"):
                    part = clamp((pos[0] - value[0]) / max(1, value[1]), 0.0, 1.0)
                    self.action(name, part * (value[2] if name == "seek" else 1.0))
                else:
                    self.action(name)
                return True
        return False

    def wheel(self, direction):
        if self.cfg["lyrics"] and self.media.lyrics and not self.media.synced:
            self.scroll = int(clamp(self.scroll - direction, 0, len(self.media.lyrics) - 1))
        else:
            self.action("volup" if direction > 0 else "voldown")
        return None

    def icon(self, g, kind, c, s, color):
        x, y = c
        sc, line = g.screen, max(1, int(s * 0.22))

        def tri(left, d, h):
            pygame.draw.polygon(sc, color, [(left, y - h), (left + d, y), (left, y + h)])

        if kind == "play":
            tri(x - s * 0.7, s * 1.6, s)
        elif kind == "pause":
            for dx in (-0.65, 0.2):
                pygame.draw.rect(sc, color, (x + dx * s, y - s, s * 0.45, 2 * s))
        elif kind == "next":
            tri(x - s, s, s * 0.7)
            tri(x, s, s * 0.7)
        elif kind == "prev":
            tri(x + s, -s, s * 0.7)
            tri(x, -s, s * 0.7)
        elif kind == "loop":
            pygame.draw.lines(sc, color, False, [(x - s, y), (x - s, y - s * .6), (x + s * .6, y - s * .6)], line)
            pygame.draw.lines(sc, color, False, [(x + s, y), (x + s, y + s * .6), (x - s * .6, y + s * .6)], line)
            pygame.draw.polygon(sc, color, [(x + s * .5, y - s), (x + s, y - s * .6), (x + s * .5, y - s * .2)])
            pygame.draw.polygon(sc, color, [(x - s * .5, y + s), (x - s, y + s * .6), (x - s * .5, y + s * .2)])
        elif kind in ("like", "liked"):
            pts = []
            for i in range(32):
                a = i / 32 * math.tau
                hx = 16 * math.sin(a) ** 3
                hy = 13 * math.cos(a) - 5 * math.cos(2 * a) - 2 * math.cos(3 * a) - math.cos(4 * a)
                pts.append((x + hx * s / 16, y - hy * s / 16))
            pygame.draw.polygon(sc, color, pts, 0 if kind == "liked" else line)
        elif kind == "lyrics":
            for i, w in enumerate((2.0, 1.4, 1.8)):
                pygame.draw.rect(sc, color, (x - s, y + (i - 1) * s * .7 - line / 2, w * s, line))

    def button(self, g, kind, name, center, size, mouse, color):
        hit = pygame.Rect(0, 0, int(size * 3), int(size * 3))
        hit.center = center
        if mouse and hit.collidepoint(mouse):
            color = g.t["accent"]
        self.icon(g, kind, center, size, color)
        self.hits.append((hit, name, None))

    def wrap(self, g, text, font, width):
        lines, cur = [], ""
        for word in text.split():
            probe = f"{cur} {word}".strip()
            if cur and g.fonts[font].size(probe)[0] > width:
                lines.append(cur)
                cur = word
            else:
                cur = probe
        return lines + [cur] if cur else lines

    def fit(self, g, text, font, width):
        if g.fonts[font].size(text)[0] <= width:
            return text
        while len(text) > 1 and g.fonts[font].size(text + "…")[0] > width:
            text = text[:-1]
        return text + "…"

    def draw_cover(self, g, r, track):
        if track.cover != self.cover_data:
            self.cover_data, self.cover, self.scaled = track.cover, None, None
            try:
                if track.cover:
                    self.cover = pygame.image.load(io.BytesIO(track.cover))
            except pygame.error:
                pass
        pygame.draw.rect(g.screen, g.t["panel"], r)
        if self.cover is None:
            g.text("NO COVER", r.centerx, r.centery, g.t["dim"], "s", "mc")
            return
        if self.scaled is None or self.scaled.get_size() != r.size:
            w, h = self.cover.get_size()
            side = min(w, h)
            square = self.cover.subsurface(((w - side) // 2, (h - side) // 2, side, side))
            try:
                self.scaled = pygame.transform.smoothscale(square, r.size)
            except ValueError:
                self.scaled = pygame.transform.scale(square, r.size)
        g.screen.blit(self.scaled, r)

    def draw(self, g, rect, engine, dt, mouse):
        t = g.t
        self.hits = []
        if self.media is None:
            return
        track = self.media.track
        pad = g.px(10)
        top = rect.y + g.px(16)
        side = max(16, min(rect.bottom - pad - top, int(rect.w * 0.42)))
        cover = pygame.Rect(rect.x + pad, top + (rect.bottom - pad - top - side) // 2, side, side)
        self.draw_cover(g, cover, track)
        liked = bool(track.title) and self.likes.has(track)
        hovered = bool(mouse) and cover.collidepoint(mouse)
        if hovered:
            shade = pygame.Surface(cover.size)
            shade.fill(t["bg"])
            shade.set_alpha(200)
            g.screen.blit(shade, cover)
            s = max(3, min(g.px(9), side // 14))
            cx, cy = cover.centerx, cover.centery - side // 8
            self.button(g, "prev", "prev", (cx - side * .28, cy), s, mouse, t["text"])
            self.button(g, "pause" if track.playing else "play", "toggle", (cx, cy), s * 1.3, mouse, t["text"])
            self.button(g, "next", "next", (cx + side * .28, cy), s, mouse, t["text"])
            y = cover.centery + side // 4
            self.button(g, "loop", "loop", (cx - side * .28, y), s, mouse, t["accent"] if track.loop else t["dim"])
            self.button(g, "liked" if liked else "like", "like", (cx, y), s, mouse,
                        t["bad"] if liked else t["dim"])
            self.button(g, "lyrics", "lyrics", (cx + side * .28, y), s, mouse,
                        t["accent"] if self.cfg["lyrics"] else t["dim"])

        x = cover.right + g.px(16)
        w = rect.right - pad - x
        if w < g.px(70):
            return
        area = pygame.Rect(x, top, w, rect.bottom - pad - top)
        g.text(self.fit(g, track.source or "BLACKBONE", "s", w), x, area.y, t["dim"], "s")
        body = pygame.Rect(x, area.y + g.px(18), w, area.h - g.px(18))
        if self.cfg["lyrics"] and self.media.lyrics and track.title:
            self.draw_lyrics(g, body, track, dt)
            return
        title = track.title or self.media.error or "Нет воспроизведения"
        g.text(self.fit(g, title, "lg", w), x, body.y, t["text"], "lg")
        y = body.y + g.fonts["lg"].get_height()
        g.text(self.fit(g, track.artist, "ui", w), x, y, t["dim"], "ui")
        y += g.px(18)

        left = rect.bottom - pad - y
        level = self.volume.get()
        bar_y = y + int(left * 0.15)
        tw = g.fonts["xs"].size("00:00")[0] + g.px(8)
        known = track.duration > 0

        def clock(v):
            return f"{int(v) // 60}:{int(v) % 60:02d}" if known else "--:--"

        bar = pygame.Rect(x + tw, bar_y - g.px(2), max(10, w - 2 * tw), g.px(5))
        g.text(clock(track.now()), x, bar_y, t["dim"], "xs", "ml")
        g.text(clock(track.duration), x + w, bar_y, t["dim"], "xs", "mr")
        pygame.draw.rect(g.screen, t["grid"], bar)
        if known:
            pygame.draw.rect(g.screen, t["accent"], (bar.x, bar.y, int(bar.w * track.now() / track.duration), bar.h))
            self.hits.append((bar.inflate(0, g.px(10)), "seek", (bar.x, bar.w, track.duration)))

        cy = y + int(left * 0.52)
        s = max(3, min(g.px(10), left // 9))
        step = min(g.px(56), w // 4)
        mid = x + w // 2
        self.button(g, "prev", "prev", (mid - step, cy), s, mouse, t["dim"])
        self.button(g, "pause" if track.playing else "play", "toggle", (mid, cy), s * 1.25, mouse, t["text"])
        self.button(g, "next", "next", (mid + step, cy), s, mouse, t["dim"])
        self.button(g, "lyrics", "lyrics", (x + w - s * 1.5, cy), s, mouse, t["dim"])

        if level is not None:
            vy = y + int(left * 0.86)
            vol = pygame.Rect(x + g.px(34), vy - g.px(2), max(10, w - g.px(68)), g.px(5))
            g.text("-", x + g.px(14), vy, t["dim"], "b", "mc")
            g.text("+", x + w - g.px(14), vy, t["dim"], "b", "mc")
            pygame.draw.rect(g.screen, t["grid"], vol)
            pygame.draw.rect(g.screen, t["text"], (vol.x, vol.y, int(vol.w * level), vol.h))
            self.hits.append((vol.inflate(0, g.px(10)), "volume", (vol.x, vol.w)))

    def lyric_surface(self, g, text, font, color, scale):
        """A line of text at any size between small and big (cached)."""
        surf = g.render(text, font, color)
        size = (max(1, round(surf.get_width() * scale)), max(1, round(surf.get_height() * scale)))
        key = (text, font, tuple(color), size)
        out = self.ly_scaled.get(key)
        if out is None:
            if len(self.ly_scaled) > 600:
                self.ly_scaled.clear()
            out = self.ly_scaled[key] = pygame.transform.smoothscale(surf, size)
        return out

    def draw_lyrics(self, g, area, track, dt):
        t = g.t
        lines = self.media.lyrics
        font = "lg" if area.h > g.px(90) and area.w > g.px(240) else "b"
        big = g.fonts[font].get_height()
        small = min(1.0, g.fonts["ui"].get_height() / big)
        gap = g.px(4)

        # wrap once per song / size, so rows never reflow while moving
        key = (track.key, id(lines), font, g.fonts[font], area.w)
        if key != self.ly_key:
            self.ly_key = key
            self.ly_rows = [self.wrap(g, text, font, area.w) or [""] for _, text in lines]
            self.ly_current, self.ly_pos, self.ly_speed = 0, None, 0.0
            self.ly_glow = [0.0] * len(lines)
            self.ly_scaled.clear()

        if self.media.synced:
            now = track.now() + self.cfg["offset"]
            current = max(0, sum(1 for at, _ in lines if at <= now) - 1)
            # the reported position wobbles: do not jump back over a tiny step
            if current == self.ly_current - 1 and lines[self.ly_current][0] - now < 0.7:
                current = self.ly_current
        else:
            current = int(clamp(self.scroll, 0, len(lines) - 1))
        self.ly_current = current

        # emphasis (size and colour) fades from the old line to the new one
        ease = 1.0 - math.exp(-dt * 10.0)
        first = self.ly_pos is None
        for i, value in enumerate(self.ly_glow):
            goal = 1.0 if i == current else 0.0
            value = goal if first else value + (goal - value) * ease
            self.ly_glow[i] = goal if abs(goal - value) < 0.005 else value

        heights, tops, total = [], [], 0.0
        for rows, glow in zip(self.ly_rows, self.ly_glow):
            h = len(rows) * big * (small + (1.0 - small) * glow)
            tops.append(total)
            heights.append(h)
            total += h + gap

        # critically damped spring: soft start, soft stop, no overshoot
        goal = tops[current] + heights[current] / 2
        if first or abs(goal - self.ly_pos) > area.h * 1.5:  # new song or seek
            self.ly_pos, self.ly_speed = goal, 0.0
        else:
            omega = 11.0
            offset = self.ly_pos - goal
            pull = (self.ly_speed + omega * offset) * dt
            decay = math.exp(-omega * dt)
            self.ly_speed = (self.ly_speed - omega * pull) * decay
            self.ly_pos = goal + (offset + pull) * decay

        old = g.screen.get_clip()
        g.screen.set_clip(area.clip(old))
        shift = area.y + area.h * 0.45 - self.ly_pos
        active = t["accent"] if self.media.synced else t["text"]
        fade = max(1.0, big * 1.2)
        for i, rows in enumerate(self.ly_rows):
            y = shift + tops[i]
            if y > area.bottom or y + heights[i] < area.y:
                continue
            glow = self.ly_glow[i]
            scale = small + (1.0 - small) * glow
            base = t["dim"] if i > current else mix(t["bg"], t["dim"], 0.65)
            for row in rows:
                h = big * scale
                # rows melt away at the edges instead of being cut off
                edge = clamp(min(y + h - area.y, area.bottom - y) / fade, 0.0, 1.0)
                for color, strength in ((base, 1.0 - glow), (active, glow)):
                    if strength > 0.0 and edge > 0.0:
                        surf = self.lyric_surface(g, row, font, color, scale)
                        surf.set_alpha(int(255 * edge * min(1.0, strength * 1.3)))
                        g.screen.blit(surf, (area.x, round(y)))
                y += h
        g.screen.set_clip(old)
        self.hits.append((area, "lyrics", None))


MODULES = [Waveform, Spectrogram, Spectrum, Oscilloscope, Stereometer, LoudnessModule, ToneModule, VUMeter, Cube,
           Player]

# action id, menu label, default key (pygame key name of the physical key)
BINDS = [
    ("pause", "Freeze", "space"), ("reset", "Reset meters", "r"), ("theme", "Theme", "t"),
    ("layout", "Layout", "l"), ("menu", "Menu", "m"), ("help", "Help", "f1"), ("shot", "Screenshot", "p"),
    ("reference", "Spectrum ref", "a"), ("dock_top", "Dock top", "up"), ("dock_bottom", "Dock bottom", "down"),
    ("quit", "Quit", "q"),
    ("pl_toggle", "Play / pause", "k"), ("pl_prev", "Previous", "j"), ("pl_next", "Next", ";"),
    ("pl_back", "Seek -5 s", ","), ("pl_forward", "Seek +5 s", "."), ("pl_loop", "Loop track", "o"),
    ("pl_like", "Like", "f"), ("pl_lyrics", "Lyrics", "y"), ("pl_volup", "Volume +", "="),
    ("pl_voldown", "Volume -", "-"),
] + [(f"mod_{m.id}", f"Show {m.title}", str((i + 1) % 10)) for i, m in enumerate(MODULES)]


def scancode_names():
    """Physical keys, so binds work in any keyboard layout."""
    names = {c: "KSCAN_" + c.upper() for c in "abcdefghijklmnopqrstuvwxyz0123456789"}
    names.update({f"f{i}": f"KSCAN_F{i}" for i in range(1, 13)})
    names.update({"space": "KSCAN_SPACE", "up": "KSCAN_UP", "down": "KSCAN_DOWN", "left": "KSCAN_LEFT",
                  "right": "KSCAN_RIGHT", ";": "KSCAN_SEMICOLON", ",": "KSCAN_COMMA", ".": "KSCAN_PERIOD",
                  "=": "KSCAN_EQUALS", "-": "KSCAN_MINUS", "/": "KSCAN_SLASH", "'": "KSCAN_APOSTROPHE",
                  "[": "KSCAN_LEFTBRACKET", "]": "KSCAN_RIGHTBRACKET", "insert": "KSCAN_INSERT",
                  "delete": "KSCAN_DELETE", "home": "KSCAN_HOME", "end": "KSCAN_END",
                  "pageup": "KSCAN_PAGEUP", "pagedown": "KSCAN_PAGEDOWN"})
    return {name: getattr(pygame, attr) for name, attr in names.items()}



# ============================================================ CONFIG
def default_config():
    return {
        "theme": "violet", "layout": "auto", "motion": "smooth", "fps": 60, "topmost": True, "opacity": 1.0, "scale": None,
        "device": None, "window": None, "global_keys": "ctrl+alt",
        "order": [m.id for m in MODULES],
        "visible": {m.id: m.id not in ("vu", "cube") for m in MODULES},
        "weights": {m.id: m.weight for m in MODULES},
        "modules": {m.id: {} for m in MODULES},
        "binds": {a: k for a, _, k in BINDS},
    }


def load_config(path=CONFIG_PATH):
    cfg = default_config()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return cfg
    if not isinstance(data, dict):
        return cfg
    if data.get("theme") in THEMES:
        cfg["theme"] = data["theme"]
    for key, allowed in (("layout", ("auto", "row", "grid2", "grid3")), ("motion", ("smooth", "fast", "off")),
                         ("fps", (30, 60, 90, 120)),
                         ("opacity", (1.0, 0.9, 0.75, 0.6)), ("scale", (None, 1.0, 1.25, 1.5, 2.0)),
                         ("topmost", (True, False)), ("global_keys", ("off", "ctrl+alt", "ctrl+shift", "alt+shift"))):
        if key in data and data[key] in allowed:
            cfg[key] = data[key]
    if isinstance(data.get("device"), str):
        cfg["device"] = data["device"]
    win = data.get("window")
    if isinstance(win, list) and len(win) == 4 and all(isinstance(v, int) for v in win):
        cfg["window"] = win
    if isinstance(data.get("order"), list):
        known = [i for i in data["order"] if i in cfg["visible"]]
        cfg["order"] = list(dict.fromkeys(known + cfg["order"]))
    for section in ("visible", "weights", "modules", "binds"):
        if isinstance(data.get(section), dict):
            for k, v in data[section].items():
                if k in cfg[section] and isinstance(v, type(cfg[section][k])):
                    cfg[section][k] = v
    cfg["weights"] = {k: clamp(float(v), 0.1, 10.0) for k, v in cfg["weights"].items()}
    return cfg


def save_config(config, path=CONFIG_PATH):
    try:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        print("Could not save settings:", exc)


# ============================================================ WINDOW (Windows API)
class WinAPI:
    def __init__(self):
        self.ok = False
        if not IS_WINDOWS:
            return
        from ctypes import wintypes
        self.wt = wintypes
        u = ctypes.windll.user32
        u.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                   ctypes.c_int, ctypes.c_int, wintypes.UINT]
        u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        u.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
        u.SetLayeredWindowAttributes.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_ubyte, wintypes.DWORD]
        u.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        u.MonitorFromWindow.restype = wintypes.HANDLE

        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                        ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]
        self.MONITORINFO = MONITORINFO
        u.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MONITORINFO)]
        self.u = u
        self.ok = True

    @staticmethod
    def dpi_aware():
        if IS_WINDOWS:
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(2)
            except Exception:
                pass

    def system_scale(self):
        if self.ok:
            try:
                return min((1.0, 1.25, 1.5, 2.0), key=lambda s: abs(s - self.u.GetDpiForSystem() / 96))
            except Exception:
                pass
        return 1.0

    def hwnd(self):
        return pygame.display.get_wm_info().get("window")

    def rect(self):
        r = self.wt.RECT()
        self.u.GetWindowRect(self.hwnd(), ctypes.byref(r))
        return r.left, r.top, r.right - r.left, r.bottom - r.top

    def cursor(self):
        p = self.wt.POINT()
        self.u.GetCursorPos(ctypes.byref(p))
        return p.x, p.y

    def move(self, x, y):
        self.u.SetWindowPos(self.hwnd(), None, int(x), int(y), 0, 0, 0x0001 | 0x0004 | 0x0010)

    def topmost(self, on):
        if self.ok:
            self.u.SetWindowPos(self.hwnd(), self.wt.HWND(-1 if on else -2), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)

    def opacity(self, value):
        if self.ok:
            h = self.hwnd()
            style = self.u.GetWindowLongW(h, -20)
            if value >= 1.0 and not style & 0x80000:
                return
            self.u.SetWindowLongW(h, -20, style | 0x80000)
            self.u.SetLayeredWindowAttributes(h, 0, int(value * 255), 0x2)

    def work_area(self):
        info = self.MONITORINFO()
        info.cbSize = ctypes.sizeof(info)
        mon = self.u.MonitorFromWindow(self.hwnd(), 2)
        self.u.GetMonitorInfoW(mon, ctypes.byref(info))
        r = info.rcWork
        return r.left, r.top, r.right, r.bottom

    def on_screen(self, x, y, w, h):
        if not self.ok:
            return True
        pt = self.wt.POINT(int(x + w // 2), int(y + 10))
        self.u.MonitorFromPoint.argtypes = [self.wt.POINT, self.wt.DWORD]
        self.u.MonitorFromPoint.restype = self.wt.HANDLE
        return bool(self.u.MonitorFromPoint(pt, 0))


# ============================================================ GLOBAL HOTKEYS
GLOBAL_MODS = {"off": "Off", "ctrl+alt": "Ctrl+Alt", "ctrl+shift": "Ctrl+Shift", "alt+shift": "Alt+Shift"}
MOD_BITS = {"alt": 0x1, "ctrl": 0x2, "shift": 0x4}
VK_CODES = {**{c: ord(c.upper()) for c in "abcdefghijklmnopqrstuvwxyz0123456789"},
            **{f"f{i}": 0x6F + i for i in range(1, 13)},
            "space": 0x20, "pageup": 0x21, "pagedown": 0x22, "end": 0x23, "home": 0x24, "left": 0x25,
            "up": 0x26, "right": 0x27, "down": 0x28, "insert": 0x2D, "delete": 0x2E, ";": 0xBA, "=": 0xBB,
            ",": 0xBC, "-": 0xBD, ".": 0xBE, "/": 0xBF, "[": 0xDB, "]": 0xDD, "'": 0xDE}


class GlobalKeys:
    """Player binds that work while a game has focus.

    Uses the standard RegisterHotKey call: no keyboard hook, nothing touches the game."""

    def __init__(self):
        self.actions, self.errors = queue.Queue(), queue.Queue()
        self.spec, self.thread, self.stop = None, None, None

    def update(self, mods, binds):
        """Cheap to call every frame; re-registers only when something changed."""
        keys = tuple((a, k) for a, k in binds.items() if a.startswith("pl_") and k in VK_CODES)
        spec = (mods, keys)
        if spec == self.spec or not IS_WINDOWS:
            return
        self.close()
        self.spec = spec
        if mods != "off":
            self.stop = threading.Event()
            self.thread = threading.Thread(target=self._run, args=(mods, keys, self.stop), daemon=True)
            self.thread.start()

    def _run(self, mods, keys, stop):
        from ctypes import wintypes
        u = ctypes.WinDLL("user32")
        flags = 0x4000  # MOD_NOREPEAT
        for name in mods.split("+"):
            flags |= MOD_BITS[name]
        registered, busy = {}, []
        for number, (action, key) in enumerate(keys, 1):
            if u.RegisterHotKey(None, number, flags, VK_CODES[key]):
                registered[number] = action
            else:
                busy.append(key.upper())
        if busy:
            self.errors.put(f"{GLOBAL_MODS[mods]}: заняты другой программой: {' '.join(busy)}")
        msg = wintypes.MSG()
        try:
            while not stop.is_set():
                while u.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                    if msg.message == 0x0312 and msg.wParam in registered:  # WM_HOTKEY
                        self.actions.put(registered[msg.wParam])
                stop.wait(0.02)
        finally:
            for number in registered:
                u.UnregisterHotKey(None, number)

    def close(self):
        if self.thread:
            self.stop.set()
            self.thread.join(1.0)
            self.thread = None


# ============================================================ APPLICATION
TABS = ["VIEW", "AUDIO", "WINDOW", "MODULES", "KEYS", "HELP"]
HELP = [
    ("Right click", "module settings"), ("M", "Blackbone menu"), ("Wheel", "speed, slope, gain..."),
    ("Divider", "drag to resize"), ("Title", "drag to reorder"), ("Double click", "maximize module"),
    ("Window edge", "drag to resize"), ("Background", "drag the window"), ("Space", "freeze"),
    ("R", "reset meters"), ("1 - 9, 0", "toggle modules"), ("A", "spectrum reference"),
    ("T / L", "theme / layout"), ("P", "screenshot"), ("Up / Down", "dock window"), ("Esc / Q", "back / quit"),
    ("J K ;", "prev / play / next"), (", .", "seek 5 s"), ("O / F / Y", "loop / like / lyrics"), ("= / -", "volume"),
    ("Menu: KEYS", "change binds"),
]
LAYOUT_NAMES = {"auto": "Auto", "row": "Single row", "grid2": "2 rows", "grid3": "3 rows"}
MOTION = {"smooth": 1.0, "fast": 0.5, "off": 0.0}
LOGO = "BLACKBONE"


def ease(t):
    t = clamp(t, 0.0, 1.0)
    return 1 - (1 - t) ** 3


class App:
    def __init__(self, demo=False, config_path=CONFIG_PATH):
        self.config_path = config_path
        self.win = WinAPI()
        self.win.dpi_aware()
        pygame.init()
        self.cfg = load_config(config_path)
        self.scale = self.cfg["scale"] or self.win.system_scale()
        saved = self.cfg["window"]
        size = (saved[2], saved[3]) if saved else (self._desktop_width(), int(260 * self.scale))
        self.size = (max(320, size[0]), max(80, size[1]))
        self.screen = pygame.display.set_mode(self.size, pygame.NOFRAME)
        pygame.display.set_caption("BLACKBONE")
        if self.win.ok:
            x, y = (saved[0], saved[1]) if saved else (0, 0)
            if not self.win.on_screen(x, y, *self.size):
                x, y = 0, 0
            self.win.move(x, y)
        self.apply_window_flags()
        self.gfx = Gfx(self.screen, THEMES[self.cfg["theme"]], self.scale)
        self.audio = AudioManager(demo, self.cfg["device"])
        self.engine = Engine(self.audio.source.rate)
        self.modules = {m.id: m(self.cfg["modules"][m.id]) for m in MODULES}
        self.modules["player"].start(demo)
        self.scancodes = scancode_names()
        self.hotkeys = GlobalKeys()
        self.waiting_bind = None
        self.running = True
        self.paused = False
        self.focus = None
        self.drag = None
        self.rects, self.targets, self.view = {}, {}, {}
        self.view_size = None
        self.top_module = None
        self.dividers = []
        # menu
        self.panel = None
        self.shown_panel = None
        self.tab = 0
        self.tab_dir = 1
        self.panel_t = 0.0
        self.tab_t = 1.0
        self.chips, self.tab_rects, self.close_rect = [], [], None
        self.anim = {}
        # effects
        self.clock_t = 0.0
        self.splash = 0.0 if self.motion() else None
        self.fade = None
        self.toolbar_a = 0.0
        self.pause_a = 0.0
        self.buttons = []
        self.toast_text, self.toast_age, self.toast_life = "", 0.0, 0.0
        self.last_audio = time.perf_counter()
        self.last_check = 0.0
        self.last_click = (0.0, None)
        self.errors = set()
        self.cursor_kind = None
        self.toast("F1 help  |  Right click: module settings  |  M: menu", 5)
        if self.audio.error:
            self.toast(f"Audio unavailable ({self.audio.error}). Demo signal is on", 8)

    def _desktop_width(self):
        try:
            return pygame.display.get_desktop_sizes()[0][0]
        except Exception:
            return 1366

    def motion(self):
        return MOTION[self.cfg["motion"]]

    def advance(self, value, target, dt, duration):
        """Linear progress toward target; duration is scaled by the motion setting."""
        duration *= self.motion()
        if duration <= 0:
            return target
        step = dt / duration
        return min(target, value + step) if target > value else max(target, value - step)

    def follow(self, key, target, dt, tau=0.06):
        """Exponential smoothing of a named UI value."""
        value = self.anim.get(key, target)
        k = 1.0 if not self.motion() else 1 - math.exp(-dt / (tau * self.motion()))
        value += (target - value) * k
        self.anim[key] = value
        return value

    def apply_window_flags(self):
        self.win.topmost(self.cfg["topmost"])
        self.win.opacity(self.cfg["opacity"])

    def save(self):
        if self.win.ok:
            r = self.win.rect()
            if r[0] > -10000:
                self.cfg["window"] = [r[0], r[1], self.size[0], self.size[1]]
        else:
            self.cfg["window"] = [0, 0, self.size[0], self.size[1]]
        save_config(self.cfg, self.config_path)

    def toast(self, text, seconds=1.6):
        self.toast_text, self.toast_age, self.toast_life = text, 0.0, seconds

    def resize(self, w, h):
        w, h = max(320, int(w)), max(80, int(h))
        if (w, h) != self.size:
            self.size = (w, h)
            self.screen = self.gfx.screen = pygame.display.set_mode(self.size, pygame.NOFRAME)
            self.fade = None
            self.apply_window_flags()

    def crossfade(self):
        """Remember the current frame and dissolve it over the next ones."""
        if self.motion():
            self.fade = [self.screen.copy(), 0.0]

    # ---------------------------------------------------- actions
    def reset_meters(self):
        self.engine.loud.reset()
        for m in self.modules.values():
            m.reset()
        self.toast("Meters reset")

    def toggle_pause(self):
        self.paused = not self.paused

    def toggle_module(self, mid):
        vis = self.cfg["visible"]
        if vis[mid] and sum(vis.values()) == 1:
            self.toast("At least one module is required")
            return
        vis[mid] = not vis[mid]
        if vis[mid]:
            self.modules[mid].reset()
        self.focus = None
        self.toast(f"{self.modules[mid].title}: {'on' if vis[mid] else 'off'}")
        self.save()

    def cycle(self, key, values, step=1):
        cur = self.cfg[key]
        self.cfg[key] = values[(values.index(cur) + step) % len(values)] if cur in values else values[0]
        self.save()
        return self.cfg[key]

    def set_theme(self, step=1):
        self.crossfade()
        name = self.cycle("theme", list(THEMES), step)
        self.gfx.t = THEMES[name]
        self.gfx.cache.clear()
        self.modules["stereo"].clear()
        self.toast(f"Theme: {THEMES[name]['name']}")

    def set_layout(self, step=1):
        name = self.cycle("layout", list(LAYOUT_NAMES), step)
        self.toast(f"Layout: {LAYOUT_NAMES[name]}")

    def set_device(self, step=1):
        values = [o[0] for o in self.audio.options()]
        cur = self.cfg["device"] if self.cfg["device"] in values else None
        name = values[(values.index(cur) + step) % len(values)]
        self.cfg["device"] = name
        if name is None:
            self.audio.refresh(None)
        else:
            self.audio.open(name)
        self.sync_rate()
        self.toast(self.audio.error or f"Source: {self.audio.source.name}", 3)
        self.save()

    def refresh_devices(self, step=1):
        self.audio.refresh(self.cfg["device"])
        self.sync_rate()
        self.toast(self.audio.error or "Device list updated")

    def sync_rate(self):
        if self.audio.source.rate != self.engine.rate:
            self.engine.set_rate(self.audio.source.rate)
        for m in self.modules.values():
            m.reset()

    def dock(self, where):
        if not self.win.ok:
            self.toast("Docking works on Windows only")
            return
        left, top, right, bottom = self.win.work_area()
        self.resize(right - left, self.size[1])
        self.win.move(left, top if where == "top" else bottom - self.size[1])
        self.save()

    def screenshot(self):
        try:
            SHOTS_DIR.mkdir(exist_ok=True)
            path = SHOTS_DIR / time.strftime("blackbone_%Y%m%d_%H%M%S.png")
            pygame.image.save(self.screen, str(path))
            self.toast(f"Saved: {path.name}", 3)
        except Exception as exc:
            self.toast(f"Could not save: {exc}", 3)

    def clean_screenshot(self):
        self.panel = self.shown_panel = None
        self.panel_t, self.fade, self.toast_life = 0.0, None, 0.0
        self.draw(0.0)
        self.screenshot()

    # ---------------------------------------------------- layout
    def layout(self):
        W, H = self.size
        ids = [i for i in self.cfg["order"] if self.cfg["visible"][i]]
        mode = self.cfg["layout"]
        if mode == "auto":
            rows = 1 if H < 380 * self.scale else (2 if H < 620 * self.scale else 3)
        else:
            rows = {"row": 1, "grid2": 2, "grid3": 3}[mode]
        rows = min(rows, len(ids))
        self.targets, self.dividers = {}, []
        start = 0
        for r in range(rows):
            count = (len(ids) - start + (rows - r) - 1) // (rows - r)
            row = ids[start:start + count]
            start += count
            y0, y1 = r * H // rows, (r + 1) * H // rows
            total = sum(self.cfg["weights"][i] for i in row)
            acc = 0.0
            for k, mid in enumerate(row):
                x0 = int(round(acc / total * W))
                acc += self.cfg["weights"][mid]
                x1 = int(round(acc / total * W))
                self.targets[mid] = pygame.Rect(x0, y0, x1 - x0, y1 - y0)
                if k < len(row) - 1:
                    self.dividers.append((pygame.Rect(x1 - 4, y0, 8, y1 - y0), mid, row[k + 1], total / W))
        if self.focus:
            full = pygame.Rect(0, 0, W, H)
            self.targets[self.focus] = full
            self.rects = {self.focus: full}
            self.dividers = []
            self.top_module = self.focus
        else:
            self.rects = dict(self.targets)

    def animate_layout(self, dt):
        """Moves the drawn rectangles toward the target layout."""
        snap = (not self.motion() or self.view_size != self.size or not self.view
                or (self.drag is not None and self.drag[0] in ("divider", "resize")))
        self.view_size = self.size
        k = 1.0 if snap else 1 - math.exp(-dt / (0.075 * self.motion()))
        for mid in list(self.view):
            if mid not in self.targets:
                del self.view[mid]
        for mid, r in self.targets.items():
            goal = [r.x, r.y, r.w, r.h]
            cur = self.view.get(mid)
            if cur is None:
                cur = goal if snap else [r.x + r.w / 2, r.y, 0.0, r.h]
            cur = [c + (g - c) * k for c, g in zip(cur, goal)]
            if all(abs(g - c) < 0.7 for c, g in zip(cur, goal)):
                cur = [float(g) for g in goal]
            self.view[mid] = cur

    def module_at(self, pos):
        return next((i for i, r in self.rects.items() if r.collidepoint(pos)), None)

    def header_rect(self, mid):
        r = self.rects[mid]
        title = self.modules[mid].title
        return pygame.Rect(r.x + 3, r.y + 2, self.gfx.fonts["xs"].size(title)[0] + 8, self.gfx.px(13))

    def edge_at(self, pos):
        x, y = pos
        W, H = self.size
        m = 5
        return ("l" if x < m else "r" if x >= W - m else "") + ("t" if y < m else "b" if y >= H - m else "")

    # ---------------------------------------------------- menu
    def open_panel(self, panel, tab=None):
        if self.panel is None:
            self.panel_t = 0.0 if self.shown_panel is None else self.panel_t
        if panel != self.shown_panel or (tab is not None and tab != self.tab):
            self.tab_t = 0.0
            self.tab_dir = 1
        if tab is not None:
            self.tab = tab
        self.panel = self.shown_panel = panel
        self.chips, self.tab_rects, self.close_rect = [], [], None

    def close_panel(self):
        self.panel = None
        self.waiting_bind = None

    def set_tab(self, index):
        self.waiting_bind = None
        index %= len(TABS)
        if index != self.tab:
            self.tab_dir = 1 if index > self.tab else -1
            self.tab = index
            self.tab_t = 0.0
            self.chips = []

    def panel_items(self, panel=None):
        """Cards of the current page: dicts with label, value, action(step) and optional on/off state."""
        panel = panel or self.panel or self.shown_panel
        items = []

        def add(label, value, fn, state=None):
            items.append(dict(label=label, value=value, fn=fn, state=state))

        if panel == "main":
            tab = TABS[self.tab]
            if tab == "VIEW":
                add("Theme", self.gfx.t["name"], self.set_theme)
                add("Layout", LAYOUT_NAMES[self.cfg["layout"]], self.set_layout)
                add("UI scale", f"{int(self.scale * 100)}%", self.set_scale)
                add("Frame rate", f"{self.cfg['fps']} FPS", lambda s: self.cycle("fps", [30, 60, 90, 120], s))
                add("Transitions", self.cfg["motion"].title(), lambda s: self.cycle("motion", list(MOTION), s))
                add("Reset layout", "Default", lambda s: self.reset_layout())
            elif tab == "AUDIO":
                add("Source", self.audio.source.name, self.set_device)
                add("Devices", "Refresh list", self.refresh_devices)
                add("Freeze", "On" if self.paused else "Off", lambda s: self.toggle_pause(), self.paused)
                add("Meters", "Reset (R)", lambda s: self.reset_meters())
            elif tab == "WINDOW":
                top = self.cfg["topmost"]
                add("Always on top", "On" if top else "Off",
                    lambda s: (self.cycle("topmost", [True, False], s), self.apply_window_flags()), top)
                add("Transparency", f"{int((1 - self.cfg['opacity']) * 100 + 0.5)}%",
                    lambda s: (self.cycle("opacity", [1.0, 0.9, 0.75, 0.6], s), self.apply_window_flags()))
                add("Dock", "Top edge", lambda s: self.dock("top"))
                add("Dock", "Bottom edge", lambda s: self.dock("bottom"))
                add("Screenshot", "Save PNG (P)", lambda s: self.clean_screenshot())
                add("Blackbone", "Quit", lambda s: setattr(self, "running", False))
            elif tab == "MODULES":
                for i, cls in enumerate(MODULES):
                    on = self.cfg["visible"][cls.id]
                    add(f"Key {self.cfg['binds']['mod_' + cls.id].upper()}", cls.title, lambda s, m=cls.id: self.toggle_module(m), on)
            elif tab == "KEYS":
                add("Плеер поверх игры", GLOBAL_MODS[self.cfg["global_keys"]],
                    lambda s: self.cycle("global_keys", list(GLOBAL_MODS), s))
                for action, label, _ in BINDS:
                    key = self.cfg["binds"][action].upper() or "-"
                    value = "press a key..." if self.waiting_bind == action else key
                    add(label, value, lambda s, a=action: setattr(self, "waiting_bind", a))
        elif panel:
            mod = self.modules[panel]
            if isinstance(mod, Player):
                if mod.likes.yandex_connected():
                    add("Яндекс Музыка", "Отключить", lambda s, m=mod: m.likes.yandex_disconnect(m.report))
                else:
                    add("Яндекс Музыка", "Подключить", lambda s, m=mod: m.likes.yandex_connect(m.report))
            for key, label, choices, _ in mod.options:
                names = dict(choices)

                def change(step, k=key, ch=choices, m=mod):
                    values = [c[0] for c in ch]
                    m.cfg[k] = values[(values.index(m.cfg[k]) + step) % len(values)]
                    self.save()

                state = mod.cfg[key] if isinstance(mod.cfg[key], bool) and names[True] == "On" else None
                add(label, names[mod.cfg[key]], change, state)
            if isinstance(mod, Spectrum):
                add("Reference", "Clear" if mod.reference is not None else "Capture (A)",
                    lambda s: self.toast(mod.capture_reference()))
            if isinstance(mod, (LoudnessModule, ToneModule)):
                add("Meters", "Reset (R)", lambda s: self.reset_meters())
            add("Module", "Hide", lambda s, m=mod.id: (self.toggle_module(m), self.close_panel()))
            add("Blackbone", "Main menu", lambda s: self.open_panel("main"))
        return items

    def set_scale(self, step=1):
        values = [1.0, 1.25, 1.5, 2.0]
        i = values.index(self.scale) if self.scale in values else 0
        self.crossfade()
        self.scale = self.cfg["scale"] = values[(i + step) % len(values)]
        self.gfx.set_scale(self.scale)
        self.save()

    def reset_layout(self):
        d = default_config()
        for key in ("order", "visible", "weights"):
            self.cfg[key] = d[key]
        self.focus = None
        self.save()

    def fit(self, text, font, width):
        f = self.gfx.fonts[font]
        if f.size(text)[0] <= width:
            return text
        while len(text) > 1 and f.size(text + "…")[0] > width:
            text = text[:-1]
        return text + "…"

    def draw_logo(self, x, y, font, reveal=1.0):
        """The wordmark with a gradient and a light sweep. Returns its rectangle."""
        g, t = self.gfx, self.gfx.t
        tracking = max(1, g.fonts[font].get_height() // 9)
        sweep = (self.clock_t * 0.45) % 1.8 - 0.4
        cx, height = x, g.fonts[font].get_height()
        for i, letter in enumerate(LOGO):
            u = i / (len(LOGO) - 1)
            color = mix(t["text"], t["accent"], u * 0.95)
            glow = max(0.0, 1 - abs(u - sweep) * 4) if self.motion() else 0.0
            color = mix(color, t["accent2"], round(glow * 12) / 12)
            appear = ease(reveal * 1.9 - u * 0.9)
            color = mix(t["bg"], color, round(appear * 24) / 24)
            surf = g.render(letter, font, color)
            if appear > 0:
                g.screen.blit(surf, (int(cx), int(y + (1 - appear) * height * 0.35)))
            cx += g.fonts[font].size(letter)[0] + tracking
        return pygame.Rect(x, y, int(cx - x - tracking), height)

    def draw_panel(self, dt):
        g, t = self.gfx, self.gfx.t
        W, H = self.size
        e = ease(self.panel_t)
        base = self.screen.copy() if e < 1 else None
        shade = pygame.Surface(self.size)
        shade.fill(t["bg"])
        shade.set_alpha(237)
        self.screen.blit(shade, (0, 0))
        pad = g.px(10)
        compact = H < g.px(200)
        slide = int((1 - e) * g.px(18))
        logo = self.draw_logo(pad + 2, g.px(4) + slide, "logo_s" if compact else "logo", self.panel_t * 1.2)
        # close button
        close = pygame.Rect(W - g.px(30), g.px(5), g.px(24), g.px(20))
        mouse = pygame.mouse.get_pos()
        hot = self.follow("close", float(close.collidepoint(mouse)), dt)
        pygame.draw.rect(self.screen, mix(t["panel"], t["bad"], hot), close, border_radius=4)
        self.draw_icon("close", close, t["text"])
        self.close_rect = close
        # tabs or module name
        self.tab_rects = []
        if compact:
            tx, ty = logo.right + g.px(22), logo.y + max(0, (logo.h - g.px(20)) // 2)
        else:
            tx, ty = pad, logo.bottom + g.px(4)
        tab_h = g.px(22 if not compact else 20)
        if self.shown_panel == "main":
            x = tx
            for i, name in enumerate(TABS):
                w = g.fonts["ui"].size(name)[0] + g.px(20)
                r = pygame.Rect(x, ty, w, tab_h)
                hover = self.follow(("tab", i), float(r.collidepoint(mouse) or i == self.tab), dt)
                g.text(name, r.centerx, r.centery, mix(t["dim"], t["text"], hover), "ui", "mc")
                if i == self.tab:
                    ux = self.follow("under_x", r.x + g.px(6), dt)
                    uw = self.follow("under_w", r.w - g.px(12), dt)
                    pygame.draw.rect(self.screen, t["accent"], (int(ux), r.bottom - g.px(2), int(uw), g.px(2)))
                self.tab_rects.append((r, i))
                x += w + g.px(2)
        else:
            title = self.modules[self.shown_panel].title
            g.text(f"/  {title}", tx, ty + tab_h // 2, t["accent"], "b", "ml")
        top = (logo.bottom + g.px(6)) if compact else (ty + tab_h + g.px(10))
        area = pygame.Rect(pad, top, W - 2 * pad, max(10, H - top - g.px(5)))
        before = self.screen.copy() if self.tab_t < 1 else None
        self.chips = []
        if self.shown_panel == "main" and TABS[self.tab] == "HELP":
            self.draw_help(area)
        else:
            self.draw_cards(area, dt)
        if before is not None:
            after = self.screen.copy()
            self.screen.blit(before, (0, 0))
            after.set_alpha(int(255 * ease(self.tab_t)))
            self.screen.blit(after, (0, 0))
        if base is not None:
            after = self.screen.copy()
            self.screen.blit(base, (0, 0))
            after.set_alpha(int(255 * e))
            self.screen.blit(after, (0, 0))

    def stagger(self, index):
        """Offset of the n-th card while a page slides in."""
        k = ease(self.tab_t * 1.6 - index * 0.06)
        j = ease(self.panel_t * 1.5 - index * 0.04)
        return int((1 - k) * self.gfx.px(34) * self.tab_dir), int((1 - j) * self.gfx.px(16))

    def draw_cards(self, area, dt):
        g, t = self.gfx, self.gfx.t
        items = self.panel_items(self.shown_panel)
        n = len(items)
        gap = g.px(5)
        card_h = g.px(40)
        dense = self.shown_panel == "main" and TABS[self.tab] == "KEYS"
        max_cols = max(1, area.w // g.px(96 if dense else 140))
        rows_fit = max(1, (area.h + gap) // (card_h + gap))
        cols = math.ceil(n / rows_fit)
        if cols > max_cols:
            card_h = g.px(22)
            rows_fit = max(1, (area.h + gap) // (card_h + gap))
            cols = math.ceil(n / rows_fit)
        cols = int(clamp(max(cols, min(n, 4)), 1, max_cols))
        rows = math.ceil(n / cols)
        card_h = max(g.px(13), min(card_h, (area.h + gap) // rows - gap))
        cw = min(g.px(236), (area.w + gap) // cols - gap)
        mouse = pygame.mouse.get_pos()
        for i, item in enumerate(items):
            dx, dy = self.stagger(i)
            slot = pygame.Rect(area.x + (i % cols) * (cw + gap), area.y + (i // cols) * (card_h + gap), cw, card_h)
            card = pygame.Rect(slot.x + dx, slot.y + dy, slot.w, slot.h)
            key = ("card", self.shown_panel, self.tab, i)
            hover = self.follow(key, float(slot.collidepoint(mouse)), dt)
            pygame.draw.rect(self.screen, mix(t["panel"], t["accent"], hover * 0.28), card, border_radius=6)
            if hover > 0.03:
                bar = int((card.h - g.px(10)) * hover)
                pygame.draw.rect(self.screen, t["accent"], (card.x, card.centery - bar // 2, g.px(3), bar),
                                 border_radius=2)
            state = item["state"]
            room = card.w - g.px(18) - (g.px(38) if state is not None else 0)
            tx = card.x + g.px(10)
            value_color = t["dim"] if state is False else t["text"]
            if card.h >= g.px(32):
                g.text(self.fit(item["label"].upper(), "xs", room), tx, card.centery - g.px(1), t["dim"], "xs", "bl")
                g.text(self.fit(item["value"], "ui", room), tx, card.centery, value_color, "ui", "tl")
            else:
                label = item["value"] if state is not None else f"{item['label']}: {item['value']}"
                g.text(self.fit(label, "ui", room), tx, card.centery, value_color, "ui", "ml")
            if state is not None:
                on = self.follow(("switch",) + key[1:], float(state), dt, 0.07)
                pw, ph = g.px(28), min(g.px(14), card.h - 4)
                pill = pygame.Rect(card.right - pw - g.px(8), card.centery - ph // 2, pw, ph)
                pygame.draw.rect(self.screen, mix(t["grid"], t["accent"], on), pill, border_radius=ph // 2)
                knob = pill.x + ph // 2 + on * (pw - ph)
                pygame.draw.circle(self.screen, mix(t["dim"], (255, 255, 255), on),
                                   (int(knob), pill.centery), max(2, ph // 2 - 2))
            self.chips.append((slot, item["fn"]))

    def draw_help(self, area):
        g, t = self.gfx, self.gfx.t
        row = g.px(17)
        rows = max(1, area.h // row)
        cols = math.ceil(len(HELP) / rows)
        cols = int(clamp(max(cols, 4), 1, max(1, area.w // g.px(190))))
        rows = math.ceil(len(HELP) / cols)
        row = max(g.px(11), min(g.px(20), area.h // rows))
        cw = min(g.px(300), area.w // cols)
        for i, (key, text) in enumerate(HELP):
            dx, dy = self.stagger(i // rows)
            x, y = area.x + (i // rows) * cw + dx, area.y + (i % rows) * row + dy
            g.text(key, x + 2, y, t["accent"], "ui")
            g.text(text, x + g.px(86), y, t["text"], "ui")

    def draw_icon(self, kind, r, color):
        s, cx, cy = self.gfx.px(4), r.centerx, r.centery
        w = max(1, self.gfx.px(2))
        screen = self.gfx.screen
        if kind == "close":
            pygame.draw.line(screen, color, (cx - s, cy - s), (cx + s, cy + s), w)
            pygame.draw.line(screen, color, (cx - s, cy + s), (cx + s, cy - s), w)
        elif kind == "min":
            pygame.draw.line(screen, color, (cx - s, cy + s), (cx + s, cy + s), w)
        elif kind == "menu":
            for dy in (-s, 0, s):
                pygame.draw.line(screen, color, (cx - s - 1, cy + dy), (cx + s + 1, cy + dy), w)
        elif kind == "pause":
            for dx in (-s, s - w):
                pygame.draw.rect(screen, color, (cx + dx, cy - s, w + 1, 2 * s + 1))
        elif kind == "play":
            pygame.draw.polygon(screen, color, [(cx - s + 1, cy - s), (cx + s, cy), (cx - s + 1, cy + s)])

    # ---------------------------------------------------- events
    def handle(self, event):
        if event.type == pygame.QUIT:
            self.running = False
        elif event.type == pygame.KEYDOWN:
            if self.splash is not None:
                self.splash = None
            self.on_key(event)
        elif event.type == pygame.MOUSEBUTTONDOWN and event.button in (1, 3):
            self.on_click(event.pos, event.button)
        elif event.type == pygame.MOUSEBUTTONUP and event.button == 1:
            self.on_release(event.pos)
        elif event.type == pygame.MOUSEWHEEL and event.y:
            if self.panel == "main":
                self.set_tab(self.tab - (1 if event.y > 0 else -1))
            elif not self.panel:
                mid = self.module_at(pygame.mouse.get_pos())
                if mid:
                    msg = self.modules[mid].wheel(1 if event.y > 0 else -1)
                    if msg:
                        self.toast(msg)
                        self.save()

    def on_key(self, event):
        # scancodes do not depend on the keyboard layout
        sc = event.scancode
        if self.waiting_bind:
            self.assign_bind(sc)
        elif sc == pygame.KSCAN_ESCAPE:
            if self.panel:
                self.close_panel()
            elif self.focus:
                self.focus = None
            else:
                self.running = False
        elif sc in (pygame.KSCAN_TAB, pygame.KSCAN_RIGHT) and self.panel == "main":
            self.set_tab(self.tab + 1)
        elif sc == pygame.KSCAN_LEFT and self.panel == "main":
            self.set_tab(self.tab - 1)
        elif sc == pygame.KSCAN_H:
            if not any(self.scancodes.get(k) == sc for k in self.cfg["binds"].values()):
                self.run_action("help")
            else:
                self.run_bind(sc)
        else:
            self.run_bind(sc)

    def run_bind(self, sc):
        for action, key in self.cfg["binds"].items():
            if self.scancodes.get(key) == sc:
                self.run_action(action)
                return

    def assign_bind(self, sc):
        action, self.waiting_bind = self.waiting_bind, None
        if sc == pygame.KSCAN_ESCAPE:
            return
        name = next((n for n, code in self.scancodes.items() if code == sc), None)
        if name is None:
            self.toast("This key cannot be bound")
            return
        binds = self.cfg["binds"]
        for other, key in binds.items():
            if key == name:
                binds[other] = binds[action]  # swap, so no key does two things
        binds[action] = name
        self.save()

    def run_action(self, action):
        if action.startswith("mod_"):
            self.toggle_module(action[4:])
        elif action.startswith("pl_"):
            player = self.modules["player"]
            name = action[3:]
            if name in ("back", "forward"):
                track = player.media.track
                if track.duration:
                    player.action("seek", clamp(track.now() + (5 if name == "forward" else -5), 0, track.duration))
            else:
                player.action(name)
        elif action == "menu":
            if self.panel == "main":
                self.close_panel()
            else:
                self.open_panel("main")
        elif action == "help":
            if self.panel == "main" and TABS[self.tab] == "HELP":
                self.close_panel()
            else:
                self.open_panel("main", TABS.index("HELP"))
        elif action == "reference":
            self.toast(self.modules["spectrum"].capture_reference())
        elif action == "quit":
            self.running = False
        else:
            {"pause": self.toggle_pause, "reset": self.reset_meters, "theme": self.set_theme,
             "layout": self.set_layout, "shot": self.screenshot,
             "dock_top": lambda: self.dock("top"), "dock_bottom": lambda: self.dock("bottom")}[action]()

    def toolbar_wanted(self, pos):
        return bool(pygame.mouse.get_focused()) and pos[1] < self.gfx.px(28) \
            and pos[0] > self.size[0] - self.gfx.px(140)

    def on_click(self, pos, button):
        if self.splash is not None:
            self.splash = None
            return
        if self.panel:
            if self.close_rect and self.close_rect.collidepoint(pos):
                self.close_panel()
                return
            for r, i in self.tab_rects:
                if r.collidepoint(pos):
                    self.set_tab(i)
                    return
            for chip, fn in self.chips:
                if chip.collidepoint(pos):
                    fn(1 if button == 1 else -1)
                    return
            if button == 3:
                self.close_panel()
            return
        if button == 1 and self.toolbar_wanted(pos):
            for rect, fn in self.buttons:
                if rect.collidepoint(pos):
                    fn()
                    return
        mid = self.module_at(pos)
        if button == 3:
            self.open_panel(mid or "main")
            return
        if mid and self.header_rect(mid).collidepoint(pos):
            self.drag = ("module", mid)
            return
        edge = self.edge_at(pos)
        if not edge and mid == "player" and self.modules["player"].click(pos):
            self.last_click = (0.0, None)
            return
        if edge:
            origin = self.win.rect() if self.win.ok else (0, 0, *self.size)
            cursor = self.win.cursor() if self.win.ok else pos
            self.drag = ("resize", edge, origin, cursor)
            return
        for rect, a, b, per_px in self.dividers:
            if rect.collidepoint(pos):
                self.drag = ("divider", a, b, pos[0], self.cfg["weights"][a], self.cfg["weights"][b], per_px)
                return
        now = time.perf_counter()
        if mid and self.last_click[1] == mid and now - self.last_click[0] < 0.35:
            self.focus = None if self.focus else mid
            self.last_click = (0.0, None)
            self.drag = None
            return
        self.last_click = (now, mid)
        if self.win.ok:
            r, c = self.win.rect(), self.win.cursor()
            self.drag = ("window", c[0] - r[0], c[1] - r[1], c)

    def on_release(self, pos):
        if not self.drag:
            return
        if self.drag[0] == "module":
            src, dst = self.drag[1], self.module_at(pos)
            if dst and dst != src:
                order = self.cfg["order"]
                i, j = order.index(src), order.index(dst)
                order[i], order[j] = order[j], order[i]
        self.drag = None
        self.save()

    def process_drag(self):
        if not self.drag:
            return
        if not pygame.mouse.get_pressed()[0]:
            self.on_release(pygame.mouse.get_pos())
            return
        kind = self.drag[0]
        if kind == "divider":
            _, a, b, x0, wa, wb, per_px = self.drag
            delta = (pygame.mouse.get_pos()[0] - x0) * per_px
            minimum = 60 * per_px
            delta = clamp(delta, min(0, minimum - wa), max(0, wb - minimum))
            self.cfg["weights"][a] = wa + delta
            self.cfg["weights"][b] = wb - delta
        elif kind == "window" and self.win.ok:
            _, ox, oy, start = self.drag
            cx, cy = self.win.cursor()
            if abs(cx - start[0]) + abs(cy - start[1]) < 3:
                return
            x, y = cx - ox, cy - oy
            left, top, right, bottom = self.win.work_area()
            snap = self.gfx.px(14)
            if abs(x - left) < snap:
                x = left
            if abs(x + self.size[0] - right) < snap:
                x = right - self.size[0]
            if abs(y - top) < snap:
                y = top
            if abs(y + self.size[1] - bottom) < snap:
                y = bottom - self.size[1]
            self.win.move(x, y)
        elif kind == "resize":
            _, edge, (x, y, w, h), start = self.drag
            cx, cy = self.win.cursor() if self.win.ok else pygame.mouse.get_pos()
            dx, dy = cx - start[0], cy - start[1]
            nw = w + (dx if "r" in edge else -dx if "l" in edge else 0)
            nh = h + (dy if "b" in edge else -dy if "t" in edge else 0)
            if not self.win.ok and ("l" in edge or "t" in edge):
                return
            nw, nh = max(320, nw), max(80, nh)
            self.resize(nw, nh)
            if self.win.ok:
                self.win.move(x + w - nw if "l" in edge else x, y + h - nh if "t" in edge else y)

    def update_cursor(self, pos):
        kind = "arrow"
        if self.drag and self.drag[0] == "module":
            kind = "move"
        elif not self.panel and self.splash is None:
            edge = self.drag[1] if self.drag and self.drag[0] == "resize" else self.edge_at(pos)
            mid = self.module_at(pos)
            on_title = bool(mid) and self.header_rect(mid).collidepoint(pos)
            if on_title and not self.drag:
                edge = ""
            if edge in ("l", "r") or (self.drag and self.drag[0] == "divider") or \
                    any(d[0].collidepoint(pos) for d in self.dividers):
                kind = "we"
            elif edge in ("t", "b"):
                kind = "ns"
            elif edge in ("lt", "rb"):
                kind = "nwse"
            elif edge in ("rt", "lb"):
                kind = "nesw"
            elif on_title:
                kind = "move"
        if kind != self.cursor_kind:
            self.cursor_kind = kind
            names = {"arrow": "ARROW", "we": "SIZEWE", "ns": "SIZENS", "nwse": "SIZENWSE",
                     "nesw": "SIZENESW", "move": "SIZEALL"}
            try:
                pygame.mouse.set_cursor(getattr(pygame, "SYSTEM_CURSOR_" + names[kind]))
            except Exception:
                pass

    # ---------------------------------------------------- frame
    def pump_audio(self, dt):
        now = time.perf_counter()
        blocks = self.audio.source.read()
        if blocks:
            self.last_audio = now
            if not self.paused:
                self.engine.push(np.concatenate(blocks)[-RING_SIZE // 2:])
        elif now - self.last_audio > 0.15 and not self.paused:
            # WASAPI loopback sends nothing while nothing is playing: feed silence
            self.engine.push(np.zeros((max(1, int(min(dt, 0.1) * self.engine.rate)), 2)))
        if now - self.last_check > 2.0:
            self.last_check = now
            if not self.audio.source.alive():
                self.audio.refresh(self.cfg["device"])
                self.sync_rate()
                self.toast("Audio device reconnected", 3)

    def draw_modules(self, dt, live):
        g, t = self.gfx, self.gfx.t
        self.screen.fill(t["bg"])
        mouse = pygame.mouse.get_pos()
        focused = pygame.mouse.get_focused()
        hover = self.module_at(mouse) if focused and live else None
        order = sorted(self.view, key=lambda m: m == self.top_module)
        covering = None
        if self.focus and self.focus in self.view:
            x, y, w, h = self.view[self.focus]
            if (round(w), round(h)) == self.size:
                covering = self.focus
        for mid in order:
            if covering and mid != covering:
                continue
            x, y, w, h = self.view[mid]
            rect = pygame.Rect(round(x), round(y), round(x + w) - round(x), round(y + h) - round(y))
            inner = rect.inflate(-2, -2)
            if inner.w < 20 or inner.h < 20:
                continue
            self.screen.set_clip(rect)
            pygame.draw.rect(self.screen, t["bg"], rect)
            self.screen.set_clip(inner)
            module = self.modules[mid]
            try:
                m = mouse if hover == mid and not self.drag and not self.header_rect(mid).collidepoint(mouse) else None
                module.draw(g, inner, self.engine, 0.0 if self.paused else dt, m)
            except Exception as exc:
                if mid not in self.errors:
                    self.errors.add(mid)
                    traceback.print_exc()
                g.text(f"Error: {exc}", inner.centerx, inner.centery, t["bad"], "ui", "mc")
            glow = self.follow(("glow", mid), float(hover == mid), dt, 0.09)
            g.text(module.title, rect.x + 6, rect.y + 3, mix(t["dim"], t["text"], glow), bg=True)
            self.screen.set_clip(None)
            pygame.draw.rect(self.screen, mix(t["grid"], t["accent"], glow * 0.55), rect, 1)
        if self.drag and self.drag[0] == "module" and live:
            target = self.module_at(mouse)
            if target:
                pygame.draw.rect(self.screen, t["accent"], self.rects[target], 2, border_radius=4)

    def draw(self, dt):
        self.clock_t += dt
        self.layout()
        self.animate_layout(dt)
        self.panel_t = self.advance(self.panel_t, 1.0 if self.panel else 0.0, dt, 0.28 if self.panel else 0.18)
        self.tab_t = self.advance(self.tab_t, 1.0, dt, 0.32)
        if self.panel_t <= 0 and not self.panel:
            self.shown_panel = None
        # modules keep running behind the translucent menu
        self.draw_modules(dt, live=not self.panel)
        self.pause_a = self.advance(self.pause_a, float(self.paused), dt, 0.2)
        if self.pause_a > 0:
            self.draw_pause()
        if self.shown_panel and self.panel_t > 0:
            self.draw_panel(dt)
        if self.fade:
            self.fade[1] = self.advance(self.fade[1], 1.0, dt, 0.35)
            if self.fade[1] >= 1:
                self.fade = None
            else:
                self.fade[0].set_alpha(int(255 * (1 - ease(self.fade[1]))))
                self.screen.blit(self.fade[0], (0, 0))
        mouse = pygame.mouse.get_pos()
        wanted = not self.panel and self.toolbar_wanted(mouse)
        self.toolbar_a = self.advance(self.toolbar_a, float(wanted), dt, 0.18)
        if self.toolbar_a > 0:
            self.draw_toolbar(mouse)
        if self.splash is not None:
            self.draw_splash(dt)
        else:
            self.draw_toast(dt)

    def overlay(self, surface, pos, alpha):
        surface.set_alpha(int(255 * clamp(alpha, 0, 1)))
        self.screen.blit(surface, pos)

    def draw_toast(self, dt):
        if self.toast_age >= self.toast_life:
            return
        self.toast_age += dt
        g, t = self.gfx, self.gfx.t
        fade_in = ease(self.toast_age / 0.2)
        alpha = min(fade_in, clamp((self.toast_life - self.toast_age) / 0.3, 0, 1))
        text = self.fit(self.toast_text, "ui", self.size[0] - g.px(40))
        tw, th = g.fonts["ui"].size(text)
        box = pygame.Surface((tw + g.px(28), th + g.px(10)))
        box.fill(t["panel"])
        pygame.draw.rect(box, t["accent"], (0, 0, g.px(3), box.get_height()))
        box.blit(g.render(text, "ui", t["text"]), (g.px(15), g.px(5)))
        x = (self.size[0] - box.get_width()) // 2
        y = self.size[1] - box.get_height() - g.px(10) + int((1 - fade_in) * g.px(14))
        self.overlay(box, (x, y), alpha)

    def draw_pause(self):
        g, t = self.gfx, self.gfx.t
        box = pygame.Surface((g.px(92), g.px(20)))
        box.fill(t["panel"])
        old, g.screen = g.screen, box
        self.draw_icon("pause", pygame.Rect(g.px(4), 0, g.px(20), g.px(20)), t["warn"])
        g.text("FROZEN", g.px(30), g.px(10), t["warn"], "s", "ml")
        g.screen = old
        e = ease(self.pause_a)
        self.overlay(box, ((self.size[0] - box.get_width()) // 2, int(-g.px(20) * (1 - e)) + 3), e)

    def draw_toolbar(self, mouse):
        g, t = self.gfx, self.gfx.t
        bw, bh = g.px(28), g.px(20)
        actions = [("close", lambda: setattr(self, "running", False)),
                   ("min", lambda: pygame.display.iconify()),
                   ("menu", lambda: self.open_panel("main")),
                   ("play" if self.paused else "pause", self.toggle_pause)]
        width = len(actions) * (bw + 2) + 2
        bar = pygame.Surface((width, bh + 4))
        bar.fill(t["bg"])
        e = ease(self.toolbar_a)
        x0, y0 = self.size[0] - width, int(-(bh + 4) * (1 - e))
        old, g.screen = g.screen, bar
        self.buttons = []
        for i, (icon, fn) in enumerate(actions):
            local = pygame.Rect(width - (i + 1) * (bw + 2), 2, bw, bh)
            hit = pygame.Rect(x0 + local.x, 2, bw, bh)
            hot = float(hit.collidepoint(mouse))
            color = mix(t["panel"], t["bad"] if i == 0 else t["accent"], hot * (1.0 if i == 0 else 0.5))
            pygame.draw.rect(bar, color, local, border_radius=4)
            self.draw_icon(icon, local, t["text"])
            self.buttons.append((hit, fn))
        g.screen = old
        self.overlay(bar, (x0, y0), e)

    def draw_splash(self, dt):
        """Opening title: the wordmark assembles itself, then dissolves into the meters."""
        g, t = self.gfx, self.gfx.t
        length = 1.9 * max(self.motion(), 0.01)
        self.splash += dt
        p = self.splash / length
        if p >= 1:
            self.splash = None
            return
        cover = pygame.Surface(self.size)
        cover.fill(t["bg"])
        old, g.screen = g.screen, cover
        W, H = self.size
        font = "splash" if H >= g.px(130) and W >= g.px(520) else "logo"
        width = sum(g.fonts[font].size(c)[0] for c in LOGO) + (len(LOGO) - 1) * (g.fonts[font].get_height() // 9)
        height = g.fonts[font].get_height()
        x, y = (W - width) // 2, (H - height) // 2 - g.px(6)
        self.draw_logo(x, y, font, clamp(p / 0.55, 0, 1))
        line = ease((p - 0.15) / 0.5) * width
        if line >= 1:
            pygame.draw.rect(cover, t["accent"], (int(W / 2 - line / 2), y + height + g.px(3), int(line), g.px(2)))
        sub = ease((p - 0.35) / 0.3)
        if sub > 0 and y + height + g.px(24) < H:
            g.text("A U D I O   V I S U A L I Z E R", W // 2, y + height + g.px(10),
                   mix(t["bg"], t["dim"], round(sub * 20) / 20), "xs", "tc")
        g.screen = old
        self.overlay(cover, (0, 0), 1 - ease((p - 0.72) / 0.28))

    def run(self):
        clock = pygame.time.Clock()
        while self.running:
            dt = min(0.1, clock.tick(self.cfg["fps"]) / 1000.0)
            for event in pygame.event.get():
                self.handle(event)
            self.process_drag()
            self.pump_audio(dt)
            self.hotkeys.update(self.cfg["global_keys"], self.cfg["binds"])
            while not self.hotkeys.actions.empty():
                self.run_action(self.hotkeys.actions.get())
            if not self.hotkeys.errors.empty():
                self.toast(self.hotkeys.errors.get(), 6)
            player = self.modules["player"]
            if player.message:
                self.toast(player.message, player.message_time)
                player.message = None
            if pygame.display.get_active():
                self.draw(dt)
                self.update_cursor(pygame.mouse.get_pos())
                pygame.display.flip()
        self.close()

    def close(self):
        self.save()
        self.hotkeys.close()
        self.modules["player"].media.close()
        self.audio.close()
        pygame.quit()


def main():
    app = App(demo="--demo" in sys.argv)
    app.run()


if __name__ == "__main__":
    main()