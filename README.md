# FrostBite: Chest Freezer Monitor

A Raspberry Pi that keeps an eye on a chest freezer. A DHT22 sensor inside the freezer reports temperature and humidity to Home Assistant over MQTT, and Home Assistant sends an alert if the freezer warms up or the monitor goes quiet.

**Status: Running on a Pi 3 B+ and reporting to Home Assistant, with alerts set up. Still to do: dashboard card, and installing the sensor in the freezer.**

---

## Roadmap

1. Flash the microSD card and boot the Pi (see [Pi setup](#pi-setup)).
2. Wire the DHT22 (see [DHT22 wiring](#dht22-wiring)) **with the Pi powered off**, and enable the kernel driver.
3. Check readings over SSH:
   ```bash
   cat /sys/bus/iio/devices/iio:device0/in_temp_input              # milli-°C, e.g. 21300
   cat /sys/bus/iio/devices/iio:device0/in_humidityrelative_input  # milli-%RH
   ```
   An occasional `Input/output error` or `Connection timed out` is normal. The script retries.
4. Install the script as a **systemd service** (see [Install](#install)).
5. **Home Assistant:** entities appear via MQTT discovery. Install the alert package and add a dashboard card.
6. Run the sensor cable into the freezer and mount the Pi outside it.

---

## Hardware

| Part | Notes |
|---|---|
| Raspberry Pi 3 Model B or B+ | Built-in Wi-Fi. The 3B is 2.4 GHz only; the 3B+ also does 5 GHz |
| DHT22 (AM2302) temperature & humidity sensor | Rated to −40 °C, so freezer temperatures are fine |
| 10 kΩ resistor | Pull-up on the data line. **Not needed if the sensor is on a 3-pin breakout board**, which has one built in |
| microSD card, 8 GB+ | |
| Thin wire, 1–2 m (e.g. flat ribbon or a stripped phone cable) | Runs under the freezer's lid seal |
| 5 V micro-USB power supply, 2.5 A | The Pi 3 draws more than the Pi 2. A weak supply causes Wi-Fi dropouts and low-voltage warnings | |

### DHT22 wiring

| DHT22 | Pi physical pin | Function |
|---|---|---|
| VCC (+) | **Pin 1** | 3.3 V |
| DATA (out) | **Pin 7** | GPIO4 |
| GND (−) | **Pin 9** | Ground |

```
                 board edge
   Pin:  2    4    6    8   10  ...  40
        [5V] [5V] [GND][  ] [  ]
        [3V3][  ] [  ] [ 4] [GND]
   Pin:  1    3    5    7    9  ...  39
  (pin 1 end, away from USB)    (USB/Ethernet end →)
```

- **Bare 4-pin sensor** (grille facing you, pins down, left to right): 1 VCC, 2 DATA, 3 not connected, 4 GND. Put the 10 kΩ resistor between VCC and DATA.
- **3-pin breakout board:** follow the labels on the board. Pin order varies between makers.
- **Power it from 3.3 V, not 5 V.** The data line is pulled up to the supply voltage, and 5 V on a GPIO pin can damage the Pi.
- **Cable length:** a 1–2 m run at 3.3 V is fine. If readings fail a lot on a long run, try a 4.7 kΩ pull-up instead.

### In the freezer

- Run the wire under the lid seal at the **hinge side**, where the gasket is squashed least. Flat cable seals best.
- Hang the sensor in the air near the top of the freezer, not touching the walls or the food. That's where the air warms first when something goes wrong.
- Keep the Pi **outside** the freezer.
- Humidity readings below freezing are unreliable, and the sensor can frost over. **Temperature is the number to trust.** A humidity spike can still tell you the lid was left open.

---

## Pi setup

- **OS:** Raspberry Pi OS Lite (32-bit), Trixie / Debian 13, written with Raspberry Pi Imager (choose **Raspberry Pi 3** as the device). The Pi 3 can also run the 64-bit image, but the 32-bit one is lighter with 1 GB of RAM.
- **Imager settings:** hostname `frostbite`, Wi-Fi, time zone, SSH with **public-key authentication only**.
- **Wi-Fi:** built in. Set the SSID, password and **Wireless LAN country** in Imager; Wi-Fi stays blocked until the country is set. A Pi 3B only sees 2.4 GHz networks. If it won't connect, boot with Ethernet and check `nmcli device status` and `rfkill list`, or fix the settings with `sudo raspi-config`.
- **Sensor driver:** add this line to the end of `/boot/firmware/config.txt`, then reboot:
  ```
  dtoverlay=dht11,gpiopin=4
  ```
  The driver is called `dht11` but also supports the DHT22. Check it loaded with `cat /sys/bus/iio/devices/iio:device*/name`.
- **Network:** the Pi must be able to reach the MQTT broker (port 1883).

---

## Software

A Python script running as a systemd service on the Pi:

- **Sensor:** read through the kernel driver's files in `/sys/bus/iio/devices/`. No Python sensor library is needed. Each reading is retried up to 5 times, and values outside the DHT22's range are thrown away.
- **MQTT:** `paho-mqtt`, connecting to the Home Assistant Mosquitto broker. **Credentials go in a local env file that is git-ignored, never in the script.**
- **Home Assistant MQTT discovery** creates a "FrostBite" device with two sensors:
  - `sensor.frostbite_temperature` (°C)
  - `sensor.frostbite_humidity` (%)
- **Going offline:** if the Pi loses power or Wi-Fi, the broker's last-will message marks both sensors unavailable. If the Pi stays up but the sensor stops giving readings, they go unavailable after 5 minutes.

MQTT topics (prefix `frostbite/`): `status` (online/offline, retained) and `state` (JSON `temperature`, `humidity`, every 60 s).

### Install

Files are in `frostbite/`. Copy them to `~/frostbite/` on the Pi, then:

```bash
sudo apt install -y --no-install-recommends python3-paho-mqtt
cd ~/frostbite
cp frostbite.env.example frostbite.env && chmod 600 frostbite.env
nano frostbite.env                    # set MQTT_HOST, MQTT_USER, MQTT_PASSWORD

# Test in the foreground first (Ctrl+C to stop)
set -a; . ./frostbite.env; set +a; python3 frostbite.py

# Then install the service (edit User/paths in frostbite.service if your login differs)
sudo cp frostbite.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now frostbite
journalctl -u frostbite -f
```

### Alerts in Home Assistant

Copy `homeassistant/frostbite_package.yaml` to `/config/packages/` and make sure `configuration.yaml` has:

```yaml
homeassistant:
  packages: !include_dir_named packages
```

Edit the notify action in `script.frostbite_notify` to point at your phone, then restart Home Assistant. You get an alert when:

| Alert | When |
|---|---|
| Freezer is warming up | Above **−10 °C for 15 minutes**. The delay rides out the lid being opened |
| All clear | Back below −15 °C for 10 minutes, after a warming alert |
| Monitor offline | No readings for **10 minutes**: power cut, Wi-Fi down or sensor failure |

If the Pi is plugged into the same circuit as the freezer, "monitor offline" doubles as a power-cut alert.

### Home Assistant requirements
- Home Assistant with the **Mosquitto broker** add-on (or any MQTT broker) and the **MQTT integration**
- A Home Assistant user for the Pi's MQTT login
- The Home Assistant companion app on your phone, for the alerts
