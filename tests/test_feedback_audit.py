"""Fixed-window sealed feedback audit contracts."""
from http.client import HTTPConnection
import json
import time
from threading import Thread
import unittest

from service.application import Application
from service.domain import workflow
from service.errors import ServiceError
from service.http_api import ApiServer
from service.scenario import load_steps, play
from tests import FIXTURE_DIRECTORY
from tests.test_operator import OperatorSetup

CREATE = 'create-feedback-audit'
READ = 'read-feedback-audit'
LIST = 'list-feedback-audits'


class FeedbackAuditStoryTests(OperatorSetup, unittest.TestCase):
    def setUp(self):
        self.start()
        self.prepare()
        self.feed()

    def expose(self, receipt, segment, at):
        return self.invoke('decide', {**self.request, 'receipt': receipt,
                                      'discipline': segment, 'at': at})

    def label(self, receipt, event, exposure_at, label):
        return self.invoke('feedback', {
            'receipt': receipt, 'event': event, 'at': exposure_at + 2,
            'received': exposure_at + 4, 'label': label})

    def build_awards_window(self):
        """18 exposures: awards 10 (7 read / 3 delayed), lap 6 all read,
        victory ceremony 2 (1 read / 1 delayed)."""
        plan = [('awards', 10), ('lap-race', 6), ('victory-ceremony', 2)]
        sequence = 0
        for segment, count in plan:
            for index in range(count):
                sequence += 1
                receipt = f'rcpt-{sequence:03d}'
                exposure_at = 110 + sequence
                self.assertEqual(self.expose(receipt, segment, exposure_at)['selected'],
                                 self.alternate)
                if segment == 'awards':
                    label = 'announcement_read' if index < 7 else 'announcement_delayed'
                elif segment == 'lap-race':
                    label = 'announcement_read'
                else:
                    label = 'announcement_read' if index == 0 else 'announcement_delayed'
                self.label(receipt, f'ev-{sequence:03d}', exposure_at, label)
        return {'scope': self.request['scope'], 'epoch': 1, 'from': 100, 'until': 140,
                'sealed_at': 200, 'limit': 1000}

    def segment_map(self, report):
        return {row['segment']: row for row in report['segments']}

    def test_stratified_audit_reveals_awards_readability_gap(self):
        payload = self.build_awards_window()
        report = self.invoke(CREATE, payload)
        self.assertTrue(report['created'])
        self.assertEqual(report['status'], 'sealed')
        self.assertEqual((report['population'], report['sampled']), (18, 18))
        self.assertEqual(report['allocation_policy'], 'census')
        segments = self.segment_map(report)
        awards = segments['awards']
        # The original failure mode: a sample that missed the three delayed
        # award records would report awards as fully readable.
        self.assertEqual((awards['population'], awards['sampled']), (10, 10))
        self.assertEqual((awards['read'], awards['delayed'], awards['pending'],
                          awards['labeled']), (7, 3, 0, 10))
        self.assertAlmostEqual(awards['read_rate'], 0.7, places=5)
        self.assertAlmostEqual(awards['confirmed_read_rate'], 0.7, places=5)
        self.assertEqual(segments['lap-race']['read_rate'], 1.0)
        self.assertEqual(segments['victory-ceremony']['read_rate'], 0.5)
        self.assertEqual(report['overall']['read'], 14)
        self.assertEqual(report['overall']['delayed'], 4)
        self.assertAlmostEqual(report['overall']['read_rate'], 14 / 18, places=5)
        self.assertEqual(report['tradeoff']['objective_chosen'], 'complete_window')
        self.assertEqual(report['tradeoff']['unsampled_records'], 0)
        self.assertEqual(len(report['items']), 18)

    def test_rerun_same_window_only_reads_original_batch(self):
        payload = self.build_awards_window()
        first = self.invoke(CREATE, payload)
        second = self.invoke(CREATE, dict(payload))
        self.assertFalse(second['created'])
        self.assertEqual(second['batch'], first['batch'])
        # A different client batch id for the identical window still dedupes
        # to the original batch instead of minting a second sample.
        aliased = self.invoke(CREATE, {**payload, 'batch': 'another-name'})
        self.assertFalse(aliased['created'])
        self.assertEqual(aliased['batch'], first['batch'])
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM feedback_audit').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT count(*) FROM feedback_audit_sample').fetchone()[0], 18)
        read_back = self.invoke(READ, {'batch': first['batch'], 'limit': 1000})
        self.assertEqual(read_back['batch'], first['batch'])
        self.assertEqual(self.segment_map(read_back)['awards']['read_rate'],
                         self.segment_map(first)['awards']['read_rate'])
        # Window-coordinate lookup (no batch id) finds the sealed batch when
        # the same window + plan parameters are supplied.
        by_window = self.invoke(READ, payload)
        self.assertEqual(by_window['batch'], first['batch'])

    def test_feedback_received_after_seal_is_excluded_from_ratio(self):
        self.expose('cut-in', 'awards', 110)
        self.expose('cut-out', 'awards', 111)
        self.invoke('feedback', {'receipt': 'cut-in', 'event': 'ev-in', 'at': 112,
                                 'received': 120, 'label': 'announcement_read'})
        self.invoke('feedback', {'receipt': 'cut-out', 'event': 'ev-out', 'at': 113,
                                 'received': 121, 'label': 'announcement_delayed'})
        report = self.invoke(CREATE, {'scope': 'river-track', 'epoch': 1, 'from': 100,
                                      'until': 130, 'sealed_at': 120, 'limit': 100})
        awards = self.segment_map(report)['awards']
        # received == sealed_at is visible; received one tick later is not.
        self.assertEqual((awards['read'], awards['delayed'], awards['pending'],
                          awards['labeled']), (1, 0, 1, 1))
        self.assertEqual(awards['read_rate'], 1.0)
        by_receipt = {item['receipt']: item for item in report['items']}
        self.assertEqual(by_receipt['cut-in']['state'], 'announcement_read')
        self.assertEqual(by_receipt['cut-out']['state'], 'pending')
        self.assertIsNone(by_receipt['cut-out']['label'])

    def test_late_feedback_cannot_rewrite_sealed_batch(self):
        self.expose('freeze-one', 'awards', 110)
        batch = self.invoke(CREATE, {'scope': 'river-track', 'epoch': 1, 'from': 100,
                                    'until': 130, 'sealed_at': 120, 'limit': 100})
        self.assertEqual(self.segment_map(batch)['awards']['pending'], 1)
        # The late feedback is still accepted by the service (inside the late
        # arrival window) and stored against the original receipt.
        recorded = self.invoke('feedback', {'receipt': 'freeze-one', 'event': 'ev-late',
                                            'at': 112, 'received': 200,
                                            'label': 'announcement_delayed'})
        self.assertTrue(recorded['recorded'])
        with self.app.storage.connection() as db:
            self.assertIsNotNone(db.execute(
                'SELECT event FROM outcome WHERE receipt=?', ('freeze-one',)).fetchone())
        reread = self.invoke(READ, {'batch': batch['batch'], 'limit': 100})
        awards = self.segment_map(reread)['awards']
        self.assertEqual((awards['read'], awards['delayed'], awards['pending'],
                          awards['labeled']), (0, 0, 1, 0))
        self.assertIsNone(awards['read_rate'])
        item = next(item for item in reread['items'] if item['receipt'] == 'freeze-one')
        self.assertEqual(item['state'], 'pending')
        self.assertIsNone(item['label'])
        # Re-running the create keeps returning the frozen original.
        rerun = self.invoke(CREATE, {'scope': 'river-track', 'epoch': 1, 'from': 100,
                                     'until': 130, 'sealed_at': 120, 'limit': 100})
        self.assertFalse(rerun['created'])
        self.assertEqual(rerun['batch'], batch['batch'])
        self.assertEqual(self.segment_map(rerun)['awards']['pending'], 1)

    def test_sealed_batch_survives_application_restart(self):
        self.build_awards_window()
        batch = self.invoke(CREATE, {'scope': 'river-track', 'epoch': 1, 'from': 100,
                                     'until': 140, 'sealed_at': 200, 'limit': 1000})
        self.app = Application(self.database, workflow.configure, workflow.ACTIONS,
                               workflow.REPLAY_ACTIONS)
        reread = self.invoke(READ, {'batch': batch['batch'], 'limit': 1000})
        self.assertEqual(reread['batch'], batch['batch'])
        self.assertEqual(reread['sampled'], 18)
        self.assertEqual(self.segment_map(reread)['awards']['read_rate'], 0.7)

    def bulk_segments(self, counts, base_at=1000):
        """Insert exposed receipts directly with deterministic sequence times."""
        with self.app.storage.connection() as db:
            with self.app.storage.transaction(db):
                cursor = 0
                for segment, count in counts:
                    for index in range(count):
                        cursor += 1
                        receipt = f'bulk-{segment}-{index}'
                        at = base_at + cursor
                        db.execute(
                            '''INSERT INTO dispatch_receipt(receipt,scope,segment,epoch,at,item,
                               request_hash,result) VALUES(?,?,?,?,?,?,?,?)''',
                            (receipt, 'river-track', segment, 1, at, 'track-board', 'hash', '{}'))
                        if index % 10 != 9:
                            label = ('announcement_read' if index % 4 != 0
                                     else 'announcement_delayed')
                            db.execute(
                                'INSERT INTO outcome(event,receipt,label,at,received) '
                                'VALUES(?,?,?,?,?)',
                                (f'bulk-ev-{segment}-{index}', receipt, label, at + 2, at + 4))

    def test_scarcity_chooses_minority_visibility_and_discloses_cost(self):
        self.bulk_segments([('awards', 30), ('lap', 60), ('ceremony', 4), ('minor', 1)])
        report = self.invoke(CREATE, {'scope': 'river-track', 'epoch': 1, 'from': 900,
                                      'until': 2100, 'sealed_at': 5000, 'limit': 2, 'floor': 2})
        self.assertEqual(report['allocation_policy'], 'minority_first_one_seat')
        self.assertTrue(report['scarcity'])
        alloc = {row['segment']: row['allocated'] for row in report['segments']}
        # Smallest populations get the two seats: minor(1), ceremony(4).
        self.assertEqual(alloc, {'awards': 0, 'lap': 0, 'ceremony': 1, 'minor': 1})
        tradeoff = report['tradeoff']
        self.assertEqual(tradeoff['objective_chosen'], 'minority_visibility')
        self.assertEqual(tradeoff['objective_sacrificed'], 'overall_proportionality_and_coverage')
        unseen = {item['segment']: item['population'] for item in tradeoff['unseen_segments']}
        self.assertEqual(unseen, {'awards': 30, 'lap': 60})
        self.assertEqual(tradeoff['unsampled_records'], 93)
        self.assertIn('90 of 95', tradeoff['decision'])
        # Seen minority segments still carry frozen rates.
        for row in report['segments']:
            if row['allocated']:
                self.assertEqual(row['sampled'], row['allocated'])

    def test_balanced_allocation_floors_then_proportional_remainder(self):
        self.bulk_segments([('awards', 30), ('lap', 60), ('ceremony', 4), ('minor', 1)])
        report = self.invoke(CREATE, {'scope': 'river-track', 'epoch': 1, 'from': 900,
                                      'until': 2100, 'sealed_at': 5000, 'limit': 10, 'floor': 2})
        self.assertEqual(report['allocation_policy'], 'floor_then_proportional')
        alloc = {row['segment']: row['allocated'] for row in report['segments']}
        self.assertEqual(alloc, {'awards': 3, 'lap': 4, 'ceremony': 2, 'minor': 1})
        self.assertEqual(sum(alloc.values()), 10)
        # Every segment is visible; ledger carries the proportional comparison.
        for row in report['segments']:
            self.assertGreaterEqual(row['allocated'], 1)
            self.assertEqual(row['population_share'],
                             round(row['population'] / 95, 6))
        tradeoff = report['tradeoff']
        self.assertEqual(tradeoff['unseen_segments'], [])
        self.assertEqual(tradeoff['reallocated_vs_proportional_seats'], 2)
        over = {item['segment']: item['extra'] for item in tradeoff['over_represented']}
        under = {item['segment']: item['missing'] for item in tradeoff['under_represented']}
        self.assertEqual(over, {'ceremony': 1, 'minor': 1})
        self.assertEqual(under, {'lap': 2})
        self.assertEqual(tradeoff['unsampled_records'], 85)

    def test_proportional_mode_preserves_shares_and_hides_minority(self):
        self.bulk_segments([('awards', 30), ('lap', 60), ('ceremony', 4), ('minor', 1)])
        report = self.invoke(CREATE, {'scope': 'river-track', 'epoch': 1, 'from': 900,
                                      'until': 2100, 'sealed_at': 5000, 'limit': 10,
                                      'mode': 'proportional'})
        self.assertEqual(report['allocation_policy'], 'proportional')
        alloc = {row['segment']: row['allocated'] for row in report['segments']}
        self.assertEqual(alloc, {'awards': 3, 'lap': 6, 'ceremony': 1, 'minor': 0})
        tradeoff = report['tradeoff']
        self.assertEqual(tradeoff['objective_chosen'], 'overall_proportionality')
        self.assertEqual([item['segment'] for item in tradeoff['unseen_segments']], ['minor'])
        self.assertEqual(tradeoff['unseen_segments'][0]['population'], 1)

    def test_equal_mode_spreads_seats_across_segments(self):
        self.bulk_segments([('awards', 30), ('lap', 60), ('ceremony', 4), ('minor', 5)])
        report = self.invoke(CREATE, {'scope': 'river-track', 'epoch': 1, 'from': 900,
                                      'until': 2100, 'sealed_at': 5000, 'limit': 8,
                                      'mode': 'equal'})
        self.assertEqual(report['allocation_policy'], 'equal_segment')
        self.assertEqual({row['segment']: row['allocated'] for row in report['segments']},
                         {'awards': 2, 'lap': 2, 'ceremony': 2, 'minor': 2})

    def test_empty_window_is_sealed_as_empty_batch(self):
        report = self.invoke(CREATE, {'scope': 'empty-scope', 'from': 0, 'until': 100,
                                      'sealed_at': 100, 'limit': 20})
        self.assertTrue(report['created'])
        self.assertEqual((report['population'], report['sampled']), (0, 0))
        self.assertEqual(report['segments'], [])
        self.assertEqual(report['overall']['read_rate'], None)
        again = self.invoke(CREATE, {'scope': 'empty-scope', 'from': 0, 'until': 100,
                                     'sealed_at': 100, 'limit': 20})
        self.assertFalse(again['created'])
        self.assertEqual(again['batch'], report['batch'])

    def test_pagination_and_segment_filter(self):
        self.bulk_segments([('awards', 8), ('lap', 4)], base_at=100)
        batch = self.invoke(CREATE, {'scope': 'river-track', 'epoch': 1, 'from': 0,
                                     'until': 10000, 'sealed_at': 100000, 'limit': 100})
        self.assertEqual(batch['sampled'], 12)
        page1 = self.invoke(READ, {'batch': batch['batch'], 'limit': 5})
        self.assertEqual(len(page1['items']), 5)
        self.assertEqual(page1['next'], page1['items'][-1]['position'])
        page2 = self.invoke(READ, {'batch': batch['batch'], 'limit': 5,
                                   'after': page1['next']})
        self.assertEqual([item['position'] for item in page2['items']], [6, 7, 8, 9, 10])
        page3 = self.invoke(READ, {'batch': batch['batch'], 'limit': 5,
                                   'after': page2['next']})
        self.assertEqual([item['position'] for item in page3['items']], [11, 12])
        self.assertIsNone(page3['next'])
        awards = self.invoke(READ, {'batch': batch['batch'], 'segment': 'awards', 'limit': 100})
        self.assertEqual({item['segment'] for item in awards['items']}, {'awards'})
        self.assertEqual(len(awards['items']), 8)

    def test_list_batches_filters_by_scope(self):
        self.invoke(CREATE, {'scope': 'river-track', 'epoch': 1, 'from': 0, 'until': 10,
                             'sealed_at': 10, 'batch': 'list-one'})
        self.invoke(CREATE, {'scope': 'other-track', 'from': 0, 'until': 10,
                             'sealed_at': 10, 'batch': 'list-two'})
        all_batches = self.invoke(LIST, {})['batches']
        self.assertEqual({b['batch'] for b in all_batches}, {'list-one', 'list-two'})
        river = self.invoke(LIST, {'scope': 'river-track'})['batches']
        self.assertEqual([b['batch'] for b in river], ['list-one'])

    def test_validation_and_conflicts(self):
        good = {'scope': 'river-track', 'epoch': 1, 'from': 100, 'until': 140,
                'sealed_at': 200, 'batch': 'conflict-batch'}
        self.invoke(CREATE, good)
        with self.assertRaises(ServiceError) as raised:
            self.invoke(CREATE, {**good, 'sealed_at': 201})
        self.assertEqual(raised.exception.code, 'audit_conflict')
        with self.assertRaises(ServiceError) as raised:
            self.invoke(CREATE, {'scope': 'river-track', 'epoch': 99, 'from': 0,
                                 'until': 10, 'sealed_at': 10})
        self.assertEqual(raised.exception.code, 'unknown_epoch')
        with self.assertRaises(ServiceError) as raised:
            self.invoke(CREATE, {'scope': 'river-track', 'from': 10, 'until': 10,
                                 'sealed_at': 10})
        self.assertEqual(raised.exception.status, 422)
        with self.assertRaises(ServiceError) as raised:
            self.invoke(CREATE, {'scope': 'river-track', 'from': 0, 'until': 10,
                                 'sealed_at': 10, 'mode': 'mystery'})
        self.assertEqual(raised.exception.status, 422)
        with self.assertRaises(ServiceError) as raised:
            self.invoke(CREATE, {'from': 0, 'until': 10, 'sealed_at': 10})
        self.assertEqual(raised.exception.status, 422)
        with self.assertRaises(ServiceError) as raised:
            self.invoke(READ, {'batch': 'does-not-exist'})
        self.assertEqual(raised.exception.code, 'unknown_audit_batch')
        with self.assertRaises(ServiceError) as raised:
            self.invoke(READ, {'scope': 'river-track', 'epoch': 1, 'from': 9000,
                               'until': 9100, 'sealed_at': 9200})
        self.assertEqual(raised.exception.code, 'audit_not_sealed')


