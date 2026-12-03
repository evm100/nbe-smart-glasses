// Node configuration: the nbe_cfg partition over the menuconfig values (nodecfg.h).
#include "nodecfg.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "esp_log.h"
#include "sdkconfig.h"

#if __has_include("esp_partition.h")  // ESP-IDF build (the host tests hand the blob in directly)
#include "esp_partition.h"
#define NC_HAVE_PARTITION 1
#endif

static const char *TAG = "nodecfg";

#define NC_SUBTYPE 0x40  // data partition subtype of nbe_cfg (partitions.csv)
#define NC_HDR 16        // "NBEC" u16 format, u16 flags, u32 length, u32 crc32
#define NC_FORMAT 1

// ---- menuconfig values (some only exist in some link configurations)
#ifndef CONFIG_PPG_WIFI_SSID
#define CONFIG_PPG_WIFI_SSID ""
#define CONFIG_PPG_WIFI_PASSWORD ""
#define CONFIG_PPG_WIFI_DNS ""
#define CONFIG_PPG_WIFI_SSID2 ""
#define CONFIG_PPG_WIFI_PASSWORD2 ""
#define CONFIG_PPG_WIFI_DNS2 ""
#define CONFIG_PPG_WIFI_SSID3 ""
#define CONFIG_PPG_WIFI_PASSWORD3 ""
#define CONFIG_PPG_WIFI_DNS3 ""
#endif
#ifndef CONFIG_PPG_MQTT_BROKER_URI
#define CONFIG_PPG_MQTT_BROKER_URI ""
#define CONFIG_PPG_MQTT_TOPIC_PREFIX "nbe"
#endif
#ifndef CONFIG_PPG_OTA_URL
#define CONFIG_PPG_OTA_URL ""
#endif
#if CONFIG_PPG_WIFI_AUTH_EAP
#define NC_EAP_USER CONFIG_PPG_WIFI_EAP_USERNAME
#define NC_EAP_ID CONFIG_PPG_WIFI_EAP_IDENTITY
#ifdef CONFIG_PPG_WIFI_EAP_DOMAIN
#define NC_EAP_DOMAIN CONFIG_PPG_WIFI_EAP_DOMAIN
#else
#define NC_EAP_DOMAIN ""
#endif
#else
#define NC_EAP_USER ""
#define NC_EAP_ID ""
#define NC_EAP_DOMAIN ""
#endif

// certificates built into the image (main/certs/, CONFIG_PPG_EMBED_CERTS)
#if CONFIG_PPG_LINK_WIFI && CONFIG_PPG_EMBED_CERTS
extern const char client_crt_start[] asm("_binary_client_crt_start");
extern const char client_key_start[] asm("_binary_client_key_start");
#if CONFIG_PPG_MQTT_CA_PEM
extern const char broker_ca_start[] asm("_binary_broker_ca_crt_start");
#endif
#endif

static nodecfg_t s_cfg;
static bool s_loaded;
static uint8_t *s_test_blob;
static size_t s_test_len;

void nodecfg_test_set_blob(uint8_t *blob, size_t len)
{
    s_test_blob = blob;
    s_test_len = len;
}

static uint32_t crc32_ieee(const uint8_t *p, size_t n)  // zlib.crc32
{
    uint32_t c = 0xFFFFFFFFu;
    for (size_t i = 0; i < n; i++) {
        c ^= p[i];
        for (int k = 0; k < 8; k++) c = (c >> 1) ^ (0xEDB88320u & (0u - (c & 1u)));
    }
    return ~c;
}

static uint32_t rd32(const uint8_t *p) { return p[0] | p[1] << 8 | p[2] << 16 | (uint32_t)p[3] << 24; }
static uint16_t rd16(const uint8_t *p) { return (uint16_t)(p[0] | p[1] << 8); }

// "\n" "\r" "\\" back to the characters, in place
static void unescape(char *s)
{
    char *w = s;
    for (char *r = s; *r; r++) {
        if (*r == '\\' && r[1]) {
            r++;
            *w++ = *r == 'n' ? '\n' : *r == 'r' ? '\r' : *r;
        } else {
            *w++ = *r;
        }
    }
    *w = 0;
}

