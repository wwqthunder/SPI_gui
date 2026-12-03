"""Variables, bit groups, presets, settings files, stepping, sweeps, write checks and lookup
tables in spi_model (no Qt; links are simulated)."""
import json
import os
import sys
import tempfile
import threading
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import spi_model as m                   # noqa: E402
from spi_links import LinkSet           # noqa: E402

PROFILE = {
    'name': 'vars',
    'chips': [{'label': 'SS0', 'link': 'ni', 'ss': 0}],
    'registers': [
        {'addr': 1, 'width': 5},
        {'addr': 2, 'width': 8, 'fields': [{'name': 'KP<3:0>', 'lo': 0, 'width': 4}, {'name': 'EN', 'lo': 4}]},
        {'addr': 3, 'width': 5},
        {'addr': 4, 'width': 5, 'ro': True},
        {'addr': 10, 'width': 5, 'fields': [{'name': 'FCW<0:4>', 'lo': 0, 'width': 5}]},
        {'addr': 11, 'width': 5, 'fields': [{'name': 'FCW<9:5>', 'lo': 0, 'width': 5}]}],
    'watches': [{'name': 'mix', 'range': 'A3[1], A1[0]'}]}


def session(chips=1, profile=None):
    d = json.loads(json.dumps(profile or PROFILE))
    d['chips'] = [{'label': 'SS%d' % k, 'link': 'ni', 'ss': k} for k in range(chips)]
    links = LinkSet(simulate=True)
    s = m.Session(links)
    s.load(m.profile_from_dict(d))
    links.get('ni').connect()
    return s, links.get('ni').backend


def var(s, name):
    return next(w for w in s.variables() if w.name == name)


def mem(sim, addr, ss=0):
    return sim.mem.get((ss, None, addr))


class Variables(unittest.TestCase):
    def test_watches_join_and_fields_split(self):
        s, _sim = session()
        names = [w.name for w in s.variables()]
        self.assertEqual(names, ['A1', 'mix', 'EN', 'KP<3:0>', 'A3', 'A4', 'FCW'])     # by top bit
        self.assertEqual(var(s, 'A1').bits, [(1, 1), (1, 2), (1, 3), (1, 4)])     # bit 0 belongs to mix
        self.assertEqual(var(s, 'FCW').width, 10)
        self.assertIs(var(s, 'FCW'), s.profile.watches[s.watch_index(var(s, 'FCW'))])
        self.assertIsNone(s.watch_index(var(s, 'EN')))

    def test_setting_a_field_variable_changes_only_its_bits(self):
        s, sim = session()
        s.read_all()
        before = s.val[0][1]
        kp = var(s, 'KP<3:0>')
        self.assertTrue(s.var_pending(kp) is False)
        self.assertIsNone(s.type_var(kp, '9'))
        self.assertEqual(s.val[0][1] & 0xF, 9)
        self.assertEqual(s.val[0][1] & ~0xF, before & ~0xF)
        self.assertTrue(s.var_pending(kp))
        self.assertFalse(s.var_pending(var(s, 'EN')))
        s.write_var(kp)
        self.assertEqual(mem(sim, 2) & 0xF, 9)
        self.assertIn('Out of range', s.type_var(kp, '16'))

    def test_bus_across_registers(self):
        s, sim = session()
        fcw = var(s, 'FCW')
        s.set_var(fcw, 0x3FF)
        s.write_all()
        self.assertEqual((mem(sim, 10), mem(sim, 11)), (31, 31))
        s.set_var(fcw, 0b10000_00001)
        s.write_all()
        self.assertEqual((mem(sim, 10), mem(sim, 11)), (1, 16))

    def test_resolve_names(self):
        s, _sim = session()
        self.assertEqual(s.resolve_name('fcw').name, 'FCW')
        self.assertEqual(s.resolve_name('FCW<9:5>').bits, [(11, b) for b in range(5)])   # a field inside a watch
        self.assertEqual(s.resolve_name('FCW<0:4>').bits, [(10, b) for b in range(5)])
        self.assertEqual(s.resolve_name('A2[0:3]').bits, [(2, 3), (2, 2), (2, 1), (2, 0)])   # bit 0 on top
        self.assertEqual(s.resolve_name('A2[4:3]').bits, [(2, 3), (2, 4)])
        self.assertEqual(s.resolve_name('A1').width, 5)
        self.assertIsNone(s.resolve_name('A2[9]'))
        self.assertIsNone(s.resolve_name('nothing'))

    def test_variable_selection(self):
        s, _sim = session()
        s.select_var(var(s, 'EN'))
        self.assertEqual(s.sel, ('var', 0))
        self.assertEqual(s.selected_regs(), [1])
        self.assertEqual(s.selected_bits(), [(1, 0b10000)])
        s.select_var(var(s, 'FCW'))
        self.assertEqual(s.sel[0], 'watch')
        s.select_vars([var(s, 'EN'), var(s, 'A3')])
        self.assertEqual(s.sel, ('vars', 0))
        self.assertEqual(s.selected_regs(), [1, 2])

    def test_watch_range_can_be_typed(self):
        s, _sim = session()
        wi = next(n for n, w in enumerate(s.profile.watches) if w.name == 'mix')
        self.assertIsNone(s.set_watch_range(wi, 'A3[2:1], A1[0]'))
        self.assertEqual(s.profile.watches[wi].bits, [(1, 0), (3, 1), (3, 2)])
        self.assertTrue(s.dirty)
        self.assertIn('missing bit', s.set_watch_range(wi, 'A3[7]'))


