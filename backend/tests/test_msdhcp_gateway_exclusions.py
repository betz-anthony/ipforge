import json
from app.providers.dhcp.msdhcp import MSDHCPProvider


def _provider():
    p = MSDHCPProvider({"dhcp_server": "dc01", "winrm_host": "dc01"}, "msdhcp01")
    p.calls = []
    return p


def test_get_scope_gateway_ps_script_queries_option_3():
    p = _provider()
    p._run = lambda ps: (p.calls.append(ps), json.dumps({"Value": ["10.10.0.1"]}))[1]
    gw = p.get_scope_gateway("10.10.0.0")
    assert "-OptionId 3" in p.calls[0]
    assert "Get-DhcpServerv4OptionValue" in p.calls[0]
    assert gw == "10.10.0.1"


def test_get_scope_gateway_none_when_no_value():
    p = _provider()
    p._run = lambda ps: "[]"
    assert p.get_scope_gateway("10.10.0.0") is None


def test_get_scope_exclusions_ps_script_and_parsing():
    p = _provider()
    p._run = lambda ps: (p.calls.append(ps), json.dumps({
        "StartRange": {"IPAddressToString": "10.10.0.1"},
        "EndRange": {"IPAddressToString": "10.10.0.9"},
    }))[1]
    excl = p.get_scope_exclusions("10.10.0.0")
    assert "Get-DhcpServerv4ExclusionRange" in p.calls[0]
    assert excl == [("10.10.0.1", "10.10.0.9")]


def test_get_scope_exclusions_empty_when_none_configured():
    p = _provider()
    p._run = lambda ps: "[]"
    assert p.get_scope_exclusions("10.10.0.0") == []


_NOT_SET = ("Get-DhcpServerv4OptionValue : Failed to get option value of 3 on DHCP "
            "server dc01. FullyQualifiedErrorId : DHCP 20010,Get-DhcpServerv4OptionValue")


def test_get_scope_gateway_none_when_router_option_not_set():
    """DHCP 20010 means the scope has no router option — not a failure, so it
    must not abort the scope's exclusions fetch."""
    import pytest
    p = _provider()

    def run(ps):
        raise RuntimeError(_NOT_SET)
    p._run = run
    assert p.get_scope_gateway("10.30.96.0") is None

    def other(ps):
        raise RuntimeError("Access is denied")
    p._run = other
    with pytest.raises(RuntimeError):
        p.get_scope_gateway("10.30.96.0")


def test_get_scope_config_tolerates_option_not_set():
    p = _provider()
    calls = []

    def run(ps):
        calls.append(ps)
        if "OptionValue" in ps:
            raise RuntimeError(_NOT_SET)
        return json.dumps({"LeaseSeconds": 3600})
    p._run = run
    cfg = p.get_scope_config("10.30.96.0")
    assert cfg.options == [] and cfg.lease_seconds == 3600


def test_v6_scope_listing_not_found_means_no_v6_scopes():
    p = _provider()

    def run(ps):
        raise RuntimeError("Get-DhcpServerv6Scope : ... ObjectNotFound ... DHCP 20010")
    p._run = run
    assert p._get_v6_scopes() == []


def test_v6_scope_listing_real_failure_is_not_swallowed():
    """Access denied / timeouts must surface (so sync keeps its cache) rather
    than silently dropping every IPv6 scope."""
    import pytest
    p = _provider()

    def run(ps):
        raise RuntimeError("Access is denied")
    p._run = run
    with pytest.raises(RuntimeError, match="Access is denied"):
        p._get_v6_scopes()
    with pytest.raises(RuntimeError):
        p.get_scopes()


def test_sync_keeps_cached_scopes_when_provider_scope_listing_fails(db):
    from unittest.mock import patch
    from app import sync as sync_module
    from app.core.time import utcnow
    from app.models.cache import CachedDHCPScope
    from tests.conftest import TestingSessionLocal

    p = _provider()
    p.source = "msdhcp01"
    p._run = lambda ps: (_ for _ in ()).throw(RuntimeError("Access is denied"))
    db.add(CachedDHCPScope(scope_id="2001:db8::", name="v6", subnet_mask="/64", start_range="",
                           end_range="", ip_version=6, source="msdhcp01", synced_at=utcnow()))
    db.commit()
    with patch("app.providers.registry.get_dhcp_providers", return_value=[p]), \
         patch("app.providers.registry.get_dns_providers", return_value=[]), \
         patch("app.sync.SessionLocal", side_effect=TestingSessionLocal):
        sync_module.sync_dhcp()
    db.expire_all()
    assert db.query(CachedDHCPScope).filter_by(source="msdhcp01", scope_id="2001:db8::").count() == 1


def _batch_row(sid, router=None, excl=(), lease=3600, dns=None):
    opts = []
    if router:
        opts.append({"OptionId": 3, "Name": "Router", "Value": [router]})
    if dns:
        opts.append({"OptionId": 6, "Name": "DNS Servers", "Value": dns})
    return {"ScopeId": sid, "LeaseSeconds": lease, "Options": opts,
            "Exclusions": [{"StartRange": {"IPAddressToString": a}, "EndRange": {"IPAddressToString": b}}
                           for a, b in excl]}


def _lease_row(sid, ip, mac="aa-bb-cc-dd-ee-01", host="h1"):
    return {"ScopeId": sid, "IPAddress": {"IPAddressToString": ip}, "ClientId": mac, "HostName": host}


