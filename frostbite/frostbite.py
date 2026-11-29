#!/usr/bin/env python3
"""FrostBite: report a chest freezer's temperature and humidity to Home Assistant over MQTT.

The DHT22 is read through the Linux kernel's dht11 driver (which also handles the
DHT22/AM2302), enabled with `dtoverlay=dht11,gpiopin=4` in /boot/firmware/config.txt.
That avoids timing-sensitive bit-banging in Python. Readings appear under
/sys/bus/iio/devices/iio:deviceN/.

Entities are created in Home Assistant via MQTT discovery. If the Pi loses power,
the broker's last-will message marks them unavailable; if the sensor stops giving
good readings, they expire after STALE_AFTER seconds.

All settings come from environment variables (see frostbite.env.example).
"""

import json
import logging
import os
import signal
import threading
import time
from pathlib import Path

import paho.mqtt.client as mqtt

log = logging.getLogger("frostbite")


# --- Configuration ----------------------------------------------------------

def env(name, default=None, cast=str):
    value = os.environ.get(name)
    if value is None or value == "":
        if default is None:
            raise SystemExit(f"Missing required setting {name} (see frostbite.env.example)")
        return default
    return cast(value)


MQTT_HOST = env("MQTT_HOST")
MQTT_PORT = env("MQTT_PORT", 1883, int)
MQTT_USER = env("MQTT_USER", "")
MQTT_PASSWORD = env("MQTT_PASSWORD", "")
DISCOVERY_PREFIX = env("DISCOVERY_PREFIX", "homeassistant")
DEVICE_ID = env("DEVICE_ID", "frostbite")

INTERVAL = env("INTERVAL", 60, float)          # s between published readings
READ_TRIES = env("READ_TRIES", 5, int)         # attempts per reading (DHT reads often fail)
STALE_AFTER = env("STALE_AFTER", 300, int)     # s without a good reading before HA shows unavailable
IIO_DEVICE = env("IIO_DEVICE", "auto")         # e.g. /sys/bus/iio/devices/iio:device0

T_STATUS = f"{DEVICE_ID}/status"
T_STATE = f"{DEVICE_ID}/state"
T_HA_STATUS = f"{DISCOVERY_PREFIX}/status"

# DHT22 spec limits. Anything outside them is a corrupted read.
TEMP_RANGE = (-40.0, 80.0)
HUMIDITY_RANGE = (0.0, 100.0)
MIN_READ_GAP = 2.1  # s; the DHT22 can't be read more often than every 2 s


# --- Sensor -----------------------------------------------------------------

def find_iio_device():
    if IIO_DEVICE != "auto":
        return Path(IIO_DEVICE)
    for dev in sorted(Path("/sys/bus/iio/devices").glob("iio:device*")):
        try:
            if (dev / "name").read_text().strip().startswith("dht11"):
                return dev
        except OSError:
            continue
    raise SystemExit(
        "No DHT sensor found under /sys/bus/iio/devices. "
        "Add 'dtoverlay=dht11,gpiopin=4' to /boot/firmware/config.txt and reboot."
    )


class DHT22:
    def __init__(self, dev):
        self.temp_file = dev / "in_temp_input"
        self.hum_file = dev / "in_humidityrelative_input"
        self.last_read = 0.0
        log.info("Using DHT sensor at %s", dev)

    def _read_once(self):
        gap = time.monotonic() - self.last_read
        if gap < MIN_READ_GAP:
            time.sleep(MIN_READ_GAP - gap)
        self.last_read = time.monotonic()
        # The driver reports milli-degrees C and milli-percent RH.
        temp = int(self.temp_file.read_text()) / 1000
        hum = int(self.hum_file.read_text()) / 1000
        return temp, hum

    def read(self, stop):
        """Return (temperature °C, humidity %) or None after READ_TRIES failures."""
        for attempt in range(1, READ_TRIES + 1):
            if stop.is_set():
                return None
            try:
                temp, hum = self._read_once()
            except (OSError, ValueError) as e:
                # EIO / ETIMEDOUT are normal now and then: a checksum or timing miss.
                log.debug("Read attempt %d failed: %s", attempt, e)
                continue
            if TEMP_RANGE[0] <= temp <= TEMP_RANGE[1] and HUMIDITY_RANGE[0] <= hum <= HUMIDITY_RANGE[1]:
                return round(temp, 1), round(hum, 1)
            log.debug("Read attempt %d out of range: %.1f °C, %.1f %%", attempt, temp, hum)
        return None


# --- MQTT / Home Assistant --------------------------------------------------

