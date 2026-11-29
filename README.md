# SPI_gui

For academic usage in Okada Lab, Tokyo Tech only.

## Introduction

This is an implementation of SPI master of Okada Lab's private SPI protocol.

For the detailed protocol and the implementation of the on-chip SPI slave, see the below path.
You may need to connect to the libra server of Okada Lab.

`\\libra\public\10Tapeout\tsmc65nm\SPI制御ソフト\SPI-Slave仕様_v4.pptx`

## Installation (For developer only)

First of all, if you do not have a Python environment, you can go to
[the official website of Anaconda](https://www.anaconda.com/products/individual)
to download and install.

After the installation of Anaconda, you can:

* Linux/Mac: Open a bash window and then `cd` to the installation path.
* Windows: Open the Anaconda Prompt and then `cd` to the installation path.

### Anaconda

If you are using Anaconda, try first create a virtual environment and install `pip`:

```bash
conda create --name spi_env
conda install pip
```

Then, follow the below section.

### Pip

With the following function, you may need to

```bash
pip install -r requirements.txt
```

## Starting

After installing the environment, you may start the program by running `GuiMain.py`.

To run a Python script, you may need to execute as followings.

### In the Command Line

If you are already in the installation path, run:

```bash
python GuiMain.py
```

### In Python Code Editor

According to your code editor, please refer to:

* Visual Studio Code: https://code.visualstudio.com/docs/python/python-tutorial
* Spyder: https://www.jcchouinard.com/python-with-spyder-ide/

## SPI Control (register array, preview)

`SpiControl.py` is a new GUI next to `GuiMain.py` (which is unchanged). Instead of a table it draws
every register as a tile: click a bit to flip it, click the value to type one (decimal, `0x…`, `0b…`).

```bash
python SpiControl.py [profile.json | old table .csv/.xlsx/.xlsm]
```

* **Profile** — the only chip-specific input: protocol, chips (link + chip select, plus chip address
  for CA), register addresses and widths, optional field names. Old tables open directly
  (File ▸ Open) and can be saved as a profile (File ▸ Save profile as…).
* **Watches** replace the ShortCutList and the Picker: buses are found from field names such as
  `FLL_KP<0>`; others are picked by clicking bits on the tiles (with an optional binary point).
* **Links** — NI USB-8452, Raspberry Pi Pico W boards (Discover), each chip routed to one link.
  *Connection ▸ Simulate hardware* runs everything against in-memory chips.
* Edits stay unsent until *Write*; *Auto-write* sends each change at once.

A minimal profile:

```json
{"name": "New chip", "protocol": "classic",
 "chips": [{"label": "SS0", "link": "ni", "ss": 0}, {"label": "SS1", "link": "pico:#1", "ss": 1}],
 "registers": [{"addr": "1-60", "width": 5},
               {"addr": 13, "fields": [{"name": "reset", "lo": 0}, {"name": "FLL_en", "lo": 2}]},
               {"addr": "111-116", "width": 13, "ro": true}],
 "watches": [{"name": "MY_BUS", "range": "A15[1:0], A14[4:3]"}]}
```

Code layout: `spi_model.py` (profiles, values, operations; no Qt), `spi_links.py` (NI / Pico /
simulator), `spi_widgets.py` and `spi_panels.py` (GUI). Tests: `python -m unittest discover tests`.

### Communication and recovery

Pico connections now use **SPI/TCP v2**: bounded length-prefixed frames, request IDs,
a clock-in-Hz handshake and explicit replies. Update the PC and Pico together; the
unframed firmware is not compatible. Copy `pico/main.py`, `spi_protocol.py` and your
`pico/wifi_config.py` (kept out of the repository; see `pico/wifi_config.example.py`) to the
Pico filesystem root. See [Pico deployment and protocol](pico/README.md).

`SpiControl.py` runs NI and Pico operations in one serial worker (`spi_worker.py`).
The worker uses a detached model; only the main Qt thread publishes results and updates
widgets. Clicks, keys and shortcuts are ignored while a transfer runs (nothing greys out and
keyboard focus stays); a transfer longer than 0.3 s shows a busy cursor and **Stop after
transfer**, which stops a batch between transfers, preserving completed results and unsent
edits. Closing the window waits for the active transfer, closes the links, and then joins the
worker; threads are never forcibly terminated. A driver call must return before cleanup can finish.

After a transfer error, reconnect explicitly: uncertain writes are not automatically retried.
**Reconnect** / **Connect** looks a Pico up by name again when its last address does not answer
(it may have rebooted with a new address). Two boards answering with the same name are reported
and not connected, because chips are routed by that name.

A dropped link leaves the last known values on screen, pale, until they are read again; they are
not unsent changes and are not written back. Unsent bit edits stay unsent, and the next partial
write reads the chip before merging those bits. Switching simulation mode forgets observations.

Snapshots and `spi-values/2` files retain partial-bit masks and exclude read-only observations.
Legacy `spi-values/1` files still load. Profiles and values are saved by replacing a fully
written temporary file, so an interrupted/failed write does not truncate the previous file.

### Picker in the new GUI

Use **Pick bits**, click register bits in most-significant-first order, optionally **Add point**,
name the result and **Save watch**. A watch can span registers and is applied to the selected
chip. **Edit bits** reopens its bit selection; **Undo last**, **Clear**, and clicking a selected
bit remove selections. Watches are stored in the profile. Read/write values are stored separately.

`spi_widgets.TileGrid` and `BitStrip` handle clicks; `spi_panels.PickPanel` provides the editor;
`spi_model.Session` owns the selection and `Watch` maps it to register bits;
`spi_panels.WatchInspector` provides value editing and read/write controls.
The new GUI does not import `Picker.py`.

Click **Exit picking** on the left, **×** at the top of the picker, or press **Esc** to leave
without saving the watch. Picking does not change register values. The normal inspector is
hidden while picking so the picker controls stay together.

### Register groups and menus

**Registers ▸ New register group…** (Ctrl+G), or **+ Range** in the left rail, creates a named
group of whole registers. Enter inclusive address ranges such as `A1-A8, A12, A20-A24`.
These are register addresses, not old table row numbers; missing addresses are rejected.
Groups are saved by **File ▸ Save profile as…**, together with watches.

Select a group on the left and use **Read group** (F6) or **Write group** (F7).
The default target is the current chip; **All chips in this profile** extends the operation
to all chips. Group writes send each register's current value, including values already in
sync. Read-only and unset registers are skipped, partial edits use read-modify-write, and
registers outside the group are untouched. Offline chips are reported as skipped. A failed
transfer stops the batch; **Stop after transfer** cancels between transfers. Group operations
use the same serial worker as other IO.

### Editing the layout

**Edit layout** (next to the profile name, or Ctrl+E) changes the profile itself, like the old
table's Add / Delete rows and its Addr, RegSize, Pos, Size and Vol columns:

* Clicking a tile selects it (values are not changed while editing); the **+** tile at the end adds a
  register at the next free address. The inspector edits the selected register: address, width,
  name, read-only, and its fields (name, lowest bit, width, optional voltage range). Each box applies
  when you leave it; a rejected change is marked red and explained in the status bar.
* **Add registers…** adds a range such as `A20-A40` of one width. **Delete register** also deletes
  watches using it and drops it from groups (you are told which first).
* **Profile and chips…** sets the profile name, the protocol (classic or chip address) and the chips:
  label, link (NI, or a Pico by name — the old Term column), SS and CAddr.
* Values stay with their register and chip through every edit; changing the protocol forgets them.
  An edited layout is marked with • after the profile name, and closing or opening another profile
  asks whether to save it first (File ▸ Save profile as…).

**Find** (Ctrl+F, box in the sub bar) jumps to a register by address (`A12`, `12`) or by part of a
register, field or watch name; Enter again shows the next match. **Copy value** (Ctrl+C) copies the
selected register's value (a group: one line per register); **Paste values** (Ctrl+V) puts one value
per line into the selected register and the ones after it (a group: its registers in order),
skipping read-only registers — a column copied from Excel works. **Help ▸ Check for updates…** uses
the same release-gated updater as GuiMain, and SPI Control checks quietly at start-up.

The menu bar contains **File**, **Connection**, **Registers**, **View** and **Help**. The header is
red when no profile links are connected, green when all are connected, amber when only some
are connected, and blue in simulation mode. NI also has a dedicated status badge and a
connect/disconnect button; simulation is explicitly labeled so it cannot be mistaken for
a physical connection.

The test suite includes native ctypes signature checks, fragmented/failed TCP replies,
masked snapshots, reconnects, cancellation, closing during IO, GUI thread ownership and
repeated picker operations. It uses bundled fixtures under `tests/fixtures` and simulated
hardware. It does not certify real-device timing or long-duration hardware stability.

Run `python tests/stress_spi.py --cycles 1000` for a repeatable simulated GUI soak
with two chips, 64 registers, repeated reconnects and Qt object-count checks.
Add `--groups` to stress range read/write, group selection and picker exits instead of full-chip batches.

## Usage

Detailed usage may see the following file. Although it is a little bit outdated,
it still works.

`\\libra\public\11Meas\SPIGUI\SPI_NI845_MANUAL.pptx`