class SplitAndJoin(unittest.TestCase):
    def test_split_names(self):
        self.assertEqual(m.split_name('0,FLL_INV,PLL_INV,DSM_DELAY_SEL,DEFAULT_DSM_DELAY<0>', 5),
                         [(None, 1), ('FLL_INV', 1), ('PLL_INV', 1), ('DSM_DELAY_SEL', 1), ('DEFAULT_DSM_DELAY<0>', 1)])
        self.assertEqual(m.split_name('FLL_FB_SEL addr_com_c<0:3>', 5), [('FLL_FB_SEL', 1), ('addr_com_c<0:3>', 4)])
        self.assertEqual(m.split_name('big__addr_com_c<1:3>,COM_write_c, COM_LUT_enable,', 5),
                         [('big__addr_com_c<1:3>', 3), ('COM_write_c', 1), ('COM_LUT_enable', 1)])
        self.assertEqual(m.split_name('MODE [2:0], EN', 4), [('MODE[2:0]', 3), ('EN', 1)])
        self.assertEqual(m.split_name('dtc_n_readout<9>,big_addr_clk', 10),          # from the top
                         [('dtc_n_readout<9>', 1), ('big_addr_clk', 1), (None, 8)])
        self.assertEqual(m.split_name('COM<4:9>', 10), [('COM<4:9>', 6), (None, 4)])
        self.assertIsNone(m.split_name('Bias current', 8))                         # plain words: a title
        self.assertIsNone(m.split_name('DTC_F<2>', 10))                            # an array element, not a bit
        self.assertIsNone(m.split_name('A<3:0> B', 4))                             # overflows
        self.assertIsNone(m.split_name('COM<4:9>', 10, exact=True))
        self.assertIsNone(m.split_name('FLL_KP<3:0>', 4))                          # one name: nothing to split
        self.assertIsNone(m.split_name('gain (dB), x', 2))

    def test_fields_split_and_buses_join_across_registers(self):
        d = {'name': 'split', 'chips': [{'label': 'SS0'}], 'registers': [
            {'addr': 1, 'width': 5, 'fields': [{'name': 'EN FCW[1:0] -,LOCK', 'lo': 0, 'width': 5}]},
            {'addr': 2, 'width': 5, 'fields': [{'name': 'FCW[6:2]', 'lo': 0, 'width': 5}]},
            {'addr': 3, 'width': 4, 'name': 'A, B, C, D'},
            {'addr': 4, 'width': 5, 'fields': [{'name': 'DLY<0～4>', 'lo': 0, 'width': 5}]},
            {'addr': 5, 'width': 2, 'fields': [{'name': 'DLY<5:6>', 'lo': 0, 'width': 2}]}]}
        s, _sim = session(profile=d)
        names = [(w.name, w.range_text()) for w in s.variables()]
        self.assertEqual(names, [('EN', 'A1[4]'), ('FCW', 'A2[4:0], A1[3:2]'), ('LOCK', 'A1[0]'),
                                 ('A', 'A3[3]'), ('B', 'A3[2]'), ('C', 'A3[1]'), ('D', 'A3[0]'),
                                 ('DLY', 'A5[1:0], A4[4:0]')])                 # '-' marks an unused bit
        self.assertEqual(s.profile.registers[0].bit_name(3), 'FCW<1>')
        self.assertEqual(s.resolve_name('lock').bits, [(1, 0)])
        s.set_var(s.resolve_name('FCW'), 0b1000001)
        self.assertEqual((s.val[0][0] >> 2 & 3, s.val[0][1]), (0b01, 0b10000))

    @unittest.skipUnless(os.path.isdir(os.path.join(ROOT, 'tests', 'fixtures')), 'lab tables are kept out of the repository')
    def test_old_table_names(self):
        import FileIO
        data, _sc = FileIO.load(os.path.join(ROOT, 'tests', 'fixtures', '1020.csv'))
        p, _v = m.profile_from_table(data.to_dict('records'), '1020')
        s = m.Session(LinkSet(simulate=True))
        s.load(p)
        found = {w.name: w.range_text() for w in s.variables()}
        self.assertEqual(found['addr_com_c'], 'A11[4:1], A10[3:0]')
        self.assertEqual(found['SIN_readout'], 'A112[9:7], A111[6:0]')           # SIN_ / sin_: one bus
        self.assertEqual(found['COM_DSM_DELAY'], 'A3[0], A2[4:0]')               # <0～4>
        self.assertEqual(found['LMS_MU<3:0>'], 'A37[4:1]')                      # written LMS_MU<0:3>
        self.assertEqual(found['COM_read0'], 'A116[9:4], A115[2:0]')             # <1:3> + <4:9> from the top
        self.assertEqual(found['COM_read<6:0>'], 'A115[9:3]')
        self.assertEqual(found['div_ratio_spi'], 'A30[2:0], A29[4:0], A28[4:3]')
        self.assertEqual(found['big__addr_com_c'], 'A12[4:2], A11[0]')          # big_addr_com_c<0>: a typo
        self.assertEqual((found['FLL_INV'], found['PLL_INV'], found['DSM_DELAY_SEL']), ('A8[3]', 'A8[2]', 'A8[1]'))
        self.assertEqual(found['dtc_n_readout'], 'A114[9], A113[8:0]')          # A114 lists 2 names in 10 bits
        self.assertEqual(found['big_addr_clk'], 'A114[8]')

    def test_manual_join_reverse_rename_and_split(self):
        s, _sim = session()
        en, a3 = var(s, 'EN'), var(s, 'A3')
        self.assertIn('two or more', s.join_vars([en]))
        self.assertIsNone(s.join_vars([en, a3], ''))
        w = s.profile.watches[-1]
        self.assertEqual(w.bits, a3.bits + en.bits)                  # the first given is most significant
        self.assertEqual(s.sel, ('watch', len(s.profile.watches) - 1))
        self.assertTrue(w.name.startswith('var_'))
        self.assertNotIn('EN', [v.name for v in s.variables()])      # its parts became the joined one
        wi = len(s.profile.watches) - 1
        s.reverse_watch(wi)
        self.assertEqual(s.profile.watches[wi].bits, list(reversed(a3.bits + en.bits)))
        self.assertIsNone(s.rename_watch(wi, 'CTRL'))
        self.assertIn('Another', s.rename_watch(wi, 'mix'))
        fcw = next(n for n, x in enumerate(s.profile.watches) if x.name == 'FCW')
        s.rename_watch(fcw, 'FREQ')                                  # an auto-joined one, renamed: kept as is
        p = m.profile_from_dict(json.loads(json.dumps(m.profile_to_dict(s.profile))))
        self.assertEqual([w.name for w in p.watches], ['FREQ', 'mix', 'CTRL'])     # in their order
        s.delete_watch(next(n for n, x in enumerate(s.profile.watches) if x.name == 'CTRL'))
        self.assertIn('EN', [v.name for v in s.variables()])         # split back into its parts

    def test_names_most_significant_first_and_reversing_any_variable(self):
        d = {'name': 'dir', 'chips': [{'label': 'SS0'}], 'registers': [
            {'addr': 1, 'width': 5, 'fields': [{'name': 'LMS<0:3>', 'lo': 1, 'width': 4}, {'name': 'EN', 'lo': 0}]},
            {'addr': 2, 'width': 4, 'fields': [{'name': 'KP<3:0>', 'lo': 0, 'width': 4}]},
            {'addr': 3, 'width': 5, 'fields': [{'name': 'RD<1:3>', 'lo': 2, 'width': 3}, {'name': 'X', 'lo': 0}]},
            {'addr': 4, 'width': 10, 'name': 'RD<4:6>'}]}
        s, sim = session(profile=d)
        lms = var(s, 'LMS<3:0>')                                         # shown most significant first
        self.assertEqual(lms.bits, [(1, 1), (1, 2), (1, 3), (1, 4)])     # LMS<0> is the lowest bit
        self.assertEqual(s.profile.registers[0].bit_name(4), 'LMS<3>')
        self.assertEqual(s.resolve_name('LMS<0:3>').bits, lms.bits)       # the written name still works
        rd = var(s, 'RD')                                                 # from index 1; A4 from the top
        self.assertEqual(rd.range_text(), 'A4[9:7], A3[4:2]')
        # By hand, either way round: a field becomes a variable of its own, and back again.
        kp = var(s, 'KP<3:0>')
        self.assertIsNone(s.reverse_var(kp))
        self.assertEqual(var(s, 'KP<3:0>').bits, list(reversed(kp.bits)))
        self.assertEqual(s.sel, ('watch', len(s.profile.watches) - 1))
        self.assertTrue(s.dirty)
        p = m.profile_from_dict(json.loads(json.dumps(m.profile_to_dict(s.profile))))
        self.assertEqual([(w.name, w.range_text()) for w in p.watches if w.src == 'picked'], [('KP<3:0>', 'A2[0:3]')])
        self.assertIsNone(s.reverse_var(var(s, 'KP<3:0>')))
        self.assertNotIn('KP<3:0>', [w.name for w in s.profile.watches])  # the field reads this way itself
        self.assertEqual(var(s, 'KP<3:0>').bits, kp.bits)
        self.assertEqual(s.sel, ('var', 0))
        self.assertIn('one bit', s.reverse_var(var(s, 'EN')))


