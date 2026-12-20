#!/usr/bin/env python3
"""sbhum - run a dehumidifier on a Kasa plug from a SwitchBot Meter's humidity."""

import asyncio
import hmac
import logging
import os
import secrets
import signal
import sys
import time
from base64 import b64encode
from hashlib import sha256

import requests
from influxdb_client import InfluxDBClient
from influxdb_client.client.write_api import SYNCHRONOUS
from kasa import (AuthenticationError, Credentials, Device, DeviceConfig,
                  Discover, KasaException, Module)

VER = '1.1.0'
UA_STRING = f'sbhum.py/{VER}'
HEARTBEAT = '/tmp/sbhum.heartbeat'
SWITCHBOT_URL = 'https://api.switch-bot.com/v1.1/devices/{}/status'
HTTP_TIMEOUT = (5, 30)  # (connect, read) seconds for SwitchBot
INFLUX_TIMEOUT = 30_000  # milliseconds
PLUG_TIMEOUT = 10        # seconds for each plug request

logger = logging.getLogger('sbhum')


# --- Configuration ---

def env(name: str, default: str = '') -> str:
    return os.getenv(name) or default


def env_flag(name: str) -> bool:
    return env(name, default='0') not in ('0', 'false', 'False', 'no')


def load_settings() -> dict:
    s = {
        'plug_ip': env('PLUG_IP'),
        'kasa_username': env('KASA_USERNAME'),
        'kasa_password': env('KASA_PASSWORD'),
        'token': env('TOKEN'),
        'secret': env('SECRET'),
        'devid': env('DEVID'),
        'influx_url': env('INFLUX_URL'),
        'influx_token': env('INFLUX_TOKEN'),
        'influx_org': env('INFLUX_ORG'),
        'influx_bucket': env('INFLUX_BUCKET'),
        'influx_measurement': env('INFLUX_MEASUREMENT'),
    }
    missing = [n.upper() for n, v in s.items()
               if not v and not n.startswith('kasa_')]
    if missing:
        raise ValueError(f'{", ".join(missing)} must be set')
    if bool(s['kasa_username']) != bool(s['kasa_password']):
        raise ValueError('set both KASA_USERNAME and KASA_PASSWORD, or neither')

    try:
        s['low'] = float(env('LOW', default='40'))
        s['high'] = float(env('HIGH', default='55'))
        s['min_run_time'] = int(env('MIN_RUN_TIME', default='900'))
        s['sleep_time'] = int(env('SLEEP_TIME', default='180'))
    except ValueError as e:
        raise ValueError(f'LOW and HIGH must be numbers, MIN_RUN_TIME and '
                         f'SLEEP_TIME integers ({e})')
    if s['low'] >= s['high']:
        raise ValueError('LOW must be less than HIGH')
    if s['sleep_time'] < 1:
        raise ValueError('SLEEP_TIME must be at least 1')
    if s['min_run_time'] < 0:
        raise ValueError('MIN_RUN_TIME must not be negative')
    return s


# --- SwitchBot ---

class SwitchBotError(Exception):
    """SwitchBot answered, but not with a usable reading."""


def switchbot_status(devid: str, secret: str, token: str) -> dict:
    nonce = secrets.token_urlsafe()
    t = str(int(round(time.time() * 1000)))
    sign = b64encode(hmac.new(secret.encode(), msg=f'{token}{t}{nonce}'.encode(),
                              digestmod=sha256).digest()).decode()
    r = requests.get(SWITCHBOT_URL.format(devid), timeout=HTTP_TIMEOUT,
                     headers={'Authorization': token, 't': t, 'sign': sign,
                              'nonce': nonce, 'User-Agent': UA_STRING})
    r.raise_for_status()
    data = r.json()
    # SwitchBot reports its own errors (bad device ID, daily limit, ...)
    # with HTTP 200 and a statusCode other than 100.
    if data.get('statusCode') != 100:
        raise SwitchBotError(f'SwitchBot statusCode {data.get("statusCode")}: '
                             f'{data.get("message")}')
    return data.get('body') or {}


def c2f(celsius: float) -> float:
    return (celsius * 9 / 5) + 32