static void set_kv(nodecfg_t *c, char *key, const char *val)
{
    if (strcmp(key, "node.id") == 0) c->device_id = val;
    else if (strcmp(key, "node.site") == 0) c->site = val;
    else if (strcmp(key, "node.board") == 0) c->board_name = val;
    else if (strcmp(key, "node.layout") == 0) c->layout = val;
    else if (strcmp(key, "link.wifi") == 0) c->wifi = val[0] == '1';
    else if (strcmp(key, "mqtt.uri") == 0) c->mqtt_uri = val;
    else if (strcmp(key, "mqtt.prefix") == 0) c->mqtt_prefix = val;
    else if (strcmp(key, "mqtt.ca") == 0) { if (strcmp(val, "bundle") == 0) c->ca_pem = NULL; }
    else if (strcmp(key, "mqtt.ca_pem") == 0) c->ca_pem = val;
    else if (strcmp(key, "ota.url") == 0) c->ota_url = val;
    else if (strcmp(key, "cert.crt") == 0) c->client_crt = val;
    else if (strcmp(key, "cert.key") == 0) c->client_key = val;
    else if (strncmp(key, "wifi.", 5) == 0) {
        char *end;
        long n = strtol(key + 5, &end, 10);
        if (n < 1 || n > NC_MAX_WIFI || *end != '.') return;
        nc_wifi_t *w = &c->net[n - 1];
        const char *f = end + 1;
        if (strcmp(f, "ssid") == 0) w->ssid = val;
        else if (strcmp(f, "pass") == 0) w->pass = val;
        else if (strcmp(f, "dns") == 0) w->dns = val;
        else if (strcmp(f, "eap_user") == 0) w->eap_user = val;
        else if (strcmp(f, "eap_id") == 0) w->eap_id = val;
        else if (strcmp(f, "eap_domain") == 0) w->eap_domain = val;
    } else if (strncmp(key, "part.", 5) == 0) {
        char *end;
        long n = strtol(key + 5, &end, 10);
        if (n < 0 || n >= NC_MAX_PARTS || *end != '.') {
            ESP_LOGW(TAG, "ignored %s (at most %d parts)", key, NC_MAX_PARTS);
            return;
        }
        if (n >= c->n_parts) c->n_parts = (int)n + 1;
        nc_part_t *p = &c->part[n];
        const char *f = end + 1;
        if (strcmp(f, "type") == 0) {
            p->type = val;
        } else if (p->n < NC_MAX_KV) {
            p->key[p->n] = f;
            p->val[p->n++] = val;
        } else {
            ESP_LOGW(TAG, "ignored %s (at most %d values per part)", key, NC_MAX_KV);
        }
    }
    // unknown keys: from a newer server, ignored
}

int nodecfg_parse(uint8_t *blob, size_t len, nodecfg_t *c)
{
    if (len < NC_HDR || memcmp(blob, "NBEC", 4) != 0) {
        snprintf(c->error, sizeof c->error, "no node config");
        return -1;
    }
    uint32_t n = rd32(blob + 8), crc = rd32(blob + 12);
    if (rd16(blob + 4) != NC_FORMAT) {
        snprintf(c->error, sizeof c->error, "config format %u not supported", rd16(blob + 4));
        return -1;
    }
    if (n > len - NC_HDR || crc32_ieee(blob + NC_HDR, n) != crc) {
        snprintf(c->error, sizeof c->error, "config CRC mismatch");
        return -1;
    }
    // lines in place: every line ends with '\n' (also the last), which becomes the strings' NUL
    char *body = (char *)blob + NC_HDR;
    if (n == 0 || body[n - 1] != '\n') {
        snprintf(c->error, sizeof c->error, "config body not terminated");
        return -1;
    }
    body[n - 1] = 0;
    nodecfg_t t = *c;
    t.n_parts = 0;
    memset(t.part, 0, sizeof t.part);
    memset(t.net, 0, sizeof t.net);
    t.ca_pem = NULL;
    t.client_crt = t.client_key = NULL;
    t.ota_url = "";
    t.layout = "";
    t.wifi = false;
    for (char *line = body; line && *line;) {
        char *nl = strchr(line, '\n');
        if (nl) *nl = 0;
        char *eq = strchr(line, '=');
        if (eq) {
            *eq = 0;
            unescape(eq + 1);
            set_kv(&t, line, eq + 1);
        }
        line = nl ? nl + 1 : NULL;
    }
    if (!t.device_id || !t.device_id[0]) {
        snprintf(c->error, sizeof c->error, "config has no node.id");
        return -1;
    }
    for (int i = 0; i < t.n_parts; i++) {
        if (!t.part[i].type) t.part[i].type = "";  // a gap in the numbering: an unused slot
    }
    for (int i = 0; i < NC_MAX_WIFI; i++) {
        nc_wifi_t *w = &t.net[i];
        const char **f[] = {&w->ssid, &w->pass, &w->dns, &w->eap_user, &w->eap_id, &w->eap_domain};
        for (size_t k = 0; k < sizeof f / sizeof f[0]; k++) {
            if (!*f[k]) *f[k] = "";
        }
    }
    t.from_blob = true;
    t.error[0] = 0;
    t.crc = crc;
    *c = t;
    return 0;
}

