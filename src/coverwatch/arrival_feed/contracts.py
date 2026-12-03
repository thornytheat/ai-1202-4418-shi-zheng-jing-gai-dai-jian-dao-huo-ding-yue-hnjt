from dataclasses import dataclass

from ..storage import Problem, as_object, key, number, whole

LABEL = 'arrival_hours'
CURRENT = 'h'
LEGACY = 'min'


@dataclass(frozen=True)
class ArrivalFeedObservation:
    stock_reference: str
    sampled: int
    received: int
    schema: int
    unit: str
    value: float
    origin: str
    record_id: str | None = None
    corrects: str | None = None

    @classmethod
    def read(cls, raw):
        stockbook_row = as_object(raw, 'observation')
        if stockbook_row.get('field') != LABEL:
            raise Problem('unknown_feature', LABEL)
        sampled = whole(stockbook_row.get('sampled'), 'sampled')
        received = whole(stockbook_row.get('received'), 'received')
        if received < sampled:
            raise Problem('observation_clock_order', 'received before sampling')
        unit = key(stockbook_row.get('unit'), 'unit')
        schema = whole(stockbook_row.get('schema'), 'schema', 1, 100)
        lead_time_value = number(stockbook_row.get('value'), 'value')
        record_id = stockbook_row.get('record_id')
        if record_id is not None:
            record_id = key(record_id, 'record_id')
        corrects = stockbook_row.get('corrects')
        if corrects is not None:
            corrects = key(corrects, 'corrects')
            if record_id is None:
                raise Problem('invalid_correction', 'a correction needs its own record_id')
            if corrects == record_id:
                raise Problem('invalid_correction', 'a record cannot correct itself')
        return cls(key(stockbook_row.get('identifier'), 'identifier'), sampled, received,
                   schema, unit, lead_time_value, key(stockbook_row.get('origin'), 'origin'), record_id, corrects)

    @property
    def unique_key(self):
        return self.stock_reference, self.sampled, self.received, self.schema, self.origin

    @property
    def identity(self):
        if self.record_id is not None:
            return 'record', self.origin, self.record_id
        return ('sample',) + self.unique_key


@dataclass(frozen=True)
class ArrivalFeedRetraction:
    origin: str
    record_id: str

    @classmethod
    def read(cls, raw):
        stockbook_row = as_object(raw, 'retraction')
        return cls(key(stockbook_row.get('origin'), 'origin'), key(stockbook_row.get('retracts'), 'retracts'))

    @property
    def identity(self):
        return 'record', self.origin, self.record_id


@dataclass(frozen=True)
class ArrivalFeedFeature:
    value: float
    source: str
    age: int | None
    reason: str | None
    observations: tuple[tuple[str, int], ...] = ()
    dispute: tuple[tuple[str, float], ...] = ()

    def describe(self):
        return {'field': LABEL, 'value': self.value, 'unit': CURRENT, 'source': self.source,
                'age': self.age, 'reason': self.reason, 'observations': self.observations,
                'dispute': [list(pair) for pair in self.dispute]}
