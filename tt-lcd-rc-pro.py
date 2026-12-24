#!/usr/bin/env python3
"""
Thermaltake RC Pro 3.9" LCD — native Linux controller
======================================================
Fork of pcmx1/thermaltake-lcd-linux (https://github.com/simardwtf/thermaltake-lcd-linux).
Protocol code is upstream's; the panels are rebuilt for an NVIDIA GPU + llama.cpp host:
  left : CPU temp (yellow while the loaded model is offloaded, red when hot), NVM0/NVM1
         drive temps, CPU load (yellow = the model's share), RAM (purple = others,
         yellow = the model; the total includes the model's mapped pages)
  right: GPU temp + robot (working/idle), GPU load (yellow = model), VRAM, model name
Needs: nvidia-smi.  Optional: a llama.cpp router at LLM_URL (model name, activity, offload).
Settings are the constants below "Configuration"; see the README for what each does.

Display:  480 × 128 px (rectangular strip)
Device:   USB HID 264a:232a  →  /dev/hidraw*  (auto-detected)
Protocol: JPEG split into 1016-byte HID Output Report chunks

Init sequence (from USB capture analysis):
  SET_REPORT 0x18  →  SET_REPORT 0x1a  →  GET_REPORT 0x07
  →  SET_REPORT 0x0c × 4  →  GET_REPORT 0x0f
  →  SET_REPORT 0x1d  →  write chunks immediately (same fd, no gap)

Chunk header (8 bytes prepended to each 1016-byte JPEG slice):
  [0x02, 0x09, 0x00, flag, size_lo, size_hi, idx_lo, idx_hi]
  flag=0x00  normal chunk, size=1016
  flag=0x01  last chunk,   size=remaining JPEG bytes in this chunk
  The display renders only after receiving the last-chunk flag.
"""

import time
import io
import os
import sys
import glob
import subprocess
import json
import re
import urllib.request
import fcntl
import psutil
from PIL import Image, ImageDraw, ImageFont

# ── Configuration ─────────────────────────────────────────────────────────────
W, H     = 480, 128
CHUNK    = 1016
INTERVAL = 2          # seconds between frame updates
LLM_URL     = 'http://127.0.0.1:8080/models'   # llama.cpp router
LLM_TIMEOUT = 0.3     # seconds; never stall the display on a slow router
LLM_CACHE   = 5       # seconds between router queries
LLM_GPU_OVERHEAD = 3.5   # GiB of the model's GPU memory that is KV cache/buffers, not weights (4B model: ~3.3)
LLM_SPILL_MIN    = 0.5   # GiB of weights outside VRAM before the model counts as offloaded
PURPLE_MIN_PX = 8     # px: the purple part of the RAM bar stays visible when the model dominates
LLM_WIDTH   = 230     # px available for the model name (right panel)

FONT_L = '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf'
FONT_R = '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf'

USB_VID, USB_PID = 0x264a, 0x232a   # Thermaltake RC Pro

# ── HID ioctl numbers (/usr/include/linux/hidraw.h) ───────────────────────────
# _IOC(_IOC_WRITE|_IOC_READ, 'H', nr, size)  →  direction bits = 3
HIDIOCSFEATURE = lambda n: (3 << 30) | (n << 16) | (0x48 << 8) | 0x06
HIDIOCGFEATURE = lambda n: (3 << 30) | (n << 16) | (0x48 << 8) | 0x07

# ── Feature Report payloads (64 bytes each, report ID 0x03) ───────────────────
CMD_18      = bytes.fromhex('0318' + '00' * 62)           # wake LCD controller
CMD_1A      = bytes.fromhex('031a' + '00' * 62)           # enable display
CMD_0C_DIMS = bytes.fromhex(                               # configure 480×128
    '030c6400000000e00180000405000000' + '00' * 48)
CMD_0C_NEXT = bytes.fromhex('030c64ffffeaffffff' + '00' * 55)  # per-frame begin
CMD_1D      = bytes.fromhex('031d00ffffeaffffff' + '00' * 55)  # start transfer

assert all(len(c) == 64 for c in (CMD_18, CMD_1A, CMD_0C_DIMS, CMD_0C_NEXT, CMD_1D))


