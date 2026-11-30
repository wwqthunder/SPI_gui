"""Core model of the register-array SPI GUI (no Qt here, so it tests with plain Python).

A *profile* is the only chip-specific input: the protocol, the chips (the link and
chip select each one hangs on), the register addresses and widths, and optional
field names.  Everything the GUI shows is derived from it.
"""
import json
import math
import os
import re
import time
import tempfile
import copy
from collections import OrderedDict
from dataclasses import dataclass, field as dc_field
from typing import Dict, List, Optional, Tuple

CLASSIC = 'classic'
CA = 'ca'
VERIFY_TRIES = 3            # writes per register before a read-back mismatch is an error


class OperationCancelled(Exception):
    """A user cancellation stops between transfers, never halfway through a frame."""


class VerifyError(Exception):
    """A register read back differently from what was written (Check writes is on)."""

BUS_ONE = re.compile(r'^([A-Za-z_]\w*)\s*[<\[](\d+)(?:[^\d<>\[\]]+(\d+))?[>\]]$')   # KP<3>, FCW[9:5], D<0～4>
BUS_ANY = re.compile(r'([A-Za-z_]\w*)\s*[<\[]\d+(?:[^\d<>\[\]]+\d+)?[>\]]')
CONSTANT = re.compile(r'^([01x\-]|nc|n/?a|rsv|reserved)$', re.I)                    # placeholder for an unused bit
RANGE_ITEM = re.compile(r'^A?(\d+)\[(\d+)(?::(\d+))?\]$')        # A30[2:0] or A28[4]


# ---------------------------------------------------------------- data classes

@dataclass
class Field:
    name: str
    lo: int
    width: int = 1
    vmin: float = 0.0
    vmax: Optional[float] = None        # set: the field is a DAC code shown as a voltage

    @property
    def hi(self):
        return self.lo + self.width - 1

    @property
    def mask(self):
        return ((1 << self.width) - 1) << self.lo

    @property
    def full(self):
        return (1 << self.width) - 1

    def volts(self, code):
        return self.vmin + (self.vmax - self.vmin) * code / self.full

    def code(self, volts):
        span = self.vmax - self.vmin
        return int(math.floor((volts - self.vmin) / span * self.full + 0.5)) if span else 0


@dataclass
class Register:
    addr: int
    width: int
    name: str = ''
    ro: bool = False
    fields: List[Field] = dc_field(default_factory=list)
    color: str = ''                     # tile background '#RRGGBB' chosen by right-click ('': default)
    nocheck: bool = False               # never read back after a write (self-clearing bits)

    @property
    def full(self):
        return (1 << self.width) - 1

    @property
    def used_mask(self):
        """Bits that mean something: the fields' bits, or every bit without fields."""
        if not self.fields:
            return self.full
        m = 0
        for f in self.fields:
            m |= f.mask
        return m & self.full

    def field_at(self, bit):
        for f in self.fields:
            if f.lo <= bit <= f.hi:
                return f
        return None

    def used(self, bit):
        """A register without fields uses every bit."""
        return not self.fields or self.field_at(bit) is not None

    def shown_bits(self):
        """Bits drawn on a tile, most significant first."""
        return [b for b in range(self.width - 1, -1, -1) if self.used(b)]

    def title(self):
        """Explicit name, else the distinct field names with bus indices stripped."""
        if self.name:
            return self.name
        seen = []
        for f in effective_fields(self) or self.fields:
            base = re.sub(r'\s*[<\[][^>\]]*[>\]]', '', f.name)
            if base not in seen:
                seen.append(base)
        return ' '.join(seen)

    def bit_name(self, bit):
        """FLL_en, div_ratio_spi<5>, V45 [7] or 'unused'."""
        f = next((x for x in effective_fields(self) if x.lo <= bit <= x.hi), None)
        if f is None:
            return 'unused' if self.fields else ''
        if f.width == 1:
            return f.name
        bus = bus_range(f.name, f.width)
        if bus:
            return '%s<%d>' % (bus[0], bus[1] + bit - f.lo)     # FCW<5:9> or FCW<9:5>: lowest index lowest
        return '%s [%d]' % (f.name, bit - f.lo)

    def scaled_field(self):
        if len(self.fields) == 1 and self.fields[0].vmax is not None:
            return self.fields[0]
        return None


@dataclass
class Chip:
    label: str
    link: str = 'ni'                    # link id: 'ni', 'sim' or 'pico:<name>'
    ss: int = 0
    caddr: Optional[int] = None         # chip address, CA protocol only


@dataclass
class Watch:
    """A value made of bits from any registers (the old shortcut / Picker result)."""
    name: str
    bits: List[Tuple[int, int]]         # (register address, bit), least significant first
    frac: int = 0                       # bits after the binary point
    src: str = 'picked'                 # 'names': found automatically in field names

    @property
    def width(self):
        return len(self.bits)

    @property
    def full(self):
        return (1 << len(self.bits)) - 1

    def fmt(self, raw):
        return '%.*f' % (self.frac, raw / (1 << self.frac)) if self.frac else str(raw)

    def width_label(self):
        n = len(self.bits)
        return '[%d:-%d]' % (n - self.frac - 1, self.frac) if self.frac else '[%d:0]' % (n - 1)

    def range_text(self):
        """Compact, most significant first: A30[2:0], A29[4:0].A28[4:3]; bits the other way round
        read A10[0:4] (bit 0 most significant)."""
        msb = list(reversed(self.bits))
        int_n = len(msb) - self.frac
        runs = []
        for n, (a, b) in enumerate(msb):
            last = runs[-1] if runs else None
            step = b - last['lo'] if last else 0
            if last and last['a'] == a and n != int_n and abs(step) == 1 and last['step'] in (0, step):
                last.update(lo=b, step=step, end=n)
            else:
                runs.append({'a': a, 'hi': b, 'lo': b, 'step': 0, 'end': n})
        text = '.' if int_n == 0 and msb else ''
        for m, r in enumerate(runs):
            text += 'A%d[%d]' % (r['a'], r['hi']) if r['hi'] == r['lo'] else 'A%d[%d:%d]' % (r['a'], r['hi'], r['lo'])
            if m < len(runs) - 1:
                text += '.' if r['end'] == int_n - 1 else ', '
        return text


def bits_text(addr, mask):
    """Runs of set bits, most significant first: (5, 0b11010) -> 'A5[4:3], A5[1]'."""
    runs, b = [], mask.bit_length() - 1
    while b >= 0:
        if (mask >> b) & 1:
            hi = b
            while b - 1 >= 0 and (mask >> (b - 1)) & 1:
                b -= 1
            runs.append('A%d[%d]' % (addr, hi) if hi == b else 'A%d[%d:%d]' % (addr, hi, b))
        b -= 1
    return ', '.join(runs)


@dataclass
class RegisterGroup:
    """An ordered set of registers, each whole or only some of its bits (a field, a flag)."""
    name: str
    addresses: List[int]
    masks: Dict[int, int] = dc_field(default_factory=dict)     # address -> its bits in the group; absent: all

    def range_text(self):
        parts = []
        for a in self.addresses:
            if a in self.masks:
                parts.append(bits_text(a, self.masks[a]))
            elif parts and isinstance(parts[-1], list) and a == parts[-1][1] + 1:
                parts[-1][1] = a
            else:
                parts.append([a, a])
        return ', '.join(p if isinstance(p, str) else 'A%d' % p[0] if p[0] == p[1] else 'A%d-A%d' % tuple(p)
                         for p in parts)

    def bits_of(self, reg):
        """The group's bits of register reg (whole registers: every bit)."""
        return self.masks.get(reg.addr, reg.full) & reg.full


@dataclass
class Preset:
    """A named set of values (the old InfoSave sheets): {chip label: {address: (value, mask)}}.

    Applying it changes only these bits, so a preset of a group switches that group alone."""
    name: str
    values: Dict[str, Dict[int, Tuple[int, int]]]
    scope: str = ''                     # what it was taken from: '' every register, else a group's name


@dataclass
class Lookup:
    """A table whose rows set several variables at once (phase tables, LUTs).

    targets maps a column name to a variable name or bit range; other columns are shown only."""
    name: str
    columns: List[str]
    rows: List[list]
    targets: Dict[str, str] = dc_field(default_factory=dict)


@dataclass
class Profile:
    name: str
    protocol: str = CLASSIC
    chips: List[Chip] = dc_field(default_factory=list)
    registers: List[Register] = dc_field(default_factory=list)
    watches: List[Watch] = dc_field(default_factory=list)
    skipped: List[str] = dc_field(default_factory=list)      # names auto-detection left out
    path: str = ''
    hidden_watches: List[str] = dc_field(default_factory=list)
    groups: List[RegisterGroup] = dc_field(default_factory=list)
    presets: List[Preset] = dc_field(default_factory=list)
    lookups: List[Lookup] = dc_field(default_factory=list)
    steps: Dict[str, Tuple[int, bool]] = dc_field(default_factory=dict)    # variable name -> (step, wrap)
    _idx: Optional[dict] = dc_field(default=None, repr=False, compare=False)

    def index(self, addr):
        if self._idx is None:
            self._idx = {r.addr: i for i, r in enumerate(self.registers)}
        return self._idx.get(addr, -1)

    def reindex(self):
        self._idx = None


# ---------------------------------------------------------------- helpers

def name_tokens(name):
    """The signal names in a name, split at commas and spaces: 'A, B FCW <3:0>' -> A, B, FCW<3:0>."""
    joined = []
    for t in re.split(r'[,\s，、]+', str(name).strip(' ,')):
        if not t:
            continue
        if joined and re.fullmatch(r'[<\[]\d+(?:[^\d<>\[\]]+\d+)?[>\]]', t):
            joined[-1] += t             # 'FCW <3:0>' written with a space before the index
        else:
            joined.append(t)
    return joined


def split_name(name, width, exact=False):
    """Signals in one name, most significant first -> [(name or None, bits)], or None.

    'A, B, C' over 3 bits: one bit each.  'FLL_FB_SEL addr<0:3>' over 5 bits: 1 + 4 bits.  A
    placeholder such as 0, 1 or - is an unused bit (None).  Names covering fewer bits than the
    width fill it from the top, the bits left at the bottom unused: 'dtc<9>,big_clk' over 10 bits
    is bit 9 + bit 8, 'COM<4:9>' over 10 bits is bits 9:4.  That needs an indexed name among
    them (plain words alone may just be a title) and is off with exact=True.  One name that fills
    the width, names that overflow it, and a lone DTC_F<2> over a whole register (an element of
    an array, not a bit) give None."""
    joined = name_tokens(name)
    if not joined:
        return None
    parts = []
    for t in joined:
        m = BUS_ONE.match(t)
        if m:
            a = int(m.group(2))
            b = int(m.group(3)) if m.group(3) is not None else a
            parts.append((t, abs(a - b) + 1))
        elif CONSTANT.match(t):
            parts.append((None, 1))
        elif re.fullmatch(r'[A-Za-z_]\w*', t):
            parts.append((t, 1))
        else:
            return None
    total = sum(w for _n, w in parts)
    if total == width:
        return parts if len(parts) > 1 else None
    if exact or total > width or not any(BUS_ONE.match(t) for t in joined) or parts == [(joined[0], 1)]:
        return None
    return parts + [(None, width - total)]


def _bus(name):
    """(stem, first index, last index) of a bus name such as FCW<9:5> or KP<3>, else None."""
    m = BUS_ONE.match(name)
    if not m:
        return None
    a = int(m.group(2))
    return m.group(1), a, int(m.group(3)) if m.group(3) is not None else a


def bus_range(name, width):
    """(stem, lowest index) for a bus name spanning width bits, else None.  Written either way
    round (FCW<9:5>, LMS<0:3>), the lowest index is the field's lowest bit."""
    bus = _bus(name)
    if bus is None or abs(bus[1] - bus[2]) + 1 != width:
        return None
    return bus[0], min(bus[1], bus[2])


def bus_label(name, width):
    """A field's name in the variables view: a bus most significant first, LMS<0:3> -> LMS<3:0>."""
    bus = bus_range(name, width)
    if bus is None or width < 2:
        return name
    left, right = '[]' if '[' in name else '<>'
    return '%s%s%d:%d%s' % (bus[0], left, bus[1] + width - 1, bus[1], right)



def effective_fields(reg):
    """The register's fields with names holding several signals split into one field each
    (see split_name); a register without fields but with such a name is split the same way.
    Placeholder and left-over bits belong to no field."""
    src = reg.fields or ([Field(reg.name, 0, reg.width)] if reg.name else [])
    out = []
    for f in src:
        parts = split_name(f.name, f.width)
        if parts is None:
            if reg.fields:
                out.append(f)
            continue
        hi = f.hi
        for name, w in parts:
            if name is not None:
                out.append(Field(name, hi - w + 1, w))
            hi -= w
    return sorted(out, key=lambda f: f.lo)


def parse_addr_list(spec):
    """'1-4, 8-60' or 13 -> [1, 2, 3, 4, 8, ...]"""
    if isinstance(spec, int):
        return [spec]
    out = []
    for part in str(spec).replace(' ', '').split(','):
        if not part:
            continue
        if '-' in part:
            a, b = part.split('-', 1)
            out.extend(range(int(a), int(b) + 1))
        else:
            out.append(int(part))
    return out


def parse_register_range(text):
    """Inclusive address ranges, e.g. A1-A8, 12, A20:24. Preserve order; deduplicate."""
    result = []
    for part in str(text).replace(' ', '').replace('–', '-').replace('，', ',').split(','):
        match = re.fullmatch(r'[Aa]?(\d+)(?:[-:][Aa]?(\d+))?', part)
        if not match:
            raise ValueError('Use register addresses such as A1-A8, A12, A20-A24.')
        first = int(match.group(1))
        last = int(match.group(2)) if match.group(2) else first
        if not 0 <= first <= last <= 511:
            raise ValueError('Ranges must be ascending and within A0-A511.')
        for a in range(first, last + 1):
            if a not in result:
                result.append(a)
    return result


def parse_group_text(text, resolve=None):
    """'A1-A8, A12[3], A13[4:2], FLL_EN' -> (addresses in order, {address: mask}).

    Whole registers and bit ranges are always understood; other items are names, looked up
    by resolve(name) -> [(address, bit)] (a variable, field or register name)."""
    addresses, masks, whole = [], {}, set()

    def add(a, mask=None):
        if a not in addresses:
            addresses.append(a)
        if mask is None:
            whole.add(a)
            masks.pop(a, None)
        elif a not in whole:
            masks[a] = masks.get(a, 0) | mask

    for part in re.split(r'[,，;；]', str(text)):
        t = part.strip().replace('–', '-')
        if not t:
            continue
        rng = re.fullmatch(r'[Aa]?(\d+)\s*(?:[-:]\s*[Aa]?(\d+))?', t)
        bit = re.fullmatch(r'[Aa]?(\d+)\s*\[\s*(\d+)\s*(?::\s*(\d+)\s*)?\]', t)
        if rng:
            first = int(rng.group(1))
            last = int(rng.group(2)) if rng.group(2) else first
            if not 0 <= first <= last <= 511:
                raise ValueError('Ranges must be ascending and within A0-A511.')
            for a in range(first, last + 1):
                add(a)
        elif bit:
            hi = int(bit.group(2))
            lo = int(bit.group(3)) if bit.group(3) is not None else hi
            hi, lo = max(hi, lo), min(hi, lo)
            if hi > 12:
                raise ValueError('%s: registers have at most 13 bits.' % t)
            add(int(bit.group(1)), ((1 << (hi - lo + 1)) - 1) << lo)
        else:
            bits = resolve(t) if resolve is not None else None
            if not bits:
                raise ValueError('Unknown register or name: %s' % t)
            for a, b in bits:
                add(a, 1 << b)
    if not addresses:
        raise ValueError('Use register addresses such as A1-A8, A12, A20[3:0], or names.')
    return addresses, masks


