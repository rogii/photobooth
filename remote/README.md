<!-- Copyright (C) 2026 Jonas Brehmer -->

# Photobooth Remote

The remote pairs with the photobooth's Raspberry Pi as a Bluetooth Low Energy (BLE) HID keyboard. One button triggers a single photo and the other triggers a four-shot sequence. The Arduino sketch is in [photobooth_remote](photobooth_remote/photobooth_remote.ino).

## Battery-powered wiring

![Schematic for the battery-powered Photobooth remote](photobooth-remote-schematic.svg)

Open the [Fritzing project](photobooth-remote.fzz) in **Schematic** view.

| Reference | Part |
| --- | --- |
| BT1 | Protected single-cell LiPo or Li-ion battery, 3.7 V nominal and 4.2 V full. Choose a cell rated for the board's approximately 50 mA default charge current. |
| SW3 | SPST on/off switch in the battery positive lead. |
| MCU | Seeed Studio XIAO nRF52840, standard model. |
| SW1, SW2 | Illuminated pushbuttons with separate normally open contacts and LED terminals. |
| R1, R2 | One 580 Ω series resistor per button LED. |

1. Connect battery positive through SW3 to the underside **BAT+** pad. Connect battery negative directly to the underside **BAT−** pad. Verify pad polarity before soldering. Leave SW3 on when charging through the XIAO's USB-C port. USB can power the XIAO even with SW3 off. [Seeed pinout and battery charging](https://wiki.seeedstudio.com/XIAO_BLE/)
2. Connect each button's normally open contact to its input (**D1** or **D2**) and its common contact to board **GND**. The firmware enables the internal pull-ups.
3. Connect **D3** through R1 to the single-photo LED anode, and **D4** through R2 to the sequence LED anode. Connect both LED cathodes to board **GND**. If an LED assembly already contains a 580 Ω resistor in series, use it as R1 or R2.
4. The firmware sources current in high-drive mode. With a 2.0 V LED, 580 Ω gives roughly 2 mA. Check brightness on the actual buttons, especially if the lamp has a forward voltage near 3.3 V. [Nordic GPIO electrical specifications](https://docs.nordicsemi.com/r/bundle/ps_nrf52840/page/gpio.html)

The [earlier 12 V prototype layout](photobooth-remote-breadboard.svg) is kept for reference.

## Build and upload

1. Add the [Seeed Boards Manager index](https://files.seeedstudio.com/arduino/package_seeeduino_boards_index.json) in Arduino IDE preferences. Install **Seeed nRF52 Boards** and select the board entry for the standard XIAO nRF52840.
2. Plug the programming cable into the XIAO. Open `remote/photobooth_remote/photobooth_remote.ino` and upload. The sketch uses the Bluefruit library bundled with the board package. It starts on battery power without waiting for a serial monitor. [Seeed BLE keyboard example](https://wiki.seeedstudio.com/XIAO-BLE-Sense-Bluetooth_Usage/)

The sketch compiles with Seeed nRF52 Boards 1.1.13. To build with Arduino CLI, run this from the repository root.

```sh
arduino-cli compile --fqbn Seeeduino:nrf52:xiaonRF52840 remote/photobooth_remote
```

## Operation

The device advertises as **Photobooth Remote** and resumes advertising after disconnects. The onboard red status LED blinks at 1 Hz while advertising or pairing and goes dark when the BLE link is encrypted. Both buttons must be released before capture is armed after connecting. Each debounced press sends one unmodified key press and release. A held button sends a single keystroke, and presses made while disconnected are discarded.

| Button | GPIO | Default key | Photobooth action |
| --- | --- | --- | --- |
| SW1 | `D1` | `a` | Single photo |
| SW2 | `D2` | `b` | Four-shot sequence |

Pair the remote through **Bluetooth remote** in the kiosk's PIN-protected local admin or in the network admin. The backend reads the selected device's HID key presses through Linux input. The table above is the remote mapping and applies independently of the configurable kiosk shortcuts, including when Chromium is out of focus. [Photobooth setup](../photobooth/README.md#bluetooth-capture-remote)

## HID control of the button LEDs

The remote receives the host's one-byte keyboard LED output report in BLE HID report or boot mode. A set bit turns its lamp on and a cleared bit turns it off. Both lamps start off on each connection until the host sends a report, retain their commanded state during connected idle, and go off on disconnect. The onboard status LED operates independently. [Bluefruit HID implementation](https://github.com/adafruit/Adafruit_nRF52_Arduino/blob/master/libraries/Bluefruit52Lib/src/services/BLEHidAdafruit.cpp)

| Keyboard indicator | Linux LED code | HID mask | Remote output |
| --- | --- | --- | --- |
| Num Lock | `LED_NUML` | `0x01` | SW1 lamp on D3 |
| Caps Lock | `LED_CAPSL` | `0x02` | SW2 lamp on D4 |
| Scroll Lock | `LED_SCROLLL` | `0x04` | Ignored |

The Pi backend would write explicit `0` or `1` values with `InputDevice.set_led()` on the selected Bluetooth keyboard event device. Use the existing device handle that takes the exclusive input grab, and check that it supports both LED codes under `EV_LED` and is writable by the Photobooth service. Device-specific LED writes avoid changing desktop lock state through simulated keystrokes. Test whether desktop lock changes can override the remote's LEDs on the kiosk. [Python evdev LED API](https://python-evdev.readthedocs.io/en/latest/tutorial.html#getting-and-setting-led-states) · [BlueZ HID over GATT output handling](https://kernel.googlesource.com/pub/scm/bluetooth/bluez/+/92f6ea8766d06e164ec3addfe75e7fdaa3e760ad/profiles/input/hog-lib.c)

The firmware is ready to receive these reports. Photobooth's backend currently handles the capture keys. Automatic lamp commands require backend integration. On reconnect, the host should apply the desired LED state again. Linux can suppress writes that repeat the cached LED state, so verify that the desired state reaches the remote on reconnect.

## Idle

The firmware waits for events while keeping BLE active. With power available, it stays connected or continues advertising indefinitely. After a long connected idle, the first press triggers capture and the host can still change either lamp.

## Prototype checks

- With USB disconnected, verify battery polarity at the XIAO pads and confirm that SW3 switches the remote on and off. Connect USB-C with SW3 on and verify that the battery charges.
- With both button LEDs on, measure the voltage across each series resistor and divide by its resistance to check branch current. Verify that both lamps are visible at the resulting current.
- Pair the remote and confirm that only the onboard red LED blinks while waiting for an encrypted link, goes out after pairing and blinks again on disconnect. With an active session, confirm each button triggers its expected capture once, including when Chromium is out of focus or the button is held.
- Exercise Num Lock and Caps Lock independently with `set_led()` and verify that Scroll Lock changes neither lamp. Check that both lamps go off on disconnect and can be set again after reconnecting.
- Leave the remote connected with both lamps on for more than 15 minutes. Confirm that they stay on, the Pi can still change them, and the first button press triggers capture. Repeat the idle power check with all LEDs off.
