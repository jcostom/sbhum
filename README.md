# sbhum

## switchbot temp sensor controlling a kasa smart plug (for a dehumidifier application)

Much like the jcostom/sbtemp app, this uses a Switchbot Meter to read environmental conditions in an area and control a Kasa smart plug. This time, instead of caring about temperature, we care about humidity. Also, instead of running a small space heater, we're running a dehumidifier. Our goal is to keep the humidity in this space under control (ie not too damp): the plug switches on when humidity reaches HIGH, and off once it drops to LOW.

The other key difference in this app is the added element of minimum run-time - once we switch into the run-state, we want to run the dehumidifier for a minimum amount of time, to avoid fast on-off cycling, which is hard on the dehumidifier unit. After all, we don't want to kill the thing, right?

Like before, this thing pushes data into the same InfluxDB 2.x instance we're using with our jcostom/sbtemp container. Just another set of measurements in the data bucket. So, I'll include that example config in the repo here as well. Again, I'm using the Influx 2.x API, so if you're trying to use Influx 1.x and wondering why this isn't working, you've got your answer.

Lastly, once again, I'm including a sample docker-compose file, suitable for launching this, or using in Portainer. Use it as you wish, or don't. You do you.

## Plugs and firmware (1.1.0)

As of 1.1.0, sbhum uses current python-kasa (0.13). It talks to the plug directly on your LAN; nothing goes through TP-Link's cloud.

- Plugs on older firmware (the original, unauthenticated local protocol) work with no extra settings, same as before.
- Plugs on newer firmware, and Tapo plugs, use TP-Link's newer authenticated local protocol. For those, also pass KASA_USERNAME and KASA_PASSWORD (your TP-Link / Kasa app login).
- A plug without energy monitoring works too; the `power` field is just left out of InfluxDB.

## Settings

- PLUG_IP (required): the plug's address.
- TOKEN / SECRET (required): your SwitchBot API token and secret, from the SwitchBot app.
- DEVID (required): the SwitchBot Meter's device ID.
- INFLUX_URL, INFLUX_TOKEN, INFLUX_ORG, INFLUX_BUCKET, INFLUX_MEASUREMENT (required): where the readings go.
- LOW / HIGH (% rH, defaults 40 / 55): off at or below LOW, on at or above HIGH.
- MIN_RUN_TIME (seconds, default 900): once switched on, the dehumidifier runs at least this long. Readings keep being recorded meanwhile.
- SLEEP_TIME (seconds, default 180): how often to read the meter and plug.
- KASA_USERNAME / KASA_PASSWORD: only for plugs on newer firmware, see above.
- DEBUG=1 for more detail in the logs.

If the meter, the plug or InfluxDB can't be reached, sbhum logs a warning and tries again on the next reading instead of exiting.

## Health check

The image has a Docker HEALTHCHECK: the container shows as `unhealthy` if it hasn't taken a reading successfully for 2 x SLEEP_TIME plus 5 minutes.