class FeedbackAuditPerformanceTests(OperatorSetup, unittest.TestCase):
    def setUp(self):
        self.start()
        self.prepare()
        self.feed()

    def test_full_readback_of_1000_record_window_under_two_seconds(self):
        segments = [('awards', 200), ('lap', 200), ('ceremony', 200),
                    ('victory', 200), ('minor', 200)]
        with self.app.storage.connection() as db:
            with self.app.storage.transaction(db):
                cursor = 0
                for segment, count in segments:
                    for index in range(count):
                        cursor += 1
                        receipt = f'perf-{segment}-{index}'
                        at = 1000 + cursor
                        db.execute(
                            '''INSERT INTO dispatch_receipt(receipt,scope,segment,epoch,at,item,
                               request_hash,result) VALUES(?,?,?,?,?,?,?,?)''',
                            (receipt, 'river-track', segment, 1, at, 'track-board', 'h', '{}'))
                        if index % 10 != 9:
                            label = ('announcement_read' if index % 4 != 0
                                     else 'announcement_delayed')
                            db.execute(
                                'INSERT INTO outcome(event,receipt,label,at,received) '
                                'VALUES(?,?,?,?,?)',
                                (f'perf-ev-{segment}-{index}', receipt, label, at + 2, at + 4))
        payload = {'scope': 'river-track', 'epoch': 1, 'from': 900, 'until': 3000,
                   'sealed_at': 100000, 'limit': 1000}
        started = time.perf_counter()
        batch = self.invoke(CREATE, payload)
        create_elapsed = time.perf_counter() - started
        self.assertEqual(batch['population'], 1000)
        self.assertEqual(batch['sampled'], 1000)

        started = time.perf_counter()
        readback = self.invoke(READ, {'batch': batch['batch'], 'limit': 1000})
        read_elapsed = time.perf_counter() - started
        self.assertLess(read_elapsed, 2.0,
                        f'readback took {read_elapsed:.3f}s (create {create_elapsed:.3f}s)')
        self.assertEqual(len(readback['items']), 1000)
        self.assertIsNone(readback['next'])
        self.assertEqual(readback['overall']['sampled'], 1000)
        for row in readback['segments']:
            self.assertEqual(row['sampled'], 200)
            self.assertEqual((row['read'], row['delayed'], row['pending']), (130, 50, 20))
            self.assertAlmostEqual(row['read_rate'], round(130 / 180, 5), places=5)
        print(f'\n[perf] create={create_elapsed*1000:.1f}ms readback={read_elapsed*1000:.1f}ms '
              f'for 1000 records')


