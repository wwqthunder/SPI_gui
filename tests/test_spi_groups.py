"""Address groups: inclusive bounds, persistence, target isolation and partial failures."""
import os
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import spi_model as m
from spi_links import LinkSet, LinkError


class RegisterGroups(unittest.TestCase):
    def setUp(self):
        self.s = m.Session(LinkSet(simulate=True))
        self.s.load(m.Profile('groups', chips=[m.Chip('SS0'), m.Chip('SS1', ss=1)],
                    registers=[m.Register(a, 5, ro=a == 3) for a in range(1, 7)]))
        self.s.links.get('ni').connect()
        self.backend = self.s.links.get('ni').backend

    def test_inclusive_ranges_preserve_order_and_deduplicate(self):
        addresses = m.parse_register_range('A5-A6, 2:4, a3，A1')
        self.assertEqual(addresses, [5, 6, 2, 3, 4, 1])
        text = m.RegisterGroup('g', addresses).range_text()
        self.assertEqual(m.parse_register_range(text), addresses)
        for invalid in ('', '1,', '-1', 'A512', 'A9-A2', '1:2:6', 'A1[0]'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                m.parse_register_range(invalid)

    def test_profile_roundtrip_and_invalid_edit_is_atomic(self):
        s = self.s
        s.save_group('PLL', 'A2-A4, A6')
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'profile.json')
            m.save_profile(s.profile, path)
            restored = m.load_profile(path)
        self.assertEqual(restored.groups, [m.RegisterGroup('PLL', [2, 3, 4, 6])])
        before = s.profile.groups[0]
        for name, text in (('bad', 'A1-A7'), ('', 'A1')):
            with self.assertRaises(ValueError):
                s.save_group(name, text, 0)
            self.assertIs(s.profile.groups[0], before)
        old = m.profile_to_dict(s.profile)
        old.pop('groups')
        self.assertEqual(m.profile_from_dict(old).groups, [])

    def test_read_only_selected_addresses_and_chip(self):
        s = self.s
        s.save_group('read', 'A2-A4, A6')
        s.set_chip(1)
        with patch.object(self.backend, 'read', wraps=self.backend.read) as read:
            s.read_group(0)
        self.assertEqual([(c[0][0].ss, c[0][1].addr) for c in read.call_args_list],
                         [(1, 2), (1, 3), (1, 4), (1, 6)])
        self.assertEqual(s.chipv[0], [None] * 6)
        self.assertIsNone(s.chipv[1][0])
        self.assertIsNone(s.chipv[1][4])

    def test_write_all_chips_resends_known_and_skips_readonly_unset(self):
        s = self.s
        s.save_group('write', 'A2-A5')
        for k in (0, 1):
            s.set_chip(k)
            s.set_value(1, k + 10)
            s.set_value(3, k + 20)
        with patch.object(self.backend, 'write', wraps=self.backend.write) as write:
            s.write_group(0, True)
            first = [(c[0][0].ss, c[0][1].addr, c[0][2]) for c in write.call_args_list]
            self.assertEqual(first, [(0, 2, 10), (0, 4, 20), (1, 2, 11), (1, 4, 21)])
            self.assertEqual(s.pending_count(), 0)
            write.reset_mock()
            s.write_group(0, True)
            self.assertEqual(write.call_count, 4)
        self.assertIn('2 read-only', s.status)
        self.assertIn('2 unset', s.status)
        self.assertEqual(s.val[0][0], None)
        self.assertEqual(s.val[0][4], None)

    def test_partial_bits_are_merged_before_group_write(self):
        s = self.s
        self.backend.write(s.profile.chips[0], s.reg(0), 30, s.profile.protocol)
        s.toggle_bit(0, 0)
        s.save_group('partial', 'A1')
        s.write_group(0)
        self.assertEqual(s.val[0][0], 31)
        self.assertEqual(self.backend.read(s.profile.chips[0], s.reg(0), s.profile.protocol), 31)

    def test_failure_stops_batch_and_retains_unsent_values(self):
        s = self.s
        s.save_group('failure', 'A1-A2, A4')
        for i in (0, 1, 3):
            s.set_value(i, 17)
        original, sent = self.backend.write, []
        def fail(chip, reg, value, protocol):
            sent.append(reg.addr)
            if reg.addr == 2:
                raise LinkError('unplug')
            original(chip, reg, value, protocol)
        with patch.object(self.backend, 'write', side_effect=fail), self.assertRaises(LinkError):
            s.write_group(0)
        self.assertEqual(sent, [1, 2])
        self.assertFalse(s.links.get('ni').connected)
        self.assertTrue(s.pending(0, 1))
        self.assertTrue(s.pending(0, 3))
        self.assertIn('stopped after 1 registers', s.status)

    def test_cancel_between_transfers_and_skip_offline(self):
        s = self.s
        s.save_group('cancel', 'A1-A6')
        cancel = threading.Event()
        detached = s.fork_for_io(cancel)
        original = self.backend.read
        def stop(chip, reg, protocol):
            result = original(chip, reg, protocol)
            cancel.set()
            return result
        with patch.object(self.backend, 'read', side_effect=stop) as read:
            with self.assertRaises(m.OperationCancelled):
                detached.read_group(0, True)
            self.assertEqual(read.call_count, 1)
        self.assertIsNotNone(detached.chipv[0][0])
        self.assertEqual(detached.chipv[0][1:], [None] * 5)
        s.links.get('ni').disconnect()
        with patch.object(self.backend, 'read') as read:
            s.read_group(0, True)
            read.assert_not_called()
        self.assertIn('SS0, SS1 offline', s.status)


if __name__ == '__main__':
    unittest.main()
