from datetime import datetime, timedelta, timezone
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from app.database import Base
from backend.services.action.m6_signal_job import freeze, read_frozen


def test_freeze_exact_calendar_and_replay(tmp_path):
    import backend.services.action.models
    engine = create_engine('sqlite:///' + str(tmp_path/'isolated.sqlite'))
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    anchor = datetime(2027, 1, 1, tzinfo=timezone.utc)
    boundary = int(anchor.timestamp()*1000)
    rows = []
    end = anchor
    for close in range(110, 100, -1):
        start = (end-timedelta(days=1)).replace(day=1)
        rows.insert(0, [int(start.timestamp()*1000), '0', '0', '0', str(close), '0', int(end.timestamp()*1000)-1])
        end = start
    calls = []
    class Client:
        def get(self, path, params):
            calls.append((path, params))
            return rows
    args = dict(authority_reader=lambda *args, **kwargs: True, client_factory=Client, clock=lambda:boundary+10000)
    assert freeze(factory, 1, '123', **args) == 'FROZEN'
    assert freeze(factory, 1, '123', **args) == 'REPLAYED'
    assert len(calls) == 1
    with factory() as session:
        assert read_frozen(session, 1, '123', '2027-01-01').long
    args['clock'] = lambda:boundary+62000
    assert freeze(factory, 1, '123', **args) == 'OUTSIDE_FREEZE_WINDOW'
