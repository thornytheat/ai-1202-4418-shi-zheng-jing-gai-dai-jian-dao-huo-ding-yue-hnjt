from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from coverwatch.fixtures import load_scenario, load_settings
from coverwatch.storage import RestockLedger
from coverwatch.stock_notices.contracts import StockNoticesEntry
from coverwatch.arrival_feed.service import ArrivalFeedObservations


class TestSignal(unittest.TestCase):
    def setUp(self):
        self.root = TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.ledger = RestockLedger(Path(self.root.name)/'features.sqlite3')
        self.settings = load_settings()
        self.features = ArrivalFeedObservations(self.settings)
        scenario = load_scenario()
        self.feature_input = scenario['observations']
        self.clock = scenario['query']['at']
        self.entries = tuple(StockNoticesEntry.read(row) for row in scenario['catalog']['changes'])

    def load(self, rows=None):
        data = self.feature_input if rows is None else self.feature_input | {'rows':rows}
        with self.ledger.transaction(writing=True) as tx:
            return self.features.append(tx, data)

    def resolve(self, time=None):
        with self.ledger.transaction() as tx:
            return self.features.at(tx, self.entries, self.clock if time is None else time)

    def test_observation_kilounit_calibrates_at_legacy_schema(self):
        first = self.load()
        _, value = self.resolve()
        expected = self.feature_input['rows'][1]['value'] * self.settings['legacy_factor']
        legacy = value[self.entries[1].stock_reference]
        self.assertAlmostEqual(legacy.value, expected, places=5)
        self.assertIsNone(legacy.reason)
        self.assertEqual(first['stored'], 4)

    def test_future_and_late_arrival_never_enter_early_decision(self):
        # TRAP-42
        row = self.feature_input['rows'][0]
        new = dict(row, sampled=self.clock-30, received=self.clock+30, value=row['value']+500)
        future = dict(row, sampled=self.clock+5, received=self.clock+10, value=row['value']+600)
        self.load([row, new, future])
        identifier = self.entries[0].stock_reference
        self.assertAlmostEqual(self.resolve()[1][identifier].value, row['value'])
        self.assertNotEqual(self.resolve(self.clock+31)[1][identifier].value,row['value'])

    def test_outside_ttl_uses_catalog_baseline(self):
        self.load()
        latest = self.feature_input['rows'][0]['sampled']
        feature = self.resolve(latest+self.settings['feature_ttl'])[1][self.entries[0].stock_reference]
        self.assertEqual(feature.reason, 'expired_observation')
        self.assertEqual(feature.value, self.entries[0].fallback_arrival_hours)

    def test_unsupported_schema_is_explicit(self):
        other_version = dict(self.feature_input['rows'][0], schema=9)
        self.load([other_version])
        _, values = self.resolve()
        self.assertEqual(values[self.entries[0].stock_reference].reason, 'incompatible_schema')
        self.assertEqual(values[self.entries[1].stock_reference].reason, 'no_observation_as_of')

    def test_conflicts_are_retired_instead_of_overwriting(self):
        first = self.feature_input['rows'][0]
        stamped = self.load([first, dict(first, value=0 if first['value'] else 1)])
        self.assertEqual(stamped['stored'], 0)
        self.assertEqual([row['reason'] for row in stamped['rejected']], ['conflicting_observation']*2)

    def test_duplicate_observation_is_stored_once(self):
        repeated = self.feature_input['rows'][1]
        result = self.load([repeated, repeated])
        self.assertEqual(result['stored'], 1)
        self.assertFalse(result['rejected'])


