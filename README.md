<!--
SPDX-FileCopyrightText: 2025 Sebastian Andersson <sebastian@bittr.nu>
SPDX-FileCopyrightText: 2026 BlueBell-XA

SPDX-License-Identifier: GPL-3.0-or-later
-->

# spoolman2klipper

`spoolman2klipper` is a small Moonraker client service that copies the active
Spoolman spool and filament metadata into Klipper macro variables.

It exists so other Klipper macros can synchronously read filament data such as
material, colour, recommended hotend temperature, bed temperature, diameter,
density, and filament weight.

## How It Works

The service:

- connects to Moonraker over websocket and listens for `active_spool_set`
  notifications and Klipper restarts
- connects to Spoolman's websocket and listens for changes to the active
  spool, its filament and its vendor
- fetches the active spool from Spoolman's API when needed
- writes a fixed set of fields into one Klipper holder macro with
  `SET_GCODE_VARIABLE`

The default holder macro is `SPOOLMAN`. Missing macros or missing variables are
skipped, so you can define only the variables you actually use.

Notifications and events only record what Klipper should hold; a single
worker does all the fetching and writing, so a slow or failed request can never
leave Klipper with an older spool's data. In practice:

- All changed variables are written in one script. Klipper runs a script
  without letting other G-code in between, so a macro never sees some
  variables from the old spool and some from the new one.
- Only variables whose value changed are written. Spoolman's usage updates
  while printing send nothing to Klipper unless the spool's data changed.
- If the lookup for a newly selected spool fails, the variables are cleared
  (and `status` is `error`) rather than keeping the previous spool's data, and
  the lookup is retried after 5, 10, 20 and 40 seconds, then every minute.
- If a refresh of the spool Klipper already holds fails (e.g. after a
  reconnect), its values are kept.
- Edits in Spoolman to the active spool, its filament or its vendor reach
  Klipper as soon as Spoolman reports them.
- At startup and after every Moonraker reconnect, the active spool is read
  from Moonraker, so a spool change made while disconnected isn't missed.
- After a Klipper restart or a Moonraker reconnect, the last known values are
  written again. After a Spoolman reconnect the spool is looked up again, so
  edits made while that connection was down are picked up too.
- While Klipper isn't ready (shut down, starting up, or the printer is
  powered off) nothing is sent to it, so no errors appear in the console; the
  values are written as soon as it is ready again.
- If Spoolman can't be reached, the printer console says so, and says so
  again when it's back. At startup (e.g. while a slow Pi boots and Spoolman
  starts after this service) that waits a minute, so a normal boot shows
  nothing; later outages show straight away.

## Klipper Macro

Add this holder macro to your Klipper config, or copy
`klipper-example-macros.cfg`.

```ini
[gcode_macro SPOOLMAN]
description: Holder macro populated by spoolman2klipper
variable_spool_id: -1
variable_filament_name: ""
variable_material: ""
variable_vendor: ""
variable_color: ""
variable_extruder_temp: 0
variable_bed_temp: 0
variable_diameter: 0.0
variable_density: 0.0
variable_filament_weight: 0.0
variable_status: ""
gcode:
  {action_respond_info("Spoolman data holder macro")}
```

Other macros can then read the values:

```ini
[gcode_macro PRINT_START]
gcode:
  {% set spool = printer["gcode_macro SPOOLMAN"] %}
  {% if spool.status == "error" %}
    {action_raise_error("Spoolman is unreachable; check the active spool")}
  {% endif %}
  {% if spool.extruder_temp > 0 %}
    M104 S{spool.extruder_temp}
  {% endif %}
  {% if spool.bed_temp > 0 %}
    M140 S{spool.bed_temp}
  {% endif %}
```

A spool change reaches Klipper once Spoolman has answered, usually well
under a second. G-code that runs right after selecting a spool (for example a
start macro in the same file that selects it) may still see the previous
spool's values.

## Variables