# ── Device discovery ──────────────────────────────────────────────────────────

def find_hidraw(vendor=USB_VID, product=USB_PID):
    """Return the /dev/hidraw* path for the given USB VID:PID, or None."""
    for path in glob.glob('/sys/class/hidraw/hidraw*'):
        try:
            uevent = open(os.path.join(path, 'device', 'uevent')).read()
            if f'{vendor:08X}:{product:08X}' in uevent.upper():
                return '/dev/' + os.path.basename(path)
        except Exception:
            pass
    return None


def find_usb_addr(vendor=USB_VID, product=USB_PID):
    """Return (bus, devnum) for USB reset, or (None, None)."""
    base = '/sys/bus/usb/devices'
    for entry in os.listdir(base):
        try:
            txt = open(os.path.join(base, entry, 'uevent')).read()
            if f'{vendor:04x}/{product:04x}' in txt:
                bus = int(open(os.path.join(base, entry, 'busnum')).read())
                dev = int(open(os.path.join(base, entry, 'devnum')).read())
                return bus, dev
        except Exception:
            pass
    return None, None


def usb_reset(bus, dev):
    """Send USBDEVFS_RESET to recover a NAK-stuck endpoint."""
    USBDEVFS_RESET = (0 << 30) | (0 << 16) | (ord('U') << 8) | 20
    path = f'/dev/bus/usb/{bus:03d}/{dev:03d}'
    try:
        fd = os.open(path, os.O_WRONLY)
        fcntl.ioctl(fd, USBDEVFS_RESET, 0)
        os.close(fd)
        time.sleep(1.0)
        return True
    except Exception as e:
        print(f'\n  USB reset failed ({path}): {e}')
        return False


# ── HID helpers ───────────────────────────────────────────────────────────────

def hid_set_feature(fd, data):
    fcntl.ioctl(fd, HIDIOCSFEATURE(len(data)), bytearray(data))

def hid_get_feature(fd, report_id=0x0f):
    buf = bytearray(64)
    buf[0] = report_id
    fcntl.ioctl(fd, HIDIOCGFEATURE(64), buf)
    return bytes(buf)


def init_display(fd):
    """
    One-time init sequence.  Must be followed immediately (same fd, no close,
    no sleep) by send_chunks() — any gap after CMD_1D causes ETIMEDOUT.
    """
    print('  [init]', end=' ', flush=True)
    hid_set_feature(fd, CMD_18);  time.sleep(0.05);  print('18', end=' ', flush=True)
    hid_set_feature(fd, CMD_1A);  time.sleep(0.05);  print('1a', end=' ', flush=True)
    try:
        r = hid_get_feature(fd, 0x07)
        print(f'rpt07={r[1:13].hex()}', end=' ', flush=True)
    except Exception as e:
        print(f'(rpt07:{e})', end=' ', flush=True)
    for _ in range(4):
        hid_set_feature(fd, CMD_0C_DIMS);  time.sleep(0.02)
    print('0c×4', end=' ', flush=True)
    try:
        r = hid_get_feature(fd, 0x0f)
        print(f'rpt0f={r[1]:#04x}', end=' ', flush=True)
    except Exception as e:
        print(f'(rpt0f:{e})', end=' ', flush=True)
    hid_set_feature(fd, CMD_1D)
    print('1d→', end='', flush=True)


def begin_next_frame(fd):
    """Per-frame handshake for frame 2 onwards."""
    try:
        hid_get_feature(fd, 0x0f)
    except Exception:
        pass
    hid_set_feature(fd, CMD_0C_NEXT)
    time.sleep(0.02)