class RegisterList(unittest.TestCase):
    TEXT = """# address  width  [ro]  names (most significant first)  [= value]
protocol classic
chips SS0 SS1
1    5   0 FLL_INV PLL_INV DSM_SEL DLY<0>
A2   5   DLY<1:5>
3    10  VB3_I = 0x200
0x10 5   ro ADC<0:4>
20-22 5
"""

    def test_simplest_register_list(self):
        p, values = m.profile_from_map(self.TEXT, 'fw')
        self.assertEqual([(r.addr, r.width, r.ro) for r in p.registers],
                         [(1, 5, False), (2, 5, False), (3, 10, False), (16, 5, True), (20, 5, False),
                          (21, 5, False), (22, 5, False)])
        self.assertEqual([c.label for c in p.chips], ['SS0', 'SS1'])
        self.assertEqual(values['SS1'], {1: 0, 2: 0, 3: 512, 20: 0, 21: 0, 22: 0})     # all 0 unless given
        s = m.Session(LinkSet(simulate=True))
        s.load(p, values)
        names = {w.name: w.range_text() for w in s.variables()}
        self.assertEqual(names['DLY'], 'A2[4:0], A1[0]')                 # joined across the two lines
        self.assertEqual(names['FLL_INV'], 'A1[3]')
        self.assertEqual(s.pending_count(), 12)                          # ready to write: 6 registers x 2 chips

    def test_mistakes_are_reported_with_the_line(self):
        for text, msg in (('12', 'Line 1'), ('1 5 A B C', 'Line 1'), ('protocol spi', 'Line 1'),
                          ('1 5\n1 5', 'Line 2: A1 is listed twice'), ('1 5 X = 99', 'does not fit'),
                          ('1-3 5 NAME', 'takes no names'), ('# nothing', 'No registers')):
            with self.assertRaises(ValueError) as e:
                m.profile_from_map(text, 'x')
            self.assertIn(msg, str(e.exception), text)
        p, _v = m.profile_from_map('4 4 FCW <3:0>', 'x')            # a space before the index is fine
        self.assertEqual(p.registers[0].fields[0].name, 'FCW <3:0>')