class HttpFeedbackAuditTests(OperatorSetup, unittest.TestCase):
    def setUp(self):
        self.start()
        self.prepare()
        self.feed()
        self.api = ApiServer(('127.0.0.1', 0), self.app)
        self.addCleanup(self.api.server_close)
        self.worker = Thread(target=self.api.serve_forever, kwargs={'poll_interval': 0.02},
                             daemon=True)
        self.worker.start()
        self.addCleanup(self.api.shutdown)
        self.addCleanup(self.worker.join, 2)

    def http_request(self, method, path, body=None):
        conn = HTTPConnection(*self.api.server_address, timeout=5)
        self.addCleanup(conn.close)
        raw = json.dumps(body).encode() if body is not None else None
        headers = {'Content-Type': 'application/json'} if raw is not None else {}
        conn.request(method, path, raw, headers)
        response = conn.getresponse()
        return response.status, json.loads(response.read())

    def test_actions_discovered_and_audit_roundtrip_over_http(self):
        status, body = self.http_request('GET', '/v1/actions')
        self.assertEqual(status, 200)
        for action in (CREATE, READ, LIST):
            self.assertIn(action, body['actions'])
        with self.app.storage.connection() as db:
            db.execute(
                '''INSERT INTO dispatch_receipt(receipt,scope,segment,epoch,at,item,request_hash,result)
                   VALUES(?,?,?,?,?,?,?,?)''',
                ('http-award-1', 'river-track', 'awards', 1, 110, 'track-board', 'h', '{}'))
        payload = {'scope': 'river-track', 'epoch': 1, 'from': 100, 'until': 130,
                   'sealed_at': 200, 'batch': 'http-audit', 'limit': 100}
        status, body = self.http_request('POST', f'/v1/actions/{CREATE}', payload)
        self.assertEqual(status, 200, body)
        self.assertFalse(body['replayed'])
        self.assertTrue(body['result']['created'])
        self.assertEqual(body['result']['sampled'], 1)
        status, body = self.http_request('POST', f'/v1/actions/{CREATE}', payload)
        self.assertEqual(status, 200, body)
        self.assertFalse(body['replayed'])
        self.assertFalse(body['result']['created'])
        self.assertEqual(body['result']['batch'], 'http-audit')
        status, body = self.http_request('POST', f'/v1/actions/{READ}',
                                          {'batch': 'http-audit'})
        self.assertEqual(status, 200, body)
        self.assertEqual(body['result']['segments'][0]['segment'], 'awards')
        status, body = self.http_request('POST', f'/v1/actions/{CREATE}',
                                          {'scope': 'river-track', 'from': 10, 'until': 10})
        self.assertEqual(status, 422)
        self.assertEqual(body['error']['code'], 'invalid_action_input')


