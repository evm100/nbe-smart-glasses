# ppg_stream – ESP-IDF firmware (XIAO ESP32-S3 + MAX30102)

Streams MAX30102 PPG data in **PPG protocol v1** (`../../PROTOCOL.md`), either over
**USB** to a PC running `sglab`, or over **Wi-Fi + MQTT (TLS, client certificate)** to the
NBE server as a *node*. Same data either way; the link is a menuconfig choice.

- Target: **ESP-IDF v6.x** (written against the v6.0/v6.1 APIs: `driver/i2c_master.h`,
  `esp_driver_*` components). It should also build on v5.3+, but that hasn't been tried.
- Board: Seeed **XIAO ESP32-S3** (any ESP32-S3 works; change the pins in menuconfig).
- Status: **builds cleanly with ESP-IDF v6.1** (`espressif/idf:v6.1` Docker image, MQTT link with
  WPA2-Enterprise PEAP, 2026-10-08); not yet run on hardware. The C sources also run on a PC against
  stub ESP-IDF headers and a simulated MAX30102 (`host_test/`).

## Wiring (XIAO ESP32-S3 defaults)

| MAX30102 breakout | XIAO pin | GPIO |
|---|---|---|
| VIN / 3V3 | 3V3 | – |
| GND | GND | – |
| SDA | D4 | GPIO5 |
| SCL | D5 | GPIO6 |
| INT (optional) | e.g. D0 | GPIO1 → set "INT pin GPIO" = 1 |
| marker button to GND (optional) | e.g. D1 | GPIO2 → set "Marker button GPIO" = 2 |

The XIAO's user LED (GPIO21) is on while streaming.

## Build & flash

1. Install ESP-IDF v6.x by following Espressif's *Get Started* guide (installer or VS Code
   extension), then open an ESP-IDF terminal.
2. Build and flash:

```bash
cd firmware/esp-idf/ppg_stream
idf.py set-target esp32s3          # once
idf.py menuconfig                  # → "PPG stream (MAX30102)"
idf.py build
idf.py -p <PORT> flash             # Linux /dev/ttyACM0, macOS /dev/cu.usbmodem*, Windows COMx
```

If the board isn't detected or flashing fails: hold **BOOT**, plug in USB, release, and flash again.

### From the browser: node builder (firmware 0.10.0)

The **Nodes** page of the NBE server has a node builder: choose the board, add the parts wired to it
(each part's pins become GPIO fields, from `config/hardware/`), register, then **Flash over USB** from
Chrome or Edge (Web Serial, esptool-js). The board gets

- one **generic image** for all XIAO ESP32-S3 nodes (`sdkconfig.generic` on top of camera + hybrid:
  both links and the camera driver are in it, no node ID, no certificate), and
- a small **config** in the `nbe_cfg` partition (0x11000, 16 kB): node ID, site, Wi-Fi on/off and
  networks, broker, the node certificate (Wi-Fi nodes only), and every part with its pins and
  settings (`main/nodecfg.h` describes the format; `src/sglab/hardware.py` writes it, the browser
  adds the Wi-Fi networks so their passwords never reach the server).

At boot `nodecfg.c` reads the partition. With a valid config it is the whole truth about the board:
unlisted parts are off (no `ov2640` part = no camera), `link.wifi=0` = USB gateway only. Without one
(boards flashed the old way, an empty partition, a bad CRC) everything is as set in menuconfig, so
per-node builds (`nbe_node.py configure`, `build-firmware.sh`) work exactly as before. A builder-
flashed board names its config in the `H` line (`cfg=<crc>,layout=<crc>`) and sends `CONFIG_ERR`
when the partition holds a damaged one.

Make and upload the package (the builder flashes the newest one; Update on the Nodes page sends its
app image over Wi-Fi to builder-flashed nodes):

```bash
. ~/.espressif/tools/activate_idf_v6.1.sh            # or an ESP-IDF terminal
python firmware/tools/package.py --build --upload     # build_generic/, then the server (nbe_node.py login)
# or without uploading: build_generic/packages/s3-generic-<version>.zip -> Nodes page -> Firmware packages
```

The package's manifest lists the part drivers in the image (`drivers`); the builder greys out parts
whose driver is missing. `package.py` refuses a build with a node key in it. A board's first builder
flash must be **Flash firmware + config** (it writes the partition table with `nbe_cfg`); after that,
**Write config only** changes pins, settings or Wi-Fi in seconds.

### Wi-Fi node (MQTT link)

Don't set this up by hand: `python ../../tools/nbe_node.py configure <ID>` writes the
certificates, node ID, broker address, Wi-Fi and link choice (see `../../README.md`), then
`idf.py build flash monitor`. The first build downloads `espressif/mqtt` (ESP-IDF v6 moved
it to the component registry; see `main/idf_component.yml`) – needs internet once.

In MQTT mode the log console moves to USB-C, so `idf.py monitor` shows what the node is doing:
`got IP`, `connected to broker`, or the reason it isn't (Wi-Fi reason code, TLS error, broker
refusal). Status for the server: retained JSON every 15 s; data: compact binary frames every 250 ms,
acknowledged by the server (`../../PROTOCOL.md`, "MQTT data frames"). Everything stays in a 2 MB
PSRAM buffer (~15–30 min at 400 sps) until the server has it, and is sent again after a lost
connection, so Wi-Fi drops and slow hotspots delay data but don't lose it. The `BOOT` event and
the status say why the board last reset (`reset=brownout`, `panic`, ...). 100–200 sps is plenty over Wi-Fi unless
you need 400 for pulse-timing features.