class BitGroups(unittest.TestCase):
    def test_parse_bits_and_names(self):
        s, _sim = session()
        g = s.parse_group('g', 'A1, A2[4], KP<3:0>, A3[4:0], A10-A11')
        self.assertEqual(g.addresses, [1, 2, 3, 10, 11])
        self.assertEqual(g.masks, {2: 0b11111})          # A3[4:0] is all of A3: whole register
        self.assertEqual(g.range_text(), 'A1, A2[4:0], A3, A10-A11')
        with self.assertRaises(ValueError):
            s.parse_group('g', 'A2[9]')
        with self.assertRaises(ValueError):
            s.parse_group('g', 'unknown_name')

    def test_all_ones_and_zeros_touch_only_group_bits(self):
        s, sim = session()
        s.read_all()
        s.save_group('flags', 'A2[4], A3')
        gi = len(s.profile.groups) - 1
        a2 = s.val[0][1]
        s.set_group_bits(gi, True)
        self.assertEqual(s.val[0][1], a2 | 0b10000)
        self.assertEqual(s.val[0][2], 31)
        s.set_group_bits(gi, False)
        self.assertEqual(s.val[0][1], a2 & ~0b10000)
        self.assertEqual(s.val[0][2], 0)

    def test_group_from_variable_selection_and_roundtrip(self):
        s, _sim = session()
        s.select_vars([var(s, 'EN'), var(s, 'A3')])
        self.assertIsNone(s.group_from_selection())
        g = s.profile.groups[-1]
        self.assertEqual((g.addresses, g.masks), ([2, 3], {2: 0b10000, 3: 0b11101}))
        p = m.profile_from_dict(json.loads(json.dumps(m.profile_to_dict(s.profile))))
        self.assertEqual((p.groups[-1].addresses, p.groups[-1].masks), ([2, 3], {2: 0b10000, 3: 0b11101}))

    def test_layout_changes_follow_group_bits(self):
        s, _sim = session()
        s.save_group('bits', 'A3[4:3], A1')
        self.assertIsNone(s.set_register(2, addr=5))         # A3 moves to A5
        g = next(g for g in s.profile.groups if g.name == 'bits')
        self.assertEqual((g.addresses, g.masks), ([5, 1], {5: 0b11000}))
        i5 = s.profile.index(5)
        self.assertIsNone(s.set_register(i5, width=3))      # its group bits are gone: dropped
        g = next(g for g in s.profile.groups if g.name == 'bits')
        self.assertEqual(g.addresses, [1])

    def test_old_shortcut_row_groups(self):
        rows = [{'Addr': 1, 'Pos': 0, 'Size': 13, 'RegSize': 13}, {'Addr': 2, 'Pos': 1, 'Size': 4, 'RegSize': 13},
                {'Addr': 2, 'Pos': 5, 'Size': 1, 'RegSize': 13}, {'Addr': 3, 'Pos': 0, 'Size': 13, 'RegSize': 13}]
        groups = m.groups_from_shortcuts(rows, [{'Name': 'Tx', 'Range': '1:2,4'}, {'Name': 'All', 'Range': 'All'},
                                                {'Name': 'w', 'Range': '1[0:3]'}, {'Name': 'en', 'Range': '3'}])
        self.assertEqual([(g.name, g.addresses, g.masks) for g in groups],
                         [('Tx', [1, 2, 3], {2: 0b1111}), ('en', [2], {2: 0b10000})])


