"""Synthetic, offline tests: no provider or Discord access."""
import copy
from datetime import date, timedelta
from statistics import pstdev, mean

import pytest

from core.session_bars import new_record, session_time
from spy_setup.informational import VERSION, build_events

DAY = date(2026, 9, 15)
MINUTE = timedelta(minutes=1)


def record(closes, *, day=DAY, delay=5):
    result = new_record(day)
    opening = session_time(day, 9, 30)
    for index, close in enumerate(closes):
        stamp = opening + index * MINUTE
        result['bars'].append(dict(timestamp=stamp.isoformat(),
                                  available_at=(stamp + MINUTE + timedelta(seconds=delay)).isoformat(),
                                  open=close, high=close + .1, low=close - .1,
                                  close=close, volume=100))
    return result


def at(minutes, seconds=5, *, day=DAY):
    return session_time(day, 9, 30) + minutes * MINUTE + timedelta(seconds=seconds)


def kinds(events):
    return [event['kind'] for event in events]


def bb(events, timeframe):
    return [event for event in events if event['kind'].startswith('bb_')
            and event['timeframe'] == str(timeframe)]


def test_opening_range_ready_close_identity_and_no_mutation():
    data = record([100] * 15)
    before = copy.deepcopy(data)
    events = build_events(data, at(15))
    assert kinds(events) == ['opening_range_ready']
    event = events[0]
    assert event['range_high'] == 100.1
    assert event['range_low'] == 99.9
    assert event['event_at'] == at(15, 0).isoformat()
    assert event['informational'] is True
    assert event['version'] == VERSION
    assert all(part in event['id'] for part in (VERSION, str(DAY), event['kind'], event['event_at']))
    assert build_events(data, at(15, 25)) == events
    assert data == before


@pytest.mark.parametrize('seconds,expected', [(90, True), (91, False)])
def test_freshness_boundary(seconds, expected):
    assert bool(build_events(record([100] * 15), at(15, seconds))) is expected


def test_opening_range_not_early_or_backfilled():
    assert build_events(record([100] * 14), at(14)) == []
    assert build_events(record([100] * 15), at(15, 0)) == []
    data = record([100] * 15)
    data['bars'][0]['available_at'] = at(15, 91).isoformat()
    assert build_events(data, at(15, 91)) == []


def orb(events):
    return [event for event in events if event['kind'].startswith('orb_')]


def after_break(events):
    """ORB events other than the 5m break, which stays fresh for 90 seconds."""
    return [event for event in orb(events) if not event['kind'].startswith('orb_break_')]


# Range is 99.9-100.1 (flat 100 closes). 5m candles end after minutes 20, 25, 30...
@pytest.mark.parametrize('price,direction', [(102, 'above'), (98, 'below')])
def test_5m_close_outside_range_is_an_unconfirmed_break(price, direction):
    data = record([100] * 19 + [price])
    assert orb(build_events(data, at(19))) == []
    events = orb(build_events(data, at(20)))
    assert kinds(events) == [f'orb_break_{direction}']
    assert events[0]['timeframe'] == '5'
    assert events[0]['close'] == price
    assert events[0]['range_high'] == 100.1 and events[0]['range_low'] == 99.9


def test_1m_moves_between_5m_closes_do_not_notify():
    data = record([100] * 16 + [102, 102, 100, 100])
    for end in (17, 18, 19, 20):
        assert orb(build_events(data, at(end))) == []


@pytest.mark.parametrize('price,direction', [(102, 'above'), (98, 'below')])
def test_next_1m_close_beyond_line_confirms(price, direction):
    data = record([100] * 19 + [price, price])
    assert kinds(orb(build_events(data, at(21)))) == [f'orb_break_{direction}',
                                                      f'orb_confirmed_{direction}']
    events = after_break(build_events(data, at(21)))
    event = events[0]
    assert event['timeframe'] == '1'
    assert event['close'] == price
    assert event['break_close'] == price
    assert event['break_at'] == at(20, 0).isoformat()
    assert event['event_at'] == at(21, 0).isoformat()