class AuditScenarioFixtureTests(OperatorSetup, unittest.TestCase):
    def setUp(self):
        self.start()

    def test_audit_demo_scenario_plays_and_freezes_story(self):
        steps = load_steps(FIXTURE_DIRECTORY / 'audit-demo.json')
        played = play(self.app, steps)
        self.assertEqual(played['passed'], len(steps))
        entries = played['steps']
        creates = [entry['result'] for entry in entries if entry['action'] == CREATE]
        reads = [entry['result'] for entry in entries if entry['action'] == READ]
        self.assertEqual(len(creates), 2)
        first_create, rerun_create = creates
        self.assertTrue(first_create['created'])
        self.assertFalse(rerun_create['created'])
        self.assertEqual(rerun_create['batch'], 'audit-demo-batch')
        segments = {row['segment']: row for row in first_create['segments']}
        self.assertEqual(segments['awards']['read'], 2)
        self.assertEqual(segments['awards']['delayed'], 1)
        self.assertAlmostEqual(segments['awards']['read_rate'], 2 / 3, places=5)
        self.assertEqual(segments['lap-race']['read_rate'], 1.0)
        self.assertEqual(segments['victory-ceremony']['read_rate'], 0.0)
        # Both post-seal reads (one before and one after the late feedback)
        # and the rerun return the frozen awards split 2 read / 1 delayed.
        for report in reads + [rerun_create]:
            awards = {row['segment']: row for row in report['segments']}['awards']
            self.assertEqual((awards['read'], awards['delayed']), (2, 1))
            self.assertEqual(report['sampled'], 5)
        late_read = reads[-1]
        late_item = next(item for item in late_read['items']
                         if item['receipt'] == 'audit-awards-3')
        self.assertEqual(late_item['state'], 'announcement_delayed')
        self.assertNotIn('audit-awards-late',
                         {item['receipt'] for item in late_read['items']})
