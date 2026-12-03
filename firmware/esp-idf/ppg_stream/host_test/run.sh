#!/usr/bin/env bash
# Build the firmware sources for the PC against stub ESP-IDF headers + a simulated
# MAX30102, run 5 configurations, and check the output with the PC-side parser.
# Needs gcc and the repo's Python env (sglab). No ESP-IDF required.
set -euo pipefail
cd "$(dirname "$0")"
CF="-std=gnu17 -Wall -Wextra -Werror -Wno-unused-parameter -Istubs -I. -I../main"
SRC="sim.c ../main/max30102.c ../main/proto.c ../main/diag.c ../main/nodecfg.c ../main/link.c"
gcc $CF -o sim $SRC
gcc $CF -DCONFIG_PPG_INT_GPIO=3 -o sim_int $SRC
gcc $CF -DTEST_UART -o sim_uart $SRC
gcc $CF -DTEST_HR_MODE -DCONFIG_PPG_SAMPLE_RATE_HZ=100 -DCONFIG_PPG_SAMPLE_AVG_N=4 -o sim_hr $SRC
gcc $CF -DCONFIG_PPG_FIFO_POLL_MS=100 -o sim_slow $SRC
# MQTT link: run the real batching code against a fake esp-mqtt (each batch must hold whole lines)
MQ="-DTEST_MQTT -Istubs_net"
gcc $CF $MQ -o sim_mqtt sim.c ../main/max30102.c ../main/proto.c ../main/diag.c ../main/nodecfg.c ../main/frame.c ../main/link_mqtt.c mqtt_fake.c
# camera glasses: USB binary link + fake OV2640 (frames + samples in envelopes, checked below)
gcc $CF -DTEST_USB_BIN -Istubs_cam -o sim_usbbin sim.c ../main/max30102.c ../main/proto.c ../main/diag.c \
    ../main/nodecfg.c ../main/frame.c ../main/link_usb_bin.c ../main/camera.c
# hybrid camera glasses: Wi-Fi + MQTT with USB gateway takeover (fake broker + fake USB gateway)
gcc $CF -DTEST_HYBRID -Istubs_net -Istubs_cam -o sim_hybrid sim.c ../main/max30102.c ../main/proto.c ../main/diag.c \
    ../main/nodecfg.c ../main/frame.c ../main/link_mqtt.c ../main/usbgw.c ../main/camera.c mqtt_fake.c
# ... and PPG first: a 2 s broker outage with a 128 kB ring costs camera frames, never samples
gcc $CF -DTEST_HYBRID -DTEST_OUTAGE -DCONFIG_PPG_MQTT_RING_KB=128 -Istubs_net -Istubs_cam -o sim_hybrid_outage sim.c \
    ../main/max30102.c ../main/proto.c ../main/diag.c ../main/nodecfg.c ../main/frame.c ../main/link_mqtt.c ../main/usbgw.c \
    ../main/camera.c mqtt_fake.c
# camera controls: "CAM WIN=280 MODE=CIF CLK=1 EXP=200" mid-stream + sensor frames the driver replaced (cam_miss)
gcc $CF -DTEST_HYBRID -DTEST_CAM_MISS -Istubs_net -Istubs_cam -o sim_cam_miss sim.c ../main/max30102.c ../main/proto.c \
    ../main/diag.c ../main/nodecfg.c ../main/frame.c ../main/link_mqtt.c ../main/usbgw.c ../main/camera.c mqtt_fake.c
# protocol v2.1, auxiliary streams (TEST_AUX = PPG_AUX + PPG_AUX_DEMO, + PPG_CAMERA_EDGE_FEATURES on the
# camera builds): the demo stream on the plain USB text link, and with the camera's frame statistics
# on the USB binary and the hybrid link
XS="-DTEST_AUX ../main/xstream.c ../main/xstream_demo.c"
gcc $CF -o sim_aux $SRC $XS
gcc $CF -DTEST_USB_BIN -Istubs_cam -o sim_aux_usbbin sim.c ../main/max30102.c ../main/proto.c ../main/diag.c \
    ../main/nodecfg.c ../main/frame.c ../main/link_usb_bin.c ../main/camera.c $XS
gcc $CF -DTEST_HYBRID -Istubs_net -Istubs_cam -o sim_aux_hybrid sim.c ../main/max30102.c ../main/proto.c ../main/diag.c \
    ../main/nodecfg.c ../main/frame.c ../main/link_mqtt.c ../main/usbgw.c ../main/camera.c mqtt_fake.c $XS