Don't use `idf.py monitor` to judge the data: it shows the protocol lines, but sglab
is the real client. Boot and debug logs go to **UART0 (D6/D7)**, not USB, so the
USB-C port carries only protocol lines. To get logs on USB instead, change
*Component config → ESP System Settings → Channel for console output*, but they will
then mix with the data (sglab ignores non-`$` lines, but a log line can split a data line).

### Camera glasses (XIAO ESP32-S3 Sense: OV2640 + MAX30102) → USB gateway

Camera boards stream over USB-C as **binary records** (protocol v2, `../../PROTOCOL.md`
"Protocol v2") to the **NBE USB gateway** on the operator's computer, which forwards everything
to the server as this node. The board itself needs no Wi-Fi and no certificates.

```bash
rm -f sdkconfig
idf.py -D SDKCONFIG_DEFAULTS="sdkconfig.defaults;sdkconfig.camera" menuconfig   # check Identity -> Device ID (GLS03)
idf.py -D SDKCONFIG_DEFAULTS="sdkconfig.defaults;sdkconfig.camera" build
idf.py -p <PORT> flash
```

`sdkconfig.camera` selects the USB binary link, the camera (240×240 grayscale, of which only the
centre 80×80 is sent, at the same pixel scale; no fps cap, i.e. the sensor's ~25 fps; 240 MHz CPU; fixed exposure 300 / gain 2 as on the old MATLAB rig), and puts the camera's SCCB on I2C port 1 so the
MAX30102 keeps port 0. The MAX30102 is wired as usual (D4/D5). Then on the server: register the node
(Nodes page), **Download gateway** for the operator's system, unzip it there, double-click the start
script, plug in the glasses. The node shows as online on the devices page and records like a Wi-Fi
node; the trial page shows a live camera preview.

Camera settings at run time (sent by the server, or typed into a serial terminal):
`CAM FPS=10 EXP=400 GAIN=4 AEC=0 WIN=252 CLK=1 MODE=CIF IR=100`. The S line reports `cam_fps` (frames actually sent per second)
and `cam_drop` (frames the board couldn't send because the PC didn't read fast enough).

**First hardware runs:** frames barely got out (a few per minute). That turned out to be the CPU clock
(below), not USB bandwidth; the 80×80 centre crop (menuconfig → Camera → Centre crop, `CONFIG_PPG_CAM_CROP`): 6.4 kB per frame,
~160 kB/s at the sensor's ~25 fps. At IDF's default 160 MHz CPU the camera driver fell behind and only
~3 frames/min got out; `sdkconfig.camera` sets 240 MHz. The cap (`CAM FPS=n`) skips whole sensor frames
(one every ~40 ms), so 15 gives 12.5 fps; 0 sends them all. If `cam_fps` drops or `cam_drop` grows,
the gateway console's camera counters and `board log:` lines show where frames are lost.

**Sensor zoom (current):** instead of cropping the stock framing (CIF mode, 5 sensor pixels per frame
pixel), the sensor runs in SVGA mode and only its middle 252×252 SVGA pixels are scaled to the 240×240
frame (`CONFIG_PPG_CAM_WINDOW`, run time `CAM WIN=n`, 0 = stock). Same field of view as the old 100×100
crop, 2.4× the linear resolution, 57.6 kB/frame. SVGA mode has twice the lines, so `CAM CLK=1` (twice
the driver's CIF sensor clock) keeps the sensor at ~25 fps (~1.44 MB/s); `CAM CLK=3` would halve it. On GLS03, `CLK=1` with the camera driver on core 0 overran the driver
(`EV-VSYNC-OVF`, one frame then 4 s timeouts); `CLK=3` worked at ~12 fps and showed USB tops out near
0.85 MB/s (a 57.6 kB frame took 67 ms). The view also came out wider than the 100×100 reference. So
`sdkconfig.camera` now sends the 160×160 middle (25.6 kB, ~640 kB/s at 25 fps) and runs the driver on
core 1 (`CONFIG_CAMERA_CORE1`). `CAM WIN=n` tunes the view live: smaller = finer pixels, narrower view
(min 240, multiple of 4). `sdkconfig.camera` now uses `WIN=376` (1.5× the 252 view, coarser pixels,
same 25.6 kB frame). The H line carries `win=` and `clkdiv=` when zoomed. Exposure is counted in
sensor lines, so the image brightness may differ from the stock framing: adjust `EXP`/`GAIN`.

Before that, 120×120 crop of the stock framing (14.4 kB, ~360 kB/s). **Finding the USB limit:** frame writes block until USB takes
them, so a crop that's too big rarely shows up as `cam_drop`. Instead the camera task falls behind
and the driver (grab-latest) quietly replaces frames nobody picked up. Signs, in the order they appear:
`usb max` (`cam_tx_ms`) climbing toward the 40 ms frame period, then `cam_fps` dropping below ~25
with `capped` still 0, and only then `usb fail`/`cam_drop`. Also watch `tx_drop` (PPG bytes lost:
PPG records share the USB port) and the console's `waiting to send` (the uplink to the server,
not USB, can't keep up; nothing is lost but the live view lags).

**Eye video at ~50 fps (current, 2026-11):** `sdkconfig.camera` now keeps the sensor in **CIF mode**
(`CONFIG_PPG_CAM_WIN_CIF`, run time `CAM MODE=CIF`): half the lines of SVGA, so `CLK=1` gives ~50 fps
instead of ~25. `WIN=160` CIF px (the same view as SVGA `WIN=480` + 160 crop) is scaled to 128×128 and the
middle 112×112 is sent (12.5 kB, ~630 kB/s). Exposure counts sensor lines (59.5 µs) and is clamped at one
frame (336 lines = 20 ms). The H line now says `mode=`, `fps_sensor=`, `line_us=`, `exp_max=`,
`win_min=`/`win_max=`; the S line adds `cam_sfps` (sensor frames/s) and `cam_miss` (sensor frames the
driver replaced before the camera task took them: invisible as seq gaps). Optional IR LED on a GPIO
(`CONFIG_PPG_CAM_IR_GPIO`, `CAM IR=n`). Measure with `scripts/cam_bench.py`; details, the exposure /
frame-rate trade-off, the IR LED and its eye-safety limits: `docs/EYE_CAMERA.md`. **Not yet run on hardware.**

### Hybrid: Wi-Fi with USB-C takeover (camera glasses, or any node)

One image, two ways out (`CONFIG_PPG_LINK_HYBRID`, `main/link_mqtt.c` + `main/usbgw.c`):

- **No gateway**: the board is an ordinary Wi-Fi node (MQTT/TLS, its own certificate, store-and-forward
  ring, OTA). Camera frames go into the same ring as the PPG. **PPG comes first**: once the
  unacknowledged data would fill `CONFIG_PPG_MQTT_CAM_SHARE_PCT` (50 %) of the ring, new frames are
  dropped (`cam_drop`, seq gap), so the samples never are.
- **NBE USB gateway running on the PC it's plugged into** (or `sglab record` on that port): the gateway
  sends `PING` every second. The board waits ≤1 s for the server's ACKs, leaves the broker cleanly,
  switches the radio **off**, and sends everything not yet acknowledged, then the live stream, over
  USB-C (`$E,..,LINK,usb`). The gateway goes on the broker as the node only after that event.
- **Gateway closed, or cable out**: no `PING` for 5 s (unplugged: at once), radio back on, new `boot`,
  `$E,..,LINK,wifi`, carry on from the ring. A running trial keeps recording across the switch (the
  recorder drops the few samples/frames sent twice at a handover by seq). Closing the gateway does
  **not** STOP a hybrid board.
- A charger or a PC without the gateway never takes the link (nothing sends `PING`).

Build (holds the node key and Wi-Fi password, like any Wi-Fi node):

```bash
python ../../tools/nbe_node.py configure GLS03 --camera --wifi-ssid <lab router SSID>   # camera + hybrid
idf.py build flash
# PPG-only node with the same USB takeover:  nbe_node.py configure FNG01 --hybrid ...
# on the server:  deploy/evmserver/build-firmware.sh --camera --hybrid GLS03
```

`--camera` writes `sdkconfig.camera` + `sdkconfig.hybrid` + the node's values into `sdkconfig.nbe`. The
log console stays on UART0 (USB-C carries data); warnings reach the gateway / server as `$E,..,LOG`.

`sdkconfig.hybrid` sizes the Wi-Fi path for the camera's ~0.65 MB/s (160×160 gray8 at ~25 fps):
64 kB MQTT frames (one frame record must fit one), a 256 kB window with ACK-clocked sending, a 4 MB
PSRAM ring (~3 s of frames, minutes of PPG) and a 32 kB TCP send buffer (ESP-IDF's 5.7 kB caps TLS
at ~150-300 kB/s). **Not yet measured on hardware.** Check on the first run: `cam_fps` ≈ 25 and
`cam_drop` flat in the S line, `heap` (internal RAM: Wi-Fi + TLS + TCP buffers + camera DMA), and the
status message's `buf` / `rtx`. Too slow → `CAM FPS=12` (or a smaller crop); still dropping with a good
RSSI → raise `CONFIG_LWIP_TCP_SND_BUF_DEFAULT` if `heap` allows. Watch the PPG for Wi-Fi TX noise on the
shared 3.3 V rail (`CONFIG_PPG_WIFI_TX_POWER_DBM` lowers the current spikes).

## menuconfig → "PPG stream (MAX30102)"

| Menu | Settings | Defaults |
|---|---|---|
| Identity | Device ID (`dev=`), measurement site, board name | FNG01, finger |
| Wiring | I2C port, SDA/SCL GPIO, I2C clock, internal pull-ups, INT GPIO, marker button GPIO, status LED GPIO + polarity | 0, 5/6, 400 kHz, on, −1, −1, 21 active-low |
| Sensor | LED mode (SpO2 red+IR / HR red-only), sample rate 50–3200, on-chip averaging 1–32, pulse width 69–411 µs, ADC range 2048–16384 nA, red/IR LED current (0.1 mA units), FIFO poll period, FIFO almost-full level | SpO2, 400 sps, 1, 411 µs, 16384 nA, 6.4 mA, 5 ms |
| Link | USB Serial/JTAG (USB-C) text lines, USB binary records (camera boards / USB gateway), UART (+ number, baud, TX/RX GPIO), or Wi-Fi + MQTT; TX buffer size | USB, 8192 B (32768 B binary) |
| Camera | OV2640 on/off (USB binary link only), frame size 96×96…640×480, centre crop (gray8), sensor zoom window + clock divider, raw grayscale or JPEG (+ quality), fps cap, auto / fixed exposure + gain, flip / mirror | off; 240×240 gray8, no crop (sdkconfig.camera: crop 160, zoom window 376 / clkdiv 1, driver on core 1), 15 fps (sdkconfig.camera: 0 = no cap), exposure 300, gain 2 |
| Link → Wi-Fi | SSID, password / WPA2-Enterprise (PEAP), fallback networks 2 + 3 (password/open, tried in order when the one before isn't found or keeps refusing), modem sleep, max transmit power, 20 MHz only, SNTP server | UCSD-DEVICE, PSK, off, 20 dBm, off, pool.ntp.org |
| Link → MQTT | broker URI, topic prefix, broker CA (public bundle / private PEM), send period, largest frame, unacknowledged window, store-and-forward buffer, outbox limit (status only), status period, stop when the server goes offline | written by nbe_node.py; 250 ms, 8 kB, 64 kB, 2 MB with PSRAM, 64 kB, 15 s, on |
| Auxiliary sensor streams | auxiliary streams on/off (`$M` lines, protocol v2.1), synthetic demo stream "sweat", camera frame statistics on the board (`cam_feat`) | off, off, off |
| Behaviour | Autostart without `START`, status-line period, die-temperature reporting, quiet logs after boot | off, 1000 ms, on, on |

**Give every board its own Device ID** (e.g. `GLS01` for the glasses, `FNG01` for the finger).
sglab uses it to name files and streams.

Output rate = sample rate ÷ averaging. Not every rate/pulse-width combination is allowed
(the LED pulses must fit in one sample period). The firmware sends a `SENSOR_ERR` warning
for clearly impossible settings, and **reports the real rate as `fs_meas` once per second**.
Always check that `fs_meas` ≈ `fs`.

## What it sends

```
$E,1002000,BOOT,0.2.0-idf*38
$H,proto=1,dev=FNG01,fw=0.2.0-idf,sensor=MAX30102,fs=400,ch=ir|red,led_ma=6.4|6.4,adc=18,pw_us=411,avg=1,sr=400,range_na=16384,site=finger,board=XIAO_ESP32S3,sensor_ok=1*51
$E,1002000,START,*1A
$D,0,1004500,118734,90211*..
...
$S,2002000,fs_meas=400.0,ovf=0,alc_ovf=0,i2c_err=0,tx_drop=0,loop_us_max=180,temp_c=31.25,heap=300000*..
```

| S-line key | Meaning | Healthy |
|---|---|---|
| `fs_meas` | samples actually read in the last period, per second | ≈ `fs` |
| `ovf` | FIFO overflow events since START (samples lost on the sensor side) | 0 |
| `alc_ovf` | ambient-light cancellation overflows (too much ambient light, e.g. sunlight) | 0 |
| `i2c_err` | failed I²C reads | 0 |
| `tx_drop` | bytes the PC didn't read in time (USB stalled / PC busy) | 0 |
| `temp_c` | sensor die temperature | stable |

The sglab live page shows these under **Device report**, and the last report is saved in
`session.json` (`streams[].device_status`).

Commands from the PC: `INFO`, `START`, `STOP` (case-insensitive). If the sensor is missing,
the firmware keeps retrying once per second and answers `START` with a `SENSOR_ERR` event.

## Adding a sensor

To make it selectable in the node builder: add `config/hardware/parts/<id>.toml` (its pins and
settings; see `config/hardware/README.md`) with `driver = "<id>"`, read its pins / settings in the
driver from the node config (`nc_part("<id>", 0)`, `nc_pin()`, `nc_int()`, see `main/nodecfg.h` and
how `camera.c` does it), and list the driver in `drivers()` in `firmware/tools/package.py`. Until a
package has the driver, the builder shows the part greyed out.

Further sensors (sweat glucose / lactate / cortisol / uric acid, temperature, anything ≤ ~20 Hz) and
values computed on the board are **auxiliary streams** (protocol v2.1, `../../PROTOCOL.md`): each has
its own `H` line and sends `$M,<sid>,<seq>,<t_us>,<values>` lines, on any link. The server reads the
`H` line and records and shows the stream; it needs no change for a new sensor.

1. Copy `main/xstream_template.c` (a commented I2C electrochemical front end with a checklist at the
   top) to `main/xstream_<name>.c` and fill in the descriptor: stream id, name, channels, units, rate,
   calibration constants for the `H` line, and `init()` / `read()` for your chip.
2. Give it a stream id in `main/xstream.h` and one `xs_register(&..._stream);` line in
   `register_streams()` in `main/xstream.c`.
3. Add a `PPG_AUX_<NAME>` option to the menu "Auxiliary sensor streams" in `main/Kconfig.projbuild`
   and the file to `srcs` in `main/CMakeLists.txt`.

Try the path first without hardware: menuconfig → Auxiliary sensor streams → enable "Auxiliary
streams" and "Demo stream 'sweat'" (`CONFIG_PPG_AUX=y`, `CONFIG_PPG_AUX_DEMO=y`). The board then sends a
synthetic glucose | lactate stream at 1 Hz (`sensor=DEMO`; turn it off again for real trials):

```
$H,proto=2,dev=FNG01,fw=0.9.0-idf,sid=2,stream=sweat,kind=samples,sensor=DEMO,fs=1,ch=glucose|lactate,unit=uM|mM,site=finger,sensor_ok=1*4E
$M,2,0,1012000,80.5,1.05*58
$S,2002000,fs_meas=400.0,...,sweat_n=1,sweat_err=0,heap=300000*06
```

Healthy: `<stream>_n` grows by `fs` per second, `<stream>_err` stays 0.

**Features computed on the board.** `CONFIG_PPG_CAMERA_EDGE_FEATURES` (camera boards, gray8) makes the
camera task compute brightness, contrast and motion per frame and send them as the stream `cam_feat`
(`kind=features,src=cam,algo=framestats@1`), next to the frames, so the server can compare them with
its own. A task that computes values from its own data calls `xs_push()` / `xs_push_at()` instead of
providing `read()`; see `frame_stats()` in `main/camera.c`.

Not yet run on hardware: the auxiliary task, the demo and the frame statistics are verified by the
host test only (below).

## First test on hardware

1. Flash, open the repo's venv, and run `sglab ports`. The XIAO appears as a USB serial device.
2. Quick manual look (optional): run `python -m serial.tools.miniterm <PORT>`, type `START`
   and Enter. `$D,...` lines should scroll. Type `STOP`. Exit with Ctrl-].
3. Put the port into `config/lab.toml` under `[devices.finger]`. Baud doesn't matter for
   USB-C; for UART, match "UART baud rate".
4. Run a 15 s recording:

   ```bash
   sglab record finger --duration 15 --yes --meta subject_id=S001 --meta protocol=other --meta operator=EV --meta quality=usable --meta keep=n
   ```

   Check: rate ≈ fs, 0 dropped, 0 bad lines. In the saved `session.json`, check
   `device_status.fs_meas` ≈ fs and `clock_fit.b` ≈ 1.000.
5. Finger on the sensor:
   - **Raw IR counts:** should sit well below 262143. If they're pinned at the top, lower the LED current or raise the ADC range. If they're tiny (< ~10 000), raise the LED current.
   - **IR vs red:** IR normally reads higher than red on skin. If they look swapped, swap the `ir[k]`/`red[k]` order in `read_and_send()`; the comment in `max30102.c` marks LED1 = red, LED2 = IR, per the datasheet.

### If something's wrong

| Symptom | Likely cause |
|---|---|
| `SENSOR_ERR MAX30102 not found` | Wiring/power; wrong SDA/SCL GPIO; some cheap breakouts pull SDA/SCL up to 1.8 V. Check with a meter and consider 4.7 kΩ pull-ups to 3.3 V. |
| `fs_meas` far below `fs` | Rate/pulse-width combination not supported → lower the rate or the pulse width |
| `ovf` increasing | FIFO poll period too long, or the task is starved → lower "FIFO poll period" or connect INT |
| `tx_drop` increasing | PC isn't reading (sglab not running, laptop asleep) or the USB hub is overloaded |
| `bad lines` in sglab with UART link | Baud mismatch between menuconfig and `config/lab.toml` |

## Host test (no ESP32 needed)

```bash
firmware/esp-idf/ppg_stream/host_test/run.sh    # also runs inside `pytest`
```

This builds `main/*.c` for the PC against `host_test/stubs/` (stand-in ESP-IDF headers)
and a simulated MAX30102 with a fake clock. It runs six configurations (default, INT pin,
UART link, HR mode at 25 Hz output, too-slow polling, MQTT link with a fake esp-mqtt that
checks every batch holds whole lines), type-checks the Wi-Fi code (PSK, PEAP) against
`host_test/stubs_net/`, and checks every output line with sglab's parser:
- checksums
- sequence continuity
- sample spacing
- channel order
- FIFO-overflow detection

Three more builds turn on the auxiliary streams (`check_xstream.py`): the demo stream on the USB text
link, and demo + camera frame statistics on the USB binary and the hybrid link. Checked: the `H` lines'
fields, `M` checksums, `seq` from 0 after `START`, increasing `t_us`, the demo's values, and the frame
statistics against a recomputation from the received pixels. `xstream_template.c` is compile-checked.

It catches logic and C errors, not ESP-IDF API mismatches; only a real `idf.py build` does that.

## Files

```
CMakeLists.txt          project (ESP-IDF)
sdkconfig.defaults      target esp32s3, 1 kHz tick, console on UART0, 8 MB flash, PSRAM, OTA partitions + rollback
partitions.csv          two ~4 MB app slots for over-the-air updates, nbe_cfg (node-builder config)
sdkconfig.generic       overlay for the node builder's generic image (camera + hybrid, no node identity)
sdkconfig.nbe           (generated, not committed) per-node values from nbe_node.py
sdkconfig.camera        overlay for camera glasses (USB binary link + OV2640), see "Camera glasses"
sdkconfig.hybrid        overlay on top of it: Wi-Fi + USB takeover, sized for the camera, see "Hybrid"
main/Kconfig.projbuild  the menuconfig menu
main/idf_component.yml  managed components (espressif/mqtt, espressif/esp32-camera)
main/app_main.c         tasks: sensor (FIFO → D lines, status, SYNC, start/stop) + commands
main/max30102.c/.h      register-level driver on i2c_master
main/proto.c/.h         line builder with XOR checksum (no printf)
main/link.h             transport interface used by app_main
main/link.c             USB Serial/JTAG or UART transport
main/link_mqtt.c        MQTT transport: batching, store-and-forward, status/LWT, commands, camera frames
                        (PPG first); hybrid link: hands the stream to the USB gateway and back
main/usbgw.c/.h         hybrid link, USB side: gateway heartbeat (PING), commands, envelope writes
main/link_usb_bin.c     USB binary transport (protocol v2 envelopes: text + samples + camera frames)
main/camera.c/.h        OV2640 stream (sid 1 "cam"): capture task, H line, CAM command, S-line stats;
                        frame statistics on the board (sid 3 "cam_feat")
main/xstream.c/.h       auxiliary streams (protocol v2.1): descriptors, H lines, M lines, polling task
main/xstream_demo.c     synthetic demo stream (sid 2 "sweat")
main/xstream_template.c copy-me template for a new sensor (not built), see "Adding a sensor"
main/frame.c/.h         binary records (MQTT frames, USB envelopes, frame records), CRC-32
main/nodecfg.c/.h       node config from the nbe_cfg partition (node builder), else the menuconfig values
main/ota.c/.h           over-the-air update ("OTA <token>" command), rollback if the new build can't reach the broker
main/net.c/.h           Wi-Fi station (PSK or PEAP, up to 3 saved networks), reconnect back-off, SNTP
main/certs/             (generated, not committed) node certificate + key
host_test/              PC build + simulator (USB, UART, MQTT batching, USB binary + fake camera,
                        hybrid Wi-Fi -> USB -> Wi-Fi + broker outage) + output checkers
```
