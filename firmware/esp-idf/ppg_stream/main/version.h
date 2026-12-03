#pragma once
// Sent as fw= in the H header line and in the MQTT status message.
// 0.9.0: protocol v2.1 - auxiliary streams (xstream.c: $M lines, CONFIG_PPG_AUX) and camera frame
//        statistics computed on the board (CONFIG_PPG_CAMERA_EDGE_FEATURES). Both off by default:
//        a build without them sends what 0.8.0 sent.
// 0.10.0: node builder - settings from the nbe_cfg partition (nodecfg.c) when it holds a config;
//         one generic image for every XIAO ESP32-S3 node (sdkconfig.generic). Without the partition
//         (or with it empty) a build behaves exactly like 0.9.0.
#define PPG_FW_VERSION "0.10.0-idf"