def send_chunks(fd, jpeg_bytes):
    """
    Write JPEG data as HID Output Report 2 chunks.

    Chunk header (8 bytes):
      byte 0:   0x02        Report ID
      byte 1:   0x09        constant
      byte 2:   0x00        constant
      byte 3:   0x00/0x01   0=normal, 1=last chunk (triggers display render)
      bytes 4-5 LE uint16   1016 for normal chunks; actual trailing bytes for last
      bytes 6-7 LE uint16   chunk index (0-based)
    """
    pad          = (-len(jpeg_bytes)) % CHUNK
    data         = jpeg_bytes + b'\x00' * pad
    total_chunks = len(data) // CHUNK

    for i in range(0, len(data), CHUNK):
        idx = i // CHUNK
        if idx == total_chunks - 1:
            trailing = len(jpeg_bytes) - i
            hdr = bytes([0x02, 0x09, 0x00, 0x01,
                         trailing & 0xff, (trailing >> 8) & 0xff,
                         idx & 0xff, (idx >> 8) & 0xff])
        else:
            hdr = bytes([0x02, 0x09, 0x00, 0x00, 0xf8, 0x03,
                         idx & 0xff, (idx >> 8) & 0xff])
        os.write(fd, hdr + data[i:i + CHUNK])


# ── Sensor helpers ────────────────────────────────────────────────────────────

def gpu_stats():
    """temp (°C), util (%), VRAM used/total (MiB) from nvidia-smi, or None."""
    try:
        r = subprocess.run(['nvidia-smi',
                            '--query-gpu=temperature.gpu,utilization.gpu,memory.used,memory.total',
                            '--format=csv,noheader,nounits'],
                           capture_output=True, text=True, timeout=2)
        if r.returncode != 0 or not r.stdout.strip():
            return None
        temp, util, used, total = (float(v) for v in r.stdout.splitlines()[0].split(','))
        return {'temp': temp, 'util': util, 'mem_used': used, 'mem_total': total}
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


_llm_cache = (-1e9, 'router offline')
_llm_loaded = []   # ids of loaded models, refreshed with the name


def llm_name():
    """Loaded model(s) on the llama.cpp router, cached for LLM_CACHE seconds."""
    global _llm_cache, _llm_loaded
    stamp, value = _llm_cache
    if time.monotonic() - stamp < LLM_CACHE:
        return value
    try:
        with urllib.request.urlopen(LLM_URL, timeout=LLM_TIMEOUT) as r:
            models = json.load(r)['data']
        loaded = [m['id'] for m in models if m['status']['value'] == 'loaded']
        value = ', '.join(loaded) or 'none loaded'
        _llm_loaded = loaded
    except (OSError, ValueError, KeyError, TypeError):
        value = 'router offline'
        _llm_loaded = []
    _llm_cache = (time.monotonic(), value)
    return value


def cpu_temp():
    t = psutil.sensors_temperatures()
    return next((e.current for e in t.get('k10temp', []) if e.label == 'Tctl'), None)


def nvme_temps():
    """Composite temperature of every NVMe drive, ordered by device (nvme0, nvme1, ...)."""
    out = []
    for h in sorted(glob.glob('/sys/class/hwmon/hwmon*')):
        try:
            if open(h + '/name').read().strip() == 'nvme':
                out.append((os.path.basename(os.path.realpath(h + '/device')),
                            int(open(h + '/temp1_input').read()) / 1000))
        except (OSError, ValueError):
            pass
    return sorted(out)


def temp_color(t, warn=70, crit=85):   # °C
    if t is None: return '#888888'
    if t >= crit: return '#ff3333'
    if t >= warn: return '#ffaa00'
    return '#44ff88'


def bar(draw, x, y, w, h, pct, color):
    draw.rectangle([x, y, x + w, y + h], fill='#1a1a1a')
    fw = max(0, int(w * min(pct, 100) / 100))
    if fw:
        draw.rectangle([x, y, x + fw, y + h], fill=color)
    draw.rectangle([x, y, x + w, y + h], outline='#333333')


def llm_gpu_share():
    """GPU SM % used by the loaded model's server process (nvidia-smi pmon), or 0."""
    if not _llm_loaded or _llm_proc is None:
        return 0.0
    try:
        r = subprocess.run(['nvidia-smi', 'pmon', '-c', '1', '-s', 'u'],
                           capture_output=True, text=True, timeout=3)
        for line in r.stdout.splitlines():
            f = line.split()
            if len(f) > 3 and f[1] == str(_llm_proc.pid):
                return float(f[3]) if f[3] != '-' else 0.0
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return 0.0


def llm_cpu_share():
    """Model server's share of total CPU (%, capped later), via psutil deltas between frames."""
    if _llm_proc is None:
        return 0.0
    try:
        return _llm_proc.cpu_percent(None) / psutil.cpu_count()
    except psutil.Error:
        return 0.0


