// Node configuration from the `nbe_cfg` flash partition (CONFIG_PPG_NODECFG), written by the node
// builder on the server's Nodes page (Web Serial flashing) - see src/sglab/hardware.py for the format:
//
//   "NBEC" | format u16 = 1 | flags u16 | length u32 | crc32 u32 (of the body) | body | 0xFF...
//   body = lines key=value (values escaped \\ \n \r), e.g.
//     node.id=GLS03            node.site=glasses       node.board=XIAO-ESP32S3-Sense
//     link.wifi=1              wifi.1.ssid=...         wifi.1.pass=...    (wifi.1..3, .dns .eap_user ...)
//     mqtt.uri=mqtts://...     mqtt.prefix=nbe         mqtt.ca=bundle|pem  mqtt.ca_pem=...  ota.url=...
//     cert.crt=-----BEGIN...   cert.key=...
//     part.0.type=max30102     part.0.pin.sda=5        part.0.set.sample_rate=1000
//
// With a valid blob, the blob is the whole truth about identity, link and hardware: a part that
// isn't listed is not there (no camera, no LED...), whatever the image was built with.
// Without one (older partition table, never written, bad CRC) everything is as in menuconfig: the
// Kconfig values are the defaults every accessor falls back to, and the parts the image was built
// with (MAX30102, the camera with CONFIG_PPG_CAMERA, LED / button with their GPIO >= 0) are present.
#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define NC_MAX_PARTS 8
#define NC_MAX_KV 32  // pins + settings of one part
#define NC_MAX_WIFI 3

typedef struct {
    const char *type;                 // driver name: "max30102", "ov2640", "status_led", "button", ...
    int n;
    const char *key[NC_MAX_KV];       // "pin.sda", "set.mode"
    const char *val[NC_MAX_KV];
} nc_part_t;

typedef struct {
    const char *ssid, *pass, *dns, *eap_user, *eap_id, *eap_domain;  // "" = not set
} nc_wifi_t;

typedef struct {
    bool from_blob;          // settings came from nbe_cfg (false = menuconfig values)
    char error[64];          // why there is no blob ("" = there is one / no partition at all)
    uint32_t crc;            // of the blob body (0 without)
    const char *device_id, *site, *board_name, *layout;  // layout: the builder's layout CRC ("" = none)
    bool wifi;               // Wi-Fi + MQTT allowed (hybrid images: false = USB gateway only)
    nc_wifi_t net[NC_MAX_WIFI];
    const char *mqtt_uri, *mqtt_prefix, *ota_url;
    const char *ca_pem;      // NULL = check the broker against the ESP-IDF CA bundle
    const char *client_crt, *client_key;  // NULL = none (an image built without main/certs/)
    int n_parts;
    nc_part_t part[NC_MAX_PARTS];
} nodecfg_t;

// Loads nbe_cfg on the first call (ESP-IDF builds); always returns a filled-in config.
const nodecfg_t *nodecfg(void);

// The idx-th configured part of a type (0 = first), NULL = not on this node.
const nc_part_t *nc_part(const char *type, int idx);
// Value of "pin.<role>" / "set.<key>" of a part; `def` when the part doesn't say (or p == NULL).
int nc_pin(const nc_part_t *p, const char *role, int def);
int nc_int(const nc_part_t *p, const char *key, int def);
bool nc_bool(const nc_part_t *p, const char *key, bool def);
const char *nc_str(const nc_part_t *p, const char *key, const char *def);

// Parses a blob (host-testable). `blob` is modified in place (values unescaped) and must stay alive:
// the config points into it. Fields the blob doesn't set keep what `out` held. 0 = ok, else -1 and
// a reason in out->error.
int nodecfg_parse(uint8_t *blob, size_t len, nodecfg_t *out);
// Host tests: use this blob instead of reading the partition (before the first nodecfg() call).
void nodecfg_test_set_blob(uint8_t *blob, size_t len);