class TestCorrections(unittest.TestCase):
    def setUp(self):
        self.root = TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.ledger = RestockLedger(Path(self.root.name)/'corrections.sqlite3')
        self.settings = load_settings()
        self.features = ArrivalFeedObservations(self.settings)
        scenario = load_scenario()
        self.clock = scenario['query']['at']
        self.entries = tuple(StockNoticesEntry.read(row) for row in scenario['catalog']['changes'])
        self.load(scenario['observations']['rows'], 0)

    def row(self, identifier, value, sampled, origin='acme', record_id=None, corrects=None):
        data = {'identifier': identifier, 'field': 'arrival_hours', 'sampled': sampled, 'received': sampled + 25,
                'schema': 2, 'unit': 'h', 'value': value, 'origin': origin}
        if record_id is not None:
            data['record_id'] = record_id
        if corrects is not None:
            data['corrects'] = corrects
        return data

    def load(self, rows, generation, effective=1780000000):
        document = {'expected_generation': generation, 'effective_at': effective, 'rows': rows}
        with self.ledger.transaction(writing=True) as tx:
            return self.features.append(tx, document)

    def resolve(self, identifier):
        with self.ledger.transaction() as tx:
            return self.features.at(tx, self.entries, self.clock)[1][identifier]

    def stored(self):
        with self.ledger.transaction() as tx:
            return tx.edition('observations')

    def test_correction_replaces_superseded_record(self):
        self.load([self.row('restock-north', 3.0, 1780000300, record_id='n-1')], 1)
        self.load([self.row('restock-north', 9.0, 1780000320, record_id='n-2', corrects='n-1')], 2)
        edition = self.stored()
        records = [row.get('record_id') for row in edition.value['rows'] if row['origin'] == 'acme']
        self.assertEqual(records, ['n-2'])
        self.assertIn({'origin': 'acme', 'record_id': 'n-1'}, edition.value['retired'])
        feature = self.resolve('restock-north')
        self.assertEqual(feature.observations, (('acme', 1780000320), ('registered', 1780000240)))
        self.assertGreater(feature.value, 3.0)

    def test_correction_retry_is_applied_once(self):
        correction = self.row('restock-north', 9.0, 1780000320, record_id='n-2', corrects='n-1')
        first = self.load([correction], 1)
        retry = self.load([correction], 2)
        self.assertEqual(retry['edition'], first['edition'])
        self.assertEqual(retry['stored'], first['stored'])
        self.assertFalse(retry['rejected'])

    def test_duplicate_correction_in_one_batch_stored_once(self):
        correction = self.row('restock-north', 9.0, 1780000320, record_id='n-2', corrects='n-1')
        result = self.load([correction, correction], 1)
        self.assertEqual(result['stored'], 5)
        self.assertFalse(result['rejected'])

    def test_retraction_before_original_blocks_late_record(self):
        self.load([{'operation': 'withdraw', 'origin': 'acme', 'retracts': 'n-1'}], 1)
        late = self.load([self.row('restock-north', 3.0, 1780000300, record_id='n-1')], 2)
        self.assertEqual(late['rejected'], [{'row': 1, 'reason': 'record_retracted'}])
        self.assertEqual(late['stored'], 4)
        feature = self.resolve('restock-north')
        self.assertEqual(feature.observations, (('registered', 1780000240),))
        self.assertAlmostEqual(feature.value, 2.0)

    def test_retraction_removes_stored_record(self):
        self.load([self.row('restock-north', 3.0, 1780000300, record_id='n-1')], 1)
        self.load([{'operation': 'withdraw', 'origin': 'acme', 'retracts': 'n-1'}], 2)
        self.assertEqual(self.resolve('restock-north').observations, (('registered', 1780000240),))

    def test_correction_supersedes_late_original(self):
        self.load([self.row('restock-north', 9.0, 1780000320, record_id='n-2', corrects='n-1')], 1)
        late = self.load([self.row('restock-north', 3.0, 1780000300, record_id='n-1')], 2)
        self.assertEqual(late['rejected'], [{'row': 1, 'reason': 'record_retracted'}])
        self.assertNotIn(('acme', 1780000300), self.resolve('restock-north').observations)

    def test_record_id_conflict_is_retired(self):
        self.load([self.row('restock-north', 3.0, 1780000300, record_id='n-1')], 1)
        conflict = self.load([self.row('restock-north', 4.0, 1780000310, record_id='n-1')], 2)
        self.assertEqual(conflict['rejected'], [{'row': 1, 'reason': 'conflicting_observation'}])
        self.assertEqual(self.resolve('restock-north').observations, (('acme', 1780000300), ('registered', 1780000240)))

    def test_contradictory_suppliers_mark_dispute(self):
        self.load([self.row('restock-north', 3.0, 1780000300, origin='acme', record_id='n-1'),
                   self.row('restock-north', 30.0, 1780000310, origin='globex', record_id='n-9')], 1)
        feature = self.resolve('restock-north')
        self.assertEqual(feature.dispute, (('acme', 3.0), ('globex', 30.0), ('registered', 2.0)))
        self.assertIsNone(feature.reason)

    def test_close_supplier_estimates_stay_confirmed(self):
        self.load([self.row('restock-north', 3.0, 1780000300, origin='acme', record_id='n-1'),
                   self.row('restock-north', 4.0, 1780000310, origin='globex', record_id='n-9')], 1)
        self.assertEqual(self.resolve('restock-north').dispute, ())
