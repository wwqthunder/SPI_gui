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
from typing import List, Optional, Tuple

CLASSIC = 'classic'
CA = 'ca'


class OperationCancelled(Exception):
    """A user cancellation stops between transfers, never halfway through a frame."""

BUS_ONE = re.compile(r'^([A-Za-z_]\w*)<(\d+)(?::(\d+))?>$')      # FLL_KP<3> or FCW_IN<5:9>
BUS_ANY = re.compile(r'([A-Za-z_]\w*)<\d+(?::\d+)?>')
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

    @property
    def full(self):
        return (1 << self.width) - 1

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
        for f in self.fields:
            base = re.sub(r'<[^>]*>', '', f.name)
            if base not in seen:
                seen.append(base)
        return ' '.join(seen)

    def bit_name(self, bit):
        """FLL_en, div_ratio_spi<5>, V45 [7] or 'unused'."""
        f = self.field_at(bit)
        if f is None:
            return 'unused' if self.fields else ''
        if f.width == 1:
            return f.name
        m = BUS_ONE.match(f.name)
        if m and m.group(3) is not None and int(m.group(3)) - int(m.group(2)) == f.width - 1:
            return '%s<%d>' % (m.group(1), int(m.group(2)) + bit - f.lo)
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
        """Compact, most significant first: A30[2:0], A29[4:0].A28[4:3]"""
        msb = list(reversed(self.bits))
        int_n = len(msb) - self.frac
        runs = []
        for n, (a, b) in enumerate(msb):
            last = runs[-1] if runs else None
            if last and last['a'] == a and last['lo'] - 1 == b and n != int_n:
                last['lo'] = b
                last['end'] = n
            else:
                runs.append({'a': a, 'hi': b, 'lo': b, 'end': n})
        text = '.' if int_n == 0 and msb else ''
        for m, r in enumerate(runs):
            text += 'A%d[%d]' % (r['a'], r['hi']) if r['hi'] == r['lo'] else 'A%d[%d:%d]' % (r['a'], r['hi'], r['lo'])
            if m < len(runs) - 1:
                text += '.' if r['end'] == int_n - 1 else ', '
        return text


@dataclass
class RegisterGroup:
    """An ordered set of whole register addresses, independent of bit watches."""
    name: str
    addresses: List[int]

    def range_text(self):
        runs = []
        for a in self.addresses:
            if runs and a == runs[-1][1] + 1:
                runs[-1][1] = a
            else:
                runs.append([a, a])
        return ', '.join('A%d' % a if a == b else 'A%d-A%d' % (a, b) for a, b in runs)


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
    _idx: Optional[dict] = dc_field(default=None, repr=False, compare=False)

    def index(self, addr):
        if self._idx is None:
            self._idx = {r.addr: i for i, r in enumerate(self.registers)}
        return self._idx.get(addr, -1)

    def reindex(self):
        self._idx = None


# ---------------------------------------------------------------- helpers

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


def detect_watches(registers):
    """Buses from field names such as FLL_KP<0> or FCW_IN<5:9>.

    A name is trusted only when every index 0..n-1 is present, it spans more than one
    field, and it never shares a field with other signals.  Returns (watches, skipped).
    """
    found = OrderedDict()
    mixed = OrderedDict()
    for r in registers:
        for f in r.fields:
            m = BUS_ONE.match(f.name)
            lo = int(m.group(2)) if m else 0
            hi = (int(m.group(3)) if m.group(3) is not None else lo) if m else -1
            if m and hi - lo + 1 == f.width:
                key = m.group(1).lower()
                g = found.setdefault(key, {'name': m.group(1), 'bits': {}, 'fields': 0})
                for k in range(f.width):
                    g['bits'][lo + k] = (r.addr, f.lo + k)
                g['fields'] += 1
            else:
                for nm in BUS_ANY.findall(f.name):
                    mixed.setdefault(nm.lower(), nm)
    watches, skipped = [], []
    for key, g in found.items():
        idx = sorted(g['bits'])
        n = len(idx)
        complete = idx[0] == 0 and idx[-1] == n - 1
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
    return p


