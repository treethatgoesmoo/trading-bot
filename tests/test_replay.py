import asyncio
import copy
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import threading

import pytest
import config
from core import market_calendar
from core.session_bars import session_time
from spy_setup.cog import SpySetupCog
from spy_setup.replay import LABEL, MAX_ORB_EVENTS, replay_date, replay_orb_session, replay_session

DAY = date(2026, 9, 8)
NOW = session_time(date(2026, 9, 9), 10)


class Provider:
    def __init__(self, *, gap=False, fail=False, events=True):
        self.calls = []
        self.closed = False
        self.gap, self.fail, self.events = gap, fail, events
        self.responses = []

    def stock_history_ohlc(self, day, **kwargs):
        self.calls.append((day, kwargs))
        if self.fail:
            raise RuntimeError('PERMISSION_DENIED secret-token must not leak')
        count = int((session_time(day, *market_calendar.close_time(day)) - session_time(day, 9, 30)).total_seconds() / 60)
        rows = [dict(timestamp=session_time(day, 9, 30) + timedelta(minutes=i), open=100, high=101, low=99, close=100, volume=100) for i in range(count)]
        if day == DAY and self.events:
            for i, values in [(15, (100, 101.5, 100, 101.3, 200)), (16, (101.3, 101.4, 101, 101.2, 100)), (17, (101.2, 101.7, 101.1, 101.6, 200))]:
                rows[i].update(zip(('open', 'high', 'low', 'close', 'volume'), values))
        if self.gap:
            rows.pop(20)
        self.responses.append(rows)
        return rows

    def close(self):
        self.closed = True


def test_dates_default_previous_even_after_close_and_reject_bad_inputs():
    assert replay_date(None, NOW) == DAY
    assert replay_date(None, session_time(date(2026, 9, 8), 18)) == date(2026, 9, 4)  # holiday/weekend
    for value in ['2026-09-09', '2026-09-10', '2026-08-01', '2026-09-07', '2026-02-30', '26-9-8', '2026-09-08 extra']:
        with pytest.raises(ValueError):
            replay_date(value, NOW)


def test_actual_formatter_chronology_receipt_isolation_and_six_requests():
    provider = Provider()
    originals = []
    method = provider.stock_history_ohlc
    def fetch(*args, **kwargs):
        rows = method(*args, **kwargs)
        originals.append(copy.deepcopy(rows))
        return rows
    provider.stock_history_ohlc = fetch
    embeds, summary = replay_session(DAY, NOW, client_factory=lambda **_: provider)
    assert len(provider.calls) == 6 and provider.closed
    assert provider.responses == originals  # no fabricated receipts on source objects
    assert len(embeds) == 4
    assert ['FORMING' in e.title for e in embeds[:2]] == [True, True]
    assert 'TRIGGERED' in embeds[2].title and 'INVALIDATED' in embeds[3].title
    assert '1 triggered entries' in summary
    for embed in embeds:
        assert LABEL in embed.title and LABEL in embed.footer.text
        assert str(DAY) in embed.title and 'Assumes history' in embed.description
        assert 'PDT' in embed.fields[0].value and len(embed) < 6000
        assert len(embed.title) <= 256


def test_no_events_is_explicit():
    embeds, summary = replay_session(DAY, NOW, client_factory=lambda **_: Provider(events=False))
    assert embeds == [] and '0 triggered entries' in summary


@pytest.mark.parametrize('kwargs', [{'gap': True}, {'fail': True}])
def test_provider_error_or_gap_fails_closed_and_closes(kwargs):
    provider = Provider(**kwargs)
    with pytest.raises((ValueError, RuntimeError)):
        replay_session(DAY, NOW, client_factory=lambda **_: provider)
    assert provider.closed and len(provider.calls) == 1


@pytest.mark.asyncio
async def test_command_is_private_and_errors_sanitized(tmp_path):
    cog = SpySetupCog(None, data_client=object(), directory=tmp_path)
    cog._now = lambda: NOW
    cog._state = {'sentinel': 'unchanged'}
    original = copy.deepcopy(cog._state)
    ctx = SimpleNamespace(channel=SimpleNamespace(id=456), send=AsyncMock())
    with patch.object(config, 'SPX_CHANNEL_ID', 123), patch.multiple(config, ALPACA_API_KEY_ID='test', ALPACA_API_SECRET_KEY='test-secret'), patch('spy_setup.replay.replay_session', side_effect=RuntimeError('secret-token')) as run:
        await SpySetupCog.replay.callback(cog, ctx)
        run.assert_not_called()
        ctx.channel.id = 123
        await SpySetupCog.replay.callback(cog, ctx, '2026-09-09')
        run.assert_not_called()
        with patch.object(config, 'COLLECTION_ENABLED', False), patch.object(config, 'PUBLICATION_ENABLED', False):
            await SpySetupCog.replay.callback(cog, ctx)
        run.assert_called_once_with(DAY, NOW)
    assert 'secret-token' not in str(ctx.send.call_args_list)
    assert cog._state == original and not list(tmp_path.iterdir())
    assert not cog._replay_tasks