class Presets(unittest.TestCase):
    def test_group_preset_switches_only_that_group(self):
        s, sim = session()
        s.read_all()
        s.save_group('ilo', 'A2[4], A3')
        gi = len(s.profile.groups) - 1
        s.set_group_bits(gi, True)
        self.assertIsNone(s.save_preset('on', gi))
        s.set_group_bits(gi, False)
        s.set_value(0, 7)                       # outside the group
        s.apply_preset(0)
        self.assertEqual(s.val[0][2], 31)
        self.assertEqual(s.val[0][1] & 0b10000, 0b10000)
        self.assertEqual(s.val[0][0], 7)
        self.assertEqual(s.profile.presets[0].scope, 'ilo')
        s.rename_group(gi, 'ILO')
        self.assertEqual(s.profile.presets[0].scope, 'ILO')

    def test_change_group_from_selection_and_preset_diff(self):
        s, _sim = session()
        s.read_all()
        s.save_group('g', 'A1')
        gi = 0
        self.assertIn('Select tiles', s.change_group(gi))              # the group itself is selected
        s.select_var(var(s, 'EN'))
        self.assertIsNone(s.change_group(gi, add=True))
        g = s.profile.groups[0]
        self.assertEqual((g.addresses, g.masks), ([1, 2], {2: 0b10000}))
        s.select_regs([0, 2])
        s.change_group(gi, add=False)                                  # A1 out, A3 was never in
        self.assertEqual(s.profile.groups[0].range_text(), 'A2[4]')
        s.select_reg(1)
        self.assertIn('needs at least one', s.change_group(gi, add=False))
        s.save_preset('p', gi)
        self.assertEqual(s.preset_diff(0), [])
        s.toggle_bit(1, 0)                                             # outside the group's bit: no difference
        self.assertEqual(s.preset_diff(0), [])
        s.toggle_bit(1, 4)
        self.assertEqual(s.preset_diff(0), [('SS0', 2)])
        s.update_preset(0)                                             # the array's values, saved into it
        self.assertEqual(s.preset_diff(0), [])
        s.apply_preset(0)
        self.assertEqual(s.preset_loaded, 0)
        other = s.fork_for_io()
        s.accept_io(other)
        self.assertEqual(s.preset_loaded, 0)
        s.delete_group(gi)                                             # its presets go with it
        self.assertEqual((s.profile.presets, s.preset_loaded), ([], None))

    def test_load_and_write_sends_every_register_of_the_preset(self):
        s, sim = session(chips=2)
        s.set_value(0, 5)
        s.set_value(2, 9, k=1)
        s.save_preset('p')
        s.discard()
        writes = []
        write = sim.write
        sim.write = lambda chip, reg, value, protocol: (writes.append((chip.label, reg.addr)), write(chip, reg, value, protocol))
        s.apply_preset(0, write=True)
        self.assertEqual(sorted(writes), [('SS0', 1), ('SS1', 3)])
        self.assertEqual((mem(sim, 1, 0), mem(sim, 3, 1)), (5, 9))
        self.assertEqual(s.pending_count(), 0)

    def test_presets_roundtrip_and_follow_renamed_chips(self):
        s, _sim = session()
        s.set_value(0, 1, mask=3)
        s.save_preset('partial')
        p = m.profile_from_dict(json.loads(json.dumps(m.profile_to_dict(s.profile))))
        self.assertEqual(p.presets[0].values, {'SS0': {1: (1, 3)}})
        self.assertIsNone(s.set_profile_info('vars', m.CLASSIC, [('TX', 'ni', 0, None)], [0]))
        self.assertEqual(list(s.profile.presets[0].values), ['TX'])
        fresh, _sim = session()
        self.assertIn('Nothing to keep', fresh.save_preset('x'))        # nothing read or set yet