def read_meter(devid: str, secret: str, token: str) -> tuple[float, float]:
    """(degrees F, relative humidity) from a SwitchBot Meter."""
    body = switchbot_status(devid, secret, token)
    try:
        return round(c2f(float(body['temperature'])), 1), float(body['humidity'])
    except (KeyError, TypeError, ValueError):
        raise SwitchBotError(f'no temperature/humidity in the reply: {body}')


# --- The plug ---

class Plug:
    """Keeps one connection to the plug, and reconnects after errors."""

    def __init__(self, host: str, username: str = '', password: str = ''):
        self.host = host
        self.credentials = Credentials(username, password) if username else None
        self.config: DeviceConfig | None = None  # what worked last time
        self.dev: Device | None = None

    async def _connect(self) -> Device:
        if self.config is not None:
            return await Device.connect(config=self.config)

        # Discovery works out which protocol the plug speaks: older firmware
        # uses the original local protocol, newer firmware (and Tapo) KLAP,
        # which needs your TP-Link account details.
        dev = None
        try:
            dev = await Discover.discover_single(self.host, credentials=self.credentials,
                                                 timeout=PLUG_TIMEOUT)
        except AuthenticationError:
            raise
        except KasaException as e:
            logger.debug(f'Discovery of {self.host} failed: {e}')
        if dev is None:
            # Discovery uses UDP, which some networks block. Fall back to
            # connecting directly with the original protocol.
            logger.debug(f'Connecting to {self.host} directly.')
            dev = await Device.connect(config=DeviceConfig(
                host=self.host, credentials=self.credentials, timeout=PLUG_TIMEOUT))
        return dev

    async def connect(self) -> Device:
        dev = await self._connect()
        try:
            await dev.update()
        except BaseException:
            await dev.disconnect()
            raise
        if self.config is None:
            logger.info(f'Connected to {dev.alias!r} ({dev.model}) at {self.host}.')
            if Module.Energy not in dev.modules:
                logger.info('This plug has no energy monitoring; power is not recorded.')
        self.config = dev.config
        self.dev = dev
        return dev

    async def disconnect(self) -> None:
        if self.dev is not None:
            try:
                await self.dev.disconnect()
            except Exception:
                pass
            self.dev = None

    async def read(self) -> tuple[bool, float | None]:
        """(is it on, watts or None if the plug can't measure power)"""
        if self.dev is None:
            dev = await self.connect()
        else:
            dev = self.dev
            await dev.update()
        watts = None
        if Module.Energy in dev.modules:
            watts = dev.modules[Module.Energy].current_consumption
        return dev.is_on, (None if watts is None else float(watts))

    async def turn_on(self) -> None:
        await (self.dev or await self.connect()).turn_on()

    async def turn_off(self) -> None:
        await (self.dev or await self.connect()).turn_off()


# --- InfluxDB ---

class Influx:
    def __init__(self, s: dict):
        self.s = s
        self.client = InfluxDBClient(url=s['influx_url'], token=s['influx_token'],
                                     org=s['influx_org'], timeout=INFLUX_TIMEOUT)
        self.write_api = self.client.write_api(write_options=SYNCHRONOUS)

    def write(self, fields: dict) -> None:
        self.write_api.write(bucket=self.s['influx_bucket'], record=[
            {'measurement': self.s['influx_measurement'], 'fields': fields}])

    def close(self) -> None:
        self.client.close()


# --- Health ---

def touch_heartbeat() -> None:
    try:
        with open(HEARTBEAT, 'w') as f:
            f.write(str(time.time()))
    except OSError:
        pass


def healthcheck() -> int:
    """Exit status for Docker's HEALTHCHECK: 0 if a cycle finished recently."""
    try:
        interval = int(os.getenv('SLEEP_TIME') or 180)
        age = time.time() - os.path.getmtime(HEARTBEAT)
    except (OSError, ValueError):
        return 1
    return 0 if age < 2 * interval + 300 else 1


# --- Main loop ---

