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
