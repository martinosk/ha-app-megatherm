# Megatherm floor heating

This app hears the wireless room units of a Megatherm floor heating system through a USB radio stick.
It only listens. It cannot change the heating.

In this version the readings are only shown in the app's log. They do not become sensors in Home Assistant yet.

## Set it up

1. Plug in the USB stick, preferably with a short extension cable, and start the app.
2. Open the **Log** tab. Every unit that is heard appears within about 5 minutes, with its ID, temperature and setpoint.
3. Find out which unit is in which room by comparing with the displays. If two rooms look alike, change the setpoint in one
   of them, restart the app and wait 5 minutes. Every unit is then listed again, with its new setpoint.
4. Open the **Configuration** tab. Under **Room units**, press **Add** and enter the unit's ID and a name. Repeat this for each
   unit, press **Save**, and restart the app when asked. Leave out units that are not yours: they can belong to a neighbour.
5. Open the **Log** tab again. Each room should appear with its name within about 5 minutes.

## Options

- **Room units** (`units`): a list with an ID and a name for each unit. If you edit it as YAML, put quotes around the IDs:

      units:
        - id: "0a0001"
          name: Kitchen

- **Log level** (`log_level`): normally `info`. Choose `debug` to log every reading while you look for a problem.

## The log

Normally the app only logs when it starts, stops or has a problem, and the first time it hears each unit.
If a problem keeps coming back, it is logged at most once an hour.
Once a day it writes a summary:

    Summary of the last 24.0 hours. Lost samples: none
      Kitchen: 489 readings, longest silence 3.1 minutes
      Office: 487 readings, longest silence 6.0 minutes
      This program: 9.0% of one processor core, 60 MB memory, 0.00 MB written to disk since it started, not counting this log

A unit sends about every 3 minutes. If one is silent for more than 10 minutes, move the stick or its antenna.

## Problems

- **No stick found, or it is busy:** check that the stick is plugged in and that no other app uses it. The app keeps trying,
  so it does not have to be restarted.
- **Lost samples:** the stick was unplugged or restarted, or the computer or its USB port was too busy. If it happens often,
  try another USB port.
- **A room is missing:** move the stick closer, or use an antenna made for 868 MHz.

## Good to know

- The radio messages are not protected. Somebody nearby could send false ones, so do not let safety depend on the readings.
- Only the room units are heard, not the receiver box. The app does not know which rooms are being heated.
- Ask questions and report problems on [GitHub](https://github.com/martinosk/ha-app-megatherm/issues).
- Licence: MIT.