static void defaults(nodecfg_t *c)
{
    memset(c, 0, sizeof *c);
    c->device_id = CONFIG_PPG_DEVICE_ID;
    c->site = CONFIG_PPG_SITE;
    c->board_name = CONFIG_PPG_BOARD_NAME;
    c->layout = "";
    c->mqtt_uri = CONFIG_PPG_MQTT_BROKER_URI;
    c->mqtt_prefix = CONFIG_PPG_MQTT_TOPIC_PREFIX;
    c->ota_url = CONFIG_PPG_OTA_URL;
    const char *ssid[] = {CONFIG_PPG_WIFI_SSID, CONFIG_PPG_WIFI_SSID2, CONFIG_PPG_WIFI_SSID3};
    const char *pass[] = {CONFIG_PPG_WIFI_PASSWORD, CONFIG_PPG_WIFI_PASSWORD2, CONFIG_PPG_WIFI_PASSWORD3};
    const char *dns[] = {CONFIG_PPG_WIFI_DNS, CONFIG_PPG_WIFI_DNS2, CONFIG_PPG_WIFI_DNS3};
    for (int i = 0; i < NC_MAX_WIFI; i++) {
        c->net[i] = (nc_wifi_t){.ssid = ssid[i], .pass = pass[i], .dns = dns[i],
                                .eap_user = i == 0 ? NC_EAP_USER : "", .eap_id = i == 0 ? NC_EAP_ID : "",
                                .eap_domain = i == 0 ? NC_EAP_DOMAIN : ""};
    }
#if CONFIG_PPG_LINK_WIFI && CONFIG_PPG_EMBED_CERTS
    c->client_crt = client_crt_start;
    c->client_key = client_key_start;
#if CONFIG_PPG_MQTT_CA_PEM
    c->ca_pem = broker_ca_start;
#endif
#endif
    c->wifi = c->client_crt != NULL;  // an image without certificates can only use the USB gateway
    // the parts this image was built with; their settings are the menuconfig values (accessor defaults)
    c->part[c->n_parts++].type = "max30102";
#if CONFIG_PPG_CAMERA
    c->part[c->n_parts++].type = "ov2640";
#endif
#if CONFIG_PPG_STATUS_LED_GPIO >= 0
    c->part[c->n_parts++].type = "status_led";
#endif
#if CONFIG_PPG_BUTTON_GPIO >= 0
    c->part[c->n_parts++].type = "button";
#endif
}

static void load(void)
{
    defaults(&s_cfg);
#if CONFIG_PPG_NODECFG
    uint8_t *blob = NULL;
    size_t len = 0;
    if (s_test_blob) {
        blob = s_test_blob;
        len = s_test_len;
    }
#ifdef NC_HAVE_PARTITION
    else {
        const esp_partition_t *part = esp_partition_find_first(ESP_PARTITION_TYPE_DATA, NC_SUBTYPE, "nbe_cfg");
        if (!part) {
            ESP_LOGI(TAG, "no nbe_cfg partition: menuconfig settings");
            return;
        }
        len = part->size;
        blob = malloc(len + 1);  // kept for the program's lifetime: the config points into it
        if (!blob) {
            snprintf(s_cfg.error, sizeof s_cfg.error, "out of memory");
            return;
        }
        if (esp_partition_read(part, 0, blob, len) != ESP_OK) {
            snprintf(s_cfg.error, sizeof s_cfg.error, "nbe_cfg read failed");
            free(blob);
            return;
        }
        blob[len] = 0;
    }
#endif
    if (!blob) return;
    if (nodecfg_parse(blob, len, &s_cfg) != 0) {
        // an erased partition is normal (flashed the old way): menuconfig settings, quietly
        if (blob[0] == 0xFF) s_cfg.error[0] = 0;
        else ESP_LOGE(TAG, "%s - using the menuconfig settings", s_cfg.error);
#ifdef NC_HAVE_PARTITION
        if (blob != s_test_blob) free(blob);
#endif
        return;
    }
    ESP_LOGI(TAG, "node %s (%s), %d parts, Wi-Fi %s, config %08lx", s_cfg.device_id, s_cfg.site, s_cfg.n_parts,
             s_cfg.wifi ? "on" : "off", (unsigned long)s_cfg.crc);
#endif
}

const nodecfg_t *nodecfg(void)
{
    if (!s_loaded) {  // first call: app_main, before any task starts
        s_loaded = true;
        load();
    }
    return &s_cfg;
}

const nc_part_t *nc_part(const char *type, int idx)
{
    const nodecfg_t *c = nodecfg();
    for (int i = 0; i < c->n_parts; i++) {
        if (c->part[i].type && strcmp(c->part[i].type, type) == 0 && idx-- == 0) return &c->part[i];
    }
    return NULL;
}

static const char *find(const nc_part_t *p, const char *prefix, const char *name)
{
    if (!p) return NULL;
    size_t pl = strlen(prefix);
    for (int i = 0; i < p->n; i++) {
        if (strncmp(p->key[i], prefix, pl) == 0 && strcmp(p->key[i] + pl, name) == 0) return p->val[i];
    }
    return NULL;
}

static int to_int(const char *v, int def)
{
    if (!v || !*v) return def;
    char *end;
    long x = strtol(v, &end, 10);
    return *end ? def : (int)x;
}

int nc_pin(const nc_part_t *p, const char *role, int def) { return to_int(find(p, "pin.", role), def); }
int nc_int(const nc_part_t *p, const char *key, int def) { return to_int(find(p, "set.", key), def); }

bool nc_bool(const nc_part_t *p, const char *key, bool def)
{
    const char *v = find(p, "set.", key);
    return v ? (v[0] == '1' || v[0] == 't' || v[0] == 'y') : def;
}

const char *nc_str(const nc_part_t *p, const char *key, const char *def)
{
    const char *v = find(p, "set.", key);
    return v ? v : def;
}