- `spool_id`
- `filament_name`
- `material`
- `vendor`
- `color`
- `extruder_temp`
- `bed_temp`
- `diameter`
- `density`
- `filament_weight`
- `status` (optional) tells macros what the other variables mean:
  - `ok`: they hold the active spool's data
  - `none`: no spool is selected, or the selected spool doesn't exist in
    Spoolman; the variables hold the defaults
  - `error`: a spool is selected but Spoolman couldn't be reached; the
    variables hold the defaults until the lookup succeeds
  - empty (the macro's default, `""`): `spoolman2klipper` hasn't updated the
    macro since Klipper started (e.g. the service isn't running)

  Write empty string defaults as `""`: Klipper reads `"''"` as the
  two-character string `''`.

## Installation & Setup

To install `spoolman2klipper` on your Klipper-based 3D printer, follow these steps.

Requirements:
- Klipper v0.13 or newer. Older versions cut a command's parameters at `#`,
  `;` or `*` even inside quotes, so names containing them wouldn't be written.
- Python 3.10 or newer, as current Moonraker needs too.

### 1. Clone the Repository
Log in to your printer's terminal (e.g. via SSH) as your standard user (usually `pi`, `mks`, `debian`, etc.) and run:

```sh
cd ~
git clone https://github.com/BlueBell-XA/spoolman2klipper.git
cd spoolman2klipper
```

### 2. Run the Installer
Make the installer script executable and run it:

```sh
chmod +x scripts/install-service.sh
./scripts/install-service.sh
```

> [!NOTE]
> Run the installer as your normal user, not with `sudo`. It asks for `sudo`
> only to install the systemd service.

The installer is short and prints each step as it goes. It:
1. Asks Moonraker where its config and logs folders are. If Moonraker doesn't
   answer, it uses `~/printer_data/config` and `~/printer_data/logs`.
2. Creates the Python virtual environment (`venv`) and installs the
   dependencies.
3. Copies `spoolman2klipper.cfg` into the config folder, unless it's already
   there.
4. Installs, enables, and starts the `spoolman2klipper` systemd service, which
   runs as your user.
5. Adds the service to `moonraker.asvc` so Moonraker can manage it.

It finishes by printing an `[update_manager]` block for `moonraker.conf`.
Running it again updates the install and keeps your config file.

The service runs as the user who ran the installer.

To install the service by hand instead, fill in the placeholders in
`spoolman2klipper.service`; the comments at its top show the steps.

### 3. Configure Moonraker & spoolman2klipper

#### Moonraker Integration (`moonraker.conf`)
Open `moonraker.conf` (either through the web UI or within `~/printer_data/config/`) and add the update manager configuration block directly into your file so that you can view and apply updates via Mainsail/Fluidd:

```ini
# Moonraker update manager configuration block for spoolman2klipper.
# Paste this block directly into moonraker.conf to enable automatic updates in Mainsail/Fluidd.
[update_manager spoolman2klipper]
# Specifies the type of software repository (git_repo indicates a Git-cloned repository)
type: git_repo
# The release channel to pull updates from (dev allows development/bleeding edge updates)
channel: dev
# The directory path on the printer where this project is checked out
path: ~/spoolman2klipper
# The Python virtual environment directory path used to run the service
virtualenv: ~/spoolman2klipper/venv
# The remote Git repository URL from which updates are fetched
origin: https://github.com/BlueBell-XA/spoolman2klipper.git
# The primary Git branch to track for updates
primary_branch: main
# Path to the dependencies file relative to the repository path
requirements: requirements.txt
# Systemd service names that Moonraker should restart after applying updates
managed_services: spoolman2klipper
# Additional tags and description displayed in the Moonraker/Mainsail interface
info_tags:
    desc=spoolman2klipper
```

#### Service Configuration (Optional)
Out of the box, `spoolman2klipper` runs with default settings which connect to Moonraker and Spoolman instances running locally on standard ports. Settings that are missing (or invalid, which is logged as a warning) use these defaults:
- `moonraker_url`: `ws://localhost:7125/websocket`
- `spoolman_url`: `http://localhost:7912/api`
- `klipper_macro`: `SPOOLMAN`

If you need to customize any settings (for example, if you run Spoolman or Moonraker on a different port/host), you can place a configuration file directly into your printer's config folder. This makes it easily editable directly from the Mainsail/Fluidd web UI file manager!

During installation, the installer copies the default configuration file `spoolman2klipper.cfg` into Moonraker's config folder (usually `~/printer_data/config/spoolman2klipper.cfg`). The service reads it from the folder given to it with `--config-dir`, which the installer sets to that same folder.

If you need to manually copy it (for example, if you deleted it or are performing a manual setup):

```sh
cp ~/spoolman2klipper/spoolman2klipper.cfg ~/printer_data/config/spoolman2klipper.cfg
```

Once copied (or automatically placed), you can edit `spoolman2klipper.cfg` directly through Mainsail/Fluidd:

```toml
[spoolman2klipper]
# Moonraker websocket address. Do not end with a slash.
moonraker_url = "ws://localhost:7125/websocket"

# Spoolman API address. Do not end with a slash.
spoolman_url = "http://localhost:7912/api"

# Klipper holder macro name that receives SET_GCODE_VARIABLE updates.
klipper_macro = "SPOOLMAN"

# Seconds to wait before reconnecting to Moonraker or Spoolman.
reconnect_delay = 2.0

# HTTP/websocket request timeout in seconds.
request_timeout = 5.0

# Seconds to wait for Klipper to run one variable update. Klipper queues
# commands behind long ones (e.g. heating in a start macro), so keep this
# generous; it only stops a lost request from blocking later updates.
gcode_timeout = 300.0

# Optional log file path. Leave commented to write spoolman2klipper.log
# in Moonraker's logs folder (usually ~/printer_data/logs).
# log_file = "~/printer_data/logs/spoolman2klipper.log"

# How much detail to write to the log: "debug", "info", "warning" or "error".
# "debug" also logs every Spoolman update to the active spool (Moonraker
# reports filament usage every few seconds while printing).
log_level = "info"
```

After modifying the configuration, restart the service to apply changes:
```sh
sudo systemctl restart spoolman2klipper
```

### Logs

`spoolman2klipper` writes `spoolman2klipper.log` to Moonraker's logs folder
(usually `~/printer_data/logs`), so it shows up in Mainsail and Fluidd next to
`klippy.log`. The installer passes the folder to the service with
`--log-dir`. You can choose another file with the optional `log_file` setting
in `spoolman2klipper.cfg`.

The log rotates the same way Moonraker's `moonraker.log` does: at midnight
the current file is renamed to `spoolman2klipper.log.YYYY-MM-DD` and the last
2 days are kept. A "Log Start" header with the platform and the service's
settings is written at startup and at the top of each new file.
Set `log_level = "debug"` in `spoolman2klipper.cfg` to also log every Spoolman
update to the active spool.

The service also keeps writing to stderr for systemd, so older output remains
available with:

```sh
journalctl -u spoolman2klipper
```

### 4. Verify the Installation
Check that the system service is active and running correctly:

```sh
sudo systemctl status spoolman2klipper
```

---

## Uninstalling

If you need to completely remove the service and its files, run the uninstallation script:

```sh
chmod +x scripts/uninstall-service.sh
./scripts/uninstall-service.sh
```

It reads the folders from the installed service, then removes everything the
installer set up:
- The `spoolman2klipper` systemd service, after stopping and disabling it.
- Its entry in `moonraker.asvc`.
- The Python virtual environment (`venv`).
- `spoolman2klipper.cfg` and the `spoolman2klipper.log` files.

It leaves the cloned folder in place. Remove the `[update_manager
spoolman2klipper]` section from `moonraker.conf` yourself if you added one.

## Development

Create a venv and install dependencies:

```sh
python3 -m venv venv
venv/bin/pip3 install -r requirements-dev.txt
```

Run tests:

```sh
venv/bin/python -m pytest -q
```

Run lint:

```sh
make lint
```