def seq_to_bits(seq):
    """Most-significant-first sequence, None marking the point -> (bits LSB first, frac)."""
    bits = [x for x in seq if x is not None]
    frac = 0
    if None in seq:
        frac = len([x for x in seq[seq.index(None) + 1:] if x is not None])
    return list(reversed(bits)), frac


def parse_range(text):
    """'A30[2:0], A29[4:0].A28[4:3]' -> (bits LSB first, frac)."""
    seq = []
    for part in re.split(r'([,.])', text.replace(' ', '')):
        if part == '.':
            seq.append(None)
            continue
        if part in (',', ''):
            continue
        m = RANGE_ITEM.match(part)
        if not m:
            raise ValueError('Bad range item: %s' % part)
        a, hi = int(m.group(1)), int(m.group(2))
        lo = int(m.group(3)) if m.group(3) is not None else hi
        step = -1 if hi >= lo else 1
        seq.extend((a, b) for b in range(hi, lo + step, step))
    return seq_to_bits(seq)


def parse_value(text, max_value):
    """Decimal, 0x… or 0b… -> (value, error).  Empty text gives (None, None)."""
    t = str(text).strip().lower().replace('_', '')
    if t == '':
        return None, None
    try:
        if t.startswith('0x'):
            v = int(t[2:], 16)
        elif t.startswith('0b'):
            v = int(t[2:], 2)
        elif re.match(r'^\d+$', t):
            v = int(t)
        else:
            raise ValueError
    except ValueError:
        return None, 'Enter a number: decimal, 0x… or 0b…'
    if v < 0 or v > max_value:
        return None, 'Out of range: 0–%d' % max_value
    return v, None


def parse_watch_value(text, watch):
    """Like parse_value; fixed-point watches also take decimals such as 12.25."""
    t = str(text).strip()
    if watch.frac and re.match(r'^(\d+\.?\d*|\.\d+)$', t):
        raw = int(math.floor(float(t) * (1 << watch.frac) + 0.5))
        if raw > watch.full:
            return None, 'Out of range: 0–%s in steps of %s' % (watch.fmt(watch.full), 1.0 / (1 << watch.frac))
        return raw, None
    return parse_value(t, watch.full)


def register_summary(regs):
    """['A1–A4, A8–A60 · 5-bit', 'A111–A116 · 13-bit, read-only', …]"""
    runs = []
    for r in regs:
        last = runs[-1] if runs else None
        if last and last['w'] == r.width and last['ro'] == r.ro and r.addr == last['end'] + 1:
            last['end'] = r.addr
        else:
            runs.append({'start': r.addr, 'end': r.addr, 'w': r.width, 'ro': r.ro})
    groups = OrderedDict()
    for run in runs:
        groups.setdefault((run['w'], run['ro']), []).append(run)
    lines = []
    for (w, ro), rs in groups.items():
        spans = ', '.join('A%d' % x['start'] if x['start'] == x['end'] else 'A%d–A%d' % (x['start'], x['end'])
                          for x in rs)
        lines.append('%s · %d-bit%s' % (spans, w, ', read-only' if ro else ''))
    return lines


def _one_typo(a, b):
    """Two names one character apart: one added, dropped or changed (PLL_LF_ / PLL_F_, big_ / big__)."""
    if abs(len(a) - len(b)) > 1 or a == b:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) == 1
    short, long_ = sorted((a, b), key=len)
    return any(long_[:i] + long_[i + 1:] == short for i in range(len(long_)))


def detect_watches(registers):
    """Buses from field names such as FLL_KP<0> or FCW_IN<5:9> (the lowest index at the lowest bit).

    A name is trusted only when its indices have no gaps (they may start above 0, as in
    COM_read0<1:9>), it spans more than one field, and it never shares a field with other
    signals.  Returns (watches, skipped).
    """
    found = OrderedDict()
    mixed = OrderedDict()
    for r in registers:
        for f in effective_fields(r):
            bus = bus_range(f.name, f.width)
            if bus:
                stem, lo = bus
                key = stem.lower()
                g = found.setdefault(key, {'name': stem, 'bits': {}, 'fields': 0})
                for k in range(f.width):
                    g['bits'][lo + k] = (r.addr, f.lo + k)
                g['fields'] += 1
            else:
                for nm in BUS_ANY.findall(f.name):
                    mixed.setdefault(nm.lower(), nm)
    # A typo in some of a bus's names (PLL_F_overide<0> beside PLL_LF_overide<1>...<6>): a name one
    # character away whose indices fill exactly the ones the bus is missing joins it.
    for key in list(found):
        g = found.get(key)
        if g is None or key in mixed:
            continue
        missing = set(range(max(g['bits']) + 1)) - set(g['bits'])
        other = next((o for o, h in found.items() if o != key and o not in mixed and set(h['bits']) == missing
                      and _one_typo(key, o)), None) if missing else None
        if other is not None:
            h = found.pop(other)
            if len(h['bits']) > len(g['bits']):
                g['name'] = h['name']
            g['bits'].update(h['bits'])
            g['fields'] += h['fields']
    watches, skipped = [], []
    for key, g in found.items():
        idx = sorted(g['bits'])
        n = len(idx)
        complete = idx[-1] - idx[0] == n - 1          # no gaps
        if key in mixed or (n >= 2 and not complete):
            skipped.append(g['name'])
            continue
        if n < 2 or g['fields'] < 2:
            continue
        watches.append(Watch(g['name'], [g['bits'][k] for k in idx], 0, 'names'))
    for key, nm in mixed.items():
        if key not in found:
            skipped.append(nm)
    return watches, skipped


# ---------------------------------------------------------------- profile files

def validate_profile(p):
    """Reject unusable profiles before replacing an active session."""
    if p.protocol not in (CLASSIC, CA):
        raise ValueError('Unknown protocol: %s' % p.protocol)
    if not p.chips or not p.registers:
        raise ValueError('A profile needs at least one chip and one register.')
    labels, addresses = set(), set()
    for chip in p.chips:
        if (not isinstance(chip.label, str) or not chip.label or chip.label in labels or
                not isinstance(chip.link, str) or not chip.link.strip()):
            raise ValueError('Chip labels must be nonempty and unique, with a link.')
        labels.add(chip.label)
        if not 0 <= chip.ss <= 255 or (chip.caddr is not None and not 0 <= chip.caddr <= 63):
            raise ValueError('Invalid chip select or chip address for %s.' % chip.label)
    max_addr, max_width = (511, 11) if p.protocol == CA else (255, 13)
    for reg in p.registers:
        if reg.addr in addresses or not 0 <= reg.addr <= max_addr or not 1 <= reg.width <= max_width:
            raise ValueError('Invalid or duplicate register A%s (width %s).' % (reg.addr, reg.width))
        if reg.color and not re.fullmatch(r'#[0-9A-Fa-f]{6}', str(reg.color)):
            raise ValueError('The colour of A%d must look like #RRGGBB.' % reg.addr)
        addresses.add(reg.addr)
        for f in reg.fields:
            if f.lo < 0 or f.width < 1 or f.hi >= reg.width:
                raise ValueError('Field %s exceeds A%d.' % (f.name, reg.addr))
            if not math.isfinite(f.vmin) or (f.vmax is not None and not math.isfinite(f.vmax)):
                raise ValueError('Field %s has a non-finite voltage range.' % f.name)
    p.reindex()
    for w in p.watches:
        if not w.bits or not 0 <= w.frac <= w.width or len(set(w.bits)) != w.width:
            raise ValueError('Invalid bit range for watch %s.' % w.name)
        for a, b in w.bits:
            i = p.index(a)
            if i < 0 or not 0 <= b < p.registers[i].width:
                raise ValueError('Watch %s refers to missing bit A%d[%d].' % (w.name, a, b))
    for group in p.groups:
        validate_group(p, group)
    for pr in p.presets:
        if not pr.name.strip() or not isinstance(pr.values, dict):
            raise ValueError('Every preset needs a name.')
    for lu in p.lookups:
        if not lu.name.strip() or not lu.columns or any(len(row) != len(lu.columns) for row in lu.rows):
            raise ValueError('Lookup table %s needs a name, columns and complete rows.' % lu.name)
        if any(c not in lu.columns for c in lu.targets):
            raise ValueError('Lookup table %s maps a column it does not have.' % lu.name)
    return p


def validate_group(profile, group):
    """Check a group against the profile; a bit range covering a whole register becomes the register."""
    if not group.name.strip() or not group.addresses or len(set(group.addresses)) != len(group.addresses):
        raise ValueError('A register group needs a name and unique register addresses.')
    missing = [a for a in group.addresses if profile.index(a) < 0]
    if missing:
        raise ValueError('These registers are not in the profile: %s' % ', '.join('A%d' % a for a in missing))
    for a, mask in list(group.masks.items()):
        if a not in group.addresses:
            raise ValueError('Group %s has bits of A%d without the register.' % (group.name, a))
        reg = profile.registers[profile.index(a)]
        if mask <= 0:
            raise ValueError('Group %s has an empty bit range in A%d.' % (group.name, a))
        if mask & ~reg.full:
            raise ValueError('A%d has no bit %d (it has %d bits).' % (a, mask.bit_length() - 1, reg.width))
        if mask == reg.full:
            del group.masks[a]
    return group


def _save_json(data, path):
    """Replace only after a complete write; leave the previous file on any failure."""
    folder = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix='.spi-', suffix='.tmp', dir=folder)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=1, ensure_ascii=False, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def profile_from_dict(d, path=''):
    if not isinstance(d, dict) or d.get('format', 'spi-profile/1') != 'spi-profile/1':
        raise ValueError('Not a SPI profile file.')
    protocol = d.get('protocol', CLASSIC)
    default_w = int(d.get('width', 10 if protocol == CA else 13))
    regs = OrderedDict()
    for entry in d.get('registers', []):
        for addr in parse_addr_list(entry['addr']):
            reg = regs.get(addr)
            if reg is None:
                reg = regs[addr] = Register(addr, int(entry.get('width', default_w)))
            elif 'width' in entry:
                reg.width = int(entry['width'])
            reg.ro = bool(entry.get('ro', reg.ro))
            reg.name = entry.get('name', reg.name)
            reg.color = entry.get('color', reg.color)
            reg.nocheck = bool(entry.get('nocheck', reg.nocheck))
            for fd in entry.get('fields', []):
                reg.fields.append(Field(fd['name'], int(fd.get('lo', 0)), int(fd.get('width', 1)),
                                        float(fd.get('vmin', 0.0)),
                                        None if fd.get('vmax') is None else float(fd['vmax'])))
    registers = sorted(regs.values(), key=lambda r: r.addr)
    for r in registers:
        r.fields.sort(key=lambda f: f.lo)
    chips = [Chip(c.get('label', 'SS%d' % c.get('ss', 0)), c.get('link', 'ni'), int(c.get('ss', 0)),
                  None if c.get('caddr') is None else int(c['caddr']))
             for c in d.get('chips', [{'label': 'SS0'}])]
    auto, skipped = detect_watches(registers)
    hidden = list(d.get('hidden_watches', []))
    watches = [w for w in auto if w.name not in hidden]
    for wd in d.get('watches', []):
        bits, frac = parse_range(wd['range'])
        watches.append(Watch(wd['name'], bits, frac, 'picked'))
    name = d.get('name') or os.path.splitext(os.path.basename(path))[0] or 'Profile'
    groups = [RegisterGroup(g['name'], *parse_group_text(g['range'])) for g in d.get('groups', [])]
    presets = [Preset(pd['name'], _values_from_json(pd.get('values', {})), pd.get('scope', ''))
               for pd in d.get('presets', [])]
    lookups = [Lookup(ld['name'], [str(c) for c in ld['columns']], [list(r) for r in ld.get('rows', [])],
                      {str(c): str(t) for c, t in ld.get('targets', {}).items() if str(t).strip()})
               for ld in d.get('lookups', [])]
    steps = {str(n): (max(1, int(st[0])), bool(st[1])) for n, st in d.get('steps', {}).items()}
    return validate_profile(Profile(name, protocol, chips, registers, watches, skipped, path, hidden, groups,
                                    presets, lookups, steps))


def _values_from_json(chips):
    """{label: {"12": 5 or [value, mask]}} -> {label: {12: (value, mask or None)}}; None: the whole register."""
    out = OrderedDict()
    for label, regs in chips.items():
        row = out[str(label)] = OrderedDict()
        for a, v in regs.items():
            if v is None:
                continue
            row[int(a)] = (int(v[0]), int(v[1])) if isinstance(v, (list, tuple)) else (int(v), None)
    return out


def _values_to_json(values):
    return OrderedDict((label, OrderedDict((str(a), v if m is None else [v, m]) for a, (v, m) in regs.items()))
                       for label, regs in values.items())


def profile_to_dict(p):
    regs = []
    for r in p.registers:
        e = OrderedDict([('addr', r.addr), ('width', r.width)])
        if r.name:
            e['name'] = r.name
        if r.ro:
            e['ro'] = True
        if r.color:
            e['color'] = r.color
        if r.nocheck:
            e['nocheck'] = True
        if r.fields:
            fl = []
            for f in r.fields:
                fd = OrderedDict([('name', f.name), ('lo', f.lo)])
                if f.width != 1:
                    fd['width'] = f.width
                if f.vmax is not None:
                    fd['vmin'] = f.vmin
                    fd['vmax'] = f.vmax
                fl.append(fd)
            e['fields'] = fl
        regs.append(e)
    chips = []
    for c in p.chips:
        cd = OrderedDict([('label', c.label), ('link', c.link), ('ss', c.ss)])
        if c.caddr is not None:
            cd['caddr'] = c.caddr
        chips.append(cd)
    watches = [OrderedDict([('name', w.name), ('range', w.range_text())]) for w in p.watches if w.src != 'names']
    d = OrderedDict([('format', 'spi-profile/1'), ('name', p.name), ('protocol', p.protocol),
                     ('chips', chips), ('registers', regs), ('watches', watches),
                     ('hidden_watches', list(p.hidden_watches)),
                     ('groups', [{'name': g.name, 'range': g.range_text()} for g in p.groups])])
    if p.presets:
        d['presets'] = [OrderedDict([('name', pr.name), ('scope', pr.scope), ('values', _values_to_json(pr.values))])
                        for pr in p.presets]
    if p.lookups:
        d['lookups'] = [OrderedDict([('name', lu.name), ('columns', list(lu.columns)), ('rows', [list(r) for r in lu.rows]),
                                     ('targets', OrderedDict((c, t) for c, t in lu.targets.items() if t))])
                        for lu in p.lookups]
    if p.steps:
        d['steps'] = OrderedDict((n, [st[0], st[1]]) for n, st in p.steps.items())
    return d


def load_profile(path):
    with open(path, 'r', encoding='utf-8') as f:
        return profile_from_dict(json.load(f), path)