@pytest.mark.parametrize('price,direction', [(102, 'above'), (98, 'below')])
def test_next_1m_close_back_inside_fails_and_rearms(price, direction):
    # 9:50 5m close breaks, 9:51 1m fails; 9:55 5m close outside breaks again.
    data = record([100] * 19 + [price, 100, 100, 100, 100, price, 100])
    assert kinds(after_break(build_events(data, at(21)))) == [f'orb_failed_{direction}']
    again = orb(build_events(data, at(25)))
    assert kinds(again) == [f'orb_break_{direction}']
    assert kinds(after_break(build_events(data, at(26)))) == [f'orb_failed_{direction}']


def test_close_exactly_on_line_fails_confirmation():
    data = record([100] * 19 + [102, 100.1])
    assert kinds(after_break(build_events(data, at(21)))) == ['orb_failed_above']


def test_failed_break_still_outside_at_next_5m_close_breaks_again():
    data = record([100] * 19 + [102, 100, 102, 102, 102, 102])
    assert kinds(after_break(build_events(data, at(21)))) == ['orb_failed_above']
    assert kinds(orb(build_events(data, at(25)))) == ['orb_break_above']


def test_confirmed_break_stays_quiet_until_fakeout_then_rearms():
    closes = [100] * 19 + [102] * 11            # break 9:50, confirm 9:51, still above 9:55/10:00
    closes += [100] * 5                         # 10:05 5m close back inside: fakeout, re-arm
    closes += [100] * 4 + [98, 98]              # 10:10 breaks below, 10:11 confirms
    data = record(closes)
    assert kinds(after_break(build_events(data, at(21)))) == ['orb_confirmed_above']
    for end in (25, 30):
        assert orb(build_events(data, at(end))) == []
    fakeout = orb(build_events(data, at(35)))
    assert kinds(fakeout) == ['orb_fakeout_above']
    assert fakeout[0]['timeframe'] == '5' and fakeout[0]['close'] == 100
    assert kinds(orb(build_events(data, at(40)))) == ['orb_break_below']
    assert kinds(after_break(build_events(data, at(41)))) == ['orb_confirmed_below']


def test_confirmed_break_flipping_to_other_side_is_fakeout_and_new_break():
    data = record([100] * 19 + [102] * 2 + [100] * 3 + [98])
    assert set(kinds(orb(build_events(data, at(25))))) == {'orb_fakeout_above', 'orb_break_below'}


def test_failed_confirmation_never_reports_fakeout():
    data = record([100] * 19 + [102, 100, 100, 100, 100, 100])
    assert not any('fakeout' in kind for kind in kinds(build_events(data, at(25))))


def test_confirmation_needs_a_notifiable_break():
    data = record([100] * 19 + [102, 102])
    data['bars'][19]['available_at'] = at(20, 91).isoformat()   # break arrived too late
    assert orb(build_events(data, at(21))) == []


def test_retired_one_minute_range_crossings_never_emit():
    data = record([100] * 15 + [102, 102, 98, 98])
    for end in range(16, 20):
        assert not any('cross' in kind for kind in kinds(build_events(data, at(end))))


@pytest.mark.parametrize('timeframe', [5, 10])
@pytest.mark.parametrize('last,direction', [(110, 'above'), (90, 'below')])
def test_bb_population_bands_and_21_bar_requirement(timeframe, last, direction):
    closes = [100] * (21 * timeframe)
    closes[-1] = last
    data = record(closes)
    assert bb(build_events(data, at(20 * timeframe)), timeframe) == []
    found = bb(build_events(data, at(21 * timeframe)), timeframe)
    assert len(found) == 1
    event = found[0]
    sample = [100] * 19 + [last]
    assert event['upper'] == pytest.approx(mean(sample) + 2 * pstdev(sample))
    assert event['lower'] == pytest.approx(mean(sample) - 2 * pstdev(sample))
    assert event['previous_upper'] == event['previous_lower'] == 100
    assert event['kind'] == f'bb_cross_{direction}'
    assert event['period'] == 20 and event['deviations'] == 2
    assert event['event_at'] == at(21 * timeframe, 0).isoformat()


@pytest.mark.parametrize('timeframe', [5, 10])
def test_bb_staying_outside_does_not_repeat(timeframe):
    closes = [price for price in [100] * 20 + [110, 111, 112]
              for _ in range(timeframe)]
    data = record(closes)
    assert len(bb(build_events(data, at(21 * timeframe)), timeframe)) == 1
    assert bb(build_events(data, at(23 * timeframe)), timeframe) == []


