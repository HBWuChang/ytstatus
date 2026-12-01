/*
 * ESP32-C3 BLE HID keyboard bridge.
 *
 * USB Serial/JTAG protocol (115200 8N1):
 *   Events (device -> Mac):
 *     BOOT <version>
 *     STATE CONNECTED | STATE DISCONNECTED
 *     EVENT READY
 *     EVENT CONNECT
 *     EVENT SECURED
 *     EVENT DISCONNECT <reason>
 *     PONG
 *   Commands (Mac -> device, one per line):
 *     PING
 *     STATUS
 *     TYPE <ascii text>
 *     KEY <hex usage id>   (e.g. KEY 04 = 'a', KEY 28 = Enter)
 *     HELP
 */

#include <ctype.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_log.h"
#include "nvs_flash.h"

#include "esp_hidd.h"
#include "esp_hid_gap.h"

#if CONFIG_BT_NIMBLE_ENABLED
#include "host/ble_hs.h"
#include "host/ble_gap.h"
#include "nimble/nimble_port.h"
#include "nimble/nimble_port_freertos.h"
#endif

static const char *TAG = "BTLOCK_HID";
static const char *DEVICE_NAME = "BTLock Keyboard";
static const char *FW_VERSION = "btlock-hid 0.1";

static esp_hidd_dev_t *s_hid_dev = NULL;
static volatile bool s_connected = false;
static volatile bool s_secured = false;

/* Keyboard report map: 8-byte input report, report ID 1. */
static const unsigned char keyboard_report_map[] = {
    0x05, 0x01,        // Usage Page (Generic Desktop)
    0x09, 0x06,        // Usage (Keyboard)
    0xA1, 0x01,        // Collection (Application)
    0x85, 0x01,        //   Report ID (1)
    0x05, 0x07,        //   Usage Page (Keyboard/Keypad)
    0x19, 0xE0,        //   Usage Minimum (0xE0)
    0x29, 0xE7,        //   Usage Maximum (0xE7)
    0x15, 0x00,        //   Logical Minimum (0)
    0x25, 0x01,        //   Logical Maximum (1)
    0x75, 0x01,        //   Report Size (1)
    0x95, 0x08,        //   Report Count (8)
    0x81, 0x02,        //   Input (Data,Var,Abs)
    0x95, 0x01,        //   Report Count (1)
    0x75, 0x08,        //   Report Size (8)
    0x81, 0x03,        //   Input (Const)
    0x95, 0x05,        //   Report Count (5)
    0x75, 0x01,        //   Report Size (1)
    0x05, 0x08,        //   Usage Page (LEDs)
    0x19, 0x01,        //   Usage Minimum (Num Lock)
    0x29, 0x05,        //   Usage Maximum (Kana)
    0x91, 0x02,        //   Output (Data,Var,Abs)
    0x95, 0x01,        //   Report Count (1)
    0x75, 0x03,        //   Report Size (3)
    0x91, 0x03,        //   Output (Const)
    0x95, 0x05,        //   Report Count (5)
    0x75, 0x08,        //   Report Size (8)
    0x15, 0x00,        //   Logical Minimum (0)
    0x25, 0x65,        //   Logical Maximum (101)
    0x05, 0x07,        //   Usage Page (Keyboard/Keypad)
    0x19, 0x00,        //   Usage Minimum (0x00)
    0x29, 0x65,        //   Usage Maximum (0x65)
    0x81, 0x00,        //   Input (Data,Array,Abs)
    0xC0               // End Collection
};

static esp_hid_raw_report_map_t report_maps[] = {
    {
        .data = keyboard_report_map,
        .len = sizeof(keyboard_report_map),
    },
};

static esp_hid_device_config_t hid_config = {
    .vendor_id = 0x16C0,
    .product_id = 0x05DF,
    .version = 0x0100,
    .device_name = "BTLock Keyboard",
    .manufacturer_name = "Espressif",
    .serial_number = "btlock-01",
    .report_maps = report_maps,
    .report_maps_len = 1,
};

/* Called by esp_hid_gap.c after LE encryption succeeds. */
void ble_hid_task_start_up(void)
{
    if (!s_secured) {
        s_secured = true;
        printf("EVENT SECURED\n");
        fflush(stdout);
    }
}

static void publish_state(void)
{
    printf("STATE %s\n", s_connected ? "CONNECTED" : "DISCONNECTED");
    fflush(stdout);
}

