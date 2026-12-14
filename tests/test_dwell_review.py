"""Independent fake-state review of the timed-out recovery-dwell change."""
from dataclasses import replace
import socket
import pytest
from orchestra.config import ConfigError, _parse_control
from orchestra.core.groups import GroupSpec
from orchestra.router.affinity import scope_key
from test_model_pools import provider, build_router, request

ALIAS = 'agentos-superior'
START = 1_800_000_000.0


@pytest.fixture(autouse=True)
def deny_review_network(monkeypatch):
    """Keep this test module self-contained outside the isolated review harness."""
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex
    def blocked_connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            raise AssertionError('Real network access forbidden in dwell review')
        return original_connect(sock, address)
    def blocked_connect_ex(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            raise AssertionError('Real network access forbidden in dwell review')
        return original_connect_ex(sock, address)
    monkeypatch.setattr(socket.socket, 'connect', blocked_connect)
    monkeypatch.setattr(socket.socket, 'connect_ex', blocked_connect_ex)


def make(tmp_path, *, start=START, dwell=300.0, three=False):
    providers = [provider('first'), provider('second')]
    if three:
        providers.append(provider('third'))
    cfg, router, ledger = build_router(tmp_path, providers, {ALIAS: [(p.id, 'm') for p in providers]}, recovery_min_dwell_s=dwell)
    ledger.set_provider_disabled('first', True)
    assert router.select(request(ALIAS), now=start).provider.id == 'second'
    return cfg, router, ledger


@pytest.mark.parametrize('start', [0.0, START])
def test_degradation_chain_does_not_reset_origin(tmp_path, start):
    _, router, ledger = make(tmp_path, start=start, three=True)
    ledger.set_provider_disabled('second', True)
    assert router.select(request(ALIAS), now=start + 100).provider.id == 'third'
    binding = router.affinity.get(scope_key('s1', ALIAS), now=start + 100)
    assert binding.degraded_since == start
    ledger.set_provider_disabled('first', False)
    # Each level must remain bound for dwell measured from its current bound_at; retain old degraded_since for chain audit.
    # third binds at start+100 and has dwelled only 200s at start+300; retain level three.
    # At 300s dwell, start+400, recover to the restored preferred first.
    assert router.select(request(ALIAS), now=start + 300).provider.id == 'third'
    assert router.select(request(ALIAS), now=start + 400).provider.id == 'first'


def test_legacy_degraded_binding_keeps_bound_at_origin_across_chain(tmp_path):
    _, router, ledger = make(tmp_path, three=True)
    key = scope_key('s1', ALIAS)
    binding = router.affinity.get(key, now=START)
    binding.degraded_since = None  # The same compatibility path select() already supports.
    ledger.set_provider_disabled('second', True)
    assert router.select(request(ALIAS), now=START + 100).provider.id == 'third'
    assert router.affinity.get(key, now=START + 100).degraded_since == START
    ledger.set_provider_disabled('first', False)
    # Each level must remain sticky for dwell measured from current bound_at.
    # third binds at START+100 and has dwelled only 200s at START+300; retain level three.
    # At 300s dwell, START+400, recover to restored preferred first.
    assert router.select(request(ALIAS), now=START + 300).provider.id == 'third'
    assert router.select(request(ALIAS), now=START + 400).provider.id == 'first'


@pytest.mark.parametrize('raw', [None, {}, {'recovery_min_dwell_s': None}])
def test_dwell_default_is_300(raw):
    assert _parse_control(raw).recovery_min_dwell_s == 300.0


@pytest.mark.parametrize('raw, expected', [(0, 0.0), (0.25, 0.25), ('17.5', 17.5), (300, 300.0)])
def test_dwell_valid_numeric_values(raw, expected):
    assert _parse_control({'recovery_min_dwell_s': raw}).recovery_min_dwell_s == expected


@pytest.mark.parametrize('bad', [-1, float('nan'), float('inf'), float('-inf'), True, False, 'bad', [], {}])
def test_dwell_invalid_values_fail_with_config_error(bad):
    with pytest.raises(ConfigError, match='recovery_min_dwell_s'):
        _parse_control({'recovery_min_dwell_s': bad})


def test_dwell_suppresses_preferred_check_only_until_exact_boundary(tmp_path, monkeypatch):
    _, router, ledger = make(tmp_path)
    ledger.set_provider_disabled('first', False)
    calls = []
    original = router._preferred_ordered_plan
    def counted(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)
    monkeypatch.setattr(router, '_preferred_ordered_plan', counted)
    assert router.select(request(ALIAS), now=START + 299.999).provider.id == 'second'
    assert calls == []
    assert router.select(request(ALIAS), now=START + 300).provider.id == 'first'
    assert calls == [1]


@pytest.mark.parametrize('block', ['disabled', 'quota', 'breaker', 'half_open'])
def test_recovery_still_checks_preferred_gates_after_dwell(tmp_path, monkeypatch, block):
    _, router, ledger = make(tmp_path)
    if block != 'disabled':
        ledger.set_provider_disabled('first', False)
    if block == 'quota':
        ledger.record('first', 1001, now=START)
    elif block == 'breaker':
        router.breaker.open_for('first', 600, START)
    elif block == 'half_open':
        router.breaker.open_for('first', 300, START)
    calls = []
    original = router._preferred_ordered_plan
    def counted(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)
    monkeypatch.setattr(router, '_preferred_ordered_plan', counted)
    result = router.select(request(ALIAS), now=START + 301)
    assert calls == [1]  # Unlike the old test, this must actually reach recovery logic.
    assert result.provider.id == 'second' and result.stuck_to_session
    assert not router.breaker.probe_held('first', START + 301)


@pytest.mark.parametrize('block', ['disabled', 'breaker', 'quota'])
def test_dwell_never_keeps_an_unusable_current_provider(tmp_path, block):
    _, router, ledger = make(tmp_path)
    ledger.set_provider_disabled('first', False)
    if block == 'disabled':
        ledger.set_provider_disabled('second', True)
    elif block == 'breaker':
        router.breaker.open_for('second', 600, START)
    else:
        ledger.record('second', 1001, now=START)
    assert router.select(request(ALIAS), now=START + 1).provider.id == 'first'


def test_new_sessions_are_not_delayed_by_another_sessions_dwell(tmp_path):
    _, router, ledger = make(tmp_path)
    ledger.set_provider_disabled('first', False)
    assert router.select(request(ALIAS), now=START + 1).provider.id == 'second'
    assert router.select(request(ALIAS, 'new-session'), now=START + 1).provider.id == 'first'


def test_ordered_non_role_group_obeys_dwell(tmp_path):
    first, second = provider('first'), provider('second')
    cfg, router, ledger = build_router(tmp_path, [first, second], {})
    cfg.groups['ordered'] = GroupSpec(name='ordered', members=(('first', 'm'), ('second', 'm')), routing='order')
    ledger.set_provider_disabled('first', True)
    assert router.select(request('ordered'), now=START).provider.id == 'second'
    ledger.set_provider_disabled('first', False)
    assert router.select(request('ordered'), now=START + 1).provider.id == 'second'
    assert router.select(request('ordered'), now=START + 300).provider.id == 'first'


def test_plain_alias_remains_sticky_without_dwell_recovery(tmp_path):
    cfg, router, ledger = make(tmp_path)
    cfg.aliases['plain'] = replace(cfg.aliases[ALIAS], name='plain')
    assert router.select(request('plain'), now=START).provider.id == 'second'
    ledger.set_provider_disabled('first', False)
    result = router.select(request('plain'), now=START + 301)
    assert result.provider.id == 'second' and result.stuck_to_session
    assert 'recovery-dwell' not in result.reason


def test_recovery_clears_origin_for_later_fresh_degradation(tmp_path):
    _, router, ledger = make(tmp_path)
    ledger.set_provider_disabled('first', False)
    assert router.select(request(ALIAS), now=START + 300).provider.id == 'first'
    key = scope_key('s1', ALIAS)
    assert router.affinity.get(key, now=START + 300).degraded_since is None
    ledger.set_provider_disabled('first', True)
    assert router.select(request(ALIAS), now=START + 400).provider.id == 'second'
    assert router.affinity.get(key, now=START + 400).degraded_since == START + 400


def test_clock_rollback_does_not_force_early_recovery(tmp_path):
    _, router, ledger = make(tmp_path)
    ledger.set_provider_disabled('first', False)
    result = router.select(request(ALIAS), now=START - 10)
    assert result.provider.id == 'second'
    assert 'remaining=300.0s' in result.reason


def test_network_blocker_is_active():
    with socket.socket() as sock, pytest.raises(AssertionError, match='network access forbidden'):
        sock.connect(('127.0.0.1', 9))
