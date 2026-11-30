"""Layout editing, find, copy and paste in spi_model (no Qt; links are simulated)."""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import spi_model as m                   # noqa: E402
from spi_links import LinkSet           # noqa: E402


def session(chips=('SS0',)):
    links = LinkSet(simulate=True)
    s = m.Session(links)
    s.load(m.Profile('t', chips=[m.Chip(c, 'ni', n) for n, c in enumerate(chips)],
                     registers=[m.Register(1, 5),
                                m.Register(2, 8, fields=[m.Field('KP<3:0>', 0, 4), m.Field('EN', 4)]),
                                m.Register(3, 5)],
                     watches=[m.Watch('mix', [(1, 0), (3, 1)])],
                     groups=[m.RegisterGroup('g', [1, 3])]))
    links.get('ni').connect()
    return s


def watch(s, name):
    return next(w for w in s.profile.watches if w.name == name)


class LayoutEditing(unittest.TestCase):
    def test_add_keeps_values_and_address_order(self):
        s = session()
        s.read_all()
        before = list(s.chipv[0])
        self.assertIsNone(s.add_register(after=0))         # A2 and A3 are taken: A4
        self.assertEqual([(r.addr, r.width) for r in s.profile.registers], [(1, 5), (2, 8), (3, 5), (4, 5)])
        self.assertEqual(s.sel, ('reg', 3))
        self.assertEqual(s.chipv[0][:3], before)
        self.assertIsNone(s.chipv[0][3])
        self.assertTrue(s.dirty)
        s.load(s.profile)
        self.assertFalse(s.dirty)

    def test_moved_register_keeps_values_watches_and_groups(self):
        s = session()
        s.read_all()
        v = s.chipv[0][2]
        self.assertIsNone(s.set_register(2, addr=10, name='bias'))
        self.assertEqual(s.profile.registers[2].addr, 10)
        self.assertEqual(s.profile.registers[2].name, 'bias')
        self.assertEqual(s.chipv[0][2], v)
        self.assertIn((10, 1), watch(s, 'mix').bits)
        self.assertEqual(s.profile.groups[0].addresses, [1, 10])
        self.assertIn('already exists', s.set_register(2, addr=1))

    def test_width_and_fields_are_checked(self):
        s = session()
        self.assertIn('Field EN', s.set_register(1, width=4))
        self.assertIn('watch', s.set_register(2, width=1))
        self.assertIsNone(s.set_fields(1, [('KP<4:0>', 0, 5, 0, None), ('DAC', 5, 3, 0.0, 1.2)]))
        reg = s.profile.registers[1]
        self.assertEqual([f.name for f in reg.fields], ['KP<4:0>', 'DAC'])
        self.assertEqual(reg.fields[1].vmax, 1.2)
        self.assertIsNotNone(s.set_fields(1, [('X', 6, 4, 0, None)]))      # past bit 7: nothing changes
        self.assertEqual(len(s.profile.registers[1].fields), 2)
        self.assertIn('name', s.set_fields(1, [('', 0, 1, 0, None)]))
        self.assertIsNone(s.set_register(0, width=13, ro=True))
        self.assertTrue(s.profile.registers[0].ro)

    def test_delete_removes_watches_and_group_members(self):
        s = session()
        self.assertEqual(s.layout_refs([2]), (['mix'], ['g']))
        self.assertIsNone(s.delete_registers([2]))
        self.assertEqual([r.addr for r in s.profile.registers], [1, 2])
        self.assertNotIn('mix', [w.name for w in s.profile.watches])
        self.assertEqual(s.profile.groups[0].addresses, [1])
        self.assertEqual(s.sel, ('reg', 1))
        self.assertIsNotNone(s.delete_registers([0, 1]))   # the last register stays

    def test_bulk_add(self):
        s = session()
        self.assertIsNone(s.add_registers('A3-A6', 13, ro=True))
        self.assertEqual([r.addr for r in s.profile.registers], [1, 2, 3, 4, 5, 6])
        self.assertEqual((s.profile.registers[2].width, s.profile.registers[3].width), (5, 13))
        self.assertTrue(s.profile.registers[3].ro)
        self.assertIn('already exist', s.add_registers('A1-A2', 5))
        self.assertIsNotNone(s.add_registers('A1-', 5))

    def test_chips_and_protocol(self):
        s = session(chips=('SS0', 'SS1'))
        s.read_all()
        second = list(s.chipv[1])
        self.assertIsNone(s.set_profile_info('renamed', m.CLASSIC, [('TX', 'ni', 0, None), ('RX', 'ni', 1, None),
                                                                     ('NEW', 'pico:#3', 2, None)], [0, 1, None]))
        self.assertEqual(s.profile.name, 'renamed')
        self.assertEqual(s.chipv[1], second)                # values follow the renamed chip
        self.assertEqual(s.chipv[2], [None] * 3)
        self.assertIsNotNone(s.links.get('pico:#3'))
        self.assertIsNone(s.set_profile_info('renamed', m.CA, [('TX', 'ni', 0, 5)], [0]))
        self.assertEqual(s.profile.chips[0].caddr, 5)
        self.assertEqual(s.chipv[0], [None] * 3)            # another protocol: old values mean nothing
        self.assertIsNotNone(s.set_profile_info('x', m.CLASSIC, [('A', 'ni', 0, None), ('A', 'ni', 1, None)], [0, None]))
        self.assertEqual(s.profile.name, 'renamed')