@pytest.mark.asyncio
async def test_cancel_retains_worker_until_client_closed_and_collector_independent(tmp_path):
    entered, release, closed = threading.Event(), threading.Event(), threading.Event()
    cog = SpySetupCog(None, data_client=object(), directory=tmp_path)
    cog._now = lambda: NOW
    ctx = SimpleNamespace(channel=SimpleNamespace(id=123), send=AsyncMock())
    def worker(*args):
        entered.set()
        try:
            release.wait(5)
            return [], 'done'
        finally:
            closed.set()
    with patch.object(config, 'SPX_CHANNEL_ID', 123), patch.multiple(config, ALPACA_API_KEY_ID='test', ALPACA_API_SECRET_KEY='test-secret'), patch('spy_setup.replay.replay_session', side_effect=worker):
        task = asyncio.create_task(SpySetupCog.replay.callback(cog, ctx))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            assert not cog._lock.locked()  # live collector not blocked by replay
            task.cancel()
            await asyncio.sleep(.02)
            assert not task.done() and task in cog._replay_tasks
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert closed.is_set() and not cog._replay_tasks
    assert ctx.send.await_count == 1


def test_command_bounds():
    cmd = SpySetupCog.replay
    assert not cmd._buckets.valid  # cooldown reserved only after callback validation
    assert cmd._max_concurrency.number == 1 and not cmd._max_concurrency.wait


@pytest.mark.asyncio
async def test_success_posts_ordered_embeds_then_summary_without_delivery(tmp_path):
    cog = SpySetupCog(None, data_client=object(), directory=tmp_path)
    cog._now = lambda: NOW
    cog._deliver = AsyncMock(side_effect=AssertionError('must not use live delivery'))
    ctx = SimpleNamespace(channel=SimpleNamespace(id=123), send=AsyncMock())
    embeds = [object(), object()]
    with patch.object(config, 'SPX_CHANNEL_ID', 123), patch.multiple(config, ALPACA_API_KEY_ID='test', ALPACA_API_SECRET_KEY='test-secret'), patch('spy_setup.replay.replay_session', return_value=(embeds, 'summary')):
        await SpySetupCog.replay.callback(cog, ctx)
    assert ctx.send.call_args_list[1].kwargs == {'embed': embeds[0]}
    assert ctx.send.call_args_list[2].kwargs == {'embed': embeds[1]}
    assert ctx.send.call_args_list[3].args == ('summary',)
    cog._deliver.assert_not_called()
    assert not list(tmp_path.iterdir())


def test_early_close_request_uses_calendar_and_pacific_standard_time():
    day = date(2026, 11, 27)
    now = session_time(date(2026, 11, 30), 10)
    provider = Provider(events=False)
    embeds, summary = replay_session(day, now, client_factory=lambda **_: provider)
    assert provider.calls[0][1]['end_time'] == '13:00:00'
    assert len(provider.responses[0]) == 210
    assert embeds == [] and '0 triggered entries' in summary


class OrbProvider(Provider):
    """Flat 100 range (99-101); 9:50 5m close breaks above, 9:51 confirms,
    10:05 5m close is back inside (fakeout)."""

    def stock_history_ohlc(self, day, **kwargs):
        rows = super().stock_history_ohlc(day, **kwargs)
        for i in range(19, 30):
            rows[i].update(open=101.5, high=102, low=101.2, close=101.5)
        return rows


def test_orb_replay_uses_one_request_and_real_alert_embeds():
    provider = OrbProvider(events=False)
    embeds, summary = replay_orb_session(DAY, NOW, client_factory=lambda **_: provider)
    assert len(provider.calls) == 1 and provider.closed
    titles = [embed.title.split('\n', 1)[1] for embed in embeds]
    assert titles == ['📏 SPY OPENING RANGE',
                      '↗️ SPY 5m CLOSE ABOVE OPENING RANGE · NEEDS 1m CONFIRM',
                      '🟢 SPY ORB BREAKOUT CONFIRMED · CALLS',
                      '⚠️ SPY POSSIBLE ORB FAKEOUT · 5m CLOSED BACK INSIDE']
    for embed in embeds:
        assert embed.title.startswith(f'{LABEL} | {DAY}\n') and len(embed) < 6000
        assert 'PDT' in embed.description
    assert '1 break, 1 confirmed, 1 fakeout' in summary and 'Assumes' in summary