static uint8_t ascii_to_usage(char ch, uint8_t *modifier)
{
    *modifier = 0;

    if (ch >= 'a' && ch <= 'z') {
        return (uint8_t)(0x04 + (ch - 'a'));
    }
    if (ch >= 'A' && ch <= 'Z') {
        *modifier = 0x02; // Left Shift
        return (uint8_t)(0x04 + (ch - 'A'));
    }
    if (ch >= '1' && ch <= '9') {
        return (uint8_t)(0x1E + (ch - '1'));
    }

    switch (ch) {
    case '0': *modifier = 0; return 0x27;
    case '\n':
    case '\r': return 0x28; // Enter
    case '\t': return 0x2B;
    case ' ': return 0x2C;
    case '-': return 0x2D;
    case '_': *modifier = 0x02; return 0x2D;
    case '=': return 0x2E;
    case '+': *modifier = 0x02; return 0x2E;
    case '[': return 0x2F;
    case '{': *modifier = 0x02; return 0x2F;
    case ']': return 0x30;
    case '}': *modifier = 0x02; return 0x30;
    case '\\': return 0x31;
    case '|': *modifier = 0x02; return 0x31;
    case ';': return 0x33;
    case ':': *modifier = 0x02; return 0x33;
    case '\'': return 0x34;
    case '"': *modifier = 0x02; return 0x34;
    case '`': return 0x35;
    case '~': *modifier = 0x02; return 0x35;
    case ',': return 0x36;
    case '<': *modifier = 0x02; return 0x36;
    case '.': return 0x37;
    case '>': *modifier = 0x02; return 0x37;
    case '/': return 0x38;
    case '?': *modifier = 0x02; return 0x38;
    case '!': *modifier = 0x02; return 0x1E;
    case '@': *modifier = 0x02; return 0x1F;
    case '#': *modifier = 0x02; return 0x20;
    case '$': *modifier = 0x02; return 0x21;
    case '%': *modifier = 0x02; return 0x22;
    case '^': *modifier = 0x02; return 0x23;
    case '&': *modifier = 0x02; return 0x24;
    case '*': *modifier = 0x02; return 0x25;
    case '(': *modifier = 0x02; return 0x26;
    case ')': *modifier = 0x02; return 0x27;
    default: return 0;
    }
}

static esp_err_t send_report(uint8_t modifier, uint8_t usage)
{
    if (s_hid_dev == NULL) {
        return ESP_ERR_INVALID_STATE;
    }

    uint8_t report[8] = {modifier, 0, usage, 0, 0, 0, 0, 0};
    esp_err_t err = esp_hidd_dev_input_set(s_hid_dev, 0, 1, report, sizeof(report));
    if (err != ESP_OK) {
        return err;
    }

    vTaskDelay(pdMS_TO_TICKS(12));

    memset(report, 0, sizeof(report));
    return esp_hidd_dev_input_set(s_hid_dev, 0, 1, report, sizeof(report));
}

static void type_text(const char *text)
{
    for (const char *p = text; *p != '\0'; p++) {
        uint8_t modifier = 0;
        uint8_t usage = ascii_to_usage(*p, &modifier);
        if (usage == 0) {
            continue;
        }
        send_report(modifier, usage);
        vTaskDelay(pdMS_TO_TICKS(8));
    }
}

static void print_help(void)
{
    printf("HELP PING | STATUS | TYPE <text> | KEY <hex usage> | DISCONNECT | ADV\n");
    fflush(stdout);
}

static int terminate_connections(void)
{
#if CONFIG_BT_NIMBLE_ENABLED
    uint16_t handle = esp_hid_ble_conn_handle();
    if (handle == 0xFFFF) {
        return 0;
    }
    return ble_gap_terminate(handle, BLE_ERR_REM_USER_CONN_TERM) == 0 ? 1 : 0;
#else
    return 0;
#endif
}

static void handle_command(char *line)
{
    while (*line == ' ' || *line == '\t') {
        line++;
    }
    if (*line == '\0') {
        return;
    }

    if (strcasecmp(line, "PING") == 0) {
        printf("PONG\n");
        fflush(stdout);
        return;
    }

    if (strcasecmp(line, "STATUS") == 0) {
        publish_state();
        if (s_secured) {
            printf("EVENT SECURED\n");
            fflush(stdout);
        }
        return;
    }

    if (strcasecmp(line, "HELP") == 0) {
        print_help();
        return;
    }

    if (strncasecmp(line, "TYPE ", 5) == 0) {
        if (!s_secured) {
            printf("ERR NOT_SECURED\n");
            fflush(stdout);
            return;
        }
        type_text(line + 5);
        printf("OK TYPED\n");
        fflush(stdout);
        return;
    }

    if (strncasecmp(line, "KEY ", 4) == 0) {
        if (!s_secured) {
            printf("ERR NOT_SECURED\n");
            fflush(stdout);
            return;
        }
        char *end = NULL;
        unsigned long usage = strtoul(line + 4, &end, 16);
        if (end == line + 4 || usage == 0 || usage > 0xFF) {
            printf("ERR BAD_KEY\n");
            fflush(stdout);
            return;
        }
        send_report(0, (uint8_t)usage);
        printf("OK KEY %02lX\n", usage);
        fflush(stdout);
        return;
    }

    if (strcasecmp(line, "DISCONNECT") == 0) {
        int count = terminate_connections();
        printf("OK DISCONNECT %d\n", count);
        fflush(stdout);
        return;
    }

    if (strcasecmp(line, "ADV") == 0) {
        int err = esp_hid_ble_gap_adv_start();
        printf("OK ADV %d\n", err);
        fflush(stdout);
        return;
    }

    printf("ERR UNKNOWN_COMMAND\n");
    fflush(stdout);
}