class SelectionAndFill(unittest.TestCase):
    def test_several_registers_change_together(self):
        s = session()
        s.read_all()
        s.select_regs([2, 0, 2])
        self.assertEqual((s.sel, s.multi, s.selected_regs()), (('regs', 0), [0, 2], [0, 2]))
        self.assertIsNone(s.set_many([0, 2], '0x3'))
        self.assertEqual((s.val[0][0], s.val[0][2]), (3, 3))
        self.assertIn('A1', s.set_many([0, 2], '40'))               # 40 needs 6 bits: nothing changes
        self.assertEqual(s.copy_text(), '3\n3')
        self.assertIsNone(s.paste_values('5\n6'))
        self.assertEqual((s.val[0][0], s.val[0][2]), (5, 6))
        s.write_selection()
        self.assertEqual((s.chipv[0][0], s.chipv[0][2]), (5, 6))
        self.assertIn('2 selected', s.status)
        self.assertIsNone(s.set_registers([0, 2], width=8, ro=True))
        regs = s.profile.registers
        self.assertEqual([(regs[0].width, regs[0].ro), (regs[2].width, regs[2].ro)], [(8, True), (8, True)])
        self.assertEqual(s.multi, [0, 2])                           # the selection stays
        self.assertIn('A2: field', s.set_registers([1, 2], width=3))
        s.select_regs([1])
        self.assertEqual((s.sel, s.multi), (('reg', 1), []))

    def test_background_colour_is_kept_in_the_profile(self):
        s = session()
        self.assertIsNone(s.set_color([0, 2], '#BCD3F2'))
        self.assertTrue(s.dirty)
        restored = m.profile_from_dict(m.profile_to_dict(s.profile))
        self.assertEqual([r.color for r in restored.registers], ['#BCD3F2', '', '#BCD3F2'])
        self.assertIsNotNone(s.set_color([0], 'blue'))
        self.assertIsNone(s.set_register(0, addr=9))                # the colour moves with the register
        self.assertEqual(s.profile.registers[2].color, '#BCD3F2')
        self.assertIsNone(s.set_color([2], ''))
        self.assertEqual(s.profile.registers[2].color, '')

    def test_fill_down(self):
        s = session()
        s.add_registers('A4-A5', 5)
        s.set_value(0, 6)
        s.profile.registers[2].ro = True
        self.assertIsNone(s.fill_down(0, 4))                        # A2, A4; A3 is read-only
        self.assertEqual([s.val[0][i] for i in range(5)], [6, 6, None, 6, None])
        s.set_value(1, 200)
        self.assertIn('does not fit', s.fill_down(1, 5))            # 200 > 5 bits: nothing changes
        self.assertIn('no value', s.fill_down(4, 5).lower())


class FindCopyPaste(unittest.TestCase):
    def test_find_by_address_name_and_watch(self):
        s = session()
        self.assertEqual(s.find('A3'), [('reg', 2)])
        self.assertEqual(s.find('kp')[0], ('reg', 1))
        self.assertIn(('watch', s.profile.watches.index(watch(s, 'mix'))), s.find('mix'))
        self.assertEqual(s.find('A2 · KP'), [('reg', 1)])          # a completer entry
        self.assertEqual(s.find('Watch: mix'), s.find('mix'))
        self.assertEqual(s.find('  '), [])
        self.assertIn('Watch: mix', s.find_entries())

    def test_paste_runs_down_skipping_read_only(self):
        s = session()
        s.read_all()
        s.profile.registers[1].ro = True
        s.select_reg(0)
        self.assertIsNone(s.paste_values('7\r\n9\r\n'))
        self.assertEqual((s.val[0][0], s.val[0][2]), (7, 9))
        self.assertTrue(s.pending(0, 0))
        self.assertIn('only 2', s.paste_values('1\n2\n3'))
        self.assertIn('A1', s.paste_values('99\n1'))                # too large: nothing changes
        self.assertEqual((s.val[0][0], s.val[0][2]), (7, 9))
        self.assertIsNone(s.paste_values('\n4'))                    # a blank line skips a register
        self.assertEqual((s.val[0][0], s.val[0][2]), (7, 4))
        self.assertEqual(s.copy_text(), '7')
        s.select_group(0)
        self.assertEqual(s.copy_text(), '7\n4')
        s.set_auto(True)
        self.assertIsNone(s.paste_values('1\t2'))                   # an Excel row
        self.assertEqual((s.chipv[0][0], s.chipv[0][2]), (1, 2))    # auto-write sends them

    def test_paste_into_watch(self):
        s = session()
        s.select_watch(s.profile.watches.index(watch(s, 'mix')))
        self.assertIsNone(s.paste_values('3'))
        self.assertEqual(s.watch_raw(watch(s, 'mix')), 3)
        self.assertIn('one value', s.paste_values('1\n2'))


if __name__ == '__main__':
    unittest.main()