class SettingsFiles(unittest.TestCase):
    def test_names_values_and_atomic_errors(self):
        s, _sim = session()
        self.assertIsNone(s.apply_settings('FCW, 0x155\nEN = 1\nA3[4:3] 2\n# comment\nKP<3:0>,\n'))
        self.assertEqual(s.watch_raw(var(s, 'FCW')), 0x155)
        self.assertEqual((s.val[0][1] >> 4) & 1, 1)
        self.assertEqual(s.val[0][2] >> 3, 2)
        before = [list(r) for r in s.val]
        err = s.apply_settings('EN, 0\nNOPE, 1\nKP<3:0>, 99\nA4, 1')
        self.assertIn('NOPE: unknown name', err)
        self.assertIn('KP<3:0>: Out of range', err)
        self.assertIn('A4: read-only', err)
        self.assertEqual(s.val, before)

    def test_binary_header_and_old_table_columns(self):
        s, _sim = session()
        self.assertIsNone(s.apply_settings('signal,bin\nKP<3:0>,1010\nEN,1\n'))
        self.assertEqual(s.val[0][1] & 0x1F, 0b11010)
        table = 'SS,Addr,Sel,Name,BinW,DecW\n0,2,0,KP<3:0>,,3\n0,2,0,EN,,\n'
        self.assertIsNone(s.apply_settings(table))
        self.assertEqual(s.val[0][1] & 0x1F, 0b10011)       # EN had no value: unchanged

    def test_export_reapplies(self):
        s, sim = session()
        s.read_all()
        text = s.settings_text()
        self.assertTrue(text.startswith('name,value\n'))
        self.assertIn('FCW,', text)
        self.assertNotIn('A4,', text)                       # read-only
        s.type_var(var(s, 'FCW'), '7')
        self.assertIsNone(s.apply_settings(text))
        s.write_all()
        self.assertEqual(s.pending_count(), 0)