static void serial_task(void *arg)
{
    char line[192];
    size_t length = 0;

    setvbuf(stdin, NULL, _IONBF, 0);

    for (;;) {
        int ch = fgetc(stdin);
        if (ch == EOF) {
            vTaskDelay(pdMS_TO_TICKS(20));
            continue;
        }

        if (ch == '\r' || ch == '\n') {
            if (length > 0) {
                line[length] = '\0';
                handle_command(line);
                length = 0;
            }
            continue;
        }

        if (length < sizeof(line) - 1) {
            line[length++] = (char)ch;
        }
    }
}

static void hidd_event_callback(void *handler_args, esp_event_base_t base, int32_t id, void *event_data)
{
    esp_hidd_event_data_t *param = (esp_hidd_event_data_t *)event_data;

    switch ((esp_hidd_event_t)id) {
    case ESP_HIDD_START_EVENT:
        printf("EVENT READY\n");
        fflush(stdout);
        int adv_err = esp_hid_ble_gap_adv_start();
        printf("EVENT ADVERTISING %d\n", adv_err);
        fflush(stdout);
        break;

    case ESP_HIDD_CONNECT_EVENT:
        s_connected = true;
        s_secured = false;
        printf("EVENT CONNECT\n");
        publish_state();
        break;

    case ESP_HIDD_DISCONNECT_EVENT:
        s_connected = false;
        s_secured = false;
        printf("EVENT DISCONNECT %d\n", param->disconnect.reason);
        publish_state();
        int disc_adv_err = esp_hid_ble_gap_adv_start();
        printf("EVENT ADVERTISING %d\n", disc_adv_err);
        fflush(stdout);
        break;

    case ESP_HIDD_CONTROL_EVENT:
        printf("EVENT CONTROL %s\n", param->control.control ? "RESUME" : "SUSPEND");
        fflush(stdout);
        break;

    case ESP_HIDD_PROTOCOL_MODE_EVENT:
        printf("EVENT PROTOCOL %s\n", param->protocol_mode.protocol_mode ? "REPORT" : "BOOT");
        fflush(stdout);
        break;

    case ESP_HIDD_OUTPUT_EVENT:
        printf("EVENT OUTPUT %u\n", param->output.report_id);
        fflush(stdout);
        break;

    case ESP_HIDD_FEATURE_EVENT:
    case ESP_HIDD_STOP_EVENT:
    default:
        break;
    }
}

#if CONFIG_BT_NIMBLE_ENABLED
void ble_hid_device_host_task(void *param)
{
    ESP_LOGI(TAG, "BLE host task started");
    nimble_port_run();
    nimble_port_freertos_deinit();
}
void ble_store_config_init(void);
#endif

void app_main(void)
{
    esp_err_t ret = nvs_flash_init();
    if (ret == ESP_ERR_NVS_NO_FREE_PAGES || ret == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        ret = nvs_flash_init();
    }
    ESP_ERROR_CHECK(ret);

    printf("BOOT %s\n", FW_VERSION);
    fflush(stdout);

    ESP_ERROR_CHECK(esp_hid_gap_init(HID_DEV_MODE));
    ESP_ERROR_CHECK(esp_hid_ble_gap_adv_init(ESP_HID_APPEARANCE_KEYBOARD, DEVICE_NAME));
    ESP_ERROR_CHECK(esp_hidd_dev_init(&hid_config, ESP_HID_TRANSPORT_BLE, hidd_event_callback, &s_hid_dev));

#if CONFIG_BT_NIMBLE_ENABLED
    ble_store_config_init();
    ble_hs_cfg.store_status_cb = ble_store_util_status_rr;
    nimble_port_freertos_init(ble_hid_device_host_task);
#endif

    xTaskCreate(serial_task, "serial_task", 4096, NULL, 5, NULL);

    printf("STATE DISCONNECTED\n");
    fflush(stdout);
}