class Dehumidifier:
    """On at or above HIGH, off at or below LOW, and once switched on it
    runs at least MIN_RUN_TIME seconds so it doesn't cycle quickly."""

    def __init__(self, s: dict, plug: Plug):
        self.s = s
        self.plug = plug
        self.on_since: float | None = None  # when we switched it on

    async def update(self, rel_hum: float, is_on: bool) -> None:
        if rel_hum >= self.s['high']:
            if not is_on:
                await self.plug.turn_on()
                self.on_since = time.monotonic()
                logger.info(f'Change state to ON, rH: {rel_hum}')
            else:
                logger.debug(f'Remains ON, rH: {rel_hum}')
        elif rel_hum <= self.s['low']:
            if not is_on:
                self.on_since = None
                logger.debug(f'Remains OFF, rH: {rel_hum}')
                return
            ran = time.monotonic() - self.on_since if self.on_since else None
            if ran is not None and ran < self.s['min_run_time']:
                logger.debug(f'Holding ON for minimum run time '
                             f'({int(ran)}/{self.s["min_run_time"]}s), rH: {rel_hum}')
                return
            await self.plug.turn_off()
            self.on_since = None
            logger.info(f'Change state to OFF, rH: {rel_hum}')
        else:
            logger.debug(f'No change ({"ON" if is_on else "OFF"}), rH: {rel_hum}')


async def cycle(s: dict, plug: Plug, influx: Influx, dehum: Dehumidifier) -> None:
    deg_f, rel_hum = await asyncio.to_thread(read_meter, s['devid'], s['secret'], s['token'])
    is_on, watts = await plug.read()
    logger.debug(f'Read {deg_f}F, {rel_hum}% rH, plug {"on" if is_on else "off"}, '
                 f'{watts} W')

    fields = {'degF': deg_f, 'rH': rel_hum}
    if watts is not None:
        fields['power'] = watts
    try:
        await asyncio.to_thread(influx.write, fields)
    except Exception as e:  # a missed data point shouldn't stop the dehumidifier
        logger.warning(f'Could not write to InfluxDB: {e}')

    await dehum.update(rel_hum, is_on)


async def run(s: dict, stop: asyncio.Event) -> None:
    plug = Plug(s['plug_ip'], s['kasa_username'], s['kasa_password'])
    influx = Influx(s)
    dehum = Dehumidifier(s, plug)

    while not stop.is_set():
        try:
            await cycle(s, plug, influx, dehum)
            touch_heartbeat()
        except (requests.RequestException, SwitchBotError) as e:
            logger.warning(f'Could not read the SwitchBot meter: {e}')
        except AuthenticationError as e:
            logger.warning(f'Plug rejected the login ({e}). '
                           'Check KASA_USERNAME / KASA_PASSWORD.')
            await plug.disconnect()
        except (KasaException, OSError, asyncio.TimeoutError) as e:
            logger.warning(f'Could not reach plug {s["plug_ip"]}: {e}')
            await plug.disconnect()
        except Exception:  # a bug; log it and keep running
            logger.exception('Unexpected error')
            await plug.disconnect()

        try:
            await asyncio.wait_for(stop.wait(), timeout=s['sleep_time'])
        except asyncio.TimeoutError:
            pass

    await plug.disconnect()
    influx.close()


async def amain(s: dict) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    # docker stop sends SIGTERM; finish cleanly instead of waiting to be killed.
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await run(s, stop)


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == '--healthcheck':
        return healthcheck()

    debug = env_flag('DEBUG')
    logging.basicConfig(level=logging.DEBUG if debug else logging.INFO,
                        format='[%(levelname)s] %(asctime)s %(message)s',
                        datefmt='[%d %b %Y %H:%M:%S %Z]')
    # Request and protocol chatter at DEBUG; keep it quiet so DEBUG=1 stays
    # readable, and so InfluxDB's debug output can't show its token.
    for name in ('urllib3', 'charset_normalizer', 'influxdb_client',
                 'reactivex', 'kasa', 'asyncio'):
        logging.getLogger(name).setLevel(logging.WARNING)

    logger.info(f'Startup: {UA_STRING}')
    try:
        s = load_settings()
    except ValueError as e:
        logger.error(f'Configuration error: {e}. Exiting.')
        return 1

    asyncio.run(amain(s))
    logger.info('Stopped.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