def llm_busy():
    """True if the loaded model is processing, False if idle, None if unknown."""
    if not _llm_loaded:
        return None
    try:
        url = f'{LLM_URL.rsplit("/", 1)[0]}/slots?model={_llm_loaded[0]}'
        with urllib.request.urlopen(url, timeout=LLM_TIMEOUT) as r:
            return any(sl['is_processing'] for sl in json.load(r))
    except (OSError, ValueError, KeyError, TypeError):
        return None


GREEN, GREY, YELLOW = '#44ff88', '#666666', '#ffcc00'


def robot_icon(draw, x, cy, busy, offloaded=False):
    """LLM activity: robot head; green (yellow if offloaded to RAM) when working, grey idle."""
    if busy is None:
        return
    c = (YELLOW if offloaded else GREEN) if busy else GREY
    draw.line([(x + 11, cy - 14), (x + 11, cy - 9)], fill=c, width=2)         # antenna
    draw.ellipse([x + 9, cy - 17, x + 13, cy - 13], fill=c)
    draw.rounded_rectangle([x, cy - 9, x + 22, cy + 11], radius=4, outline=c, width=2)
    draw.rectangle([x + 5, cy - 3, x + 8, cy + 1], fill=c)                    # eyes
    draw.rectangle([x + 14, cy - 3, x + 17, cy + 1], fill=c)
    draw.line([(x + 6, cy + 6), (x + 16, cy + 6)], fill=c, width=2)           # mouth
    draw.line([(x - 3, cy), (x - 3, cy + 5)], fill=c, width=2)                # ears
    draw.line([(x + 25, cy), (x + 25, cy + 5)], fill=c, width=2)


_llm_proc = None
_offload_cache = (-1e9, None)


def llm_offload():
    """(RAM used by the model process in GiB, offloaded?) for the loaded model, or None.
    Offloaded = weights bigger than the VRAM the process holds minus buffer overhead."""
    global _llm_proc, _offload_cache
    if not _llm_loaded:
        _llm_proc = None
        return None
    if time.monotonic() - _offload_cache[0] < LLM_CACHE:
        return _offload_cache[1]
    result = None
    try:
        if _llm_proc is None or not _llm_proc.is_running():
            _llm_proc = next((q for q in psutil.process_iter(['cmdline'])
                              if q.info['cmdline'] and 'llama-server' in q.info['cmdline'][0]
                              and '--alias' in q.info['cmdline']), None)
        if _llm_proc is not None:
            cmd = _llm_proc.cmdline()
            path = cmd[cmd.index('--model') + 1]
            m = re.search(r'-(\d+)-of-(\d+)\.gguf$', path)
            files = sorted(glob.glob(path[:m.start()] + '-*-of-' + m.group(2) + '.gguf')) if m else [path]
            weights = sum(os.path.getsize(f) for f in files) / 1024**3
            r = subprocess.run(['nvidia-smi', '--query-compute-apps=pid,used_memory',
                                '--format=csv,noheader,nounits'],
                               capture_output=True, text=True, timeout=2)
            vram = next((float(u) for pid, u in (l.split(',') for l in r.stdout.splitlines() if ',' in l)
                         if int(pid) == _llm_proc.pid), None)
            if vram is not None:
                spill = weights - (vram / 1024 - LLM_GPU_OVERHEAD)
                mi = _llm_proc.memory_info()
                anon = next((int(l.split()[1]) for l in open(f'/proc/{_llm_proc.pid}/status')
                             if l.startswith('RssAnon:')), 0) / 1024**2
                result = (mi.rss / 1024**3, spill > LLM_SPILL_MIN, anon)
    except (psutil.Error, OSError, ValueError, IndexError, subprocess.SubprocessError):
        _llm_proc = None
    _offload_cache = (time.monotonic(), result)
    return result


def fit(draw, text, font, width):
    if draw.textlength(text, font=font) <= width:
        return text
    while text and draw.textlength(text + '…', font=font) > width:
        text = text[:-1]
    return text + '…'


# ── Frame renderer ────────────────────────────────────────────────────────────