def _fake_server(p, config_rows, lease_rows=(), fail_when=None):
    """_run that answers config batches and lease batches from fixtures."""
    def run(ps):
        p.calls.append(ps)
        if fail_when and fail_when(ps):
            raise RuntimeError("Access is denied")
        if "Get-DhcpServerv4Lease" in ps:
            return json.dumps([r for r in lease_rows if f"'{r['ScopeId']}'" in ps])
        return json.dumps([r for r in config_rows if f"'{r['ScopeId']}'" in ps])
    p._run = run


def test_prefetch_answers_per_scope_calls_without_more_winrm_calls():
    p = _provider()
    _fake_server(p, [
        _batch_row("10.0.0.0", router="10.0.0.1", excl=[("10.0.0.2", "10.0.0.9")], dns=["10.9.9.9"]),
        _batch_row("10.0.1.0"),
    ], [_lease_row("10.0.0.0", "10.0.0.50")])
    p.prefetch_scope_data(["10.0.0.0", "10.0.1.0", "2001:db8::"])
    assert len(p.calls) == 2  # one config batch + one lease batch; v6 isn't fetched
    p._run = lambda ps: (_ for _ in ()).throw(AssertionError("unexpected per-scope call"))
    assert p.get_scope_gateway("10.0.0.0") == "10.0.0.1"
    assert p.get_scope_exclusions("10.0.0.0") == [("10.0.0.2", "10.0.0.9")]
    cfg = p.get_scope_config("10.0.0.0")
    assert [(o.code, o.value) for o in cfg.options] == [(3, "10.0.0.1"), (6, "10.9.9.9")]
    assert cfg.lease_seconds == 3600
    assert p.get_scope_gateway("10.0.1.0") is None
    assert p.get_scope_exclusions("10.0.1.0") == []
    leases = p.get_leases("10.0.0.0")
    assert [(l.ip_address, l.mac_address, l.name) for l in leases] == [("10.0.0.50", "aa-bb-cc-dd-ee-01", "h1")]
    assert p.get_leases("10.0.1.0") == []  # fetched, just empty — no per-scope call


def test_prefetch_batches_and_falls_back_per_scope_on_batch_failure():
    p = _provider()
    p._PREFETCH_BATCH = 2
    ids = [f"10.0.{i}.0" for i in range(5)]
    rows = [_batch_row(s, router=f"{s[:-1]}1") for s in ids]
    n = {"cfg": 0}

    def fail_second_config(ps):
        if "Get-DhcpServerv4Lease" in ps:
            return False
        n["cfg"] += 1
        return n["cfg"] == 2
    _fake_server(p, rows, fail_when=fail_second_config)
    p.prefetch_scope_data(ids)
    cfg_calls = [c for c in p.calls if "Get-DhcpServerv4OptionValue" in c]
    assert len(cfg_calls) == 3  # 5 scopes / batch of 2
    assert {"10.0.0.0", "10.0.1.0", "10.0.4.0"} <= set(p._config_cache)
    assert not ({"10.0.2.0", "10.0.3.0"} & set(p._config_cache))  # failed batch

    # A scope missing from the prefetch falls back to the per-scope call.
    p._run = lambda ps: json.dumps({"Value": ["10.0.2.1"]})
    assert p.get_scope_gateway("10.0.2.0") == "10.0.2.1"


def test_lease_batch_failure_falls_back_to_per_scope_leases():
    p = _provider()
    p._LEASE_BATCH = 2
    ids = ["10.0.0.0", "10.0.1.0", "10.0.2.0"]
    _fake_server(p, [_batch_row(s) for s in ids],
                 [_lease_row(s, f"{s[:-1]}5") for s in ids],
                 fail_when=lambda ps: "Get-DhcpServerv4Lease" in ps and "'10.0.2.0'" in ps)
    p.prefetch_scope_data(ids)
    assert set(p._lease_cache) == {"10.0.0.0", "10.0.1.0"}  # batch with 10.0.2.0 failed
    p._run = lambda ps: json.dumps([{"IPAddress": {"IPAddressToString": "10.0.2.5"}, "ClientId": "", "HostName": "x"}])
    assert [l.ip_address for l in p.get_leases("10.0.2.0")] == ["10.0.2.5"]


def test_scope_settings_cached_across_passes_until_ttl_or_force():
    p = _provider()
    p._config_ttl = 3600
    ids = ["10.0.0.0", "10.0.1.0"]
    _fake_server(p, [_batch_row(s, router="10.0.0.1") for s in ids])

    def cfg_calls():
        return len([c for c in p.calls if "Get-DhcpServerv4OptionValue" in c])
    p.prefetch_scope_data(ids)
    assert cfg_calls() == 1
    p.prefetch_scope_data(ids)  # still fresh: no config refetch (leases are refetched)
    assert cfg_calls() == 1
    p.prefetch_scope_data(ids + ["10.0.2.0"])  # new scope is fetched immediately
    assert cfg_calls() == 2
    p.prefetch_scope_data(ids, force=True)  # manual sync refreshes everything
    assert cfg_calls() == 3
    p._config_at = {k: v - 7200 for k, v in p._config_at.items()}  # TTL expired
    p.prefetch_scope_data(ids)
    assert cfg_calls() == 4
    assert "10.0.2.0" not in p._config_cache  # scope that disappeared is dropped
