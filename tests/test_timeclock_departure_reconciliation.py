import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

from portal.routes import (
    _attendance_departure_type_label,
    _attendance_event_code,
    _attendance_event_label,
    _attach_departure_sources_to_attendance_events,
    _departure_display_lines,
    _departure_analysis_rows,
    _departure_analysis_summary,
    _filter_departure_analysis_rows,
    _departure_records_match,
    _permissions_fingerprint_pair_records,
    _parse_timeclock_line,
    _reconciled_departure_records,
    _sort_attendance_events_for_display,
)


class TimeclockDepartureReconciliationTests(unittest.TestCase):
    def test_fixed_length_departure_codes_are_preserved(self):
        for code in ('C', 'D', 'E', 'F'):
            row = _parse_timeclock_line(f'2026-09-01000080439073700{code}1002')
            with self.subTest(code=code):
                self.assertIsNotNone(row)
                self.assertEqual(row['event_type'], code)

    def test_csv_departure_codes_are_preserved(self):
        row = _parse_timeclock_line('80439,2026-09-01,10:30:00,E,1002')
        self.assertEqual(row['event_type'], 'E')

    def test_csv_afternoon_checkout_is_imported_as_an_exit(self):
        row = _parse_timeclock_line('80439,9/13/2026 1:30 PM,O,9/13/2026')

        self.assertEqual(row['event_type'], 'O')
        self.assertEqual(row['event_dt'], datetime(2026, 9, 13, 13, 30))

    def test_departure_codes_have_clear_private_and_official_categories(self):
        self.assertEqual(_attendance_departure_type_label('C'), 'شخصية')
        self.assertEqual(_attendance_departure_type_label('D'), 'شخصية')
        self.assertEqual(_attendance_departure_type_label('E'), 'رسمية')
        self.assertEqual(_attendance_departure_type_label('F'), 'رسمية')
        self.assertEqual(_attendance_departure_type_label('I'), '')

    def test_attendance_labels_do_not_expose_clock_codes(self):
        self.assertEqual(_attendance_event_label('A'), 'دخول')
        self.assertEqual(_attendance_event_label('B'), 'خروج')
        self.assertEqual(_attendance_event_label('C'), 'مغادرة شخصية')
        self.assertEqual(_attendance_event_label('D'), 'عودة من مغادرة شخصية')
        self.assertEqual(_attendance_event_label('E'), 'مغادرة رسمية')
        self.assertEqual(_attendance_event_label('F'), 'عودة من مغادرة رسمية')

    def test_display_order_uses_time_then_daily_employee_number(self):
        at_eight_eighteen = datetime(2026, 9, 1, 8, 18)
        events = [
            SimpleNamespace(id=1, event_dt=datetime(2026, 9, 1, 8, 32), daily_employee_number=17),
            SimpleNamespace(id=2, event_dt=at_eight_eighteen, daily_employee_number=14),
            SimpleNamespace(id=3, event_dt=at_eight_eighteen, daily_employee_number=13),
            SimpleNamespace(id=4, event_dt=at_eight_eighteen, daily_employee_number=15),
            SimpleNamespace(id=5, event_dt=datetime(2026, 9, 1, 8, 14), daily_employee_number=12),
        ]

        ordered = _sort_attendance_events_for_display(events)

        self.assertEqual([event.daily_employee_number for event in ordered], [17, 13, 14, 15, 12])

    def test_legacy_out_row_recovers_departure_code_from_raw_fixed_record(self):
        legacy_event = SimpleNamespace(
            event_type='O',
            raw_line='2026-09-01000080439073700C1002',
        )
        self.assertEqual(_attendance_event_code(legacy_event), 'C')

    def test_matching_clock_and_system_records_do_not_double_count(self):
        clock_record = {
            'kind': 'PRIVATE',
            'from_dt': datetime(2026, 9, 1, 10, 0),
            'to_dt': datetime(2026, 9, 1, 11, 0),
        }
        matching_system_record = {
            'kind': 'PRIVATE',
            'from_dt': datetime(2026, 9, 1, 10, 20),
            'to_dt': datetime(2026, 9, 1, 11, 20),
        }
        different_kind = dict(matching_system_record, kind='OFFICIAL')

        self.assertTrue(_departure_records_match(clock_record, matching_system_record))
        self.assertFalse(_departure_records_match(clock_record, different_kind))

    def test_departures_more_than_half_an_hour_apart_remain_separate(self):
        clock_record = {
            'kind': 'PRIVATE',
            'from_dt': datetime(2026, 9, 1, 10, 0),
            'to_dt': datetime(2026, 9, 1, 11, 0),
        }
        system_record = {
            'kind': 'PRIVATE',
            'from_dt': datetime(2026, 9, 1, 10, 31),
            'to_dt': datetime(2026, 9, 1, 11, 31),
        }

        self.assertFalse(_departure_records_match(clock_record, system_record))

    def test_permissions_fingerprint_report_matches_one_clock_interval_to_one_masar_request(self):
        clock = {
            'user_id': 7,
            'day': '2026-09-01',
            'kind': 'PRIVATE',
            'from_dt': datetime(2026, 9, 1, 10, 5),
            'to_dt': datetime(2026, 9, 1, 11, 4),
        }
        system = {
            'user_id': 7,
            'day': '2026-09-01',
            'kind': 'PRIVATE',
            'from_dt': datetime(2026, 9, 1, 10, 0),
            'to_dt': datetime(2026, 9, 1, 11, 0),
            'permission_id': 21,
        }

        pairs = _permissions_fingerprint_pair_records([clock], [system])

        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0]['issue'], 'ok')
        self.assertEqual(pairs[0]['match_mode'], 'exact')

    def test_permissions_fingerprint_report_keeps_type_mismatch_as_one_audit_row(self):
        clock = {
            'user_id': 7,
            'day': '2026-09-01',
            'kind': 'OFFICIAL',
            'from_dt': datetime(2026, 9, 1, 10, 5),
            'to_dt': datetime(2026, 9, 1, 11, 4),
        }
        system = {
            'user_id': 7,
            'day': '2026-09-01',
            'kind': 'PRIVATE',
            'from_dt': datetime(2026, 9, 1, 10, 0),
            'to_dt': datetime(2026, 9, 1, 11, 0),
            'permission_id': 22,
        }

        pairs = _permissions_fingerprint_pair_records([clock], [system])

        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0]['issue'], 'mismatch')
        self.assertEqual(pairs[0]['match_mode'], 'exact')

    def test_permissions_fingerprint_report_exposes_both_unmatched_directions(self):
        clock = {
            'user_id': 7,
            'day': '2026-09-01',
            'kind': 'PRIVATE',
            'from_dt': datetime(2026, 9, 1, 14, 0),
            'to_dt': datetime(2026, 9, 1, 14, 30),
        }
        system = {
            'user_id': 7,
            'day': '2026-09-01',
            'kind': 'PRIVATE',
            'from_dt': datetime(2026, 9, 1, 10, 0),
            'to_dt': datetime(2026, 9, 1, 11, 0),
            'permission_id': 23,
        }

        pairs = _permissions_fingerprint_pair_records([clock], [system])

        self.assertEqual({pair['issue'] for pair in pairs}, {'perm_no_fp', 'fp_no_perm'})
        self.assertEqual(sum(bool(pair['system']) for pair in pairs), 1)
        self.assertEqual(sum(bool(pair['clock']) for pair in pairs), 1)

    def test_permissions_fingerprint_report_can_match_an_open_clock_departure_by_start_time(self):
        clock = {
            'user_id': 7,
            'day': '2026-09-01',
            'kind': 'PRIVATE',
            'from_dt': datetime(2026, 9, 1, 10, 5),
            'to_dt': None,
        }
        system = {
            'user_id': 7,
            'day': '2026-09-01',
            'kind': 'PRIVATE',
            'from_dt': datetime(2026, 9, 1, 10, 0),
            'to_dt': datetime(2026, 9, 1, 11, 0),
            'permission_id': 24,
        }

        pairs = _permissions_fingerprint_pair_records([clock], [system])

        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0]['issue'], 'ok')
        self.assertEqual(pairs[0]['match_mode'], 'partial')

    def test_reconciliation_keeps_two_movements_when_difference_exceeds_tolerance(self):
        clock = {
            'user_id': 7,
            'day': '2026-09-01',
            'kind': 'PRIVATE',
            'from_dt': datetime(2026, 9, 1, 10, 0),
            'to_dt': datetime(2026, 9, 1, 11, 0),
            'minutes': 60,
            'complete': True,
            'countable': True,
            'source': 'CLOCK',
        }
        system = {
            'user_id': 7,
            'day': '2026-09-01',
            'kind': 'PRIVATE',
            'from_dt': datetime(2026, 9, 1, 10, 31),
            'to_dt': datetime(2026, 9, 1, 11, 31),
            'minutes': 60,
            'complete': True,
            'countable': True,
            'source': 'SYSTEM',
            'approval_status': 'APPROVED',
            'permission_id': 3,
            'permission_type_id': 2,
        }

        with patch('portal.routes._clock_departure_records', return_value=[clock]), patch(
            'portal.routes._system_departure_records', return_value=[system]
        ):
            records = _reconciled_departure_records([7], '2026-09-01', '2026-09-01')

        self.assertEqual(len(records), 2)
        self.assertEqual({record['source'] for record in records}, {'CLOCK', 'SYSTEM'})
        self.assertEqual(sum(record['display_minutes'] for record in records), 120)

    def test_reconciliation_uses_clock_as_authoritative_source_when_both_match(self):
        clock = {
            'user_id': 7,
            'day': '2026-09-01',
            'kind': 'PRIVATE',
            'from_dt': datetime(2026, 9, 1, 12, 10),
            'to_dt': datetime(2026, 9, 1, 13, 30),
            'minutes': 80,
            'complete': True,
            'countable': True,
            'source': 'CLOCK',
        }
        matching_system = {
            'user_id': 7,
            'day': '2026-09-01',
            'kind': 'PRIVATE',
            'from_dt': datetime(2026, 9, 1, 12, 0),
            'to_dt': datetime(2026, 9, 1, 13, 0),
            'minutes': 60,
            'complete': True,
            'countable': True,
            'source': 'SYSTEM',
            'permission_id': 3,
            'permission_type_id': 2,
        }
        system_only = dict(
            matching_system,
            day='2026-09-02',
            from_dt=datetime(2026, 9, 2, 12, 0),
            to_dt=datetime(2026, 9, 2, 12, 30),
            minutes=30,
        )

        with patch('portal.routes._clock_departure_records', return_value=[clock]), patch(
            'portal.routes._system_departure_records', return_value=[matching_system, system_only]
        ):
            records = _reconciled_departure_records([7], '2026-09-01', '2026-09-02')

        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]['source'], 'CLOCK_SYSTEM')
        self.assertEqual(records[0]['from_dt'], datetime(2026, 9, 1, 12, 10))
        self.assertEqual(records[0]['to_dt'], datetime(2026, 9, 1, 13, 30))
        self.assertEqual(records[0]['counted_minutes'], 80)
        self.assertEqual(records[0]['system_from_dt'], datetime(2026, 9, 1, 12, 0))
        self.assertEqual(records[0]['system_to_dt'], datetime(2026, 9, 1, 13, 0))
        self.assertEqual(records[1]['source'], 'SYSTEM')
        self.assertEqual(records[1]['counted_minutes'], 30)

    def test_report_cell_shows_clock_and_masar_times_separately(self):
        record = {
            'kind': 'PRIVATE',
            'label': 'مغادرة شخصية',
            'source': 'CLOCK_SYSTEM',
            'clock_from_dt': datetime(2026, 9, 1, 10, 0),
            'clock_to_dt': datetime(2026, 9, 1, 11, 0),
            'system_from_dt': datetime(2026, 9, 1, 10, 10),
            'system_to_dt': datetime(2026, 9, 1, 11, 10),
        }

        lines = _departure_display_lines([record])

        self.assertEqual(len(lines), 2)
        self.assertEqual([line['source_label'] for line in lines], ['ساعة الدوام', 'نظام مسار'])
        self.assertIn('10:00', lines[0]['time_range'])
        self.assertIn('10:10', lines[1]['time_range'])

    def test_system_only_departure_creates_a_report_row(self):
        record = {
            'user_id': 7,
            'day': '2026-09-01',
            'kind': 'PRIVATE',
            'label': 'مغادرة شخصية',
            'source': 'SYSTEM',
            'system_from_dt': datetime(2026, 9, 1, 12, 0),
            'system_to_dt': datetime(2026, 9, 1, 12, 30),
        }

        rows = _attach_departure_sources_to_attendance_events([], [record])

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].display_event_code, 'SYSTEM_DEPARTURE')
        self.assertFalse(getattr(rows[0], 'is_effective_departure_checkout', False))
        self.assertEqual(rows[0].departure_display_lines[0]['source_label'], 'نظام مسار')

    def test_system_departure_is_not_attached_to_the_checkin_row(self):
        checkin = SimpleNamespace(
            id=1,
            user_id=7,
            event_dt=datetime(2026, 9, 1, 7, 32),
            event_type='I',
            raw_line=None,
        )
        record = {
            'user_id': 7,
            'day': '2026-09-01',
            'kind': 'PRIVATE',
            'source': 'SYSTEM',
            'approval_status': 'SUBMITTED',
            'system_from_dt': datetime(2026, 9, 1, 13, 45),
            'system_to_dt': datetime(2026, 9, 1, 15, 0),
        }

        rows = _attach_departure_sources_to_attendance_events([checkin], [record])

        self.assertEqual(len(rows), 2)
        self.assertFalse(hasattr(checkin, 'departure_display_lines'))
        departure_row = next(row for row in rows if row.event_type == 'SYSTEM_DEPARTURE')
        self.assertEqual(departure_row.event_dt, datetime(2026, 9, 1, 13, 45))
        self.assertTrue(departure_row.departure_is_pending)

    def test_departure_analysis_adds_approval_actor_and_summarizes_visible_rows(self):
        employee = SimpleNamespace(
            id=7,
            name='موظف الاختبار',
            full_name=None,
            email='employee@example.test',
            employee_file=SimpleNamespace(
                employee_no='E-7',
                full_name_quad='موظف الاختبار الرباعي',
            ),
        )
        approver = SimpleNamespace(
            id=9,
            name='المعتمد',
            full_name=None,
            email='approver@example.test',
            employee_file=None,
        )
        permission = SimpleNamespace(
            id=11,
            status='APPROVED',
            decided_by=approver,
            decided_by_id=9,
            permission_type=SimpleNamespace(name_ar='مغادرة شخصية'),
            note=None,
        )
        records = [
            {
                'user_id': 7,
                'day': '2026-09-01',
                'kind': 'PRIVATE',
                'source': 'CLOCK_SYSTEM',
                'permission_id': 11,
                'permission_name': 'مغادرة شخصية',
                'approval_status': 'APPROVED',
                'from_dt': datetime(2026, 9, 1, 10, 0),
                'to_dt': datetime(2026, 9, 1, 11, 0),
                'clock_from_dt': datetime(2026, 9, 1, 10, 0),
                'clock_to_dt': datetime(2026, 9, 1, 11, 0),
                'system_from_dt': datetime(2026, 9, 1, 10, 0),
                'system_to_dt': datetime(2026, 9, 1, 11, 0),
                'minutes': 60,
                'complete': True,
            },
            {
                'user_id': 7,
                'day': '2026-09-01',
                'kind': 'OFFICIAL',
                'source': 'CLOCK',
                'from_dt': datetime(2026, 9, 1, 12, 0),
                'to_dt': datetime(2026, 9, 1, 12, 30),
                'minutes': 30,
                'complete': True,
            },
            {
                'user_id': 7,
                'day': '2026-09-01',
                'kind': 'PRIVATE',
                'source': 'CLOCK',
                'from_dt': datetime(2026, 9, 1, 14, 0),
                'to_dt': None,
                'minutes': 0,
                'complete': False,
            },
        ]

        rows = _departure_analysis_rows(
            records,
            {7: employee},
            {11: permission},
        )
        summary = _departure_analysis_summary(rows, [7], {7: employee})[0]

        approved = next(row for row in rows if row['permission_id'] == 11)
        fingerprint_only = next(row for row in rows if row['source'] == 'CLOCK' and row['kind'] == 'OFFICIAL')
        self.assertEqual(approved['approver_name'], 'المعتمد')
        self.assertEqual(fingerprint_only['approval_code'], 'FINGERPRINT_ONLY')
        self.assertEqual(summary['private_count'], 2)
        self.assertEqual(summary['private_minutes'], 60)
        self.assertEqual(summary['official_count'], 1)
        self.assertEqual(summary['official_minutes'], 30)

    def test_departure_analysis_counts_visible_incomplete_movements(self):
        employee = SimpleNamespace(
            id=7,
            name='موظف الاختبار',
            full_name=None,
            email='employee@example.test',
            employee_file=SimpleNamespace(employee_no='E-7', full_name_quad='موظف الاختبار'),
        )
        rows = _departure_analysis_rows(
            [{
                'user_id': 7,
                'day': '2026-11-15',
                'kind': 'OFFICIAL',
                'source': 'CLOCK',
                'from_dt': datetime(2026, 11, 15, 12, 0),
                'to_dt': None,
                'minutes': 0,
                'complete': False,
            }],
            {7: employee},
            {},
        )

        summary = _departure_analysis_summary(rows, [7], {7: employee})[0]

        self.assertEqual(summary['official_count'], 1)
        self.assertEqual(summary['official_minutes'], 0)

    def test_departure_analysis_kind_filter_returns_only_requested_kind(self):
        rows = [
            {'kind': 'PRIVATE', 'day': '2026-11-01'},
            {'kind': 'OFFICIAL', 'day': '2026-11-02'},
            {'kind': 'OFFICIAL', 'day': '2026-11-03'},
        ]

        self.assertEqual(
            _filter_departure_analysis_rows(rows, 'OFFICIAL'),
            rows[1:],
        )
        self.assertEqual(
            _filter_departure_analysis_rows(rows, 'PRIVATE'),
            rows[:1],
        )
        self.assertEqual(_filter_departure_analysis_rows(rows, ''), rows)

    def test_submitted_system_departure_is_marked_pending_in_the_event_log(self):
        record = {
            'user_id': 7,
            'day': '2026-09-01',
            'kind': 'PRIVATE',
            'source': 'SYSTEM',
            'approval_status': 'SUBMITTED',
            'system_from_dt': datetime(2026, 9, 1, 12, 0),
            'system_to_dt': datetime(2026, 9, 1, 12, 30),
        }

        rows = _attach_departure_sources_to_attendance_events([], [record])

        self.assertTrue(rows[0].departure_is_pending)

    def test_each_clock_departure_is_attached_to_its_own_event_row(self):
        first_departure = SimpleNamespace(
            id=1,
            user_id=7,
            event_dt=datetime(2026, 9, 1, 10, 0),
            event_type='C',
            raw_line=None,
        )
        last_departure = SimpleNamespace(
            id=2,
            user_id=7,
            event_dt=datetime(2026, 9, 1, 13, 30),
            event_type='C',
            raw_line=None,
        )
        records = [
            {
                'user_id': 7,
                'day': '2026-09-01',
                'kind': 'PRIVATE',
                'source': 'CLOCK',
                'clock_from_dt': first_departure.event_dt,
                'clock_to_dt': datetime(2026, 9, 1, 11, 0),
            },
            {
                'user_id': 7,
                'day': '2026-09-01',
                'kind': 'PRIVATE',
                'source': 'CLOCK',
                'clock_from_dt': last_departure.event_dt,
                'clock_to_dt': None,
            },
        ]

        rows = _attach_departure_sources_to_attendance_events(
            [first_departure, last_departure],
            records,
        )

        self.assertEqual(len(rows), 2)
        self.assertIn('10:00', first_departure.departure_display_lines[0]['time_range'])
        self.assertIn('13:30', last_departure.departure_display_lines[0]['time_range'])
        self.assertNotIn('13:30', first_departure.departure_display_lines[0]['time_range'])
        self.assertFalse(getattr(first_departure, 'is_effective_departure_checkout', False))
        self.assertFalse(getattr(last_departure, 'is_effective_departure_checkout', False))
        self.assertFalse(hasattr(last_departure, 'display_event_code'))

    def test_return_after_departure_keeps_it_as_a_departure_movement(self):
        departure = SimpleNamespace(
            id=1,
            user_id=7,
            event_dt=datetime(2026, 9, 1, 9, 10),
            event_type='C',
            raw_line=None,
        )
        returned = SimpleNamespace(
            id=2,
            user_id=7,
            event_dt=datetime(2026, 9, 1, 11, 46),
            event_type='D',
            raw_line=None,
        )
        record = {
            'user_id': 7,
            'day': '2026-09-01',
            'kind': 'PRIVATE',
            'source': 'CLOCK',
            'clock_from_dt': departure.event_dt,
            'clock_to_dt': returned.event_dt,
        }

        _attach_departure_sources_to_attendance_events(
            [departure],
            [record],
        )

        self.assertFalse(getattr(departure, 'is_effective_departure_checkout', False))
        self.assertFalse(hasattr(departure, 'display_event_label'))

    def test_pending_system_departure_after_return_remains_a_departure(self):
        checkin = SimpleNamespace(
            id=1,
            user_id=7,
            event_dt=datetime(2026, 9, 1, 8, 14),
            event_type='I',
            raw_line=None,
        )
        returned = SimpleNamespace(
            id=2,
            user_id=7,
            event_dt=datetime(2026, 9, 1, 11, 46),
            event_type='D',
            raw_line=None,
        )
        record = {
            'user_id': 7,
            'day': '2026-09-01',
            'kind': 'PRIVATE',
            'source': 'SYSTEM',
            'approval_status': 'SUBMITTED',
            'system_from_dt': datetime(2026, 9, 1, 13, 35),
            'system_to_dt': datetime(2026, 9, 1, 15, 0),
        }

        rows = _attach_departure_sources_to_attendance_events(
            [checkin, returned],
            [record],
        )

        departure = next(row for row in rows if row.event_type == 'SYSTEM_DEPARTURE')
        self.assertEqual(departure.display_event_code, 'SYSTEM_DEPARTURE')
        self.assertFalse(getattr(departure, 'is_effective_departure_checkout', False))
        self.assertTrue(departure.departure_is_pending)


if __name__ == '__main__':
    unittest.main()