DEVICE = {
    "identifiers": [DEVICE_ID],
    "name": "FrostBite",
    "model": "Raspberry Pi 3 + DHT22 freezer monitor",
    "manufacturer": "DIY",
}


def discovery_configs():
    common = {
        "availability_topic": T_STATUS,
        "device": DEVICE,
        "state_topic": T_STATE,
        "state_class": "measurement",
        "expire_after": STALE_AFTER,
    }
    return {
        f"{DISCOVERY_PREFIX}/sensor/{DEVICE_ID}/temperature/config": {
            **common,
            "name": "Temperature",
            "unique_id": f"{DEVICE_ID}_temperature",
            "value_template": "{{ value_json.temperature }}",
            "device_class": "temperature",
            "unit_of_measurement": "°C",
            "suggested_display_precision": 1,
        },
        f"{DISCOVERY_PREFIX}/sensor/{DEVICE_ID}/humidity/config": {
            **common,
            "name": "Humidity",
            "unique_id": f"{DEVICE_ID}_humidity",
            "value_template": "{{ value_json.humidity }}",
            "device_class": "humidity",
            "unit_of_measurement": "%",
            "suggested_display_precision": 0,
        },
    }


class Publisher:
    def __init__(self):
        self.lock = threading.Lock()
        self.last_state = None
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=DEVICE_ID)
        if MQTT_USER:
            self.client.username_pw_set(MQTT_USER, MQTT_PASSWORD)
        self.client.will_set(T_STATUS, "offline", qos=1, retain=True)
        self.client.reconnect_delay_set(min_delay=1, max_delay=60)
        self.client.on_connect = self.on_connect
        self.client.on_disconnect = self.on_disconnect
        self.client.on_message = self.on_message

    def start(self):
        # connect_async + loop_start keeps retrying until the broker is reachable.
        self.client.connect_async(MQTT_HOST, MQTT_PORT, keepalive=60)
        self.client.loop_start()

    def on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            log.error("MQTT connect refused: %s", reason_code)
            return
        log.info("Connected to MQTT broker %s:%d", MQTT_HOST, MQTT_PORT)
        client.subscribe(T_HA_STATUS)
        self.announce()

    def on_disconnect(self, client, userdata, flags, reason_code, properties):
        log.warning("MQTT disconnected: %s", reason_code)

    def on_message(self, client, userdata, msg):
        # Home Assistant restarted: re-send discovery and the latest reading.
        if msg.topic == T_HA_STATUS and msg.payload == b"online":
            log.info("Home Assistant came online; re-announcing")
            self.announce()

    def announce(self):
        for topic, config in discovery_configs().items():
            self.client.publish(topic, json.dumps(config), qos=1, retain=True)
        self.client.publish(T_STATUS, "online", qos=1, retain=True)
        with self.lock:
            if self.last_state:
                self.client.publish(T_STATE, self.last_state, qos=1)

    def reading(self, temp, hum):
        payload = json.dumps({"temperature": temp, "humidity": hum})
        with self.lock:
            self.last_state = payload
            # Not retained: an old reading must not look current after a restart.
            self.client.publish(T_STATE, payload, qos=1)

    def stop(self):
        # If we can't say goodbye, the broker's last-will message sets "offline" anyway.
        if self.client.is_connected():
            try:
                self.client.publish(T_STATUS, "offline", qos=1, retain=True).wait_for_publish(5)
            except (RuntimeError, ValueError):
                pass
        self.client.disconnect()
        self.client.loop_stop()


# --- Main loop --------------------------------------------------------------

def main():
    logging.basicConfig(level=env("LOG_LEVEL", "INFO").upper(), format="%(levelname)s %(message)s")

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())

    sensor = DHT22(find_iio_device())
    pub = Publisher()
    pub.start()

    failures = 0
    try:
        while not stop.is_set():
            started = time.monotonic()
            result = sensor.read(stop)
            if result:
                temp, hum = result
                if failures:
                    log.info("Sensor back after %d failed readings", failures)
                failures = 0
                log.info("%.1f °C, %.1f %% RH", temp, hum)
                pub.reading(temp, hum)
            elif not stop.is_set():
                failures += 1
                # Log the first failure and then every 10th, to keep the journal readable.
                if failures == 1 or failures % 10 == 0:
                    log.warning("No good reading after %d tries (%d in a row); check the wiring",
                                READ_TRIES, failures)
            stop.wait(max(0.0, INTERVAL - (time.monotonic() - started)))
    finally:
        pub.stop()
        log.info("Stopped")


if __name__ == "__main__":
    main()