def save_profile(p, path):
    validate_profile(p)
    _save_json(profile_to_dict(p), path)
    p.path = path


def _int(x):
    try:
        return int(float(str(x).strip()))
    except (TypeError, ValueError):
        return None


def _float(x):
    try:
        return float(str(x).strip())
    except (TypeError, ValueError):
        return None


def profile_from_table(rows, name, path=''):
    """Import the old SPIgui table (rows = field records with FileIO.data_headers keys).

    Returns (profile, values) where values = {chip label: {addr: (value, mask)}} holds
    the table's write values (DecW); only the bits of fields that had one are set.
    """
    ca = any(_int(r.get('CAddr')) is not None for r in rows)
    protocol = CA if ca else CLASSIC
    chip_keys = OrderedDict()
    regs = OrderedDict()
    raw_values = {}
    for r in rows:
        addr = _int(r.get('Addr'))
        if addr is None:
            continue
        term = str(r.get('Term', '') or '').strip()
        ss = _int(r.get('SS')) or 0
        caddr = _int(r.get('CAddr')) if ca else None
        key = (term, ss, caddr)
        chip_keys.setdefault(key, None)
        regsize = _int(r.get('RegSize'))
        width = 10 if ca else (regsize or 13)
        reg = regs.get(addr)
        if reg is None:
            reg = regs[addr] = Register(addr, width)
        reg.width = max(reg.width, width)
        pos = _int(r.get('Pos')) or 0
        size = _int(r.get('Size')) or width
        lo = pos - 1 if pos >= 1 else 0
        if ca:
            # The old GUI shows CA registers as 10 bits and ignores RegSize (often the default 13).
            # The frame carries 11, so a field that needs bit 10 widens the register to fit;
            # a wider Size (also ignored by the old GUI) is cut at bit 10.
            reg.width = max(reg.width, min(11, lo + size))
            size = max(1, min(size, reg.width - lo))
        fname = str(r.get('Name', '') or '').strip()
        if fname and not any(f.name == fname and f.lo == lo and f.width == size for f in reg.fields):
            vmax = _float(r.get('VolMax'))
            vmin = _float(r.get('VolMin')) or 0.0
            scaled = size >= 8 and vmax is not None and vmax != vmin
            reg.fields.append(Field(fname, lo, size, vmin, vmax if scaled else None))
        dec = _int(r.get('DecW'))
        if dec is not None:
            fm = ((1 << size) - 1) << lo
            v, m = raw_values.setdefault(key, {}).get(addr, (0, 0))
            raw_values[key][addr] = ((v & ~fm) | ((dec << lo) & fm), m | fm)
    terms = {k[0] for k in chip_keys}
    chips, values = [], {}
    for key in chip_keys:
        term, ss, caddr = key
        label = 'SS%d' % ss
        if caddr is not None:
            label += '·C%d' % caddr
        if len(terms) > 1 and term:
            label = '%s·%s' % (term, label)
        chips.append(Chip(label, 'pico:' + term if term else 'ni', ss, caddr))
        values[label] = raw_values.get(key, {})
    if not chips:
        chips = [Chip('SS0')]
    registers = sorted(regs.values(), key=lambda x: x.addr)
    for reg in registers:
        reg.fields.sort(key=lambda f: f.lo)
    watches, skipped = detect_watches(registers)
    return Profile(name, protocol, chips, registers, watches, skipped, path), values


def watches_from_shortcuts(rows, shortcuts):
    """Old ShortCutList rows: Range such as '12[3],12[4].13[0]' = table row, bit of that row's field."""
    out = []
    for sc in shortcuts:
        name = str(sc.get('Name', '') or '').strip()
        rng = str(sc.get('Range', '') or '').replace(' ', '')
        if not name or '[' not in rng:
            continue
        seq, ok = [], True
        for part in re.split(r'([,.])', rng):
            if part == '.':
                seq.append(None)
                continue
            if part in (',', ''):
                continue
            mm = re.match(r'^(\d+)\[(\d+)\]$', part)
            r = int(mm.group(1)) - 1 if mm else -1
            addr = _int(rows[r].get('Addr')) if 0 <= r < len(rows) else None
            if addr is None:
                ok = False
                break
            pos = _int(rows[r].get('Pos')) or 0
            seq.append((addr, (pos - 1 if pos >= 1 else 0) + int(mm.group(2))))
        if ok and any(x is not None for x in seq):
            bits, frac = seq_to_bits(seq)
            out.append(Watch(name, bits, frac, 'picked'))
    return out


def _row_bits(row, ca):
    """(address, mask) of an old table row: the bits of its field (Pos, Size) or None for the whole register."""
    addr = _int(row.get('Addr'))
    if addr is None:
        return None
    width = 10 if ca else (_int(row.get('RegSize')) or 13)
    pos = _int(row.get('Pos')) or 0
    lo = pos - 1 if pos >= 1 else 0
    size = _int(row.get('Size')) or width
    if lo == 0 and size >= width:
        return addr, None
    return addr, ((1 << size) - 1) << lo


def groups_from_shortcuts(rows, shortcuts):
    """Old ShortCutList rows without bits, e.g. '1:18' or '36:53,55:72' (table rows, both ends
    included): the old group read/write.  Rows become registers, or the bits of their field."""
    ca = any(_int(r.get('CAddr')) is not None for r in rows)
    out = []
    for sc in shortcuts:
        name = str(sc.get('Name', '') or '').strip()
        rng = str(sc.get('Range', '') or '').replace(' ', '')
        if not name or not rng or '[' in rng or name.lower() == 'all':
            continue
        numbers = []
        try:
            for part in rng.split(','):
                if not part:
                    continue
                bits = [int(x) for x in re.split(r'[:\-]', part)]
                if len(bits) == 1:
                    numbers.append(bits[0])
                else:
                    step = bits[2] if len(bits) > 2 and bits[2] > 0 else 1
                    numbers.extend(range(bits[0], bits[1] + 1, step))
        except ValueError:
            continue
        addresses, masks = [], {}
        for n in numbers:
            got = _row_bits(rows[n - 1], ca) if 1 <= n <= len(rows) else None
            if got is None:
                continue
            a, mask = got
            if a not in addresses:
                addresses.append(a)
                if mask is not None:
                    masks[a] = mask
            elif a in masks:
                if mask is None:
                    del masks[a]
                else:
                    masks[a] |= mask
        if addresses:
            out.append(RegisterGroup(name, addresses, masks))
    return out


def _cell(text):
    """A table cell: an int or float when it is one, else the text."""
    t = str(text).strip()
    try:
        return int(t, 0) if re.fullmatch(r'[+-]?(\d+|0[xX][0-9a-fA-F]+|0[bB][01]+)', t) else (
            float(t) if re.fullmatch(r'[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?', t) else t)
    except ValueError:
        return t


def read_table_text(text):
    """CSV or tab separated text with a header row -> (columns, rows of cells)."""
    import csv
    lines = [ln for ln in text.replace('\r\n', '\n').split('\n') if ln.strip()]
    if not lines:
        raise ValueError('The table is empty.')
    dialect = 'excel-tab' if '\t' in lines[0] and ',' not in lines[0] else 'excel'
    table = [r for r in csv.reader(lines, dialect) if any(c.strip() for c in r)]
    columns = [c.strip() for c in table[0]]
    if any(not c for c in columns) or len(set(columns)) != len(columns):
        raise ValueError('The first row must name every column once.')
    rows = []
    for n, r in enumerate(table[1:], 2):
        if len(r) < len(columns):
            raise ValueError('Row %d has %d cells; the header has %d.' % (n, len(r), len(columns)))
        rows.append([_cell(c) for c in r[:len(columns)]])
    if not rows:
        raise ValueError('The table has a header but no rows.')
    return columns, rows


def profile_from_map(text, name, path=''):
    """The simplest register list, e.g. printed by the SPI firmware or a script -> (profile, values).

        # address  width  [ro]  names, most significant first   [= value]
        protocol ca                       (optional; classic by default)
        chips SS0 SS1                     (optional; one chip SS0 on NI by default)
        1    5   0 FLL_INV PLL_INV DSM_SEL DLY<0>
        A2   5   COM_DSM_DELAY<0:4>
        3    10  VB3_I = 512
        111  10  ro SIN_readout<0:9>
        20-40 5

    Names are split and joined by the usual rules (Session.variables).  Every writable register
    starts at its value, 0 unless given, as an unsent change on every chip (like an old table's DecW).
    """
    protocol, labels = CLASSIC, ['SS0']
    regs, start = OrderedDict(), {}
    for n, line in enumerate(text.replace('\r\n', '\n').split('\n'), 1):
        t = line.split('#', 1)[0].strip()
        if not t:
            continue
        words = t.split()
        head = words[0].lower()
        if head == 'protocol':
            if len(words) != 2 or words[1].lower() not in (CLASSIC, CA):
                raise ValueError('Line %d: protocol classic or protocol ca.' % n)
            protocol = words[1].lower()
            continue
        if head == 'chips':
            labels = words[1:]
            if not labels or len(set(labels)) != len(labels):
                raise ValueError('Line %d: chips needs unique labels, e.g. chips SS0 SS1.' % n)
            continue
        value = None
        if '=' in t:
            t, v = t.rsplit('=', 1)
            try:
                value = int(v.strip().replace('_', ''), 0)
            except ValueError:
                raise ValueError('Line %d: the value after = must be a number.' % n)
        parts = re.split(r'[\s,;]+', t.strip(), maxsplit=2)
        if len(parts) < 2:
            raise ValueError('Line %d: write the address and the width, e.g. "12 5 NAME".' % n)
        m = re.fullmatch(r'[Aa]?((?:0[xX])?[0-9A-Fa-f]+)(?:-[Aa]?((?:0[xX])?[0-9A-Fa-f]+))?', parts[0])
        if not m or not re.fullmatch(r'\d+', parts[1]):
            raise ValueError('Line %d: "%s %s" is not an address and a width.' % (n, parts[0], parts[1]))
        try:
            first = int(m.group(1), 0)
            last = int(m.group(2), 0) if m.group(2) else first
        except ValueError:
            raise ValueError('Line %d: bad address %s.' % (n, parts[0]))
        width = int(parts[1])
        rest = parts[2].strip() if len(parts) > 2 else ''
        ro = False
        if re.match(r'(?i)ro\b', rest):
            ro, rest = True, rest[2:].strip(' ,;')
        if last < first or (rest and last != first):
            raise ValueError('Line %d: a range (%s) takes no names; list named registers one per line.' % (n, parts[0]))
        if len(name_tokens(rest)) > 1 and split_name(rest, width, exact=True) is None:
            raise ValueError('Line %d: the names do not add up to %d bits (one bit each, NAME<a:b> for '
                             'several, 0 for an unused bit).' % (n, width))
        for a in range(first, last + 1):
            if a in regs:
                raise ValueError('Line %d: A%d is listed twice.' % (n, a))
            regs[a] = Register(a, width, ro=ro, fields=[Field(rest, 0, width)] if rest else [])
            if not ro:
                if value is not None and not 0 <= value <= regs[a].full:
                    raise ValueError('Line %d: %d does not fit in %d bits.' % (n, value, width))
                start[a] = value or 0
    if not regs:
        raise ValueError('No registers found: write one per line, e.g. "12 5 FLL_EN".')
    registers = sorted(regs.values(), key=lambda r: r.addr)
    watches, skipped = detect_watches(registers)
    chips = [Chip(label, 'ni', k) for k, label in enumerate(labels)]
    profile = validate_profile(Profile(name, protocol, chips, registers, watches, skipped, path))
    return profile, {label: dict(start) for label in labels}


def blank_profile(count=64, width=5):
    return Profile('New chip', CLASSIC, [Chip('SS0', 'ni', 0)],
                   [Register(a, width) for a in range(1, count + 1)])


# ---------------------------------------------------------------- session

