# thermaltake-lcd-linux (simardwtf fork)

Native Linux drivers for Thermaltake LCD displays — no Windows, no VM, no TT RGB Plus required.

> **This is a fork** of [pcmx1/thermaltake-lcd-linux](https://github.com/pcmx1/thermaltake-lcd-linux) (the original project, by Sean Williams). Only the RC Pro script (`tt-lcd-rc-pro.py`) is changed; the AIO and Tower 500 scripts are as upstream. The one other change is `systemd/tt-lcd-tower500.service`, whose hard-coded `/home/sean/…` path is now `%h/…`. Install from this fork (see [Installation](#installation)). See [Differences from upstream](#differences-from-upstream-rc-pro).

Displays live CPU/GPU temperatures, loads and RAM usage on:

| Device | Display | Script |
|---|---|---|
| Thermaltake RC Pro (Tower 500 / 900) | 3.9" rectangular, 480×128 | `tt-lcd-rc-pro.py` |
| Thermaltake AIO cooler LCD | Round, 480×480 | `tt-lcd-aio.py` |
| Thermaltake Tower 500 bar LCD | 480×128 | `tt-lcd-tower500.py` |

![RC Pro 3.9" display](https://github.com/simardwtf/thermaltake-lcd-linux/raw/main/doc/rc-pro-preview.png) ![AIO round display](https://github.com/simardwtf/thermaltake-lcd-linux/raw/main/doc/aio-preview.png)

---

## Differences from upstream (RC Pro)

| Upstream | This fork |
|---|---|
| ![upstream](https://github.com/simardwtf/thermaltake-lcd-linux/raw/main/doc/rc-pro-upstream.png) | ![fork](https://github.com/simardwtf/thermaltake-lcd-linux/raw/main/doc/rc-pro-preview.png) |

The right panel is rebuilt for a machine that runs local LLMs on an NVIDIA GPU with llama.cpp's router mode:

| Area | Upstream | This fork |
|---|---|---|
| GPU temperature | AMD `amdgpu` sensor via psutil | NVIDIA, read with `nvidia-smi` |
| GPU load | not shown | load %, VRAM used and a load bar |
| NVMe temperature | one drive, right panel | both drives (`NVM0`, `NVM1`), stacked next to the CPU temperature, read from `/sys/class/hwmon` (green, orange from 55 °C, red from 70 °C) |
| Clock, date | shown | removed |
| Loaded LLM | not shown | name of the model loaded on the llama.cpp router, sized to fit the panel (13-18 px), cut with `…` if too long |
| LLM activity | not shown | robot icon next to the GPU temperature: green while the model is working, grey when idle (hidden if no model is loaded or the router is down) |
| AI share of GPU load | not shown | the model's part of the load is yellow inside the load bar, the rest green (per process, from `nvidia-smi pmon`) |
| Offloaded model | not shown | if the model's weights do not fit in VRAM (llama.cpp `--fit` spills layers or experts to RAM): the model process's RAM is a yellow segment on the RAM bar with a yellow `AI x.x` note, and the model name and the working robot turn yellow |
| RAM total | used RAM | used RAM, with the offloaded model's memory-mapped weights added (they live in page cache, which "used" leaves out), so `RAM x/63 GB` equals the purple (everything else) plus yellow (`AI`, the model) parts of the bar; purple keeps a minimum width (`PURPLE_MIN_PX`) when the model dominates |
| CPU temperature while offloaded | green / orange / red by heat | yellow while the model is offloaded; red still wins when the CPU is hot (85 °C and above) |
| AI share of CPU load | not shown | while the model is offloaded, its server process's share of the CPU load is yellow inside the CPU load bar, the rest blue. A model fully on the GPU shows no yellow: its worker threads spin while waiting for the GPU, which is not real CPU work |

Offload detection compares the model's GGUF size (all split files) with the GPU memory its server process holds, minus a fixed buffer overhead. Checked on `qwen3.5-4b` (4.2 GiB, fully on GPU: not flagged) and `qwen3.6-35b-a3b` (20.8 GiB, 19 GiB in RAM: flagged). The screenshot above shows the fully-on-GPU case while the model answers; the one below is the offloaded `qwen3.6-35b-a3b` while it answers (yellow `AI` footprint after the purple used-RAM part of the RAM bar, because the mapped weights sit in page cache, yellow name and robot, yellow AI part of the load bar).

![offloaded model working](https://github.com/simardwtf/thermaltake-lcd-linux/raw/main/doc/rc-pro-offload.png)

Fork-only settings, at the top of `tt-lcd-rc-pro.py`:

| Variable | Default | Description |
|---|---|---|
| `LLM_URL` | `http://127.0.0.1:8080/models` | llama.cpp router model list; per-model activity is read from `/slots?model=<name>` on the same host |
| `LLM_TIMEOUT` | `0.3` | Seconds before a router query is abandoned, so a slow router never stalls the display |
| `LLM_CACHE` | `5` | Seconds between model-list and offload queries |
| `LLM_WIDTH` | `230` | Pixels available for the model name |
| `LLM_GPU_OVERHEAD` | `3.5` | GiB of the model's GPU memory that is KV cache and buffers, not weights |
| `LLM_SPILL_MIN` | `0.5` | GiB of weights outside VRAM before the model counts as offloaded |
| `PURPLE_MIN_PX` | `8` | Minimum width in px of the purple part of the RAM bar while a model is offloaded |

The RC Pro script requires the NVIDIA driver (`nvidia-smi`). The llama.cpp router (`llama-server --models-preset ...`) is optional: without it the name shows `router offline` and the robot and yellow parts are hidden; the rest of the display works.

---

## How it works

These devices are standard USB HID devices. The Windows software sends JPEG frames over HID Output Reports (interrupt OUT endpoint). By reverse-engineering a USB capture, the full protocol was determined:

- **Init**: a sequence of HID Feature Reports (SET/GET) wakes the controller and configures the display resolution
- **Frame data**: the JPEG is split into 1016-byte chunks, each prefixed with an 8-byte header and written to the hidraw fd
- **Last-chunk flag**: byte 3 of the header must be `0x01` on the final chunk (with the actual trailing byte count in bytes 4–5); the display renders only after receiving this flag
- **Timing** (RC Pro only): chunks must be written on the same open fd immediately after the `0x1d` SET_REPORT — any gap causes the interrupt OUT endpoint to NAK and time out

All scripts are pure Python, require no kernel modules or special privileges beyond `plugdev` group membership, and auto-detect the hidraw device by USB VID:PID.

### RC Pro init sequence
```
SET_REPORT 0x18  →  SET_REPORT 0x1a  →  GET_REPORT 0x07
→  SET_REPORT 0x0c × 4  →  GET_REPORT 0x0f
→  SET_REPORT 0x1d  →  write chunks immediately
```

### AIO init sequence
```
SET_REPORT 0x1a  →  GET_REPORT 0x07
→  SET_REPORT 0x0c × 3  →  GET_REPORT 0x0f
→  write chunks immediately  (no 0x1d required)
```

### Chunk header format
```
Byte 0:    0x02        HID Output Report ID
Byte 1:    0x09        constant
Byte 2:    0x00        constant
Byte 3:    0x00/0x01   0 = normal chunk; 1 = last chunk (triggers render)
Bytes 4-5: LE uint16   1016 for normal chunks; actual trailing bytes for last chunk
Bytes 6-7: LE uint16   chunk index (0-based)
Bytes 8+:  1016 bytes  JPEG data (zero-padded on last chunk)
```

---

## Requirements

- Linux (upstream tested on Ubuntu 24.04, kernel 6.x; this fork's RC Pro script runs on Pop!_OS 26.04 (kernel 7.x) with an NVIDIA GPU)
- Python 3.8+
- `Pillow` and `psutil` Python packages (`requirements.txt`)
- RC Pro script, this fork: `nvidia-smi` (NVIDIA driver); optional llama.cpp router for the AI features
- User in the `plugdev` group

### Sensor support

The AIO and Tower 500 scripts read temperatures via `psutil.sensors_temperatures()`; the RC Pro script reads the CPU the same way and the GPU and NVMe drives directly. Out of the box:

| Sensor | psutil key | label |
|---|---|---|
| AMD CPU (k10temp) | `k10temp` | `Tctl` |
| AMD GPU (amdgpu), upstream scripts | `amdgpu` | `edge` |
| NVIDIA GPU, RC Pro in this fork | `nvidia-smi` | n/a |
| NVMe SSD, upstream scripts | `nvme` | `Composite` |
| NVMe SSDs, RC Pro in this fork | `/sys/class/hwmon` (`nvme`) | `temp1_input` of each drive |

For Intel CPUs, edit the `get_temps()` function in the AIO and Tower 500 scripts, or `cpu_temp()` in the RC Pro script — the psutil key and label will differ. Run `python3 -c "import psutil; print(psutil.sensors_temperatures())"` to see what's available on your system.

---

## Installation

```bash
git clone https://github.com/simardwtf/thermaltake-lcd-linux.git
cd thermaltake-lcd-linux
bash install.sh
```

The install script:
1. Installs Python dependencies (`pip install --user`)
2. Copies udev rules and reloads them (`sudo` required for this step only)
3. Installs and enables systemd user services for any detected devices

### Manual installation

```bash
# Python deps
pip install --user Pillow psutil

# udev rules (run once, requires sudo)
sudo cp udev/99-thermaltake-lcd.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules && sudo udevadm trigger

# Add yourself to plugdev if not already a member
sudo usermod -aG plugdev $USER   # log out and back in after this

# systemd user services
cp systemd/tt-lcd-rc.service  ~/.config/systemd/user/
cp systemd/tt-lcd-aio.service ~/.config/systemd/user/
cp systemd/tt-lcd-tower500.service ~/.config/systemd/user/   # Tower 500 only; install.sh does not set this one up
systemctl --user daemon-reload

# Enable whichever device(s) you have
systemctl --user enable --now tt-lcd-rc.service
systemctl --user enable --now tt-lcd-aio.service
systemctl --user enable --now tt-lcd-tower500.service
```

### Running without systemd

```bash
python3 tt-lcd-rc-pro.py
python3 tt-lcd-aio.py
```

---

## Configuration

Edit the constants near the top of each script. The RC Pro script has more settings, listed under [Differences from upstream](#differences-from-upstream-rc-pro).

| Variable | Default | Description |
|---|---|---|
| `INTERVAL` | `2` | Seconds between frame updates |
| `FONT_L` | DejaVu Sans Bold | Bold font path (temperatures) |
| `FONT_R` | DejaVu Sans | Regular font path (labels, bars) |

---

## Useful commands

```bash
# Check service status
systemctl --user status tt-lcd-rc.service tt-lcd-aio.service

# Follow live logs
journalctl --user -u tt-lcd-rc.service -f
journalctl --user -u tt-lcd-aio.service -f

# Restart after editing a script
systemctl --user restart tt-lcd-rc.service
systemctl --user restart tt-lcd-aio.service
```

---

## Troubleshooting

**Device not found**
```
Waiting for Thermaltake RC Pro (USB 264a:232a)...
```
Check that the udev rules are installed, your user is in `plugdev`, and you have logged out and back in since adding yourself to the group.

**ETIMEDOUT on write**
The RC Pro's interrupt OUT endpoint timed out. This usually means the init sequence was interrupted or a previous run left the device in a bad state. The script will attempt a `USBDEVFS_RESET` automatically after two consecutive errors. You can also unplug and replug the USB cable.

**Permission denied on /dev/hidraw***
Your user is not in the `plugdev` group, or the udev rules haven't been reloaded. Run `sudo udevadm control --reload-rules && sudo udevadm trigger`, then confirm with `groups`.

**Display stays blank**
Check that the last-chunk flag is being sent (it should be in this version). Try restarting the service — if the device was in an intermediate state from a previous run, the reset on the second error will recover it.

**Wrong sensors / N/A displayed**
Run `python3 -c "import psutil; import pprint; pprint.pprint(psutil.sensors_temperatures())"` and update `get_temps()` (AIO and Tower 500 scripts) or `cpu_temp()` (RC Pro script) to match your hardware's key and label names. In the RC Pro script, a missing GPU or drive shows `N/A` or nothing: check `nvidia-smi` and `ls /sys/class/hwmon/*/name`.

---

## Contributing

Pull requests are welcome on this fork. Changes to the protocol or to the AIO and Tower 500 scripts also belong [upstream](https://github.com/pcmx1/thermaltake-lcd-linux). Especially welcome:
- Intel CPU sensor support (the RC Pro script already handles NVIDIA GPUs)
- Other Thermaltake LCD models (different VID:PID or display resolution)
- Improved layouts or configurable themes

---

## License

MIT — see [LICENSE](LICENSE).
