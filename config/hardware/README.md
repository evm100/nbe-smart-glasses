# Hardware descriptions (node builder)

The node builder on the **Nodes** page is drawn from these files. Add a file and the builder
offers it right away; no code change is needed on the server.

    boards/<id>.toml   a microcontroller board: chip, pin names, pins to avoid, which firmware it runs,
                       default wiring per part, and "start from" presets
    parts/<id>.toml    something wired to a board: a sensor (MAX30102, OV2640, ...) or a peripheral
                       (status LED, marker button). Its [[pin]] entries become the GPIO fields in the
                       builder, its [[setting]] entries the options.

A part names the sensor it provides (`sensor = "ppg"`, an id from `config/sensors.toml`), so the
builder groups parts under the sensor's name and the Platform page's vocabulary stays the same.
A sensor in `sensors.toml` with no part file yet is listed in the builder as "no hardware
description yet".

A part can only be flashed if the firmware image has a driver for it: `driver = "max30102"` has to
appear in the firmware package's manifest (`drivers`, written by `firmware/tools/package.py`).
Parts without one are shown greyed out ("no firmware driver yet"). Writing the driver is the
firmware side of adding a sensor (firmware/esp-idf/ppg_stream/README.md, "Adding a sensor").

## parts/<id>.toml

```toml
id = "max30102"                 # file name without .toml; lower case
name = "MAX30102 pulse sensor"
sensor = "ppg"                  # config/sensors.toml id (or a peripheral: "peripheral")
driver = "max30102"             # firmware driver name; omit if there is none yet
max_per_node = 1                # the builder never allows more (the firmware may allow fewer)
bus = "i2c"                     # "i2c" | "camera" | "gpio": how pins are checked
i2c_address = 0x57              # two parts with the same address can't share an I2C bus
help = "One line shown under the part."

[[pin]]
role = "sda"                    # key on the board (part.N.pin.sda); lower case
label = "SDA"
kind = "i2c_sda"                # i2c_sda | i2c_scl: may be shared by parts on the same bus
                                # input | output | any: one part per pin
optional = false                # optional pins may be left "not connected" (-1)

[[setting]]
key = "mode"                    # key on the board (part.N.set.mode)
label = "LED mode"
type = "choice"                 # choice | int | bool
choices = [["hr", "Heart rate (red LED)"], ["spo2", "SpO2 (red + IR)"]]
default = "hr"
# int: min / max / step / unit
help = "Shown as the field's tooltip."
```

## boards/<id>.toml

```toml
id = "xiao_esp32s3_sense"
name = "Seeed XIAO ESP32-S3 Sense"
chip = "esp32s3"
firmware = "s3-generic"         # firmware package profile flashed onto it
board_name = "XIAO-ESP32S3-Sense" # sent in the stream header (board=)
gpio_max = 48
i2c_ports = 2

[labels]                        # silk-screen names shown next to the GPIO number
"1" = "D0"

[unusable]                      # pins the builder refuses (with the reason)
"26" = "SPI flash"

[caution]                       # pins the builder warns about
"0" = "BOOT strapping pin"

[defaults.max30102]             # wiring the builder fills in when the part is added
pins = { sda = 5, scl = 6 }
settings = { }

[[preset]]                      # "Start from ..." entries
name = "Camera glasses"
site = "glasses"
wifi = true
parts = ["ov2640", "max30102", "status_led"]
```
