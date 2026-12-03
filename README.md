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

### Install and run SPI Control

SPI Control is a normal Python package (`pyproject.toml`). The simplest way to install it is
[uv](https://docs.astral.sh/uv/), which also fetches a suitable Python and keeps the program in its own
environment. You get a `spicontrol` command (no console window). It runs on Python 3.7.3 or newer (tested
with 3.7.3 — also the portable bundle's — and 3.12, 3.13); uv itself needs 3.8+, so on 3.7 use
`pip install <folder or zip>`, or copy the program files into the portable bundle's `python-3.7.3` folder.

```powershell
uv tool install git+https://github.com/wwqthunder/SPI_gui      # install
spicontrol                                                     # run (or spicontrol table.txt)
uv tool upgrade spicontrol                                     # update to the latest commit
```

From a checkout you are editing, `uv tool install --editable .` runs your working copy, and
`uv run spicontrol` starts it without installing. Dependencies: PyQt5; pandas, openpyxl and xlrd only for
opening the old CSV / Excel tables. The NI USB-8452 needs the NI-845x driver; a Pico W needs nothing.
The portable bundle (`spi.bat`, Python inside the folder) still updates itself from GitHub Releases.

`SpiControl.py` is a new GUI next to `GuiMain.py` (which is unchanged). Instead of a table it draws
every register as a tile: click a bit to flip it, click the value to type one (decimal, `0x…`, `0b…`).
While the value is open, the mouse wheel moves it up or down one step at a time (Ctrl: ten steps; a variable
uses its own step), applied at once — with Auto-write, each step is written.

```bash
python SpiControl.py [profile.json | old table .csv/.xlsx/.xlsm]
```

* **Profile** — the only chip-specific input: protocol, chips (link + chip select, plus chip address
  for CA), register addresses and widths, optional field names. Old tables open directly
  (File ▸ Open) and can be saved as a profile (File ▸ Save profile as…).
* **Variables** replace the ShortCutList and the Picker: values spread over registers are joined and
  registers holding several signals are split, from the field names (see Variables view); others are
  picked by clicking bits on the tiles (**+ Variable**, with an optional binary point) or joined by hand.
* **Links** — NI USB-8452, Raspberry Pi Pico W boards (Discover), each chip routed to one link.
  *Connection ▸ Simulate hardware* runs everything against in-memory chips.
* Edits stay unsent until *Write*; *Auto-write* sends each change at once.
* One register (or variable): hover over its tile, or select it, and small **R** / **W** buttons appear at
  the end of its name row (W turns orange when the tile has an unsent change). **R** / **W** on the keyboard
  read or write whatever is selected — one tile, several, or a group — and right-click has Read / Write too.

The tiles take the window's width. The **right panel** has three pages: **Groups** (with their
presets), **Tables**, and **Details**, the inspector of the selection (per-chip values, field voltages, a
variable's step and sweep, the layout editor). Double-click a tile (or right-click ▸ Details,
Ctrl+I) to see its details; a value is typed by clicking it. Pages change only when asked, except that a
new group or table shows its page and Edit layout or bit picking show Details. Hovering over the profile
name shows the protocol, chips and registers; clicking it opens Profile and chips.

The simplest input is a **register list** (`.txt` or `.map`), easy to print from the SPI firmware or a
script: one register per line, address, width, then its names most significant first. File ▸ Open reads it;
every writable register starts at 0 (or at `= value`) as an unsent change, ready for **Write**.

```text
# address  width  [ro]  names, most significant first   [= value]
protocol classic             # optional (classic or ca)
chips SS0 SS1                # optional (one chip SS0 on NI otherwise)
1    5   0 FLL_INV PLL_INV DSM_SEL DLY<0>
A2   5   DLY<1:5>
3    10  VB3_I = 0x200
0x10 5   ro ADC<0:4>
20-40 5
```

Several names on a line become one variable each (`0` marks an unused bit) and must add up to the width;
`NAME<a:b>` spread over lines are joined into one variable (here `DLY`, 6 bits). A mistake is reported with
its line number and nothing is loaded. Save it as a profile (File ▸ Save profile as…) to keep groups,
presets and the rest.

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
After the event loop ends, `teardown()` releases the Qt objects in a fixed order (IO thread, settings,
queued events, links popup, window, then the application); left to Python and sip, a quit during a
transfer crashed at exit about once in a hundred runs. The window cannot be closed while an update is
being installed, and the install thread is never cut off at exit.

After a transfer error, reconnect explicitly: uncertain writes are not automatically retried.
**Reconnect** / **Connect** looks a Pico up by name again when its last address does not answer
(it may have rebooted with a new address). Two boards answering with the same name are reported
and not connected, because chips are routed by that name.

A dropped link leaves the last known values on screen, pale, until they are read again; they are
not unsent changes and are not written back. Unsent bit edits stay unsent, and the next partial
write reads the chip before merging those bits. Switching simulation mode forgets observations.

Presets and `spi-values/2` files retain partial-bit masks and exclude read-only observations.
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

Click **Exit picking** (the **+ Variable** button above the tiles), **×** at the top of the picker, or press **Esc** to leave
without saving the watch. Picking does not change register values. The picker is shown on the
Details page, in place of the inspector, so its controls stay together.

### Register groups and menus

**Registers ▸ New register group…** (Ctrl+G), or **+ Range** on the Groups page, creates a named
group of whole registers. Enter inclusive address ranges such as `A1-A8, A12, A20-A24`.
These are register addresses, not old table row numbers; missing addresses are rejected.
Groups are saved by **File ▸ Save profile as…**, together with watches.

A group can also hold only some bits of a register: `A12[3]`, `A13[4:2]`, or a variable, field or
register name (`FLL_EN`), which is stored as its bits. **All 1** / **All 0** set exactly those bits;
when the group is selected its bits are ringed on the register tiles. Old tables' shortcut rows that
list table rows (`1:18`, `36:53,55:72`) open as groups, each row becoming its register or its field's bits.

Select a group on the Groups page and use **Read group** (F6) or **Write group** (F7).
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
  register at the next free address. The Details page edits the selected register: address, width,
  name, read-only, and its fields (name, lowest bit, width, optional voltage range). Each box applies
  when you leave it; a rejected change is marked red and explained in the status bar.
* **Add registers…** adds a range such as `A20-A40` of one width. **Delete register** also deletes
  watches using it and drops it from groups (you are told which first).
* **Profile and chips…** sets the profile name, the protocol (classic or chip address) and the chips:
  label, link (NI, or a Pico by name — the old Term column), SS and CAddr.
* Values stay with their register and chip through every edit; changing the protocol forgets them.
  A changed profile (layout, watches, groups, presets, tables or steps) is marked with • after its
  name, and closing or opening another profile asks whether to save it first (File ▸ Save profile as…).

**Right-click** a tile (or a row of the bits overview) for Read / Write, Copy / Paste, **Fill down…**
(the value into the registers after it, up to an address), Copy to all chips, **Background colour**
(palette, Custom…, Default; it fills the whole tile in every state — unsent then shows as a thick
border and the dot — and is saved in the profile), Insert / Delete register, Edit layout and Profile
and chips. Right-click a group, a preset or a table on its page for its own menu.

**Selecting several registers**: drag a box from empty space (with Ctrl, or in Edit layout, from
anywhere), Ctrl+click to add or remove one, Shift+click for a run, Ctrl+A for all, Esc to keep only
the first. A bar above the tiles then sets one value for all of them, all ones or zeros, reads or
writes them (current chip or all chips) and makes them a register group on the spot (**Create group**, or
Ctrl+G, or right-click ▸ Create group; the name defaults to the address range and is typed over on the
Groups page); in Edit layout it also changes their width, makes them read-only or writable, or deletes
them. Right-click
inside the selection offers the same, including Background colour for all of them.

### Variables view

**Variables** (next to Registers and Bits above the tiles, Ctrl+3) shows one tile per variable instead of
per register: a value spread over several registers is one tile, and a register holding several signals
is one tile per signal. From the names (fields, or a register's name):

* A name listing several signals, separated by commas or spaces, is split most significant first:
  `0,FLL_INV,PLL_INV,DSM_DELAY_SEL,DEFAULT_DSM_DELAY<0>` over 5 bits, or `FLL_FB_SEL addr_com_c<0:3>`.
  `0`, `1`, `-` or `x` mark unused bits. Names covering fewer bits than the field fill it from the top
  and the bits left at the bottom are unused (`dtc_n_readout<9>,big_addr_clk` over 10 bits is bit 9 and
  bit 8; `COM_read0<4:9>` over 10 bits is bits 9:4); this needs at least one indexed name, since plain
  words may just be a title. Names that overflow the field are not split.
* Indexed names are joined across registers and fields: `FCW<4:0>` / `FCW<9:5>`, `FCW[1:0]`,
  `D<0～4>` (any separator, either order, any case); the indices may start above 0 (`COM_read0<1:3>` +
  `COM_read0<4:9>`). The lowest index is the least significant bit, and names are shown most significant
  first whichever way they were written (`LMS_MU<0:3>` appears as `LMS_MU<3:0>`). A typo in part of a
  bus is forgiven when the name is
  one character away and fills exactly the missing indices (`PLL_F_overide<0>` beside
  `PLL_LF_overide<1>`…`<6>`). A name still with gaps is listed under the line below the heading.
* By hand: Ctrl+click tiles in order and **Join** (the first clicked is the most significant).
  Right-click any variable of two or more bits to **Reverse bit order** (a field reversed by hand is
  kept as a variable of its own; reversing it again gives the field back), and a joined variable to
  **Rename**, **Edit bits**, type its range in Details, or **Split into its fields** again.
 Bits, typing a value, Ctrl/Shift+click, box selection, right-click and zoom work as on
the register tiles, and changes still go to the registers underneath. **+** / **−** step the selected
variable. Several selected variables can be set to one value, set to all ones or zeros, read, written
or made a group of their bits. A watch's bit range can be typed in its inspector.

### Presets and settings files

**Presets** keep values under a name, like the old InfoSave / InfoLoad sheets, and sit under their group
on the **Groups** page: a preset of **All registers** keeps every known value, a group's preset
only that group's bits (for every chip). Select All registers or a group and **Save preset**; select a
preset to **Load** it as unsent changes (or double-click it), **Load and write** (the old InfoLoad + full
update), rename, export or delete it. A preset's values are the array's: to change one, load it, change
the values on the tiles, and **Save array values** (the panel says which registers differ). The preset
loaded last is shown in bold.

Every group row has a **Read** button that reads the whole group from the current chip; All registers
has **Read** (everything) and **Write** (every unsent change). To change a group, select tiles in the array while the group is shown and **Add selected** /
**Remove selected** (registers whole, Variables-view fields by their bits), or **Edit range…**. Only the preset's bits change, so a group's preset switches
that group alone. Deleting a group deletes its presets. Presets are saved in the profile.

**File ▸ Apply settings file…** applies files of `name, value` lines (several files are applied in the
order chosen). Names are variables, fields or registers, or `A12` / `A12[3:0]`; an optional header row
names the columns, and a value column called `bin` (or `BinW`) reads plain digits as binary, so old table
CSVs with `Name` and `DecW` columns work too. A file is all or nothing: one unknown name or bad value and
none of it is applied. **Export settings…** writes the current chip's variables in the same format.

Before a preset or settings file replaces values, and when the window closes, the known values are saved
to an automatic backup (the newest 50 per profile; **File ▸ Backups folder**, load one with Load values…).

### Step, sweep and lookup tables

A variable's Details have a **Step** (and **Wrap at the ends**) used by − / +, kept in the profile.
**Sweep…** writes a range of values to a variable, waits after each write and optionally reads another
variable (an on-chip ADC, for example); afterwards it goes back to the start value, stays, or goes to the
lowest / highest read-back, and it can log `seconds, value, read-back` to a CSV. The wait runs on the PC
between transfers (expect a few ms more than set on Windows); progress shows in the status bar and
**Stop after transfer** ends the sweep, still restoring the start value if chosen.

**Lookup tables** (Tables page, **+ Table**) load a CSV with a header row, e.g. a phase table, and map
columns to variables (a prefix such as `TX1_` fills the mapping when the names match). Double-click a row
(or find the nearest one by a column such as the phase) to set all mapped variables at once; the row
matching the current values is highlighted. Tables are kept in the profile.

**Read back** (the switch next to Auto-write, also Connection ▸ Read back after writes; on by default)
reads every register right after writing it, once, and the tile shows what the chip returned. Registers
marked **Never read back** in Edit layout are skipped.

**Transfer log** (the **Log** page on the right, or Connection ▸ Transfer log) shows every transfer as it
happens and appends it to a file per day in `%LOCALAPPDATA%\OkadaLab\SPIControl\logs` (**Open file**,
**Folder**). One line per read, write or reset: time to the millisecond, R / W / RST, the link, the chip,
the address, the value in hex, binary and decimal, and for the NI adapter and the Pico the bytes sent and
received. A read right after a write is its read-back. Lines starting with `#` say what the transfers
were for (`W SS0 FCW_IN = 300 (3 registers) ok`), and that a link connected or dropped.

```text
14:05:12.031  W    NI    SS0    A3    0x14  0b10100            20   tx C0 74 | rx 00 00
14:05:12.034  R    NI    SS0    A3    0x14  0b10100            20   tx 40 60 | rx 00 14
14:05:12.035  #    W  SS0  A3 TMR_TRIM SGAP_TRIM  0x14  ok
```

**View ▸ Unsent colour** chooses the background of registers whose changes are not written yet
(orange by default); the border and dot follow in a stronger shade. It is kept per computer.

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