def make_frame():
    """Render one frame; returns (image, console status line)."""
    cpu_t   = cpu_temp()
    gpu     = gpu_stats()
    cpu_pct = psutil.cpu_percent(interval=None)
    ram     = psutil.virtual_memory()

    img  = Image.new('RGB', (W, H), '#080808')
    draw = ImageDraw.Draw(img)

    try:
        fl = ImageFont.truetype(FONT_L, 30)
        fm = ImageFont.truetype(FONT_R, 16)
        fs = ImageFont.truetype(FONT_R, 13)
    except Exception:
        fl = fm = fs = ImageFont.load_default()

    draw.line([(238, 6), (238, 122)], fill='#2a2a2a', width=1)

    # ── Left panel: CPU ───────────────────────────────────────────────────────
    off = llm_offload()
    offloaded = bool(off and off[1])
    cpu_col = temp_color(cpu_t)
    if offloaded and cpu_col != '#ff3333':      # yellow while the model runs from RAM; red (hot) still wins
        cpu_col = YELLOW
    draw.text((8, 4),  'CPU TEMP', font=fs, fill='#555555')
    nx = 8 + int(draw.textlength(f'{cpu_t:.1f}°C' if cpu_t else 'N/A', font=fl)) + 14
    fd = ImageFont.truetype(FONT_R, 15)                          # largest size that fits beside a 100 °C CPU
    for i, (_, nt) in enumerate(nvme_temps()[:2]):               # up to two NVMe drives, stacked beside the CPU temp
        draw.text((nx, 19 + 19 * i), f'NVM{i} {nt:.0f}°C', font=fd, fill=temp_color(nt, warn=55, crit=70))
    draw.text((8, 20), f'{cpu_t:.1f}°C' if cpu_t else 'N/A',
              font=fl, fill=cpu_col)

    draw.text((8, 58), f'LOAD  {cpu_pct:.0f}%', font=fm, fill='#aaaaaa')
    ai_cpu = min(llm_cpu_share(), cpu_pct) if offloaded else 0.0   # only when the model runs from RAM
    bar(draw, 8, 78, 222, 10, cpu_pct - ai_cpu, '#3377ff')
    if ai_cpu:
        x0 = 8 + int(222 * (cpu_pct - ai_cpu) / 100)
        draw.rectangle([x0, 78, x0 + int(222 * ai_cpu / 100), 88], fill=YELLOW)
        draw.rectangle([8, 78, 230, 88], outline='#333333')

    ram_tot = ram.total / 1024**3
    ai_gb   = off[0] if offloaded else 0.0        # model process RSS
    anon_gb = off[2] if offloaded else 0.0        # part of it already counted in 'used'
    # 'used' excludes page cache, where a mapped GGUF lives: add the file-backed part so the total adds up
    others_gb = ram.used / 1024**3 - anon_gb
    ram_gb  = others_gb + ai_gb
    ram_txt = f'RAM   {ram_gb:.1f}/{ram_tot:.0f} GB'
    draw.text((8, 94), ram_txt, font=fm, fill='#aaaaaa')
    if offloaded:
        draw.text((8 + int(draw.textlength(ram_txt, font=fm)) + 6, 94), f'AI {ai_gb:.1f}',
                  font=fm, fill=YELLOW)
    purple = max(others_gb / ram_tot * 100, 0)
    if ai_gb:
        purple_px = max(int(222 * purple / 100), PURPLE_MIN_PX)   # never let the model hide the rest
        yellow_px = min(int(222 * ai_gb / ram_tot), 222 - purple_px)
        draw.rectangle([8, 112, 8 + 222, 122], fill='#1a1a1a')
        draw.rectangle([8, 112, 8 + purple_px, 122], fill='#8844cc')
        draw.rectangle([8 + purple_px, 112, 8 + purple_px + yellow_px, 122], fill=YELLOW)
        draw.rectangle([8, 112, 230, 122], outline='#333333')
    else:
        bar(draw, 8, 112, 222, 10, purple, '#8844cc')

    # ── Right panel: GPU temp, load, VRAM, loaded LLM ─────────────────────────
    gpu_temp = gpu['temp'] if gpu else None
    gpu_util = gpu['util'] if gpu else 0
    draw.text((248, 4),  'GPU TEMP', font=fs, fill='#555555')
    draw.text((248, 20), f'{gpu_temp:.1f}°C' if gpu_temp else 'N/A',
              font=fl, fill=temp_color(gpu_temp, warn=75, crit=90))

    draw.text((248, 58), f'LOAD  {gpu_util:.0f}%' if gpu else 'LOAD  N/A',
              font=fm, fill='#aaaaaa')
    draw.text((362, 58), f'VRAM {gpu["mem_used"] / 1024:.1f}G' if gpu else 'VRAM N/A',
              font=fm, fill='#aaaaaa')
    ai_util = min(llm_gpu_share(), gpu_util)       # AI part of the load, drawn in the same bar
    bar(draw, 248, 78, 222, 10, gpu_util - ai_util, '#33aa66')
    if ai_util:
        x0 = 248 + int(222 * (gpu_util - ai_util) / 100)
        draw.rectangle([x0, 78, x0 + int(222 * ai_util / 100), 88], fill=YELLOW)
        draw.rectangle([248, 78, 470, 88], outline='#333333')

    llm  = llm_name()
    temp_txt = f'{gpu_temp:.1f}°C' if gpu_temp else 'N/A'
    robot_icon(draw, 248 + int(draw.textlength(temp_txt, font=fl)) + 18, 38, llm_busy(), offloaded)
    font = fs
    for size in range(18, 12, -1):          # largest size that fits the panel
        f = ImageFont.truetype(FONT_R, size)
        if draw.textlength(llm, font=f) <= LLM_WIDTH:
            font = f
            break
    draw.text((248, 109), fit(draw, llm, font, LLM_WIDTH), font=font, anchor='lm',
              fill='#666666' if llm in ('none loaded', 'router offline') else YELLOW if offloaded else '#cccccc')

    status = (f'  CPU {cpu_t or 0:.1f}°  GPU {gpu_temp or 0:.1f}° {gpu_util:.0f}%'
              f'  load {cpu_pct:.0f}%   ')
    return img, status