# the copy-me sensor template is not part of any build: keep it compiling
gcc $CF -DCONFIG_PPG_AUX=1 -DCONFIG_PPG_AUX_TEMPLATE=1 -fsyntax-only ../main/xstream_template.c
# compile-check the Wi-Fi code and the other Kconfig variants against stub headers
gcc $CF $MQ -fsyntax-only ../main/net.c
gcc $CF $MQ -DTEST_EAP -fsyntax-only ../main/net.c
# node builder: the generic hybrid image, configured by an nbe_cfg blob (sglab.hardware makes it)
gcc $CF -DTEST_HYBRID -DTEST_NODECFG -Istubs_net -Istubs_cam -o sim_nodecfg sim.c ../main/max30102.c ../main/proto.c \
    ../main/diag.c ../main/nodecfg.c ../main/frame.c ../main/link_mqtt.c ../main/usbgw.c ../main/camera.c mqtt_fake.c
gcc $CF $MQ -DTEST_CA_PEM -fsyntax-only ../main/link_mqtt.c
./sim 3 > out_default.txt 2>/dev/null
./sim_int 3 > out_int.txt 2>/dev/null
./sim_uart 2 > out_uart.txt 2>/dev/null
./sim_hr 3 > out_hr.txt 2>/dev/null
./sim_slow 3 > out_slow.txt 2>/dev/null
rm -f frames_mqtt.bin
./sim_mqtt 6 > out_mqtt_usb.txt 2>mqtt_log.txt || { cat mqtt_log.txt; exit 1; }
grep "mqtt frames" mqtt_log.txt
# the server side: reassemble the frames as sglab does (duplicates dropped, gap -> RESEND)
"${PYTHON:-python3}" - <<'PY'
import struct
from sglab.framing import FrameReceiver
rx, out, raw = FrameReceiver(), [], open("frames_mqtt.bin", "rb").read()
i = 0
while i < len(raw):
    n, = struct.unpack_from("<I", raw, i); i += 4
    lines, _ = rx.feed(raw[i:i + n], now=i); i += n
    out += lines
open("out_mqtt.txt", "w", newline="").write("".join(out))
print("framing:", rx.stats)
assert rx.stats["gaps"] >= 1 and rx.stats["lost_bytes"] == 0 and rx.stats["bad_frames"] == 0
PY
./sim_usbbin 3 > out_usbbin.bin 2>usbbin_log.txt || { cat usbbin_log.txt; exit 1; }
grep "usb bin" usbbin_log.txt
"${PYTHON:-python3}" check_usbbin.py out_usbbin.bin
rm -f frames_mqtt.bin
./sim_hybrid 8 > out_hybrid_usb.bin 2>hybrid_log.txt || { cat hybrid_log.txt; exit 1; }
grep "hybrid:" hybrid_log.txt
"${PYTHON:-python3}" check_hybrid.py out_hybrid_usb.bin
rm -f frames_mqtt.bin
./sim_hybrid_outage 8 > out_hybrid_usb.bin 2>hybrid_log.txt || { cat hybrid_log.txt; exit 1; }
grep "hybrid:" hybrid_log.txt
"${PYTHON:-python3}" check_hybrid.py out_hybrid_usb.bin --outage
rm -f frames_mqtt.bin
./sim_cam_miss 8 > out_cam.bin 2>cam_log.txt || { cat cam_log.txt; exit 1; }
"${PYTHON:-python3}" check_cam.py out_cam.bin cam_log.txt
"${PYTHON:-python3}" check_output.py
./sim_aux 12 > out_aux.txt 2>/dev/null
"${PYTHON:-python3}" check_xstream.py text out_aux.txt
./sim_aux_usbbin 12 > out_aux_usbbin.bin 2>usbbin_log.txt || { cat usbbin_log.txt; exit 1; }
"${PYTHON:-python3}" check_xstream.py usbbin out_aux_usbbin.bin
rm -f frames_mqtt.bin
./sim_aux_hybrid 12 > out_aux_hybrid.bin 2>hybrid_log.txt || { cat hybrid_log.txt; exit 1; }
"${PYTHON:-python3}" check_xstream.py hybrid out_aux_hybrid.bin
for case in camera ppg damaged; do
  "${PYTHON:-python3}" check_nodecfg.py make "$case" nodecfg_$case.bin
  rm -f frames_mqtt.bin
  NODECFG_BLOB=nodecfg_$case.bin ./sim_nodecfg 4 > out_nodecfg.bin 2>nodecfg_log.txt || { cat nodecfg_log.txt; exit 1; }
  grep "nodecfg:" nodecfg_log.txt
  "${PYTHON:-python3}" check_nodecfg.py check "$case" out_nodecfg.bin nodecfg_log.txt
done
rm -f sim sim_int sim_uart sim_hr sim_slow sim_mqtt mqtt_log.txt frames_mqtt.bin out_mqtt_usb.txt \
      sim_usbbin out_usbbin.bin usbbin_log.txt sim_hybrid sim_hybrid_outage out_hybrid_usb.bin hybrid_log.txt \
      sim_aux sim_aux_usbbin sim_aux_hybrid out_aux_usbbin.bin out_aux_hybrid.bin \
      sim_cam_miss out_cam.bin cam_log.txt sim_nodecfg out_nodecfg.bin nodecfg_log.txt nodecfg_*.bin
