"""Live alerts stay glanceable; detailed command/replay renderers stay separate."""
from copy import deepcopy

import pytest

from spy_setup.embeds import alert_embed, snapshot_embed
from spy_setup.informational_delivery import informational_embed


def snapshot(lifecycle, direction='bullish'):
    return {'fresh': True, 'classification': {
        'available': True, 'direction': direction, 'lifecycle': lifecycle,
        'setup_id': 'example', 'phase': 'retest',
        'event_at': '2026-09-24T16:14:00+00:00',
        'bar_at': '2026-09-24T16:13:00+00:00',
        'expires_at': '2026-09-24T16:29:00+00:00',
        'trigger': 765.80, 'entry_reference': 765.86,
        'invalidation': 765.20, 'target': 767.18}}


def compact(embed):
    assert not embed.fields
    assert not embed.footer.text
    assert '\n' not in embed.description
    assert len(embed.title) < 100
    assert len(embed.description) < 200


@pytest.mark.parametrize('direction,side', [('bullish', 'CALL'), ('bearish', 'PUT')])
@pytest.mark.parametrize('lifecycle,detail', [
    ('forming', 'Retest confirmed · Not triggered'),
    ('triggered', 'Ref $765.86 · Invalid $765.20 · Target $767.18'),
    ('invalidated', '$765.20 level breached'),
    ('target_reached', '$767.18 reference reached'),
    ('expired', 'Setup window ended'),
])
def test_live_setup_lifecycles_are_compact_and_preserve_references(direction, side, lifecycle, detail):
    data = snapshot(lifecycle, direction)
    before = deepcopy(data)
    embed = alert_embed(data)
    compact(embed)
    assert f'SPY {side} SETUP · {lifecycle.replace("_", " ").upper()}' in embed.title
    assert embed.description == f'{detail} · 09:14 AM PDT'
    assert data == before
    if lifecycle == 'invalidated':
        assert embed.color.value == 0xE74C3C


def test_reversal_kind_remains_distinguishable():
    data = snapshot('forming')
    data['classification']['kind'] = 'failed_breakdown_reversal'
    embed = alert_embed(data)
    compact(embed)
    assert embed.description.startswith('Failed-breakdown reversal · ')


@pytest.mark.parametrize('fresh,available', [(False, True), (True, False), (False, False)])
def test_unavailable_alert_does_not_expose_actionable_levels(fresh, available):
    data = snapshot('triggered')
    data['fresh'] = fresh
    data['classification']['available'] = available
    embed = alert_embed(data)
    compact(embed)
    assert embed.title == '⚪ SPY UNAVAILABLE'
    assert '$' not in embed.description
    assert 'CALL' not in embed.title


def test_detailed_snapshot_still_has_levels_context_and_event_times():
    data = snapshot('triggered')
    embed = snapshot_embed(data)
    fields = {field.name: field.value for field in embed.fields}
    assert 'Confirmed close reference: 765.86' in fields['SPY levels']
    assert 'Expiry: 09:29 AM PDT' in fields['SPY levels']
    assert 'SPY context' in fields
    assert 'Unvalidated rules' in embed.footer.text


RANGE = dict(range_high=765.10, range_low=763.40, event_at='2026-09-24T16:16:00+00:00')


@pytest.mark.parametrize('direction,color,line', [('above', 0xA8E6A3, '$765.10 high'),
                                                  ('below', 0xF5A9A9, '$763.40 low')])
def test_orb_break_is_light_colored_and_asks_for_confirmation(direction, color, line):
    event = dict(RANGE, kind=f'orb_break_{direction}', direction=direction, timeframe='5', close=765.86)
    before = deepcopy(event)
    embed = informational_embed(event)
    compact(embed)
    assert embed.title.endswith(f'SPY 5m CLOSE {direction.upper()} OPENING RANGE · NEEDS 1m CONFIRM')
    assert embed.color.value == color
    assert embed.description == f'$765.86 vs {line} · 09:16 AM PDT'
    assert event == before


@pytest.mark.parametrize('direction,title,color', [
    ('above', '🟢 SPY ORB BREAKOUT CONFIRMED · CALLS', 0x2ECC71),
    ('below', '🔴 SPY ORB BREAKDOWN CONFIRMED · PUTS', 0xE74C3C)])
def test_orb_confirmation_is_full_color_with_side(direction, title, color):
    event = dict(RANGE, kind=f'orb_confirmed_{direction}', direction=direction, timeframe='1', close=765.86)
    embed = informational_embed(event)
    compact(embed)
    assert embed.title == title
    assert embed.color.value == color


def test_orb_failed_confirmation_says_back_to_watching():
    event = dict(RANGE, kind='orb_failed_above', direction='above', timeframe='1', close=765.00)
    embed = informational_embed(event)
    compact(embed)
    assert embed.title == '⚪ SPY ORB CONFIRM FAILED · BACK TO WATCHING 5m'
    assert embed.description == '1m closed $765.00, not above $765.10 high · 09:16 AM PDT'


@pytest.mark.parametrize('direction,lost', [('above', 'breakout'), ('below', 'breakdown')])
def test_orb_fakeout_warns_back_inside(direction, lost):
    event = dict(RANGE, kind=f'orb_fakeout_{direction}', direction=direction, timeframe='5', close=764.00)
    embed = informational_embed(event)
    compact(embed)
    assert embed.title == '⚠️ SPY POSSIBLE ORB FAKEOUT · 5m CLOSED BACK INSIDE'
    assert embed.color.value == 0xF1C40F
    assert embed.description == (f'$764.00 vs $763.40–$765.10 range · {lost} lost'
                                 ' · watching 5m again · 09:16 AM PDT')