class Session:
    """Values and editing state of one profile, and every operation the GUI offers.

    val[k][i]      value shown for register i of chip k (None: never read nor set).  While
                   chipv is unknown, bits outside touched are the last known value only.
    chipv[k][i]    value the chip is known to hold (None: unknown)
    touched[k][i]  bits edited since chipv was last known.  Writing a register whose
                   chip value is unknown reads it first and replaces only these bits,
                   like the old table's read-modify-write for fields with Pos != 0.
    Link errors propagate to the caller; the GUI shows them.
    """

    def __init__(self, links):
        self.links = links
        self.profile = None
        self.val, self.chipv, self.touched = [], [], []
        self.chip = 0
        self.sel = ('reg', 0)
        self.auto = False
        self.pick = None            # {'seq': [(addr, bit) or None], 'name': str, 'edit': index or None}
        self.dirty = False          # the profile (layout, watches, groups, presets…) changed since load or save
        self.multi = []             # register indices of a several-register selection (sel 'regs')
        self.var = None             # the selected variable of the variable view (sel 'var')
        self.multi_vars = []        # several selected variables (sel 'vars')
        self.verify = False         # read every write back (Connection > Check writes)
        self.preset_loaded = None   # index of the preset loaded last (its tree row is bold)
        self.status = ''
        self.on_status = None       # set on a worker copy: shows progress while the job runs
        self._subs = []
        self.cancel_event = None
        self.links.subscribe(self._link_changed)

    def fork_for_io(self, cancel_event=None):
        other = Session(self.links.fork())
        other.profile = copy.deepcopy(self.profile)
        for name in ('val', 'chipv', 'touched'):
            setattr(other, name, [list(row) for row in getattr(self, name)])
        other.chip, other.sel, other.auto, other.multi = self.chip, self.sel, self.auto, list(self.multi)
        other.var, other.multi_vars, other.verify = self.var, list(self.multi_vars), self.verify
        other.preset_loaded = self.preset_loaded
        other.status = self.status
        other.cancel_event = cancel_event
        return other

    def accept_io(self, other):
        def link_state(links):
            return (links.simulate, links.found,
                    [(x.id, x.connected, x.addr) for x in links.all()])
        changed = link_state(self.links) != link_state(other.links)
        self.links.accept(other.links)
        self.val, self.chipv, self.touched = other.val, other.chipv, other.touched
        self.preset_loaded = other.preset_loaded
        self.status = other.status
        self.emit(*(('links', 'values', 'status') if changed else ('values', 'status')))

    def _check_cancel(self):
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise OperationCancelled('Stopped between transfers; completed writes were kept.')

    # -- notification
    def subscribe(self, fn):
        self._subs.append(fn)

    def emit(self, *kinds):
        for fn in list(self._subs):
            fn(set(kinds))

    def say(self, text, stamp=False):
        self.status = (time.strftime('%H:%M:%S') + '  ' + text) if stamp else text
        if self.on_status is not None:
            self.on_status(self.status)
        self.emit('status')

    # -- profile
    def load(self, profile, values=None, status=''):
        validate_profile(profile)
        prepared = self._prepare_values(profile, values or {})
        self.profile = profile
        n, c = len(profile.registers), len(profile.chips)
        self.val = [[None] * n for _ in range(c)]
        self.chipv = [[None] * n for _ in range(c)]
        self.touched = [[0] * n for _ in range(c)]
        self.chip = 0
        self.pick = None
        self.dirty = False
        self.multi = []
        self.var, self.multi_vars = None, []
        self.preset_loaded = None
        for chip in profile.chips:
            self.links.ensure(chip.link)
        self._apply_prepared(prepared)
        self.sel = ('reg', 0)
        self.emit('profile')
        self.say(status or 'Loaded %s · %d registers on %d chip%s' % (
            profile.name, n, c, '' if c == 1 else 's'))

    @staticmethod
    def _prepare_values(profile, values):
        prepared = []
        for k, chip in enumerate(profile.chips):
            for addr, v in values.get(chip.label, {}).items():
                i = profile.index(int(addr))
                if i < 0:
                    continue
                reg = profile.registers[i]
                if reg.ro or v is None:
                    continue
                m = reg.full
                if isinstance(v, (list, tuple)):
                    v, m = v
                v, m = int(v), int(m)
                if not 0 <= v <= reg.full or not 0 <= m <= reg.full:
                    raise ValueError('Value or mask out of range for A%d.' % reg.addr)
                if m:
                    prepared.append((k, i, v, m))
        return prepared

    def _apply_prepared(self, prepared):
        for k, i, v, mask in prepared:
            cur = self.val[k][i] or 0
            self.val[k][i] = (cur & ~mask) | (v & mask)
            self.touched[k][i] |= mask

    def apply_values(self, values):
        """Accept legacy integers and masked [value, mask] values atomically."""
        self._apply_prepared(self._prepare_values(self.profile, values))

    def known_mask(self, k, i):
        return self.reg(i).full if self.chipv[k][i] is not None else self.touched[k][i]

    def unconfirmed_mask(self, k, i):
        """Bits shown without being confirmed: the last known value after the link dropped,
        or bits around a partial edit of a register never read.  The GUI dims them."""
        if self.val[k][i] is None or self.chipv[k][i] is not None:
            return 0
        return self.reg(i).full & ~self.touched[k][i]

    def values_dict(self, only_known=True):
        out = OrderedDict()
        for k, chip in enumerate(self.profile.chips):
            row = out[chip.label] = OrderedDict()
            for i, r in enumerate(self.profile.registers):
                if r.ro:
                    continue
                v, mask = self.val[k][i], self.known_mask(k, i)
                if v is None or not mask:
                    if not only_known:
                        row[str(r.addr)] = None
                else:
                    row[str(r.addr)] = v if mask == r.full else [v & mask, mask]
        return out

    def _invalidate_chip(self, k, restore=False, forget=False):
        """The chip's contents are no longer confirmed; unsent bits stay unsent.

        By default shown values stay as the last known ones (a dropped link does not change
        the chip).  restore: the chip was reset, so values known before become unsent changes
        and the rest is cleared.  forget: the old observations never came from this chip.
        """
        for i, reg in enumerate(self.profile.registers):
            v, cv, mask = self.val[k][i], self.chipv[k][i], self.touched[k][i]
            if restore and v is not None and not reg.ro:
                mask = self.known_mask(k, i)
            elif v == cv or reg.ro:
                mask = 0
            self.chipv[k][i] = None
            self.touched[k][i] = mask
            if restore or forget:
                self.val[k][i] = v & mask if v is not None and mask else None

    def _link_changed(self, link_id, forget=False):
        if self.profile is None:
            return
        for k, chip in enumerate(self.profile.chips):
            if chip.link == link_id:
                self._invalidate_chip(k, forget=forget)
        self.emit('links', 'values')

    # -- queries
    def reg(self, i):
        return self.profile.registers[i]

    def chip_link(self, k):
        return self.links.get(self.profile.chips[k].link)

    def online(self, k):
        link = self.chip_link(k)
        return link is not None and link.connected

    def pending(self, k, i):
        v = self.val[k][i]
        if v is None or self.reg(i).ro:
            return False
        cv = self.chipv[k][i]
        return bool(self.touched[k][i]) if cv is None else v != cv     # a last known value is not unsent

    def pending_count(self, online_only=False):
        n = 0
        for k in range(len(self.profile.chips)):
            if online_only and not self.online(k):
                continue
            n += sum(1 for i in range(len(self.profile.registers)) if self.pending(k, i))
        return n

    def differs(self, i):
        if len(self.val) < 2:
            return False
        first = self.val[0][i]
        return any(row[i] != first for row in self.val[1:])

    # -- variables: what the variable view shows instead of registers
    def variables(self):
        """Every watch, then each field (or whole register) that no watch covers, in register order.

        A watch spanning registers is one variable; a register holding several fields is several.
        Watches are the profile's own objects; the others are new Watch objects with src 'field'
        or 'reg'.  Bits outside a register's fields are unused and not shown."""
        p = self.profile
        covered, anchored = set(), {}
        for w in p.watches:
            covered.update(w.bits)
            first = min(p.index(a) for a, _b in w.bits)
            anchored.setdefault(first, []).append(w)
        out = []
        for i, reg in enumerate(p.registers):
            a = reg.addr
            # Watches that start here and the register's fields, by their top bit here, highest first.
            here = [(max(b for x, b in w.bits if x == a), w) for w in anchored.get(i, [])]
            fields = effective_fields(reg)
            if fields:
                for f in fields:
                    bits = [(a, b) for b in range(f.lo, f.hi + 1) if (a, b) not in covered]
                    if bits:
                        here.append((max(b for _x, b in bits), Watch(bus_label(f.name, f.width), bits, 0, 'field')))
            elif not reg.fields:
                bits = [(a, b) for b in range(reg.width) if (a, b) not in covered]
                if bits:
                    here.append((max(b for _x, b in bits), Watch(reg.name or 'A%d' % a, bits, 0, 'reg')))
            out += [w for _top, w in sorted(here, key=lambda t: -t[0])]       # stable for equal tops
        return out

    def watch_index(self, w):
        """Index of w among the profile's watches (by identity), or None for a field / register variable."""
        return next((n for n, x in enumerate(self.profile.watches) if x is w), None)

    def var_masks(self, w):
        """{register index: mask} of the bits a variable uses, most significant register first."""
        out = OrderedDict()
        for a, b in reversed(w.bits):
            i = self.profile.index(a)
            if i >= 0:
                out[i] = out.get(i, 0) | (1 << b)
        return out

    def var_ro(self, w):
        return all(self.reg(i).ro for i in self.var_masks(w))

    def var_pending(self, w, k=None):
        """Some of the variable's bits are unsent on chip k."""
        k = self.chip if k is None else k
        for i, mask in self.var_masks(w).items():
            v, cv = self.val[k][i], self.chipv[k][i]
            if v is None or self.reg(i).ro:
                continue
            if (self.touched[k][i] if cv is None else v ^ cv) & mask:
                return True
        return False

    def var_dim(self, w, k=None):
        """Some bits are shown without being confirmed (pale)."""
        k = self.chip if k is None else k
        return any(self.unconfirmed_mask(k, i) & mask for i, mask in self.var_masks(w).items())

    def var_by_bits(self, bits):
        """The current variable with these bits (after a layout change), or None."""
        key = list(bits)
        return next((w for w in self.variables() if w.bits == key), None)

    def resolve_name(self, name):
        """A variable by name: a watch, field or register name (any case), A12 or A12[3:0]."""
        t = str(name).strip()
        m = re.fullmatch(r'[Aa](\d+)(?:\s*\[\s*(\d+)\s*(?::\s*(\d+)\s*)?\])?', t)
        if m:
            i = self.profile.index(int(m.group(1)))
            if i < 0:
                return None
            reg = self.reg(i)
            if m.group(2) is None:
                return Watch(t, [(reg.addr, b) for b in range(reg.width)], 0, 'reg')
            first = int(m.group(2))
            last = int(m.group(3)) if m.group(3) is not None else first
            if max(first, last) >= reg.width:
                return None
            bits = [(reg.addr, b) for b in range(min(first, last), max(first, last) + 1)]
            return Watch(t, bits if first >= last else bits[::-1], 0, 'field')     # A5[0:3]: bit 0 on top
        low = t.lower()
        for w in self.variables():
            if w.name.lower() == low:
                return w
        for reg in self.profile.registers:              # fields joined into a watch keep their own names
            for f in effective_fields(reg) + reg.fields:
                if f.name.lower() == low:
                    return Watch(f.name, [(reg.addr, b) for b in range(f.lo, f.hi + 1)], 0, 'field')
            if reg.name and reg.name.lower() == low:
                return Watch(reg.name, [(reg.addr, b) for b in range(reg.width)], 0, 'reg')
        return None

    # -- selection
    def select_reg(self, i):
        if 0 <= i < len(self.profile.registers) and self.sel != ('reg', i):
            self.multi = []
            self.sel = ('reg', i)
            self.emit('select')

    def select_watch(self, wi):
        if 0 <= wi < len(self.profile.watches):
            self.sel = ('watch', wi)
            self.emit('select')

    def select_var(self, w):
        """A tile of the variable view; a watch selects the watch itself."""
        wi = self.watch_index(w)
        if wi is not None:
            return self.select_watch(wi)
        self.multi, self.multi_vars = [], []
        if self.sel != ('var', 0) or self.var is None or self.var.bits != w.bits:
            self.var, self.sel = w, ('var', 0)
            self.emit('select')

    def select_vars(self, ws):
        """Several variables (box selection or Ctrl/Shift+click in the variable view)."""
        ws = list(ws)
        if len(ws) == 1:
            return self.select_var(ws[0])
        if ws and (self.sel != ('vars', 0) or [w.bits for w in self.multi_vars] != [w.bits for w in ws]):
            self.multi, self.multi_vars, self.sel = [], ws, ('vars', 0)
            self.emit('select')

    def selected_var(self):
        """The selected variable (a watch or a variable-view tile), or None."""
        kind, n = self.sel
        if kind == 'watch' and n < len(self.profile.watches):
            return self.profile.watches[n]
        if kind == 'var' and self.var is not None:
            return self.var_by_bits(self.var.bits) or self.var
        return None

    def selected_bits(self):
        """[(register index, mask)] the selection covers, for All 1 / All 0 and new groups."""
        kind, n = self.sel
        out = OrderedDict()
        if kind in ('var', 'vars', 'watch'):
            for w in (self.multi_vars if kind == 'vars' else [self.selected_var()] if self.selected_var() else []):
                for i, mask in self.var_masks(w).items():
                    out[i] = out.get(i, 0) | mask
        elif kind == 'group' and n < len(self.profile.groups):
            g = self.profile.groups[n]
            for a in g.addresses:
                i = self.profile.index(a)
                out[i] = g.bits_of(self.reg(i))
        else:
            for i in self.selected_regs():
                out[i] = self.reg(i).used_mask
        return list(out.items())

    def select_group(self, gi):
        if 0 <= gi < len(self.profile.groups):
            self.pick = None
            self.sel = ('group', gi)
            self.emit('select', 'pick')

    def select_lookup(self, n):
        if 0 <= n < len(self.profile.lookups):
            self.pick = None
            self.sel = ('lookup', n)
            self.emit('select', 'pick')

    def select_regs(self, indices):
        """Several registers at once (box selection, Ctrl/Shift+click); one is a plain selection."""
        idx = sorted({i for i in indices if 0 <= i < len(self.profile.registers)})
        if len(idx) == 1:
            self.multi = []
            if self.sel != ('reg', idx[0]):
                self.sel = ('reg', idx[0])
                self.emit('select')
        elif idx and (self.sel != ('regs', 0) or self.multi != idx):
            self.multi, self.sel = idx, ('regs', 0)
            self.emit('select')

    def selected_regs(self):
        """Register indices the selection covers: one, several, or a group's."""
        kind, n = self.sel
        if kind == 'regs':
            return list(self.multi)
        if kind == 'reg':
            return [n]
        if kind == 'group' and n < len(self.profile.groups):
            return [self.profile.index(a) for a in self.profile.groups[n].addresses]
        if kind in ('var', 'vars'):
            return sorted({i for w in (self.multi_vars if kind == 'vars' else [self.selected_var()] if self.var else [])
                           for i in self.var_masks(w)})
        return []

    def set_many(self, indices, text):
        """The same value into several registers (read-only ones are skipped); all or nothing."""
        targets = [i for i in indices if not self.reg(i).ro]
        if not targets:
            return self._fail('Every selected register is read-only.')
        pairs = []
        for i in targets:
            v, err = parse_value(text, self.reg(i).full)
            if err:
                return self._fail('A%d: %s' % (self.reg(i).addr, err))
            if v is None:
                return None
            pairs.append((i, v))
        self._put_values(pairs, 'Set')
        return None

    def set_registers(self, indices, width=None, ro=None):
        """Width and/or read-only flag of several registers at once; the selection stays."""
        p = copy.deepcopy(self.profile)
        addrs = [p.registers[i].addr for i in indices]
        for i in indices:
            reg = p.registers[i]
            if width is not None and width != reg.width:
                over = [f.name for f in reg.fields if f.hi >= width]
                if over:
                    return self._fail('A%d: field %s uses bits above %d.' % (reg.addr, over[0], width - 1))
                if any(a == reg.addr and b >= width for w in p.watches if w.src != 'names' for a, b in w.bits):
                    return self._fail('A%d: a watch uses bits above %d.' % (reg.addr, width - 1))
                reg.width = int(width)
            if ro is not None:
                reg.ro = bool(ro)
        err = self._relayout(p, select=addrs[0], status='Changed %d registers' % len(addrs))
        if not err:
            self.select_regs([self.profile.index(a) for a in addrs])
        return err

    def set_chip(self, k):
        if 0 <= k < len(self.profile.chips) and k != self.chip:
            self.chip = k
            self.emit('chip')

    def set_auto(self, on):
        self.auto = bool(on)
        self.emit('values')

    # -- editing (chip k defaults to the current chip)
    def _edit(self, k, i, v, mask):
        reg = self.reg(i)
        if reg.ro:
            return
        m = mask & reg.full
        cur = self.val[k][i] or 0
        self.val[k][i] = (cur & ~m) | (int(v) & m)
        self.touched[k][i] |= m
        if self.auto:
            if self.online(k):
                self.write_reg(k, i)
                self.say('W  %s  A%d %s  0x%X  ok' % (self.profile.chips[k].label, reg.addr, reg.title(), self.val[k][i]), True)
            else:
                self.say('%s A%d kept unsent · %s is offline' % (self.profile.chips[k].label, reg.addr,
                                                                  self.chip_link(k).name if self.chip_link(k) else 'no link'))

    def set_value(self, i, v, k=None, mask=None):
        k = self.chip if k is None else k
        reg = self.reg(i)
        try:
            self._edit(k, i, max(0, min(reg.full, int(v))), reg.full if mask is None else mask)
        finally:
            self.emit('values')

    def toggle_bit(self, i, b, k=None):
        k = self.chip if k is None else k
        cur = self.val[k][i] or 0
        self.set_value(i, cur ^ (1 << b), k, 1 << b)

    def set_field(self, i, f, code, k=None):
        code = max(0, min(f.full, int(code)))
        self.set_value(i, code << f.lo, k, f.mask)

    def type_value(self, i, text, k=None):
        """Returns an error message, or None when the value was taken (or nothing typed)."""
        reg = self.reg(i)
        v, err = parse_value(text, reg.full)
        if err:
            self.say('A%d: %s' % (reg.addr, err))
            return err
        if v is not None:
            self.set_value(i, v, k)
        return None

    def copy_to_all(self, i):
        v = self.val[self.chip][i]
        mask = self.known_mask(self.chip, i)
        if v is None:
            return
        if not mask:
            return self.say('A%d: the value shown is not confirmed · read it first' % self.reg(i).addr)
        try:
            for k in range(len(self.profile.chips)):
                if k != self.chip:
                    self._edit(k, i, v, mask)
            self.say('Copied %s A%d to all chips%s' % (self.profile.chips[self.chip].label, self.reg(i).addr,
                                                      '' if self.auto else ' · not sent yet'))
        finally:
            self.emit('values')

    def rename(self, i, name):
        if self.reg(i).name != name.strip():
            self.reg(i).name = name.strip()
            self.dirty = True
        self.emit('names')

    def set_width(self, i, w):
        reg = self.reg(i)
        if reg.fields or w == reg.width:
            return
        if not 1 <= w <= (11 if self.profile.protocol == CA else 13):
            return self.say('Unsupported register width for this protocol.')
        if any(a == reg.addr and b >= w for watch in self.profile.watches for a, b in watch.bits):
            return self.say('Edit watches using the high bits before reducing this width.')
        reg.width = w
        self.dirty = True
        for rows in (self.val, self.chipv):
            for row in rows:
                if row[i] is not None:
                    row[i] &= reg.full
        for row in self.touched:
            row[i] &= reg.full
        self.emit('layout')

    def discard(self):
        for k, row in enumerate(self.chipv):
            for i, cv in enumerate(row):
                if cv is not None or self.touched[k][i]:
                    self.val[k][i] = cv     # an edited unconfirmed register goes back to unknown
        self.touched = [[0] * len(row) for row in self.chipv]
        self.say('Unsent changes discarded')
        self.emit('values')

    # -- I/O (link errors propagate)
    def _got(self, k, i, v):
        v &= self.reg(i).full
        self.chipv[k][i] = v
        t = self.touched[k][i]
        cur = self.val[k][i]
        if cur is None or not t:
            self.val[k][i] = v
            self.touched[k][i] = 0
        else:
            self.val[k][i] = (v & ~t) | (cur & t)       # keep the unsent bits
            if self.val[k][i] == v:
                self.touched[k][i] = 0

    def read_reg(self, k, i):
        self._check_cancel()
        chip, reg = self.profile.chips[k], self.reg(i)
        self._got(k, i, self.chip_link(k).read(chip, reg, self.profile.protocol))

    def write_reg(self, k, i):
        self._check_cancel()
        chip, reg = self.profile.chips[k], self.reg(i)
        v = self.val[k][i]
        if reg.ro or v is None:
            return False
        link = self.chip_link(k)
        t = self.touched[k][i] & reg.full
        if self.chipv[k][i] is None and t != reg.full:
            cur = link.read(chip, reg, self.profile.protocol) & reg.full     # read-modify-write
            v = (cur & ~t) | (v & t)
            self.val[k][i] = v
        link.write(chip, reg, v, self.profile.protocol)
        if self.verify and not reg.nocheck:
            for attempt in range(1, VERIFY_TRIES + 1):
                back = link.read(chip, reg, self.profile.protocol) & reg.full
                if back == v:
                    break
                if attempt == VERIFY_TRIES:
                    # The chip holds `back`; the wanted value stays as an unsent change.
                    self.chipv[k][i] = back
                    self.touched[k][i] = 0
                    raise VerifyError('A%d on %s: wrote 0x%X, read back 0x%X (%d tries). Check the link, or '
                                      'mark the register "never read back" if its bits clear themselves.'
                                      % (reg.addr, chip.label, v, back, VERIFY_TRIES))
                link.write(chip, reg, v, self.profile.protocol)
        self.chipv[k][i] = v
        self.touched[k][i] = 0
        return True

    def _offline_msg(self, k):
        link = self.chip_link(k)
        return '%s is offline · %s is not connected' % (self.profile.chips[k].label, link.name if link else 'its link')

    def read_one(self, i):
        k = self.chip
        if not self.online(k):
            return self.say(self._offline_msg(k))
        try:
            self.read_reg(k, i)
            self.say('R  %s  A%d %s  0x%X' % (self.profile.chips[k].label, self.reg(i).addr, self.reg(i).title(),
                                               self.chipv[k][i]), True)
        finally:
            self.emit('values')

    def write_one(self, i):
        k = self.chip
        if not self.online(k):
            return self.say(self._offline_msg(k))
        try:
            if self.write_reg(k, i):
                self.say('W  %s  A%d %s  0x%X  ok' % (self.profile.chips[k].label, self.reg(i).addr,
                                                       self.reg(i).title(), self.chipv[k][i]), True)
        finally:
            self.emit('values')

    def read_selected(self):
        """R: read whatever is selected: a register, several, a group, or variables."""
        kind, n = self.sel
        if kind == 'reg':
            return self.read_one(n)
        if kind in ('watch', 'var') and self.selected_var() is not None:
            return self.read_var(self.selected_var())
        if self.selected_regs():
            return self.read_selection()
        return None

    def write_selected(self):
        """W: write whatever is selected (its unsent changes; several registers resend their values)."""
        kind, n = self.sel
        if kind == 'reg':
            return self.write_one(n)
        if kind in ('watch', 'var') and self.selected_var() is not None:
            return self.write_var(self.selected_var())
        if self.selected_regs():
            return self.write_selection()
        return None

    def write_all(self):
        n, waiting, idle = 0, 0, []
        try:
            for k in range(len(self.profile.chips)):
                for i in range(len(self.profile.registers)):
                    if not self.pending(k, i):
                        continue
                    if not self.online(k):
                        waiting += 1
                        name = self.chip_link(k).name if self.chip_link(k) else self.profile.chips[k].link
                        if name not in idle:
                            idle.append(name)
                        continue
                    self.write_reg(k, i)
                    n += 1
            self.say('W  %d register%s written, one frame each  ok%s' % (
                n, '' if n == 1 else 's', ' · %d waiting for %s' % (waiting, ', '.join(idle)) if waiting else ''), True)
        except Exception:
            self.say('W  stopped after %d register%s' % (n, '' if n == 1 else 's'), True)
            raise
        finally:
            self.emit('values')

    def read_all(self):
        n, skipped = 0, []
        try:
            for k in range(len(self.profile.chips)):
                if not self.online(k):
                    skipped.append(self.profile.chips[k].label)
                    continue
                for i in range(len(self.profile.registers)):
                    self.read_reg(k, i)
                    n += 1
            self.say('R  %d register%s%s' % (n, '' if n == 1 else 's',
                                            ' · %s skipped, offline' % ', '.join(skipped) if skipped else ''), True)
        except Exception:
            self.say('R  stopped after %d register%s' % (n, '' if n == 1 else 's'), True)
            raise
        finally:
            self.emit('values')

    def reset_chips(self):
        done = []
        try:
            for k, chip in enumerate(self.profile.chips):
                if self.online(k):
                    self._check_cancel()
                    try:
                        self.chip_link(k).reset(chip, self.profile.protocol)
                        done.append(chip.label)
                    finally:
                        # A failed reply cannot prove whether reset reached the chip.
                        self._invalidate_chip(k, restore=True)
            self.say('RST  cmd 7 sent to %s' % (', '.join(done) or 'no chip (nothing connected)'), True)
        finally:
            self.emit('values')

    # -- register groups: whole registers, or some of their bits (fields, flags)
    def parse_group(self, name, text):
        """A validated group from text such as 'A1-A8, A12[3], FLL_EN' (names become their bits)."""
        def resolve(t):
            w = self.resolve_name(t)
            return w.bits if w is not None else None
        addresses, masks = parse_group_text(text, resolve)
        return validate_group(self.profile, RegisterGroup(name.strip(), addresses, masks))

    def save_group(self, name, text, gi=None):
        group = self.parse_group(name, text)
        if gi is None:
            gi = len(self.profile.groups)
            self.profile.groups.append(group)
        else:
            old = self.profile.groups[gi].name
            self.profile.groups[gi] = group
            for pr in self.profile.presets:
                if pr.scope == old:
                    pr.scope = group.name
        self.pick = None
        self.dirty = True
        self.sel = ('group', gi)
        self.emit('groups', 'select', 'pick')
        self.say('Saved register group %s · %d registers%s' % (group.name, len(group.addresses),
                 ' · %d of them partly' % len(group.masks) if group.masks else ''))

    def delete_group(self, gi):
        """Delete group gi and the presets saved for it."""
        name = self.profile.groups.pop(gi).name
        self.profile.presets = [pr for pr in self.profile.presets if pr.scope != name]
        self.preset_loaded = None
        self.dirty = True
        self.sel = ('reg', 0)
        self.emit('groups', 'presets', 'select')

    def group_from_regs(self, indices, name=''):
        """A register group made of these registers at once (box selection); the name defaults
        to their address range and can be changed in the group inspector."""
        return self._group_from_bits([(i, self.reg(i).full) for i in sorted(set(indices))], name)

    def group_from_selection(self, name=''):
        """The selection as a group at once: registers whole, variables (fields) by their bits."""
        if self.sel[0] in ('reg', 'regs'):
            return self.group_from_regs(self.selected_regs(), name)
        return self._group_from_bits(sorted(self.selected_bits()), name)

    def _group_from_bits(self, pairs, name):
        if not pairs:
            return self._fail('Select registers first.')
        addrs = [self.reg(i).addr for i, _m in pairs]
        masks = {self.reg(i).addr: mask for i, mask in pairs if mask != self.reg(i).full}
        text = RegisterGroup('', addrs, masks).range_text()
        base = name.strip() or (text if len(text) <= 24 else 'Group %d' % (len(self.profile.groups) + 1))
        self.save_group(self._unique(base, {g.name for g in self.profile.groups}), text)
        return None

    def change_group(self, gi, add=True):
        """Add the selected tiles to group gi, or take them out (registers whole, variables by their bits)."""
        g = self.profile.groups[gi]
        if self.sel[0] == 'group':
            return self._fail('Select tiles in the array first (registers, or variables in the Variables view).')
        pairs = ([(i, self.reg(i).full) for i in self.selected_regs()] if self.sel[0] in ('reg', 'regs')
                 else self.selected_bits())
        if not pairs:
            return self._fail('Select tiles in the array first.')
        bits = OrderedDict((a, g.bits_of(self.reg(self.profile.index(a)))) for a in g.addresses)
        for i, mask in pairs:
            a = self.reg(i).addr
            if add:
                bits[a] = bits.get(a, 0) | mask
            elif a in bits:
                bits[a] &= ~mask
        bits = OrderedDict((a, mm) for a, mm in sorted(bits.items(), key=lambda x: self.profile.index(x[0])) if mm)
        if not bits:
            return self._fail('A group needs at least one register; delete the group instead.')
        full = {a: self.reg(self.profile.index(a)).full for a in bits}
        text = RegisterGroup('', list(bits), {a: mm for a, mm in bits.items() if mm != full[a]}).range_text()
        before = g.range_text()
        self.save_group(g.name, text, gi)
        if self.profile.groups[gi].range_text() == before:
            self.say('Group %s already %s those tiles' % (g.name, 'has' if add else 'leaves out'))
        return None

    def rename_group(self, gi, name):
        if not name.strip():
            return self._fail('A register group needs a name.')
        g = self.profile.groups[gi]
        if g.name != name.strip():
            for pr in self.profile.presets:
                if pr.scope == g.name:
                    pr.scope = name.strip()
            g.name = name.strip()
            self.dirty = True
            self.emit('groups', 'presets')
        return None

    # -- layout editing (the GUI's Edit layout mode)
    def _fail(self, message):
        self.say(message)
        return message

    def _relayout(self, p, select=None, addr_map=None, chip_map=None, status=''):
        """Make the edited copy p the profile, keeping values by chip and register address.

        addr_map {new address: old address} follows registers that moved.  chip_map gives the
        old index of each new chip (None: a new chip); by default chips match by label.  A
        changed protocol drops every value: the same address is then another register.
        Returns an error message, with nothing changed, or None.
        """
        p.registers.sort(key=lambda r: r.addr)
        for r in p.registers:
            r.fields.sort(key=lambda f: f.lo)
        picked = [w for w in p.watches if w.src != 'names']
        auto, p.skipped = detect_watches(p.registers)          # field names may have changed
        p.watches = [w for w in auto if w.name not in p.hidden_watches] + picked
        p.reindex()
        # Groups and presets keep only bits that still exist (a register got narrower or went).
        full = {r.addr: r.full for r in p.registers}
        for g in p.groups:
            keep, masks = [], {}
            for a in g.addresses:
                if a not in full or (a in g.masks and not g.masks[a] & full[a]):
                    continue
                if a in g.masks:
                    masks[a] = g.masks[a] & full[a]
                keep.append(a)
            g.addresses, g.masks = keep, masks
        p.groups = [g for g in p.groups if g.addresses]
        for pr in p.presets:
            for label, regs in pr.values.items():
                pr.values[label] = OrderedDict(
                    (a, (v & full[a] & (mm if mm is not None else full[a]), mm if mm is None else mm & full[a]))
                    for a, (v, mm) in regs.items() if a in full and (mm is None or mm & full[a]))
        try:
            validate_profile(p)
        except ValueError as e:
            return self._fail(str(e))
        old, addr_map = self.profile, addr_map or {}
        if chip_map is None:
            labels = [c.label for c in old.chips]
            chip_map = [labels.index(c.label) if c.label in labels else None for c in p.chips]
        renamed = {old.chips[ko].label: p.chips[k].label for k, ko in enumerate(chip_map) if ko is not None}
        for pr in p.presets:                    # presets follow renamed chips
            pr.values = OrderedDict((renamed.get(label, label), regs) for label, regs in pr.values.items())
        n, c = len(p.registers), len(p.chips)
        val, chipv, touched = [[None] * n for _ in range(c)], [[None] * n for _ in range(c)], [[0] * n for _ in range(c)]
        for k, ko in enumerate(chip_map):
            if ko is None or p.protocol != old.protocol:
                continue
            for i, reg in enumerate(p.registers):
                io = old.index(addr_map.get(reg.addr, reg.addr))
                if io < 0:
                    continue
                v, cv = self.val[ko][io], self.chipv[ko][io]
                val[k][i] = None if v is None else v & reg.full
                chipv[k][i] = None if cv is None else cv & reg.full
                touched[k][i] = 0 if reg.ro else self.touched[ko][io] & reg.full
        if select is None and self.sel[0] == 'reg' and self.sel[1] < len(old.registers):
            select = old.registers[self.sel[1]].addr
        self.profile = p
        self.val, self.chipv, self.touched = val, chipv, touched
        for chip in p.chips:
            self.links.ensure(chip.link)
        self.chip = chip_map.index(self.chip) if self.chip in chip_map else 0
        self.pick = None
        self.multi = []
        self.var, self.multi_vars = None, []
        self.sel = ('reg', max(0, p.index(select) if select is not None else 0))
        self.dirty = True
        self.emit('profile')
        if status:
            self.say(status)
        return None

    def _free_addr(self, p, start):
        top = 511 if p.protocol == CA else 255
        used = {r.addr for r in p.registers}
        for a in list(range(max(0, start), top + 1)) + list(range(0, max(0, start))):
            if a not in used:
                return a
        return None

    def add_register(self, after=None):
        """A new register at the next free address after register `after` (default: the
        last one), as wide as that one."""
        p = copy.deepcopy(self.profile)
        base = p.registers[after] if after is not None and 0 <= after < len(p.registers) else p.registers[-1]
        a = self._free_addr(p, base.addr + 1)
        if a is None:
            return self._fail('Every address is in use.')
        p.registers.append(Register(a, base.width))
        return self._relayout(p, select=a, status='Added A%d · %d bits' % (a, base.width))

    def add_registers(self, text, width, ro=False):
        try:
            addrs = parse_register_range(text)
        except ValueError as e:
            return self._fail(str(e))
        p = copy.deepcopy(self.profile)
        new = [a for a in addrs if p.index(a) < 0]
        if not new:
            return self._fail('Those registers already exist.')
        p.registers += [Register(a, int(width), ro=bool(ro)) for a in new]
        skipped = len(addrs) - len(new)
        return self._relayout(p, select=new[0], status='Added %d register%s%s' % (
            len(new), '' if len(new) == 1 else 's', ' · %d already existed' % skipped if skipped else ''))

    def layout_refs(self, indices):
        """Picked watches and groups that use these registers: deleting them removes the
        watches and drops the registers from the groups."""
        gone = {self.reg(i).addr for i in indices}
        watches = [w.name for w in self.profile.watches if w.src != 'names' and any(a in gone for a, _b in w.bits)]
        groups = [g.name for g in self.profile.groups if any(a in gone for a in g.addresses)]
        return watches, groups

    def delete_registers(self, indices):
        p = copy.deepcopy(self.profile)
        gone = {p.registers[i].addr for i in indices}
        if len(gone) >= len(p.registers):
            return self._fail('A profile needs at least one register.')
        after = [r.addr for r in p.registers[max(indices) + 1:] if r.addr not in gone]
        before = [r.addr for r in p.registers[:min(indices)] if r.addr not in gone]
        p.registers = [r for r in p.registers if r.addr not in gone]
        p.watches = [w for w in p.watches if w.src == 'names' or not any(a in gone for a, _b in w.bits)]
        # _relayout drops the deleted registers from groups and presets.
        return self._relayout(p, select=after[0] if after else before[-1], status='Deleted %s' % ', '.join(
            'A%d' % a for a in sorted(gone)))

    def set_register(self, i, addr=None, width=None, name=None, ro=None, nocheck=None):
        p = copy.deepcopy(self.profile)
        reg = p.registers[i]
        old_addr, addr_map = reg.addr, {}
        if addr is not None and addr != reg.addr:
            if p.index(addr) >= 0:
                return self._fail('A%d already exists.' % addr)
            reg.addr = int(addr)
            addr_map[reg.addr] = old_addr
            for w in p.watches:
                w.bits = [(reg.addr if a == old_addr else a, b) for a, b in w.bits]
            for g in p.groups:
                g.addresses = [reg.addr if a == old_addr else a for a in g.addresses]
                if old_addr in g.masks:
                    g.masks[reg.addr] = g.masks.pop(old_addr)
            for pr in p.presets:
                for label, regs in pr.values.items():
                    pr.values[label] = OrderedDict((reg.addr if a == old_addr else a, v) for a, v in regs.items())
        if width is not None and width != reg.width:
            over = [f.name for f in reg.fields if f.hi >= width]
            if over:
                return self._fail('Field %s uses bits above %d · change the fields first.' % (over[0], width - 1))
            if any(a == reg.addr and b >= width for w in p.watches if w.src != 'names' for a, b in w.bits):
                return self._fail('A watch uses bits above %d · edit the watch first.' % (width - 1))
            reg.width = int(width)
        if name is not None:
            reg.name = name.strip()
        if ro is not None:
            reg.ro = bool(ro)
        if nocheck is not None:
            reg.nocheck = bool(nocheck)
        return self._relayout(p, select=reg.addr, addr_map=addr_map)

    def set_fields(self, i, fields):
        """fields: [(name, lo, width, vmin, vmax)]; vmax None: not a voltage."""
        p = copy.deepcopy(self.profile)
        reg = p.registers[i]
        new = []
        for name, lo, width, vmin, vmax in fields:
            if not str(name).strip():
                return self._fail('Every field needs a name.')
            new.append(Field(str(name).strip(), int(lo), int(width), float(vmin or 0.0),
                             None if vmax is None else float(vmax)))
        reg.fields = new
        return self._relayout(p, select=reg.addr)

    def set_profile_info(self, name, protocol, chips, chip_map):
        """chips: [(label, link, ss, caddr)]; chip_map: old index of each, None for new ones."""
        p = copy.deepcopy(self.profile)
        if not name.strip():
            return self._fail('The profile needs a name.')
        p.name, p.protocol = name.strip(), protocol
        p.chips = [Chip(str(label).strip(), link, int(ss), int(caddr) if protocol == CA and caddr is not None else None)
                   for label, link, ss, caddr in chips]
        return self._relayout(p, chip_map=chip_map, status='Profile %s · %d chip%s · %s' % (
            p.name, len(p.chips), '' if len(p.chips) == 1 else 's', 'chip address' if protocol == CA else 'classic'))

    # -- find, copy and paste
    def find(self, text):
        """[('reg', i) or ('watch', wi)] for an address (A12, 12) or part of a name."""
        t = text.strip()
        if not t:
            return []
        if t.startswith('Watch: '):
            t = t[7:]
        hits = []
        m = re.match(r'[Aa]?(\d+)(\s|$)', t)
        if m and self.profile.index(int(m.group(1))) >= 0:
            hits.append(('reg', self.profile.index(int(m.group(1)))))
            if t[m.end():].strip().startswith('·'):
                return hits                     # a completer entry: "A12 · name"
        low = t.lower()
        for i, r in enumerate(self.profile.registers):
            names = [r.title(), r.name] + [f.name for f in r.fields]
            if ('reg', i) not in hits and any(low in n.lower() for n in names if n):
                hits.append(('reg', i))
        hits += [('watch', wi) for wi, w in enumerate(self.profile.watches) if low in w.name.lower()]
        return hits

    def find_entries(self):
        regs = ['A%d · %s' % (r.addr, r.title() or '%d bits' % r.width) for r in self.profile.registers]
        return regs + ['Watch: %s' % w.name for w in self.profile.watches]

    def copy_text(self):
        """Values of the selection for the clipboard, one per line ('' if none is known)."""
        k, (kind, n) = self.chip, self.sel
        if kind in ('watch', 'var') and self.selected_var() is not None:
            w = self.selected_var()
            return w.fmt(self.watch_raw(w)) if self.watch_shown(w) else ''
        if kind == 'vars':
            vals = [w.fmt(self.watch_raw(w)) if self.watch_shown(w) else '' for w in self.multi_vars]
            return '\n'.join(vals) if any(vals) else ''
        idx = self.selected_regs()
        vals = [self.val[k][i] for i in idx]
        return '' if all(v is None for v in vals) else '\n'.join('' if v is None else str(v) for v in vals)

    def paste_values(self, text):
        """One value per line into the selection: the selected register and the ones after
        it, or the selected / group registers in order.  Read-only registers are skipped and blank lines
        leave a register unchanged.  Nothing changes if any value is invalid."""
        lines = [t.strip() for row in text.rstrip('\r\n').replace('\r\n', '\n').split('\n')
                 for t in row.split('\t')]      # rows from Excel arrive tab separated
        kind, n = self.sel
        if kind in ('watch', 'var'):
            if len(lines) != 1:
                return self._fail('A variable takes one value.')
            return self.type_var(self.selected_var(), lines[0])
        if kind == 'vars':
            ws = [w for w in self.multi_vars if not self.var_ro(w)]
            if len(lines) > len(ws):
                return self._fail('%d values, but only %d writable variables selected.' % (len(lines), len(ws)))
            pairs = []
            for line, w in zip(lines, ws):
                raw, err = parse_watch_value(line, w)
                if err:
                    return self._fail('%s: %s' % (w.name, err))
                if raw is not None:
                    pairs.append((w, raw))
            self._put_vars(pairs, 'Pasted')
            return None
        if kind in ('group', 'regs'):
            targets = self.selected_regs()
        else:
            targets = list(range(n, len(self.profile.registers)))
        targets = [i for i in targets if not self.reg(i).ro]
        if len(lines) > len(targets):
            return self._fail('%d values, but only %d writable registers from here.' % (len(lines), len(targets)))
        parsed = []
        for line, i in zip(lines, targets):
            v, err = parse_value(line, self.reg(i).full)
            if err:
                return self._fail('A%d: %s' % (self.reg(i).addr, err))
            if v is not None:
                parsed.append((i, v))
        self._put_values(parsed, 'Pasted')
        return None

    def _put_values(self, pairs, verb):
        """Set [(register index, value)] on the current chip; auto-write sends them together."""
        k, auto = self.chip, self.auto
        try:
            self.auto = False
            for i, v in pairs:
                self._edit(k, i, v, self.reg(i).full)
            sent = 0
            if auto and self.online(k):
                sent = sum(1 for i, _v in pairs if self.pending(k, i) and self.write_reg(k, i))
            self.say('%s %d value%s%s' % (verb, len(pairs), '' if len(pairs) == 1 else 's',
                                         ' · %d written' % sent if sent else ''), True)
        finally:
            self.auto = auto
            self.emit('values')

    def fill_down(self, i, last_addr):
        """The old table's Fill Down: register i's value into the writable registers after it,
        up to address last_addr.  A value too wide for a register is refused, nothing changes."""
        v = self.val[self.chip][i]
        if v is None:
            return self._fail('A%d has no value to fill with · read or type it first.' % self.reg(i).addr)
        targets = [j for j in range(i + 1, len(self.profile.registers))
                   if self.reg(j).addr <= last_addr and not self.reg(j).ro]
        if not targets:
            return self._fail('No writable register after A%d up to A%d.' % (self.reg(i).addr, last_addr))
        narrow = [self.reg(j).addr for j in targets if v > self.reg(j).full]
        if narrow:
            return self._fail('%d does not fit in A%d (%d bits).' % (v, narrow[0], self.reg(self.profile.index(narrow[0])).width))
        self._put_values([(j, v) for j in targets], 'Filled')
        return None

    def set_color(self, indices, color):
        """Tile background of these registers ('#RRGGBB', or '' for the default); saved in the profile."""
        if color and not re.fullmatch(r'#[0-9A-Fa-f]{6}', color):
            return self._fail('Colours look like #RRGGBB.')
        for i in indices:
            self.reg(i).color = color
        self.dirty = True
        self.emit('colors')
        return None

    def read_group(self, gi, all_chips=False):
        self._group_io(gi, all_chips, write=False)

    def write_group(self, gi, all_chips=False):
        self._group_io(gi, all_chips, write=True)

    def _group_io(self, gi, all_chips, write):
        group = validate_group(self.profile, self.profile.groups[gi])
        self._addr_io(group.name, group.addresses, all_chips, write)

    def read_selection(self, all_chips=False):
        idx = self.selected_regs()
        self._addr_io('%d selected' % len(idx), [self.reg(i).addr for i in idx], all_chips, False)

    def write_selection(self, all_chips=False):
        idx = self.selected_regs()
        self._addr_io('%d selected' % len(idx), [self.reg(i).addr for i in idx], all_chips, True)

    def _addr_io(self, label, addresses, all_chips, write):
        """Read or write whole registers by address, like a group (selection or group IO)."""
        group = RegisterGroup(label, addresses)
        chips = range(len(self.profile.chips)) if all_chips else [self.chip]
        n, ro, unset, unconfirmed, offline = 0, 0, 0, 0, []
        mode = 'W' if write else 'R'
        try:
            for k in chips:
                self._check_cancel()
                if not self.online(k):
                    offline.append(self.profile.chips[k].label)
                    continue
                for addr in group.addresses:
                    i = self.profile.index(addr)
                    if write and self.reg(i).ro:
                        ro += 1
                        continue
                    if write and self.val[k][i] is None:
                        unset += 1
                        continue
                    if write and not self.known_mask(k, i):
                        unconfirmed += 1        # only a last known value: nothing to send
                        continue
                    # Explicit group writes resend every known writable value, even if in sync.
                    (self.write_reg if write else self.read_reg)(k, i)
                    n += 1
            skipped = []
            if ro:
                skipped.append('%d read-only' % ro)
            if unset:
                skipped.append('%d unset' % unset)
            if unconfirmed:
                skipped.append('%d unconfirmed (read first)' % unconfirmed)
            if offline:
                skipped.append('%s offline' % ', '.join(offline))
            self.say('%s  %s · %d registers %s%s' % (mode, group.name, n, 'written' if write else 'read',
                     ' · skipped ' + ', '.join(skipped) if skipped else ''), True)
        except Exception:
            self.say('%s  %s · stopped after %d registers' % (mode, group.name, n), True)
            raise
        finally:
            self.emit('values')

    # -- watches
    def watch_raw(self, w, k=None):
        k = self.chip if k is None else k
        raw = 0
        for n, (a, b) in enumerate(w.bits):
            i = self.profile.index(a)
            v = self.val[k][i] if i >= 0 else None
            if v is not None and (v >> b) & 1:
                raw |= 1 << n
        return raw

    def watch_known(self, w, k=None):
        k = self.chip if k is None else k
        return all(self.profile.index(a) >= 0 and
                   self.known_mask(k, self.profile.index(a)) & (1 << b) for a, b in w.bits)

    def watch_shown(self, w, k=None):
        """Every bit has a value to show, confirmed or last known."""
        k = self.chip if k is None else k
        return all(self.profile.index(a) >= 0 and self.val[k][self.profile.index(a)] is not None
                   for a, _b in w.bits)

    def toggle_watch_bit(self, wi, bit):
        self.toggle_var_bit(self.profile.watches[wi], bit)

    def toggle_var_bit(self, w, bit):
        a, b = w.bits[bit]
        self.toggle_bit(self.profile.index(a), b)

    def watch_regs(self, w):
        """Register indices a watch touches, most significant first."""
        out = []
        for a, _b in reversed(w.bits):
            i = self.profile.index(a)
            if i >= 0 and i not in out:
                out.append(i)
        return out

    def set_watch(self, wi, raw, k=None):
        self.set_var(self.profile.watches[wi], raw, k)

    def set_var(self, w, raw, k=None):
        """A watch or variable-view value into its bits; auto-write sends its registers together."""
        k = self.chip if k is None else k
        raw = max(0, min(w.full, int(raw)))
        per = OrderedDict()
        for n, (a, b) in enumerate(w.bits):
            i = self.profile.index(a)
            if i < 0 or self.reg(i).ro:
                continue
            v, m = per.get(i, (0, 0))
            per[i] = (v | (((raw >> n) & 1) << b), m | (1 << b))
        auto = self.auto
        try:
            self.auto = False
            for i, (v, m) in per.items():
                self._edit(k, i, v, m)
            if auto and self.online(k):
                n = sum(1 for i in per if self.pending(k, i) and self.write_reg(k, i))
                self.say('W  %s  %s = %s  (%d register%s)  ok' % (self.profile.chips[k].label, w.name, w.fmt(raw),
                                                                   n, '' if n == 1 else 's'), True)
            elif auto:
                self.say('%s kept unsent · %s' % (w.name, self._offline_msg(k)))
        finally:
            self.auto = auto
            self.emit('values')

    def type_watch(self, wi, text):
        return self.type_var(self.profile.watches[wi], text)

    def type_var(self, w, text):
        raw, err = parse_watch_value(text, w)
        if err:
            self.say('%s: %s' % (w.name, err))
            return err
        if raw is not None:
            self.set_var(w, raw)
        return None

    def read_watch(self, wi):
        self.read_var(self.profile.watches[wi])

    def read_var(self, w):
        k = self.chip
        if not self.online(k):
            return self.say(self._offline_msg(k))
        try:
            for i in self.watch_regs(w):
                self.read_reg(k, i)
            self.say('R  %s  %s = %s' % (self.profile.chips[k].label, w.name, w.fmt(self.watch_raw(w))), True)
        finally:
            self.emit('values')

    def write_watch(self, wi):
        self.write_var(self.profile.watches[wi])

    def write_var(self, w):
        k = self.chip
        if not self.online(k):
            return self.say(self._offline_msg(k))
        try:
            n = sum(1 for i in self.watch_regs(w) if self.pending(k, i) and self.write_reg(k, i))
            self.say('W  %s  %s = %s  (%d register%s)  ok' % (self.profile.chips[k].label, w.name,
                                                               w.fmt(self.watch_raw(w)), n, '' if n == 1 else 's'), True)
        finally:
            self.emit('values')

    def delete_watch(self, wi):
        w = self.profile.watches.pop(wi)
        if w.src == 'names' and w.name not in self.profile.hidden_watches:
            self.profile.hidden_watches.append(w.name)
        regs = self.watch_regs(w)
        self.pick = None
        self.dirty = True
        self.sel = ('reg', regs[0] if regs else 0)
        self.say('Deleted watch %s' % w.name)
        self.emit('watches', 'select', 'pick')

    def join_vars(self, ws, name=''):
        """Join variables into one, the first most significant (manual concatenation); select it."""
        ws = [w for w in ws if w is not None]
        if len(ws) < 2:
            return self._fail('Select two or more variables to join.')
        bits = [b for w in reversed(ws) for b in w.bits]               # least significant first
        if len(set(bits)) != len(bits):
            return self._fail('Those variables share bits; join variables that do not overlap.')
        if not name.strip():
            stems = [re.sub(r'\s*[<\[][^>\]]*[>\]]$', '', w.name) for w in ws]
            prefix = os.path.commonprefix(stems).rstrip('_')
            name = prefix if len(prefix) >= 2 else 'var_%d' % (len(self.profile.watches) + 1)
        name = self._unique(name.strip(), {w.name for w in self.profile.watches})
        self.profile.watches.append(Watch(name, bits, 0, 'picked'))
        self.dirty = True
        self.pick = None
        self.sel = ('watch', len(self.profile.watches) - 1)
        self.multi_vars = []
        self.say('Joined %d variables into %s · %s' % (len(ws), name, self.profile.watches[-1].range_text()))
        self.emit('watches', 'select')
        return None

    def reverse_var(self, w):
        """Swap any variable's bit order.  A field or register becomes a variable of its own with
        the same name and its bits the other way round; reversing it again gives the field back."""
        wi = self.watch_index(w)
        if wi is not None:
            return self.reverse_watch(wi)
        if w.width < 2:
            return self._fail('%s is one bit: nothing to reverse.' % w.name)
        name = self._unique(w.name, {x.name for x in self.profile.watches})
        self.profile.watches.append(Watch(name, list(reversed(w.bits)), 0, 'picked'))
        self.dirty = True
        self.pick = None
        self.multi_vars = []
        self.sel = ('watch', len(self.profile.watches) - 1)
        self.say('%s reversed · %s' % (name, self.profile.watches[-1].range_text()))
        self.emit('watches', 'select')
        return None

    def reverse_watch(self, wi):
        """Swap a variable's bit order (most significant becomes least significant)."""
        old = self.profile.watches[wi]
        bits = list(reversed(old.bits))
        if old.src == 'picked' and not old.frac:
            self.profile.watches.pop(wi)
            plain = self.var_by_bits(bits)      # the field underneath already reads this way
            if plain is not None and plain.src in ('field', 'reg') and plain.name == old.name:
                self.dirty = True
                self.pick = None
                self.var, self.sel, self.multi, self.multi_vars = plain, ('var', 0), [], []
                self.say('%s reversed · %s' % (plain.name, plain.range_text()))
                self.emit('watches', 'select')
                return None
            self.profile.watches.insert(wi, old)
        w = Watch(old.name, bits, 0, 'picked')
        if old.src == 'names' and old.name not in self.profile.hidden_watches:
            self.profile.hidden_watches.append(old.name)        # keep the auto-joined one from coming back
        self.profile.watches[wi] = w
        self.dirty = True
        self.say('%s reversed · %s' % (w.name, w.range_text()))
        self.emit('watches', 'select')
        return None

    def rename_watch(self, wi, name):
        name = name.strip()
        old = self.profile.watches[wi]
        if not name:
            return self._fail('A variable needs a name.')
        if name == old.name:
            return None
        if any(n != wi and w.name == name for n, w in enumerate(self.profile.watches)):
            return self._fail('Another variable is called %s.' % name)
        if old.src == 'names':
            if old.name not in self.profile.hidden_watches:
                self.profile.hidden_watches.append(old.name)
            old.src = 'picked'                  # renamed: saved as a variable of its own
        old.name = name
        self.dirty = True
        self.emit('watches', 'select')
        return None

    def set_watch_range(self, wi, text):
        """Type a watch's bits, e.g. 'A10[3], A11[1], A12[2:0]' (most significant first)."""
        try:
            bits, frac = parse_range(text)
        except ValueError as e:
            return self._fail(str(e))
        old = self.profile.watches[wi]
        w = Watch(old.name, bits, frac, 'picked')
        for a, b in bits:
            i = self.profile.index(a)
            if i < 0 or b >= self.reg(i).width:
                return self._fail('%s refers to missing bit A%d[%d].' % (old.name, a, b))
        if not bits or len(set(bits)) != len(bits):
            return self._fail('Every bit must appear once.')
        if bits == old.bits and frac == old.frac:
            return None
        if old.src == 'names' and old.name not in self.profile.hidden_watches:
            self.profile.hidden_watches.append(old.name)
        self.profile.watches[wi] = w
        self.dirty = True
        self.say('Watch %s · %s' % (w.name, w.range_text()))
        self.emit('watches', 'select')
        return None

    # -- picking bits (the old Picker window, now done on the tiles)
    def start_pick(self, edit=None):
        if edit is None:
            self.pick = {'seq': [], 'name': '', 'edit': None}
        else:
            w = self.profile.watches[edit]
            seq = list(reversed(w.bits))
            if w.frac:
                seq.insert(len(seq) - w.frac, None)
            self.pick = {'seq': seq, 'name': w.name, 'edit': edit}
            self.sel = ('watch', edit)
        self.emit('pick', 'select')

    def cancel_pick(self):
        self.pick = None
        self.emit('pick')

    def toggle_pick(self):
        if self.pick is None:
            self.start_pick()
        else:
            self.cancel_pick()

    def _set_seq(self, seq):
        self.pick['seq'] = seq
        self.emit('pick')

    def pick_bit(self, a, b):
        if self.pick is None:
            return
        seq = self.pick['seq']
        self._set_seq([x for x in seq if x != (a, b)] if (a, b) in seq else seq + [(a, b)])

    def pick_point(self):
        if self.pick is not None:
            seq = self.pick['seq']
            self._set_seq([x for x in seq if x is not None] if None in seq else seq + [None])

    def pick_undo(self):
        if self.pick and self.pick['seq']:
            self._set_seq(self.pick['seq'][:-1])

    def pick_clear(self):
        if self.pick is not None:
            self._set_seq([])

    def pick_drop(self, n):
        if self.pick is not None:
            self._set_seq([x for m, x in enumerate(self.pick['seq']) if m != n])

    def pick_rename(self, name):
        if self.pick is not None:
            self.pick['name'] = name

    def pick_labels(self):
        """[(position label, (addr, bit) or None)] in order, e.g. ('0', (13, 4)), ('', None), ('.0', …)."""
        out, ip, fp, after = [], 0, 0, False
        for x in (self.pick['seq'] if self.pick else []):
            if x is None:
                after = True
                out.append(('', None))
            elif after:
                out.append(('.%d' % fp, x))
                fp += 1
            else:
                out.append((str(ip), x))
                ip += 1
        return out

    def pick_watch(self):
        bits, frac = seq_to_bits(self.pick['seq'] if self.pick else [])
        return Watch(self.pick['name'].strip() if self.pick else '', bits, frac)

    def save_pick(self):
        if not self.pick:
            return False
        w = self.pick_watch()
        if not w.bits:
            return False
        edit = self.pick['edit']
        idx = edit if edit is not None else len(self.profile.watches)
        w.name = w.name or 'watch_%d' % (idx + 1)
        if edit is not None:
            old = self.profile.watches[edit]
            if old.src == 'names' and old.name not in self.profile.hidden_watches:
                self.profile.hidden_watches.append(old.name)
            self.profile.watches[edit] = w
        else:
            self.profile.watches.append(w)
        self.pick = None
        self.dirty = True
        self.sel = ('watch', idx)
        self.say('%s watch %s · %s' % ('Updated' if edit is not None else 'Added', w.name, w.range_text()))
        self.emit('watches', 'select', 'pick')
        return True

    # -- presets (the old InfoSave / InfoLoad sheets and preset files), kept in the profile
    def _unique(self, base, used):
        name, n = base, 2
        while name in used:
            name, n = '%s (%d)' % (base, n), n + 1
        return name

    def _coverage(self, scope):
        """[(register index, mask)] of every register ('') or of the group named scope."""
        g = next((g for g in self.profile.groups if g.name == scope), None) if scope else None
        if scope and g is None:
            raise ValueError('Group %s no longer exists.' % scope)
        if g is not None:
            return [(self.profile.index(a), g.bits_of(self.reg(self.profile.index(a)))) for a in g.addresses]
        return [(i, r.full) for i, r in enumerate(self.profile.registers)]

    def _preset_values(self, scope):
        values = OrderedDict()
        for k, chip in enumerate(self.profile.chips):
            row = OrderedDict()
            for i, mask in self._coverage(scope):
                reg = self.reg(i)
                v, m = self.val[k][i], mask & self.known_mask(k, i)
                if reg.ro or v is None or not m:
                    continue
                row[reg.addr] = (v & m, None if m == reg.full else m)
            if row:
                values[chip.label] = row
        return values

    def save_preset(self, name='', gi=None):
        """Keep the known values of every register, or of group gi, of every chip under a name."""
        scope = self.profile.groups[gi].name if gi is not None else ''
        values = self._preset_values(scope)
        if not values:
            return self._fail('Nothing to keep yet · read the chip or set values first.')
        base = name.strip() or ('%s · %s' % (scope, time.strftime('%H:%M')) if scope else
                                'Preset %d · %s' % (len(self.profile.presets) + 1, time.strftime('%H:%M')))
        pr = Preset(self._unique(base, {p.name for p in self.profile.presets}), values, scope)
        self.profile.presets.append(pr)
        self.dirty = True
        n = sum(len(r) for r in values.values())
        self.say('Saved preset %s · %d register%s' % (pr.name, n, '' if n == 1 else 's'))
        self.emit('presets')
        return None

    def update_preset(self, n):
        """Replace preset n's values by the current ones (same registers or group)."""
        pr = self.profile.presets[n]
        try:
            values = self._preset_values(pr.scope)
        except ValueError as e:
            return self._fail(str(e))
        if not values:
            return self._fail('Nothing to keep yet · read the chip or set values first.')
        pr.values = values
        self.dirty = True
        self.say('Updated preset %s' % pr.name)
        self.emit('presets')
        return None

    def preset_diff(self, n):
        """[(chip label, address)] where the array does not hold preset n's value (or holds none)."""
        out = []
        chips = {c.label: k for k, c in enumerate(self.profile.chips)}
        for label, regs in self.profile.presets[n].values.items():
            k = chips.get(label)
            if k is None:
                continue
            for a, (v, mm) in regs.items():
                i = self.profile.index(a)
                if i < 0:
                    continue
                mask = self.reg(i).full if mm is None else mm
                cur = self.val[k][i]
                if cur is None or (cur ^ v) & mask:
                    out.append((label, a))
        return out

    def rename_preset(self, n, name):
        if not name.strip():
            return self._fail('A preset needs a name.')
        pr = self.profile.presets[n]
        if pr.name != name.strip():
            pr.name = self._unique(name.strip(), {p.name for m, p in enumerate(self.profile.presets) if m != n})
            self.dirty = True
            self.emit('presets')
        return None

    def delete_preset(self, n):
        name = self.profile.presets.pop(n).name
        if self.preset_loaded is not None:
            self.preset_loaded = None if self.preset_loaded == n else self.preset_loaded - (self.preset_loaded > n)
        self.dirty = True
        self.say('Deleted preset %s' % name)
        self.emit('presets')

    def apply_preset(self, n, write=False):
        """Load preset n as unsent changes; write=True then writes every register it holds,
        like the old InfoLoad followed by the full update.  Only its bits change."""
        pr = self.profile.presets[n]
        prepared = self._prepare_values(self.profile, _values_to_json(pr.values))   # all or nothing
        self.preset_loaded = n
        auto = self.auto
        regs = OrderedDict()
        try:
            self.auto = False
            for k, i, v, mask in prepared:
                self._edit(k, i, v, mask)
                regs.setdefault(k, []).append(i)
            sent, offline = 0, []
            if write or auto:
                for k, idx in regs.items():
                    if not self.online(k):
                        offline.append(self.profile.chips[k].label)
                        continue
                    for i in idx:
                        if (self.known_mask(k, i) if write else self.pending(k, i)) and self.write_reg(k, i):
                            sent += 1
            n_regs = sum(len(x) for x in regs.values())
            self.say('Loaded preset %s · %d register%s%s%s' % (
                pr.name, n_regs, '' if n_regs == 1 else 's', ' · %d written' % sent if sent else
                ' · not sent yet' if not (write or auto) else '', ' · %s offline' % ', '.join(offline) if offline else ''),
                True)
        finally:
            self.auto = auto
            self.emit('values')

    # -- settings by name ("signal, value" files: apply only the variables they list)
    def settings_pairs(self, text):
        """Parse 'name, value' lines -> ([(variable, raw)], error).  An optional header row names
        the columns; a value column called bin / hex reads plain digits as binary / hex."""
        rows = []
        for line in text.replace('\r\n', '\n').split('\n'):
            t = line.strip()
            if not t or t.startswith('#'):
                continue
            sep = next((c for c in ('\t', ',', ';', '=') if c in t), None)
            cells = t.split(sep) if sep else t.split()
            rows.append([c.strip().strip('"').strip() for c in cells])
        base, name_col, value_col = 10, 0, 1
        if rows and len(rows[0]) >= 2 and parse_value(rows[0][1], 1 << 62)[1] and re.search('[A-Za-z]', rows[0][1]):
            head = [c.lower() for c in rows.pop(0)]
            name_col = next((n for n, c in enumerate(head) if c in ('name', 'signal', 'variable')), 0)
            for n, c in enumerate(head):
                if c in ('bin', 'binary', 'binw', 'binr'):
                    value_col, base = n, 2
                elif c in ('hex',):
                    value_col, base = n, 16
                elif c in ('value', 'dec', 'decw', 'decr', 'code'):
                    value_col, base = n, 10
        pairs, errors = [], []
        for cells in rows:
            name = cells[name_col] if len(cells) > name_col else ''
            text_v = cells[value_col] if len(cells) > value_col else ''
            if not name or not text_v:
                continue                        # a blank value leaves that variable as it is
            w = self.resolve_name(name)
            if w is None:
                errors.append('%s: unknown name' % name)
                continue
            if base != 10 and re.fullmatch(r'[0-9A-Fa-f_]+', text_v):
                text_v = ('0b' if base == 2 else '0x') + text_v
            raw, err = parse_watch_value(text_v, w)
            if err or raw is None:
                errors.append('%s: %s' % (name, err or 'no value'))
                continue
            if self.var_ro(w):
                errors.append('%s: read-only' % name)
                continue
            pairs.append((w, raw))
        if errors:
            more = ' · and %d more' % (len(errors) - 8) if len(errors) > 8 else ''
            return [], 'Nothing applied · ' + ' · '.join(errors[:8]) + more
        if not pairs:
            return [], 'No settings found (lines of name, value).'
        return pairs, None

    def apply_settings(self, text, source='settings'):
        """Apply a 'name, value' file to the current chip, all or nothing; returns an error or None."""
        pairs, err = self.settings_pairs(text)
        if err:
            return self._fail('%s: %s' % (source, err))
        self._put_vars(pairs, 'Applied %s ·' % source)
        return None

    def settings_text(self, scope=''):
        """The current chip's known variable values as 'name,value' lines (for apply_settings)."""
        k = self.chip
        cover = {}
        for i, mask in self._coverage(scope):
            cover[self.reg(i).addr] = mask
        ws = [w for w in self.variables() if all(cover.get(a, 0) >> b & 1 for a, b in w.bits)]
        names = [w.name.lower() for w in ws]
        lines = ['name,value']
        for w in ws:
            if self.var_ro(w) or not self.watch_known(w, k):
                continue
            found = self.resolve_name(w.name)
            if names.count(w.name.lower()) == 1 and found is not None and found.bits == w.bits:
                lines.append('%s,%s' % (w.name, w.fmt(self.watch_raw(w, k))))
                continue
            # A name used twice, or bits without a name: one line per run of bits, e.g. A3[4:2],5
            for i, mask in self.var_masks(w).items():
                v = self.val[k][i]
                for run in bits_text(self.reg(i).addr, mask).split(', '):
                    hi, _c, lo = run[run.index('[') + 1:-1].partition(':')
                    lo = int(lo or hi)
                    lines.append('%s,%d' % (run, (v >> lo) & ((1 << (int(hi) - lo + 1)) - 1)))
        return '\n'.join(lines) + '\n' if len(lines) > 1 else ''

    def _put_vars(self, pairs, verb):
        """Set [(variable, raw)] on the current chip; auto-write sends the registers together."""
        k, auto = self.chip, self.auto
        per = OrderedDict()
        for w, raw in pairs:
            raw = max(0, min(w.full, int(raw)))
            for n, (a, b) in enumerate(w.bits):
                i = self.profile.index(a)
                if i < 0 or self.reg(i).ro:
                    continue
                v, m = per.get(i, (0, 0))
                per[i] = ((v & ~(1 << b)) | (((raw >> n) & 1) << b), m | (1 << b))
        try:
            self.auto = False
            for i, (v, m) in per.items():
                self._edit(k, i, v, m)
            sent = 0
            if auto and self.online(k):
                sent = sum(1 for i in per if self.pending(k, i) and self.write_reg(k, i))
            self.say('%s %d value%s%s' % (verb, len(pairs), '' if len(pairs) == 1 else 's',
                                         ' · %d registers written' % sent if sent else ''), True)
        finally:
            self.auto = auto
            self.emit('values')

    def set_vars_text(self, ws, text):
        """The same value into several variables (read-only ones skipped); all or nothing."""
        pairs = []
        for w in ws:
            if self.var_ro(w):
                continue
            raw, err = parse_watch_value(text, w)
            if err:
                return self._fail('%s: %s' % (w.name, err))
            if raw is None:
                return None
            pairs.append((w, raw))
        if not pairs:
            return self._fail('Every selected variable is read-only.')
        self._put_vars(pairs, 'Set')
        return None

    # -- all ones / all zeros (a group, a selection, the bits of several fields)
    def set_bits(self, pairs, on, chips=None):
        """[(register index, mask)] to all ones or all zeros on these chips (default: current)."""
        chips = [self.chip] if chips is None else list(chips)
        per = OrderedDict()
        for i, mask in pairs:
            if not self.reg(i).ro and mask & self.reg(i).full:
                per[i] = per.get(i, 0) | (mask & self.reg(i).full)
        if not per:
            return self._fail('Nothing writable selected.')
        auto = self.auto
        try:
            self.auto = False
            for k in chips:
                for i, mask in per.items():
                    self._edit(k, i, mask if on else 0, mask)
            sent = 0
            if auto:
                sent = sum(1 for k in chips if self.online(k) for i in per if self.pending(k, i) and self.write_reg(k, i))
            nb = sum(bin(mm).count('1') for mm in per.values())
            self.say('Set %d bit%s in %d register%s to %d%s%s' % (
                nb, '' if nb == 1 else 's', len(per), '' if len(per) == 1 else 's', 1 if on else 0,
                ' on %d chips' % len(chips) if len(chips) > 1 else '', ' · %d written' % sent if sent else ''), True)
        finally:
            self.auto = auto
            self.emit('values')
        return None

    def set_selection_bits(self, on):
        return self.set_bits(self.selected_bits(), on)

    def set_group_bits(self, gi, on, all_chips=False):
        g = self.profile.groups[gi]
        pairs = [(self.profile.index(a), g.bits_of(self.reg(self.profile.index(a)))) for a in g.addresses]
        return self.set_bits(pairs, on, range(len(self.profile.chips)) if all_chips else None)

    # -- stepping (the old +/- buttons with a Step column)
    def step_of(self, w):
        """(step, wrap) of a variable; the default steps by 1 and stops at the ends."""
        return self.profile.steps.get(w.name, (1, False))

    def set_step(self, w, step, wrap):
        step = max(1, min(w.full or 1, int(step)))
        if (step, bool(wrap)) == self.step_of(w):
            return None
        if (step, bool(wrap)) == (1, False):
            self.profile.steps.pop(w.name, None)
        else:
            self.profile.steps[w.name] = (step, bool(wrap))
        self.dirty = True
        self.emit('steps')
        return None

    def step_var(self, w, direction):
        """Add or subtract the variable's step; past an end it stops, or wraps if set so."""
        if not self.watch_known(w):
            return self._fail('Read %s or type a value before stepping it.' % w.name)
        step, wrap = self.step_of(w)
        raw = self.watch_raw(w) + (step if direction > 0 else -step)
        if wrap:
            raw %= w.full + 1
        self.set_var(w, max(0, min(w.full, raw)))
        return None

    # -- sweep: write a range of values, wait, optionally read another variable each step
    def _wait(self, seconds):
        """Sleep between sweep steps; Stop ends the wait at once."""
        if seconds <= 0:
            return self._check_cancel()
        if self.cancel_event is not None:
            if self.cancel_event.wait(seconds):
                self._check_cancel()
        else:
            time.sleep(seconds)

    def sweep(self, w, start, stop, step, dwell_ms=0, readback=None, after='restore', log_path=''):
        """Write start, start±step, … stop to variable w on the current chip, waiting dwell_ms
        after each write and then reading variable readback.  after: 'restore' (the value before),
        'keep' (the last one), 'min' / 'max' (where readback was lowest / highest).  Returns
        [(seconds since start, value, readback or None)]; the log CSV is written even when stopped."""
        k = self.chip
        if not self.online(k):
            return self._fail(self._offline_msg(k))
        if self.var_ro(w):
            return self._fail('%s is read-only.' % w.name)
        if not (0 <= start <= w.full and 0 <= stop <= w.full and step >= 1):
            return self._fail('%s takes 0–%d; the step must be at least 1.' % (w.name, w.full))
        values = list(range(start, stop + 1, step)) if stop >= start else list(range(start, stop - 1, -step))
        start_raw = self.watch_raw(w, k) if self.watch_known(w, k) else None
        rows, t0, error = [], time.perf_counter(), None
        try:
            for n, v in enumerate(values):
                self._check_cancel()
                self._set_now(w, v, k)
                self._wait(dwell_ms / 1000.0)
                r = None
                if readback is not None:
                    for i in self.watch_regs(readback):
                        self.read_reg(k, i)
                    r = self.watch_raw(readback, k)
                rows.append((round(time.perf_counter() - t0, 4), v, r))
                self.say('Sweep %s · %d of %d · %s = %d%s' % (w.name, n + 1, len(values), w.name, v,
                         '' if r is None else ' · %s = %s' % (readback.name, readback.fmt(r))))
        except Exception as e:
            error = e
        finally:
            if log_path:
                self._write_sweep_log(log_path, w, readback, rows)
        end, final = None, None
        if after in ('min', 'max') and rows and readback is not None and error is None:
            pick = (min if after == 'min' else max)(rows, key=lambda row: row[2])
            end = pick[1]
        elif after == 'restore':
            end = start_raw
        if end is not None:
            event, self.cancel_event = self.cancel_event, None      # Stop must not skip putting it back
            try:
                self._set_now(w, end, k)
                final = end
            except Exception:
                if error is None:
                    raise
            finally:
                self.cancel_event = event
        summary = 'Sweep %s · %d step%s%s%s' % (w.name, len(rows), '' if len(rows) == 1 else 's',
                                                ' · stopped' if isinstance(error, OperationCancelled) else '',
                                                ' · left at %d' % final if final is not None else '')
        if rows and readback is not None:
            lo, hi = min(rows, key=lambda row: row[2]), max(rows, key=lambda row: row[2])
            summary += ' · %s min %s at %d, max %s at %d' % (readback.name, readback.fmt(lo[2]), lo[1],
                                                           readback.fmt(hi[2]), hi[1])
        self.say(summary, True)
        self.emit('values')
        if error is not None:
            raise error
        return rows

    def _set_now(self, w, raw, k):
        """Put raw into w on chip k and write its changed registers at once (sweep steps)."""
        auto = self.auto
        try:
            self.auto = False
            for i, mask in self.var_masks(w).items():
                if self.reg(i).ro:
                    continue
                v = 0
                for n, (a, b) in enumerate(w.bits):
                    if self.profile.index(a) == i and (raw >> n) & 1:
                        v |= 1 << b
                self._edit(k, i, v, mask)
            for i in self.var_masks(w):
                if self.pending(k, i):
                    self.write_reg(k, i)
        finally:
            self.auto = auto

    @staticmethod
    def _write_sweep_log(path, w, readback, rows):
        lines = ['seconds,%s%s' % (w.name, ',' + readback.name if readback is not None else '')]
        for t, v, r in rows:
            lines.append('%s,%d%s' % (t, v, '' if readback is None else ',' + readback.fmt(r)))
        folder = os.path.dirname(os.path.abspath(path))
        os.makedirs(folder, exist_ok=True)
        with open(path, 'w', encoding='utf-8', newline='') as f:
            f.write('\n'.join(lines) + '\n')

    # -- lookup tables: one row sets several variables (phase tables, LUTs)
    def lookup_targets(self, n):
        """[(column index, variable)] of lookup n; raises ValueError for a target that is gone."""
        lu = self.profile.lookups[n]
        out = []
        for c, col in enumerate(lu.columns):
            t = lu.targets.get(col, '').strip()
            if not t:
                continue
            w = self.resolve_name(t)
            if w is None:
                raise ValueError('%s: column %s goes to %s, which this profile does not have.' % (lu.name, col, t))
            out.append((c, w))
        return out

    def apply_lookup_row(self, n, r):
        """Set every mapped column of row r into its variable (all or nothing)."""
        lu = self.profile.lookups[n]
        try:
            targets = self.lookup_targets(n)
        except ValueError as e:
            return self._fail(str(e))
        if not targets:
            return self._fail('%s maps no column to a variable · use Targets….' % lu.name)
        pairs = []
        for c, w in targets:
            cell = lu.rows[r][c]
            if not isinstance(cell, int) or not 0 <= cell <= w.full:
                return self._fail('%s row %d: %s = %s does not fit %s (0–%d).' % (
                    lu.name, r + 1, lu.columns[c], cell, w.name, w.full))
            if self.var_ro(w):
                return self._fail('%s is read-only.' % w.name)
            pairs.append((w, cell))
        key = ', '.join('%s %s' % (col, lu.rows[r][c]) for c, col in enumerate(lu.columns) if col not in lu.targets)
        self._put_vars(pairs, '%s %s ·' % (lu.name, key or 'row %d' % (r + 1)))
        return None

    def lookup_nearest(self, n, column, value):
        """Index of the row whose column is closest to value (exact match first)."""
        lu = self.profile.lookups[n]
        c = lu.columns.index(column)
        best = None
        for r, row in enumerate(lu.rows):
            cell = row[c]
            if isinstance(cell, (int, float)):
                d = abs(cell - value)
                if best is None or d < best[0]:
                    best = (d, r)
        return None if best is None else best[1]

    def lookup_current(self, n):
        """Index of the row matching the current values of every mapped variable, or None."""
        try:
            targets = self.lookup_targets(n)
        except ValueError:
            return None
        if not targets or not all(self.watch_known(w) for _c, w in targets):
            return None
        now = [self.watch_raw(w) for _c, w in targets]
        for r, row in enumerate(self.profile.lookups[n].rows):
            if [row[c] for c, _w in targets] == now:
                return r
        return None

    def save_lookup(self, name, columns, rows, targets, n=None):
        """Add (n None) or replace lookup n; targets {column: variable name or bit range}."""
        targets = {c: t.strip() for c, t in targets.items() if t and t.strip()}
        lu = Lookup(name.strip(), list(columns), [list(r) for r in rows], targets)
        if not lu.name:
            return self._fail('The table needs a name.')
        bad = [t for t in targets.values() if self.resolve_name(t) is None]
        if bad:
            return self._fail('Unknown variable: %s' % ', '.join(bad))
        try:
            validate_profile(Profile('check', self.profile.protocol, self.profile.chips, self.profile.registers,
                                     lookups=[lu]))
        except ValueError as e:
            return self._fail(str(e))
        if n is None:
            lu.name = self._unique(lu.name, {x.name for x in self.profile.lookups})
            self.profile.lookups.append(lu)
            n = len(self.profile.lookups) - 1
        else:
            self.profile.lookups[n] = lu
        self.dirty = True
        self.pick = None
        self.sel = ('lookup', n)
        self.say('Lookup table %s · %d rows · %d column%s mapped' % (lu.name, len(lu.rows), len(targets),
                                                                    '' if len(targets) == 1 else 's'))
        self.emit('lookups', 'select', 'pick')
        return None

    def delete_lookup(self, n):
        name = self.profile.lookups.pop(n).name
        self.dirty = True
        self.sel = ('reg', 0)
        self.say('Deleted lookup table %s' % name)
        self.emit('lookups', 'select')


def save_values(session, path):
    data = OrderedDict([('format', 'spi-values/2'), ('profile', session.profile.name),
                        ('saved', time.strftime('%Y-%m-%d %H:%M:%S')), ('chips', session.values_dict())])
    _save_json(data, path)


def load_values(path):
    with open(path, 'r', encoding='utf-8') as f:
        data = json.load(f)
    if data.get('format', 'spi-values/1') not in ('spi-values/1', 'spi-values/2'):
        raise ValueError('Not a SPI values file.')
    return {label: {int(a): v for a, v in regs.items() if v is not None}
            for label, regs in data.get('chips', {}).items()}
