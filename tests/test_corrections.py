from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from coverwatch.desk import RestockDesk
from coverwatch.fixtures import load_scenario, load_settings, stage_initial


def observation(identifier, value, sampled, origin, record_id, corrects=None):
    row = {'identifier': identifier, 'field': 'arrival_hours', 'sampled': sampled, 'received': sampled + 10,
           'schema': 2, 'unit': 'h', 'value': value, 'origin': origin, 'record_id': record_id}
    if corrects:
        row['corrects'] = corrects
    return row


class TestCorrectionFlow(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data = load_scenario()
        self.now = self.data['query']['at']
        self.desk = RestockDesk(Path(folder.name)/'corrections.sqlite3', load_settings(), lambda: self.now)
        stage_initial(self.desk, self.data)

    def query(self, **options):
        return self.desk.search(self.data['query'] | options, 'reader')

    def correct(self, generation, rows, effective):
        return self.desk.manage('observations', {'expected_generation': generation, 'effective_at': effective, 'rows': rows})

    def test_supplier_correction_changes_the_ranking(self):
        before = self.query(request_id='before-correction')
        self.assertEqual(before['arrival_notices'][0]['identifier'], 'restock-north')
        self.correct(1, [observation('restock-north', 5.0, 1780000300, 'registered', 'n-1')], 1780000310)
        self.correct(2, [observation('restock-north', 30.0, 1780000320, 'registered', 'n-2', 'n-1')], 1780000330)
        after = self.query(request_id='after-correction')
        order = [line['identifier'] for line in after['arrival_notices']]
        self.assertEqual(order, ['restock-central', 'restock-west', 'restock-north'])
        self.assertGreater(after['arrival_notices'][-1]['signals']['value'],
                           before['arrival_notices'][0]['signals']['value'])

    def test_issued_notice_receipt_survives_correction(self):
        issued = self.query(request_id='issued-before-correction')
        self.correct(1, [observation('restock-west', 40.0, 1780000300, 'acme', 'w-1')], 1780000310)
        reread = self.desk.receipt('reader', 'issued-before-correction')
        self.assertEqual(reread, issued)
        retry = self.query(request_id='issued-before-correction')
        self.assertEqual(retry, issued)

    def test_concurrent_correction_and_sending_stay_consistent(self):
        pre = self.query(request_id='pre-concurrency')
        self.correct(1, [observation('restock-west', 4.0, 1780000300, 'acme', 'w-1')], 1780000310)
        mid = self.query(request_id='mid-concurrency')
        correction = [observation('restock-west', 40.0, 1780000320, 'acme', 'w-2', 'w-1')]
        with ThreadPoolExecutor(max_workers=6) as pool:
            searches = [pool.submit(self.query, request_id=f'during-{index}') for index in range(10)]
            self.correct(2, correction, 1780000330)
            results = [future.result() for future in searches]
        post = self.query(request_id='post-concurrency')
        by_generation = {}
        for receipt in [pre, mid, post, *results]:
            generation = receipt['binding']['query_editions']['observations']['generation']
            etas = tuple((line['identifier'], line['signals']['value']) for line in receipt['arrival_notices'])
            if generation in by_generation:
                self.assertEqual(by_generation[generation], etas)
            else:
                by_generation[generation] = etas
        self.assertEqual(set(by_generation), {1, 2, 3})
        west = {generation: dict(etas)['restock-west'] for generation, etas in by_generation.items()}
        self.assertNotEqual(west[1], west[2])
        self.assertNotEqual(west[2], west[3])
        self.assertEqual(self.desk.receipt('reader', 'pre-concurrency'), pre)

    def test_cutoff_list_arbitrates_disputed_item(self):
        self.correct(1, [observation('restock-north', 30.0, 1780000300, 'acme', 'n-1')], 1780000310)
        tight = self.query(request_id='cutoff-tight', limit=1)
        self.assertEqual([line['identifier'] for line in tight['arrival_notices']], ['restock-central'])
        self.assertEqual(tight['details']['slot_arbitration'],
                         [{'identifier': 'restock-north', 'ruling': 'released', 'reason': 'supplier_eta_disputed'}])
        self.assertEqual(tight['details']['signal_summary']['supplier_eta_disputed'], ['restock-north'])
        self.assertEqual(tight['details']['reason_counts']['supplier_eta_disputed'], 1)
        reread = self.desk.receipt('reader', 'cutoff-tight')
        self.assertEqual(reread, tight)
        self.assertEqual(reread['selection']['notice_spool'],
                         [{'key': reread['details']['delivery_keys']['restock-central'], 'supplier': '登记点2',
                           'arrival_hours': 6.0, 'confirmed': True}])
        wide = self.query(request_id='cutoff-wide')
        north = [line for line in wide['arrival_notices'] if line['identifier'] == 'restock-north'][0]
        self.assertEqual(north['reason'], 'supplier_eta_unconfirmed')
        self.assertFalse(north['confirmed'])
        self.assertEqual(wide['details']['slot_arbitration'][0]['ruling'], 'held_unconfirmed')