def validate_group(profile, group):
    if not group.name.strip() or not group.addresses or len(set(group.addresses)) != len(group.addresses):
        raise ValueError('A register group needs a name and unique register addresses.')
    missing = [a for a in group.addresses if profile.index(a) < 0]
    if missing:
        raise ValueError('These registers are not in the profile: %s' % ', '.join('A%d' % a for a in missing))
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
    groups = [RegisterGroup(g['name'], parse_register_range(g['range'])) for g in d.get('groups', [])]
    return validate_profile(Profile(name, protocol, chips, registers, watches, skipped, path, hidden, groups))


def profile_to_dict(p):
    regs = []
    for r in p.registers:
        e = OrderedDict([('addr', r.addr), ('width', r.width)])
        if r.name:
            e['name'] = r.name
        if r.ro:
            e['ro'] = True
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
    return OrderedDict([('format', 'spi-profile/1'), ('name', p.name), ('protocol', p.protocol),
                        ('chips', chips), ('registers', regs), ('watches', watches),
                        ('hidden_watches', list(p.hidden_watches)),
                        ('groups', [{'name': g.name, 'range': g.range_text()} for g in p.groups])])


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
        self.snapshots = []         # [{'name': str, 'values': {...}}]
        self.dirty = False          # the layout was edited since the profile was loaded or saved
        self.status = ''
        self._subs = []
        self.cancel_event = None
        self.links.subscribe(self._link_changed)

    def fork_for_io(self, cancel_event=None):
        other = Session(self.links.fork())
        other.profile = copy.deepcopy(self.profile)
        for name in ('val', 'chipv', 'touched'):
            setattr(other, name, [list(row) for row in getattr(self, name)])
        other.chip, other.sel, other.auto = self.chip, self.sel, self.auto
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
        self.snapshots = []
        self.dirty = False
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

    # -- selection
    def select_reg(self, i):
        if 0 <= i < len(self.profile.registers) and self.sel != ('reg', i):
            self.sel = ('reg', i)
            self.emit('select')

    def select_watch(self, wi):
        if 0 <= wi < len(self.profile.watches):
            self.sel = ('watch', wi)
            self.emit('select')

    def select_group(self, gi):
        if 0 <= gi < len(self.profile.groups):
            self.pick = None
            self.sel = ('group', gi)
            self.emit('select', 'pick')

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

    # -- whole-register groups
    def save_group(self, name, text, gi=None):
        group = validate_group(self.profile, RegisterGroup(name.strip(), parse_register_range(text)))
        if gi is None:
            gi = len(self.profile.groups)
            self.profile.groups.append(group)
        else:
            self.profile.groups[gi] = group
        self.pick = None
        self.sel = ('group', gi)
        self.emit('groups', 'select', 'pick')
        self.say('Saved register group %s · %d registers' % (group.name, len(group.addresses)))

    def delete_group(self, gi):
        self.profile.groups.pop(gi)
        self.sel = ('reg', 0)
        self.emit('groups', 'select')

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
        try:
            validate_profile(p)
        except ValueError as e:
            return self._fail(str(e))
        old, addr_map = self.profile, addr_map or {}
        if chip_map is None:
            labels = [c.label for c in old.chips]
            chip_map = [labels.index(c.label) if c.label in labels else None for c in p.chips]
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
        for g in p.groups:
            g.addresses = [a for a in g.addresses if a not in gone]
        p.groups = [g for g in p.groups if g.addresses]
        return self._relayout(p, select=after[0] if after else before[-1], status='Deleted %s' % ', '.join(
            'A%d' % a for a in sorted(gone)))

    def set_register(self, i, addr=None, width=None, name=None, ro=None):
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
        if kind == 'watch' and n < len(self.profile.watches):
            w = self.profile.watches[n]
            return w.fmt(self.watch_raw(w)) if self.watch_shown(w) else ''
        if kind == 'group' and n < len(self.profile.groups):
            idx = [self.profile.index(a) for a in self.profile.groups[n].addresses]
        else:
            idx = [n] if kind == 'reg' else []
        vals = [self.val[k][i] for i in idx]
        return '' if all(v is None for v in vals) else '\n'.join('' if v is None else str(v) for v in vals)

    def paste_values(self, text):
        """One value per line into the selection: the selected register and the ones after
        it, or a group's registers in order.  Read-only registers are skipped and blank lines
        leave a register unchanged.  Nothing changes if any value is invalid."""
        lines = [t.strip() for row in text.rstrip('\r\n').replace('\r\n', '\n').split('\n')
                 for t in row.split('\t')]      # rows from Excel arrive tab separated
        kind, n = self.sel
        if kind == 'watch':
            if len(lines) != 1:
                return self._fail('A watch takes one value.')
            return self.type_watch(n, lines[0])
        if kind == 'group':
            targets = [self.profile.index(a) for a in self.profile.groups[n].addresses]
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
        k, auto = self.chip, self.auto
        try:
            self.auto = False
            for i, v in parsed:
                self._edit(k, i, v, self.reg(i).full)
            sent = 0
            if auto and self.online(k):
                sent = sum(1 for i, _v in parsed if self.pending(k, i) and self.write_reg(k, i))
            self.say('Pasted %d value%s%s' % (len(parsed), '' if len(parsed) == 1 else 's',
                                              ' · %d written' % sent if sent else ''), True)
        finally:
            self.auto = auto
            self.emit('values')
        return None

    def read_group(self, gi, all_chips=False):
        self._group_io(gi, all_chips, write=False)

    def write_group(self, gi, all_chips=False):
        self._group_io(gi, all_chips, write=True)

    def _group_io(self, gi, all_chips, write):
        group = validate_group(self.profile, self.profile.groups[gi])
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
        a, b = self.profile.watches[wi].bits[bit]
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
        k = self.chip if k is None else k
        w = self.profile.watches[wi]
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
        w = self.profile.watches[wi]
        raw, err = parse_watch_value(text, w)
        if err:
            self.say('%s: %s' % (w.name, err))
            return err
        if raw is not None:
            self.set_watch(wi, raw)
        return None

    def read_watch(self, wi):
        k = self.chip
        if not self.online(k):
            return self.say(self._offline_msg(k))
        w = self.profile.watches[wi]
        try:
            for i in self.watch_regs(w):
                self.read_reg(k, i)
            self.say('R  %s  %s = %s' % (self.profile.chips[k].label, w.name, w.fmt(self.watch_raw(w))), True)
        finally:
            self.emit('values')

    def write_watch(self, wi):
        k = self.chip
        if not self.online(k):
            return self.say(self._offline_msg(k))
        w = self.profile.watches[wi]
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
        self.sel = ('reg', regs[0] if regs else 0)
        self.say('Deleted watch %s' % w.name)
        self.emit('watches', 'select', 'pick')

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
        self.sel = ('watch', idx)
        self.say('%s watch %s · %s' % ('Updated' if edit is not None else 'Added', w.name, w.range_text()))
        self.emit('watches', 'select', 'pick')
        return True

    # -- snapshots (replace the old preset files)
    def take_snapshot(self, name=None):
        snap = {'name': name or 'Snapshot %d · %s' % (len(self.snapshots) + 1, time.strftime('%H:%M')),
                'values': self.values_dict()}
        self.snapshots.append(snap)
        self.say('Saved %s' % snap['name'])
        self.emit('snapshots')
        return snap

    def restore_snapshot(self, n):
        snap = self.snapshots[n]
        self.apply_values(snap['values'])
        self.say('Restored %s as unsent changes' % snap['name'])
        self.emit('values')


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