def encode_jpeg(img):
    buf = io.BytesIO()
    img.save(buf, format='JPEG', quality=92, subsampling=0)
    return buf.getvalue()


# ── Main loop ─────────────────────────────────────────────────────────────────

def main():
    hidraw = find_hidraw()
    while hidraw is None:
        print(f'Waiting for Thermaltake RC Pro (USB {USB_VID:04x}:{USB_PID:04x})...')
        time.sleep(10)
        hidraw = find_hidraw()

    print(f'tt-lcd-rc-pro: {hidraw}  {W}×{H}  update={INTERVAL}s')
    psutil.cpu_percent()   # warm-up call (first call always returns 0.0)
    time.sleep(0.5)

    fd = None
    first_frame      = True
    consecutive_errors = 0

    while True:
        try:
            if fd is None:
                if not os.path.exists(hidraw):
                    raise FileNotFoundError(f'{hidraw} not found')
                fd = os.open(hidraw, os.O_RDWR)
                first_frame = True

            # Encode JPEG before any protocol commands (timing-critical after CMD_1D)
            img, status = make_frame()
            jpeg = encode_jpeg(img)

            if first_frame:
                init_display(fd)
                send_chunks(fd, jpeg)
                first_frame = False
                print('OK')
            else:
                begin_next_frame(fd)
                send_chunks(fd, jpeg)

            print('\r' + status, end='', flush=True)

            consecutive_errors = 0
            time.sleep(INTERVAL)

        except (TimeoutError, OSError) as e:
            consecutive_errors += 1
            print(f'\n  Error #{consecutive_errors}: {e}')
            if fd is not None:
                try: os.close(fd)
                except Exception: pass
                fd = None

            if consecutive_errors >= 2:
                print('  Attempting USB reset...')
                bus, dev = find_usb_addr()
                if bus:
                    usb_reset(bus, dev)
                    print(f'  Reset bus{bus}/dev{dev:03d}, waiting...')
                    consecutive_errors = 0
                else:
                    print('  Could not locate USB device for reset')
                    time.sleep(5)

        except Exception as e:
            print(f'\n  Unexpected error: {e}')
            import traceback; traceback.print_exc()
            time.sleep(2)


if __name__ == '__main__':
    main()