class Stepping(unittest.TestCase):
    def test_step_stops_or_wraps(self):
        s, _sim = session()
        kp = var(s, 'KP<3:0>')
        self.assertIn('Read', s.step_var(kp, 1))
        s.set_var(kp, 14)
        s.set_step(kp, 4, False)
        self.assertTrue(s.dirty)
        s.step_var(kp, 1)
        self.assertEqual(s.watch_raw(kp), 15)
        s.set_step(kp, 4, True)
        s.step_var(kp, 1)
        self.assertEqual(s.watch_raw(kp), 3)
        s.step_var(kp, -1)
        self.assertEqual(s.watch_raw(kp), 15)
        p = m.profile_from_dict(json.loads(json.dumps(m.profile_to_dict(s.profile))))
        self.assertEqual(p.steps, {'KP<3:0>': (4, True)})


class Sweep(unittest.TestCase):
    def setup(self):
        s, sim = session()
        read = sim.read
        sim.read = lambda chip, reg, protocol: abs(sim.mem.get((0, None, 1), 0) - 7) if reg.addr == 4 else read(chip, reg, protocol)
        return s, sim

    def test_sweep_reads_back_and_goes_to_the_minimum(self):
        s, sim = self.setup()
        a1, adc = s.resolve_name('A1'), s.resolve_name('A4')
        with tempfile.TemporaryDirectory() as folder:
            log = os.path.join(folder, 'sub', 'sweep.csv')
            rows = s.sweep(a1, 0, 12, 3, 0, adc, 'min', log)
            self.assertEqual([(v, r) for _t, v, r in rows], [(0, 7), (3, 4), (6, 1), (9, 2), (12, 5)])
            with open(log) as f:
                lines = f.read().splitlines()
        self.assertEqual(lines[0], 'seconds,A1,A4')
        self.assertEqual(len(lines), 6)
        self.assertEqual(mem(sim, 1), 6)
        self.assertEqual(s.pending_count(), 0)

    def test_sweep_restores_and_stops_cleanly(self):
        s, sim = self.setup()
        a1 = s.resolve_name('A1')
        s.set_value(0, 20)
        s.write_all()
        s.cancel_event = threading.Event()
        written = []
        write = sim.write

        def counting(chip, reg, value, protocol):
            written.append(value)
            if len(written) == 3:
                s.cancel_event.set()            # Stop after transfer, during the third step
            write(chip, reg, value, protocol)
        sim.write = counting
        with self.assertRaises(m.OperationCancelled):
            s.sweep(a1, 31, 0, 1, 0, None, 'restore')
        self.assertEqual(written, [31, 30, 29, 20])          # the start value is written back
        self.assertEqual(mem(sim, 1), 20)

    def test_sweep_refuses_bad_input(self):
        s, _sim = self.setup()
        self.assertIn('read-only', s.sweep(s.resolve_name('A4'), 0, 3, 1))
        self.assertIn('0–31', s.sweep(s.resolve_name('A1'), 0, 40, 1))


