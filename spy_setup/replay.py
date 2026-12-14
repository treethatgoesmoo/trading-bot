"""Explicit historical simulation. Never imports the live store or delivery queue."""
from datetime import date, timedelta
import re
import logging
import time
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

from core import market_calendar
from core.session_bars import new_record, session_time, update_record, utc
from core.alpaca_client import AlpacaClient
from spy_setup.signals import VERSION, build_snapshot, preceding_sessions, state_key
from spy_setup.embeds import snapshot_embed

LABEL = 'REPLAY — NOT A LIVE SIGNAL'
ASSUMPTION = 'Assumes history ready before open and each candle received 5 seconds after close. Not observed live alerts, fills or option returns.'
MAX_EVENTS = 10


TODAY_SETTLE = timedelta(minutes=5)


def _today_closed(today, now):
    """True once today's full session (including early closes) has settled."""
    return (market_calendar.is_trading_day(today)
            and utc(now) >= session_time(today, *market_calendar.close_time(today)) + TODAY_SETTLE)


def replay_date(value, now, *, allow_closed_today=False):
    """Prior trading session within 30 days; optionally today once it has closed."""
    today = utc(now).astimezone(market_calendar.ET).date()
    today_ok = allow_closed_today and _today_closed(today, now)
    if value is None:
        day = today if today_ok else today - timedelta(days=1)
        while not market_calendar.is_trading_day(day):
            day -= timedelta(days=1)
    else:
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
            raise ValueError('Use a YYYY-MM-DD date, for example 2026-09-08.')
        try:
            day = date.fromisoformat(value)
        except ValueError:
            raise ValueError('Invalid calendar date.') from None
    if day == today and today_ok:
        return day
    if allow_closed_today and day == today and market_calendar.is_trading_day(today):
        settle = (session_time(today, *market_calendar.close_time(today)) + TODAY_SETTLE)
        raise ValueError("Today's session can be replayed from "
                         f"{settle.astimezone(ZoneInfo('America/Los_Angeles')).strftime('%I:%M %p %Z')}, "
                         'after the market closes.')
    if not today - timedelta(days=30) <= day < today or not market_calendar.is_trading_day(day):
        raise ValueError('Choose a prior trading session within the last 30 calendar days'
                         + ('; today is allowed after the close' if allow_closed_today else
                            '; today/future dates are not allowed') + '.')
    return day


def replay_session(day, now, *, client_factory=None):
    """Six sequential requests, isolated client, in-memory normalized evidence only."""
    replay_date(day.isoformat(), now)
    client = (client_factory or AlpacaClient)(purpose='unspecified')
    records = {}
    try:
        for index, session in enumerate([day, *preceding_sessions(day)], 1):
            started = time.monotonic()
            logger.info('Replay fetching target=%s session=%s request=%d/6', day, session, index)
            closing = session_time(session, *market_calendar.close_time(session))
            bars = client.stock_history_ohlc(session, end_time=closing.astimezone(market_calendar.ET).strftime('%H:%M:%S'))
            record = new_record(session)
            update_record(record, bars, now, data_cutoff=closing)
            expected = int((closing - session_time(session, 9, 30)).total_seconds() / 60)
            if (len(record['bars']) != expected or any(
                    utc(row['timestamp']) != session_time(session, 9, 30) + timedelta(minutes=i)
                    for i, row in enumerate(record['bars']))):
                raise ValueError('Incomplete historical session; replay aborted.')
            records[session] = record
            logger.info('Replay fetched session=%s bars=%d elapsed=%.2fs', session, len(record['bars']), time.monotonic() - started)
    finally:
        client.close()
    # Copies only: never falsify receipts in normalized evidence, even in memory.
    current = dict(records[day], bars=[dict(row, available_at=(utc(row['timestamp']) + timedelta(seconds=65)).isoformat())
                                    for row in records[day]['bars']])
    history = [dict(row, available_at=session_time(day, 9, 29).isoformat())
               for session in preceding_sessions(day) for row in records[session]['bars']]
    embeds, seen, triggered = [], set(), 0
    closing = session_time(day, *market_calendar.close_time(day))
    # Discover candidate event times, then independently recompute and apply the
    # live current-classification gate at each time. Never enqueue raw events.
    candidates = build_snapshot(current, history, closing - timedelta(seconds=1))['events']
    for event in candidates:
        at = utc(event['event_at']) + timedelta(seconds=5)
        if at >= closing:
            continue
        snapshot = build_snapshot(current, history, at)
        classification = snapshot['classification']
        if not (snapshot['fresh'] and classification.get('available') and classification.get('setup_id')):
            continue
        key = tuple(sorted(state_key(classification).items()))
        if key in seen or not 0 <= (at - utc(classification['event_at'])).total_seconds() <= 90:
            continue
        seen.add(key)
        triggered += classification['lifecycle'] == 'triggered'
        if len(embeds) < MAX_EVENTS:
            embed = snapshot_embed(snapshot)
            embed.title = f'{LABEL} | {day}\n{embed.title}'
            embed.description = f'{ASSUMPTION}\n\n{embed.description}'
            embed.set_footer(text=f'{LABEL} | {day} | {VERSION} | Unvalidated rules; historical simulation only.')
            embeds.append(embed)
    logger.info('Replay computed session=%s transitions=%d triggered=%d shown=%d', day, len(seen), triggered, len(embeds))
    return embeds, f'{LABEL} | {day} | {VERSION}\n{len(seen)} transitions; {triggered} triggered entries; {len(embeds)} shown (cap {MAX_EVENTS}).\n{ASSUMPTION}'


