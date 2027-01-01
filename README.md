# Megatherm floor heating for Home Assistant

A Home Assistant app that hears the wireless room units of a Megatherm floor heating system, using a USB radio stick (SDR).
It shows each room's temperature and setpoint in its log. Sensors in Home Assistant are planned.

## What you need

- **Heating system:** Megatherm RF2012, a receiver box with battery-powered wireless room units on 868.3 MHz.
  It is Watts WFHC hardware sold under another name, so other brands of the same hardware may work too. That has not been tested.
- **USB stick:** an RTL-SDR stick with an R820T or R828D tuner.
- **Home Assistant** on a 64-bit Raspberry Pi or PC (`aarch64` or `amd64`).

## Install

1. Press the button, and add the repository.

   [![Add repository](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fmartinosk%2Fha-app-megatherm)

   Or go to **Settings > Apps**, press **Install app**, open the menu at the top right, choose **Repositories** and add
   `https://github.com/martinosk/ha-app-megatherm`.
2. Find **Megatherm floor heating** in the app store and press **Install**.
3. Plug in the USB stick and start the app.
4. Follow the app's **Documentation** tab to add your room units. It is also [here](megatherm/DOCS.md).

## For developers

- `megatherm/`: the app. `listen.py` reads the stick, and `decoder.py` turns radio samples into readings.
- `docs/message-format.md`: the radio messages.
- `tools/radio.py`: records and analyses radio signals on a computer. Needs the `rtl-sdr` package. Not part of the app.
- `tests/`: the tests need Python and numpy, but no stick. They make their own radio signals, with made-up units.

Run the tests with `python3 -m unittest discover -t . tests`.

To release, change `version` in `megatherm/config.yaml` and add it to `megatherm/CHANGELOG.md`. Push that to the `release`
branch, where GitHub tests it, builds the images and publishes them. When that has succeeded, push the same commit to `main`.
Home Assistant reads `main`, so users never see a version that cannot be downloaded yet.

## Credits

This project was inspired by [rtl_433](https://github.com/merbanan/rtl_433), started by Benjamin Larsson (merbanan) and
developed with Christian W. Zuckschwerdt (zuckschwerdt) and many others. rtl_433 is licensed under the GPL, version 2 or later. None of its code is included here.

The USB stick is read with [librtlsdr](https://osmocom.org/projects/rtl-sdr/wiki) from Osmocom, also under the GPL, version 2
or later. It is installed in the app's image as an unchanged Debian package.

## Licence

[MIT](LICENSE), for the code in this repository. The app's image also contains Python, numpy and Debian packages under their own
licences. The source of the Debian packages, including `rtl-sdr` 2.0.2-2, is at [snapshot.debian.org](https://snapshot.debian.org).

This project has no connection to Megatherm or Watts.