def test_orb_replay_quiet_day_and_bad_data():
    embeds, summary = replay_orb_session(DAY, NOW, client_factory=lambda **_: Provider(events=False))
    assert len(embeds) == 1 and 'no 5m breaks' in summary  # range announcement only
    provider = Provider(gap=True)
    with pytest.raises(ValueError):
        replay_orb_session(DAY, NOW, client_factory=lambda **_: provider)
    assert provider.closed


def test_orb_replay_caps_embeds():
    class Choppy(Provider):
        def stock_history_ohlc(self, day, **kwargs):
            rows = super().stock_history_ohlc(day, **kwargs)
            for i in range(19, len(rows), 5):   # every 5m close above, next 1m back inside
                rows[i].update(high=102, close=101.5)
            return rows
    embeds, summary = replay_orb_session(DAY, NOW, client_factory=lambda **_: Choppy(events=False))
    assert len(embeds) == MAX_ORB_EVENTS and f'{MAX_ORB_EVENTS} of' in summary


@pytest.mark.asyncio
async def test_orbreplay_command_shares_private_channel_and_cooldown(tmp_path):
    cog = SpySetupCog(None, data_client=object(), directory=tmp_path)
    ctx = SimpleNamespace(channel=SimpleNamespace(id=123), send=AsyncMock())
    embeds = [SimpleNamespace()]
    with patch.object(config, 'SPX_CHANNEL_ID', 123), \
            patch.multiple(config, ALPACA_API_KEY_ID='test', ALPACA_API_SECRET_KEY='test-secret'), \
            patch('spy_setup.replay.replay_orb_session', return_value=(embeds, 'orb summary')) as run:
        await SpySetupCog.orb_replay.callback(cog, ctx)
        assert run.call_count == 1
        sent = [call.kwargs.get('embed') or call.args[0] for call in ctx.send.await_args_list]
        assert embeds[0] in sent and 'orb summary' in sent
        with pytest.raises(Exception) as blocked:
            await SpySetupCog.replay.callback(cog, ctx)
        assert 'cooldown' in type(blocked.value).__name__.lower()
    other = SimpleNamespace(channel=SimpleNamespace(id=999), send=AsyncMock())
    with patch.object(config, 'SPX_CHANNEL_ID', 123):
        await SpySetupCog.orb_replay.callback(cog, other)
    assert 'private channel' in other.send.await_args.args[0]


# 2026-09-08 closes 16:00 ET (13:00 PDT); 2026-11-27 is an early close (13:00 ET).
@pytest.mark.parametrize('day,before,after', [
    (DAY, session_time(DAY, 16, 4), session_time(DAY, 16, 5)),
    (date(2026, 11, 27), session_time(date(2026, 11, 27), 13, 4), session_time(date(2026, 11, 27), 13, 5))])
def test_orb_replay_allows_today_only_after_close(day, before, after):
    with pytest.raises(ValueError, match='after the market closes'):
        replay_date(day.isoformat(), before, allow_closed_today=True)
    assert replay_date(day.isoformat(), after, allow_closed_today=True) == day
    assert replay_date(None, after, allow_closed_today=True) == day       # default is today once closed
    assert replay_date(None, before, allow_closed_today=True) < day       # still the prior session
    with pytest.raises(ValueError, match='today/future dates are not allowed'):
        replay_date(day.isoformat(), after)                                # !replay is unchanged
    assert replay_date(None, after) < day


def test_orb_replay_today_still_rejects_future_and_non_trading_days():
    after = session_time(DAY, 17)
    for value in ['2026-09-09', '2026-09-07', '2026-08-01']:
        with pytest.raises(ValueError, match='today is allowed after the close'):
            replay_date(value, after, allow_closed_today=True)
    saturday = session_time(date(2026, 9, 12), 12)
    assert replay_date(None, saturday, allow_closed_today=True) == date(2026, 9, 11)


def test_orb_replay_runs_for_today_after_close():
    provider = OrbProvider(events=False)
    embeds, summary = replay_orb_session(DAY, session_time(DAY, 16, 30),
                                         client_factory=lambda **_: provider)
    assert len(provider.calls) == 1 and len(embeds) == 4 and str(DAY) in summary
    with pytest.raises(ValueError):
        replay_orb_session(DAY, session_time(DAY, 15), client_factory=lambda **_: OrbProvider(events=False))