ORB_KINDS = ('opening_range_ready', 'orb_')
MAX_ORB_EVENTS = 25


def replay_orb_session(day, now, *, client_factory=None):
    """ORB-flow replay: one request, isolated client, real informational embeds.

    Accepts today's session once it has closed (plus a five-minute settle).
    Recomputes the live informational rules one minute at a time, as if each
    candle arrived five seconds after its close, and keeps the opening-range
    and ORB break/confirm/fail/fakeout events. Nothing is written or journaled.
    """
    from spy_setup.informational import VERSION as INFO_VERSION, build_events
    from spy_setup.informational_delivery import informational_embed
    replay_date(day.isoformat(), now, allow_closed_today=True)
    client = (client_factory or AlpacaClient)(purpose='unspecified')
    opening = session_time(day, 9, 30)
    closing = session_time(day, *market_calendar.close_time(day))
    try:
        started = time.monotonic()
        logger.info('ORB replay fetching session=%s request=1/1', day)
        bars = client.stock_history_ohlc(day, end_time=closing.astimezone(market_calendar.ET).strftime('%H:%M:%S'))
        record = new_record(day)
        update_record(record, bars, now, data_cutoff=closing)
        expected = int((closing - opening).total_seconds() / 60)
        if (len(record['bars']) != expected or any(
                utc(row['timestamp']) != opening + timedelta(minutes=i)
                for i, row in enumerate(record['bars']))):
            raise ValueError('Incomplete historical session; replay aborted.')
        logger.info('ORB replay fetched session=%s bars=%d elapsed=%.2fs', day, len(record['bars']), time.monotonic() - started)
    finally:
        client.close()
    # Copies only: never falsify receipts in normalized evidence, even in memory.
    current = dict(record, bars=[dict(row, available_at=(utc(row['timestamp']) + timedelta(seconds=65)).isoformat())
                                 for row in record['bars']])
    seen, found = set(), []
    for minute in range(15, expected):
        at = opening + timedelta(minutes=minute, seconds=5)
        for event in build_events(current, at):
            if event['kind'].startswith(ORB_KINDS) and event['id'] not in seen:
                seen.add(event['id'])
                found.append(event)
    counts = {}
    for event in found:
        name = event['kind'].replace('_above', '').replace('_below', '')
        counts[name] = counts.get(name, 0) + 1
    embeds = []
    for event in found[:MAX_ORB_EVENTS]:
        embed = informational_embed(event)
        embed.title = f'{LABEL} | {day}\n{embed.title}'
        embeds.append(embed)
    breakdown = ', '.join(f'{count} {name.replace("orb_", "").replace("_", " ")}'
                          for name, count in counts.items() if name.startswith('orb_')) or 'no 5m breaks'
    logger.info('ORB replay computed session=%s events=%d shown=%d', day, len(found), len(embeds))
    summary = (f'{LABEL} | {day} | {INFO_VERSION} ORB flow\n{breakdown}; '
               f'{len(embeds)} of {len(found)} events shown (cap {MAX_ORB_EVENTS}).\n{ASSUMPTION}')
    return embeds, summary