@pytest.mark.parametrize('timeframe', [5, 10])
def test_bb_requires_complete_aligned_block(timeframe):
    data = record([100] * (20 * timeframe) + [110] * timeframe)
    assert bb(build_events(data, at(21 * timeframe - 1)), timeframe) == []
    assert len(bb(build_events(data, at(21 * timeframe)), timeframe)) == 1
    assert bb(build_events(data, at(21 * timeframe + 2)), timeframe) == []


def test_returns_all_fresh_events_not_only_latest():
    data = record([100] * 209 + [110])
    events = build_events(data, at(210))
    assert set(kinds(events)) == {'orb_break_above', 'bb_cross_above'}
    assert len({e['id'] for e in events}) == 3
    assert {e['timeframe'] for e in events} == {'5', '10'}
    assert events == sorted(events, key=lambda e: (e['event_at'], e['id']))


@pytest.mark.parametrize('damage', ['missing', 'duplicate', 'bad_price', 'bad_receipt', 'other_day'])
def test_invalid_or_incomplete_evidence_fails_closed(damage):
    data = record([100] * 20 + [110])
    if damage == 'missing':
        del data['bars'][4]
    elif damage == 'duplicate':
        data['bars'].insert(4, copy.deepcopy(data['bars'][4]))
    elif damage == 'bad_price':
        data['bars'][4]['close'] = float('nan')
    elif damage == 'bad_receipt':
        data['bars'][4]['available_at'] = at(0).isoformat()
    else:
        data['bars'][4]['timestamp'] = session_time(DAY - timedelta(days=1), 9, 34).isoformat()
    assert build_events(data, at(21)) == []


@pytest.mark.parametrize('timeframe', [5, 10])
def test_receipt_gating_gap_and_late_crossing(timeframe):
    end = 21 * timeframe
    data = record([100] * (end - 1) + [110])
    data['bars'][4]['available_at'] = at(end, 80).isoformat()
    assert build_events(data, at(end)) == []
    assert bb(build_events(data, at(end, 80)), timeframe)
    data['bars'][-1]['available_at'] = at(end, 91).isoformat()
    assert build_events(data, at(end, 91)) == []


@pytest.mark.parametrize('timeframe', [5, 10])
def test_late_previous_crossing_candle_is_not_trusted(timeframe):
    end = 21 * timeframe
    data = record([100] * (end - 1) + [110])
    data['bars'][20 * timeframe - 1]['available_at'] = at(20 * timeframe, 100).isoformat()
    assert bb(build_events(data, at(end, 60)), timeframe) == []


@pytest.mark.parametrize('day', [DAY, date(2026, 11, 27)])
def test_no_postclose_events_including_early_close(day):
    from core.market_calendar import close_time
    closing = session_time(day, *close_time(day))
    count = int((closing - session_time(day, 9, 30)).total_seconds() / 60)
    data = record([100] * (count - 1) + [110], day=day)
    assert build_events(data, closing + timedelta(seconds=5)) == []


def test_nontrading_date_and_wrong_session_are_rejected():
    holiday = date(2026, 12, 25)
    assert build_events(record([100] * 21, day=holiday), at(21, day=holiday)) == []
    assert build_events(record([100] * 20 + [110]), at(21, day=DAY + timedelta(days=1))) == []


@pytest.mark.parametrize('timeframe', [5, 10])
def test_flat_bands_do_not_emit_a_touch(timeframe):
    end = 21 * timeframe
    assert bb(build_events(record([100] * end), at(end)), timeframe) == []


def test_retired_one_minute_and_unsupported_thirty_minute_bb_never_emit():
    data = record([100] * 20 + [110] + [100] * 187 + [110])
    for end in (21, 210):
        events = build_events(data, at(end))
        assert bb(events, 1) == []
        assert bb(events, 30) == []


def test_ten_minute_bb_cannot_warm_up_on_early_close():
    day = date(2026, 11, 27)
    data = record([100] * 209 + [110], day=day)
    assert bb(build_events(data, at(209, day=day)), 10) == []
    assert build_events(data, at(210, day=day)) == []