class WriteCheck(unittest.TestCase):
    def test_read_back_once_shows_what_the_chip_holds(self):
        s, sim = session()
        s.verify = True
        calls = []
        write = sim.write

        def flaky(chip, reg, value, protocol):
            calls.append(value)
            write(chip, reg, value ^ 1 if reg.addr == 3 else value, protocol)
        sim.write = flaky
        s.set_value(0, 4)
        s.set_value(2, 4)
        s.write_all()                                       # no retry, no error
        self.assertEqual(calls, [4, 4])
        self.assertEqual((s.chipv[0][2], s.val[0][2]), (5, 5))     # the tile shows what came back
        self.assertEqual((s.chipv[0][0], s.val[0][0]), (4, 4))
        s.verify = False
        s.set_value(2, 6)
        s.write_all()
        self.assertEqual((s.chipv[0][2], s.val[0][2]), (6, 6))     # switch off: no read, the written value

    def test_nocheck_and_good_writes(self):
        s, sim = session()
        s.verify = True
        self.assertIsNone(s.set_register(2, nocheck=True))
        reads = []
        read = sim.read
        sim.read = lambda chip, reg, protocol: (reads.append(reg.addr), read(chip, reg, protocol))[1]
        s.set_value(0, 4)
        s.set_value(2, 4)
        s.write_all()
        self.assertEqual(reads, [1])            # whole values need no read first; A3 is never read back
        self.assertEqual(s.pending_count(), 0)
        self.assertTrue(m.profile_to_dict(s.profile)['registers'][2]['nocheck'])


class Lookups(unittest.TestCase):
    TABLE = 'deg,SW,FINE,gain\n-90,1,10,0.5\n0,2,20,0.7\n90,4,30,0.9\n'

    def test_table_rows_set_variables(self):
        s, sim = session()
        columns, rows = m.read_table_text(self.TABLE)
        self.assertEqual(rows[0], [-90, 1, 10, 0.5])
        self.assertIn('Unknown variable', s.save_lookup('phase', columns, rows, {'SW': 'nope'}))
        self.assertIsNone(s.save_lookup('phase', columns, rows, {'SW': 'KP<3:0>', 'FINE': 'A3'}))
        self.assertEqual(s.sel, ('lookup', 0))
        self.assertIsNone(s.lookup_current(0))
        self.assertEqual(s.lookup_nearest(0, 'deg', 80), 2)
        self.assertIsNone(s.apply_lookup_row(0, 1))
        self.assertEqual((s.val[0][1] & 0xF, s.val[0][2]), (2, 20))
        self.assertEqual(s.lookup_current(0), 1)
        p = m.profile_from_dict(json.loads(json.dumps(m.profile_to_dict(s.profile))))
        self.assertEqual((p.lookups[0].rows, p.lookups[0].targets), (rows, {'SW': 'KP<3:0>', 'FINE': 'A3'}))

    def test_values_that_do_not_fit_change_nothing(self):
        s, _sim = session()
        columns, rows = m.read_table_text('deg,SW\n0,99\n')
        s.save_lookup('bad', columns, rows, {'SW': 'KP<3:0>'})
        self.assertIn('does not fit', s.apply_lookup_row(0, 0))
        self.assertIsNone(s.val[0][1])
        with self.assertRaises(ValueError):
            m.read_table_text('a,a\n1,2\n')


if __name__ == '__main__':
    unittest.main()
