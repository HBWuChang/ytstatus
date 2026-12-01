# blecon — ESP32-C3 BLE HID 桥

ESP32-C3 SuperMini 模拟 BLE 键盘，手机配对后通过“连接/断开”判断手机是否在场；同时通过 USB 串口向 Mac 上报状态。

当前验证结果：
- USB 串口命令可用（`PING`/`STATUS`/`DISCONNECT`/`ADV`）。
- BLE 广播可见：名称 `BTLock Keyboard`，HID 服务 `1812`。
- 断链后自动重新广播；广播永久有效（`BLE_HS_FOREVER`）。
- 断开事件可上报：`EVENT DISCONNECT <reason>` → `STATE DISCONNECTED` → `EVENT ADVERTISING 0`。

## 硬件

- ESP32-C3 SuperMini（仅 BLE，不支持经典蓝牙）。
- USB 连接 Mac；用板载 USB Serial/JTAG 做日志、命令和烧录。
- 本机端口：`/dev/cu.usbmodem21201`（换机器/USB 口后会变）。

## 构建与烧录

```bash
source ~/.espressif/tools/activate_idf_v6.0.2.sh
cd blecon
idf.py set-target esp32c3     # 首次
idf.py build
idf.py -p /dev/cu.usbmodem21201 flash
```

清除配对信息时先整片擦除，再烧录：

```bash
esptool --port /dev/cu.usbmodem21201 erase-flash
idf.py -p /dev/cu.usbmodem21201 flash
```

串口监视（IDF 自带 pyserial）：

```bash
python scripts/serial_monitor.py --port /dev/cu.usbmodem21201 --ping
```

## 手机配对

1. 手机蓝牙设置里扫描，选择 `BTLock Keyboard`。
2. 若提示配对码，输入 `123456`。
3. 串口应出现：
   ```
   EVENT CONNECT
   STATE CONNECTED
   EVENT SECURED
   ```
4. 手机离开范围：`EVENT DISCONNECT <reason>`、`STATE DISCONNECTED`，ESP32 自动重新广播。
5. 手机回来：一般会自动回连，串口再次出现 `EVENT CONNECT`。

> 回连依赖手机系统。iPhone/多数 Android 对已绑定的 BLE HID 会自动重连，但蓝牙关闭、手动忽略设备、部分厂商省电策略下不会。

## 串口协议

设备 → Mac：

```
BOOT btlock-hid 0.1
STATE CONNECTED | STATE DISCONNECTED
EVENT READY
EVENT ADVERTISING <err>
EVENT CONNECT
EVENT SECURED
EVENT DISCONNECT <reason>
EVENT PASSKEY 123456
PONG
OK TYPED
OK KEY 61
OK DISCONNECT 1
OK ADV 0
ERR NOT_SECURED | ERR BAD_KEY | ERR UNKNOWN_COMMAND
```

Mac → 设备（每行一条）：

```
PING
STATUS
TYPE hello world
KEY 28
DISCONNECT
ADV
HELP
```

`KEY` 使用 USB HID Keyboard/Keypad usage id（十六进制）。例如 `04`=a，`28`=Enter，`2C`=Space。

## 关键实现

- `main/esp_hid_gap.c/h`：来自 ESP-IDF `esp_hid_device` 示例，改为：
  - 广播时长永久，断链后重新广播。
  - 安全模式：显示配对码 `123456`（`DISP_ONLY` + MITM），避免 Mac 静默占用。
  - 记录当前连接 handle，供 `DISCONNECT` 命令使用。
- `main/main.c`：键盘 HID、串口任务、连接状态机、事件输出。
- `sdkconfig.defaults`：NimBLE、单连接、NVS 绑定持久化、USB Serial/JTAG 控制台、4MB flash。
- 绑定写入 NVS，ESP32 重启后保留；整片擦除会清空。

## 注意

- 这是真实的 HID 键盘，配对后可以向手机/电脑输入文字。不要刷入不可信固件。
- Mac 的 HID 子系统可能在有 App 主动连接后接管该设备并保持连接（`system_profiler` 里显示为 `nimble`）。正常部署时 Mac 只扫描、不连接，不会触发。
- 如果 Mac 占用了连接，可在串口发 `DISCONNECT`，或复位 ESP32；必要时在 Mac 蓝牙设置中移除该设备。
- 当前 `CONFIG_BT_NIMBLE_MAX_CONNECTIONS=1`：同一时间只允许一个主机连接。手机和 Mac 不要同时连。
- 下一步：Mac 端读取串口 `STATE`/`EVENT`，接入 BTLock 的锁屏状态机；或改 Wi-Fi/MQTT 上报。
