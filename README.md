<!--
SPDX-FileCopyrightText: 2025 Sebastian Andersson <sebastian@bittr.nu>
SPDX-FileCopyrightText: 2026 BlueBell-XA
SPDX-FileCopyrightText: 2026 AncientRoman

SPDX-License-Identifier: GPL-3.0-or-later
-->

# spoolman2klipper

`spoolman2klipper` is a small Moonraker client (agent) service that copies the active
Spoolman spool and filament metadata into Klipper macro variables.

This allows other Klipper macros to synchronously read filament data such as
material, colour, hotend temperature, bed temperature, diameter,
density, and filament weight.

This fork is a rewrite of BlueBell-XA's [update/revision](https://github.com/BlueBell-XA/spoolman2klipper) of Sebastian's [original](https://github.com/bofh69/spool2klipper). This rewrite makes a significant architectural change to reduce race conditions and increase robustness. I've also fixed a few bugs and added a couple of minor features.


## How It Works

The service:

- connects to Moonraker via websocket and listens for `active_spool_set` notifications and Klipper restarts
- connects to Spoolman's websocket and listens for changes to the active spool, its filament, and its vendor
- fetches the active spool from Spoolman's API when needed
- writes the spool's data to a Klipper holder macro with `SET_GCODE_VARIABLE`

The default holder macro is `SPOOLMAN`. Missing macros or missing variables are
skipped, so you can define only the variables you use.

Notifications and events only record what Klipper should hold, and a single worker does all the fetching and writing.
Thus, a slow or failed request can never leave Klipper with an older spool's data. In practice:

- All changed variables are written in one script, so a macro never sees some
  variables from an old spool and some from a new one.
- Only variables whose value changed are written. Spoolman's usage updates
  while printing send nothing to Klipper unless the spool's data changed.
- If the lookup for a newly selected spool fails, the variables are cleared
  (and `status` is `error`) rather than keeping the previous spool's data. The
  lookup is retried after 5, 10, 20 and 40 seconds, then every minute.
- If a refresh of the spool Klipper already holds fails (e.g. after a
  reconnect), the values are kept.
- Edits in Spoolman to the active spool, its filament, or its vendor reach
  Klipper as soon as Spoolman reports them.
- At startup and after every Moonraker reconnect, the active spool is read
  from Moonraker, so a spool change made while disconnected isn't missed.
- After a Klipper restart or a Moonraker reconnect, the last known values are
  written again. After a Spoolman reconnect the spool is looked up again, so
  edits made while that connection was down are picked up as well.
- While Klipper isn't ready (shut down, starting up, or the printer is
  powered off) nothing is sent to it, so no errors appear in the console. The
  values are written as soon as Klipper is ready.
- Spoolman going down or reconnecting is shown in the printer console.
  Every disconnect and problem is written to a log file which can log routine activity as well.
  Macros can check the `status` [variable](#variables) to check for valid spool data.


## Klipper Macro

Add this holder macro to your Klipper config:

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
  ;Print all variables. Not necessary but useful for testing
  {% set spool = printer["gcode_macro SPOOLMAN"] %}
  {% set lines = [] %}
  {% for name, value in spool.items()|sort %}
    {% set _ = lines.append("%s = %r" % (name, value)) %}
  {% endfor %}
  {action_respond_info("SPOOLMAN:\n" ~ lines|join("\n"))}
```

Other macros can then read the values:

```ini
[gcode_macro PRINT_START_EXAMPLE]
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
under a second. However, G-code that runs right after selecting a spool (for example a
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
- `status`
  - `ok`: other variables hold the active spool's data
  - `none`: no spool is selected, or the selected spool doesn't exist in
    Spoolman; the variables hold the defaults
  - `error`: a spool is selected but Spoolman couldn't be reached; the
    variables hold the defaults until the lookup succeeds
  - empty (the macro's default, `""`): `spoolman2klipper` hasn't updated the
    macro since Klipper started (e.g. the service isn't running)


## Installation & Setup

To install `spoolman2klipper` on your Klipper-based 3D printer, follow these steps.

Requirements:
- Klipper v0.13 or newer. Older versions cut a command's parameters at `#`,
  `;` or `*` even inside quotes, so names containing them wouldn't be written.
- Python 3.10 or newer, which current Moonraker requires too.

### 1. Clone the Repository
Log in to your printer's terminal (e.g. via SSH) as your klipper service user and run:

```sh
cd ~
git clone https://github.com/AncientRoman/spoolman2klipper.git
cd spoolman2klipper
```

### 2. Run the Installer
Make the installer script executable and run it:

```sh
chmod +x scripts/install-service.sh
./scripts/install-service.sh
```

> [!NOTE]
> Run the installer as your normal user, not with `sudo`.
> It will run `sudo` and ask for your password to install the systemd service.

The installer is short and prints each step as it goes. It:
1. Fetches Moonraker's config and logs folders. If Moonraker doesn't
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
The service runs as the user who ran the installer (using the systemd User option).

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
# The remote Git repository URL from which updates are fetched
origin: https://github.com/AncientRoman/spoolman2klipper.git
# The primary Git branch to track for updates
primary_branch: main
# The directory path on the printer where this project is checked out
path: ~/spoolman2klipper
# The Python virtual environment directory path used to run the service
virtualenv: ~/spoolman2klipper/venv
# Path to the dependencies file relative to the repository path
requirements: requirements.txt
# Systemd service names that Moonraker should restart after applying updates
managed_services: spoolman2klipper
```

#### Service Configuration (Optional)
Out of the box, `spoolman2klipper` runs with default settings which connect to Moonraker and Spoolman instances running locally on standard ports. Settings that are missing (or invalid, which is logged as a warning) use these defaults:
- `moonraker_url`: `ws://localhost:7125/websocket`
- `spoolman_url`: `http://localhost:7912/api`
- `klipper_macro`: `SPOOLMAN`

During installation, the installer copies the default configuration file `spoolman2klipper.cfg` into Moonraker's config folder (usually `~/printer_data/config/spoolman2klipper.cfg`). `spoolman2klipper` reads it from the folder given with `--config-dir`, which the installer sets in the systemd service.

If you need to customize any settings (for example, if you run Spoolman or Moonraker on a different port/host), you can edit the configuration file within your printer's config folder. This makes it easily editable directly from the Mainsail/Fluidd web UI file manager:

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

If you need to completely remove the service and its files, run the uninstall script:

```sh
chmod +x scripts/uninstall-service.sh
./scripts/uninstall-service.sh
```

It reads the folders from the installed systemd service, then removes everything the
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
