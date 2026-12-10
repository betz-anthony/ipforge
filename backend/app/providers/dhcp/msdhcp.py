import logging
import threading
import time
from winrm.exceptions import WinRMTransportError
from app.core.mac import normalize_mac
from app.core.dhcp_options import option_name
from app.providers.dhcp.base import (
    DHCPProvider, DHCPScope, DHCPReservation, DHCPScopeConfig, DHCPScopeOption,
)
from app.providers._ps import ps_quote
from app.providers._winrm import build_session, check_result, parse_ps_json

logger = logging.getLogger(__name__)

try:
    from spnego.exceptions import BadMICError as _BadMICError
    _WINRM_RETRY = (WinRMTransportError, _BadMICError)
except ImportError:
    _WINRM_RETRY = (WinRMTransportError,)


def _is_v6(scope_id: str) -> bool:
    return ":" in scope_id


def _option_not_set(e: Exception) -> bool:
    """DHCP error 20010 — Get-DhcpServerv4OptionValue raises (ObjectNotFound)
    when the requested option simply isn't configured, which is a normal state
    rather than a failure."""
    msg = str(e)
    return "20010" in msg or "Failed to get option value" in msg


def _dash_mac(mac: str) -> str:
    """Add/Set-DhcpServerv4Reservation's -ClientId requires dash-delimited
    hex (aa-bb-cc-dd-ee-ff) — IPForge's own canonical MAC form is colon-
    delimited (core.mac.normalize_mac), which Windows rejects outright with
    a CimException rather than accepting or reformatting it."""
    return normalize_mac(mac).replace(":", "-")


def _v4_client_mac(client_id: str) -> str:
    """Get-DhcpServerv4Lease's ClientId is the raw DHCP option-61 value — for a
    normal client that's the 6-byte hardware MAC, but a client can (and newer
    Windows guest OSes commonly do) send a DUID-based client identifier for
    IPv4 instead, which is a different shape entirely. Only accept it as a MAC
    if it actually is one; otherwise leave it blank rather than mislabel it."""
    if not client_id:
        return ""
    try:
        normalize_mac(client_id)
    except ValueError:
        logger.debug("msdhcp: ClientId %r is not a MAC (likely a DUID-based client-id) — leaving blank", client_id)
        return ""
    return client_id


class MSDHCPProvider(DHCPProvider):
    def __init__(self, cfg: dict, name: str):
        self.source = name
        self._winrm_host = cfg.get("winrm_host", "")
        self._winrm_user = cfg.get("winrm_user", "")
        self._winrm_password = cfg.get("winrm_password", "")
        self._winrm_transport = cfg.get("winrm_transport", "ntlm")
        self._dhcp_server = cfg.get("dhcp_server", "")
        self._session = None
        self._lock = threading.Lock()
        # Rarely-changing per-scope settings, kept across sync passes and
        # refreshed every scope_config_ttl_seconds (default 1h) or on a forced
        # sync: {scope_id: {"options": [...], "exclusions": [...], "lease": int|None}}
        self._config_ttl = int(cfg.get("scope_config_ttl_seconds", 3600))
        self._config_cache: dict[str, dict] = {}
        self._config_at: dict[str, float] = {}
        # Leases for the current pass only, from prefetch_scope_data.
        self._lease_cache: dict[str, list[DHCPReservation]] = {}

    @property
    def session(self):
        if self._session is None:
            self._session = build_session(
                self._winrm_host,
                self._winrm_user,
                self._winrm_password,
                self._winrm_transport,
            )
        return self._session

    def _run(self, ps: str) -> str:
        with self._lock:
            try:
                result = self.session.run_ps(ps)
            except _WINRM_RETRY:
                self._session = None
                result = self.session.run_ps(ps)
            return check_result(result)

    def _parse_json(self, out: str) -> list:
        return parse_ps_json(out)

    def get_scopes(self) -> list[DHCPScope]:
        return self._get_v4_scopes() + self._get_v6_scopes()

    def _get_v4_scopes(self) -> list[DHCPScope]:
        out = self._run(
            f"Get-DhcpServerv4Scope -ComputerName {ps_quote(self._dhcp_server)} "
            "| ConvertTo-Json -Depth 3"
        )
        return [
            DHCPScope(
                scope_id=s["ScopeId"]["IPAddressToString"],
                name=s["Name"],
                subnet_mask=s["SubnetMask"]["IPAddressToString"],
                start_range=s["StartRange"]["IPAddressToString"],
                end_range=s["EndRange"]["IPAddressToString"],
                description=s.get("Description") or "",
                active=s.get("State") == "Active",
                ip_version=4,
            )
            for s in self._parse_json(out)
        ]

    def _get_v6_scopes(self) -> list[DHCPScope]:
        try:
            out = self._run(
                f"Get-DhcpServerv6Scope -ComputerName {ps_quote(self._dhcp_server)} "
                "| ConvertTo-Json -Depth 3"
            )
        except RuntimeError as e:
            # Only "nothing there" (ObjectNotFound / DHCP 20010) means this
            # server has no IPv6 scopes. Anything else (access denied,
            # timeout, ...) is a real failure: raising keeps the previous
            # scope cache instead of silently dropping every IPv6 scope.
            if "ObjectNotFound" in str(e) or "20010" in str(e):
                return []
            logger.error("msdhcp %s: Get-DhcpServerv6Scope failed: %s", self.source, e)
            raise
        return [
            DHCPScope(
                scope_id=s["Prefix"]["IPAddressToString"],
                name=s.get("Name") or s["Prefix"]["IPAddressToString"],
                subnet_mask=f"/{s.get('SubnetLength', 64)}",
                start_range="",
                end_range="",
                description=s.get("Description") or "",
                active=s.get("State") == "Active",
                ip_version=6,
            )
            for s in self._parse_json(out)
        ]

    def get_leases(self, scope_id: str) -> list[DHCPReservation]:
        if _is_v6(scope_id):
            return self._get_v6_leases(scope_id)
        cached = self._lease_cache.get(scope_id)
        if cached is not None:
            return cached
        return self._get_v4_leases(scope_id)

    @staticmethod
    def _v4_lease(scope_id: str, l: dict) -> DHCPReservation:
        return DHCPReservation(
            scope_id=scope_id,
            ip_address=l["IPAddress"]["IPAddressToString"],
            mac_address=_v4_client_mac(l.get("ClientId") or ""),
            name=l.get("HostName") or "",
        )

    def _get_v4_leases(self, scope_id: str) -> list[DHCPReservation]:
        out = self._run(
            f"Get-DhcpServerv4Lease -ScopeId {ps_quote(scope_id)} "
            f"-ComputerName {ps_quote(self._dhcp_server)} "
            "| ConvertTo-Json -Depth 3"
        )
        return [self._v4_lease(scope_id, l) for l in self._parse_json(out)]

    def _get_v6_leases(self, scope_id: str) -> list[DHCPReservation]:
        out = self._run(
            f"Get-DhcpServerv6Lease -Prefix {ps_quote(scope_id)} "
            f"-ComputerName {ps_quote(self._dhcp_server)} "
            "| ConvertTo-Json -Depth 3"
        )
        return [
            DHCPReservation(
                scope_id=scope_id,
                ip_address=l["IPAddress"]["IPAddressToString"],
                client_duid=l.get("ClientDuid") or "",
                iaid=l.get("Iaid") or 0,
                name=l.get("HostName") or "",
            )
            for l in self._parse_json(out)
        ]

    def add_reservation(self, reservation: DHCPReservation) -> None:
        if _is_v6(reservation.scope_id):
            self._run(
                f"Add-DhcpServerv6Reservation -Prefix {ps_quote(reservation.scope_id)} "
                f"-IPAddress {ps_quote(reservation.ip_address)} "
                f"-ClientDuid {ps_quote(reservation.client_duid)} "
                f"-Iaid {int(reservation.iaid)} "
                f"-Name {ps_quote(reservation.name)} "
                f"-Description {ps_quote(reservation.description)} "
                f"-ComputerName {ps_quote(self._dhcp_server)}"
            )
        else:
            self._run(
                f"Add-DhcpServerv4Reservation -ScopeId {ps_quote(reservation.scope_id)} "
                f"-IPAddress {ps_quote(reservation.ip_address)} "
                f"-ClientId {ps_quote(_dash_mac(reservation.mac_address))} "
                f"-Name {ps_quote(reservation.name)} "
                f"-Description {ps_quote(reservation.description)} "
                f"-ComputerName {ps_quote(self._dhcp_server)}"
            )

    def delete_reservation(self, scope_id: str, ip_address: str) -> None:
        if _is_v6(scope_id):
            self._run(
                f"Remove-DhcpServerv6Reservation -Prefix {ps_quote(scope_id)} "
                f"-IPAddress {ps_quote(ip_address)} "
                f"-ComputerName {ps_quote(self._dhcp_server)}"
            )
        else:
            self._run(
                f"Remove-DhcpServerv4Reservation -IPAddress {ps_quote(ip_address)} "
                f"-ComputerName {ps_quote(self._dhcp_server)}"
            )

    def update_reservation_name(self, scope_id: str, ip_address: str, name: str) -> None:
        if _is_v6(scope_id):
            self._run(
                f"Set-DhcpServerv6Reservation -IPAddress {ps_quote(ip_address)} "
                f"-Name {ps_quote(name)} "
                f"-ComputerName {ps_quote(self._dhcp_server)}"
            )
        else:
            self._run(
                f"Set-DhcpServerv4Reservation -IPAddress {ps_quote(ip_address)} "
                f"-Name {ps_quote(name)} "
                f"-ComputerName {ps_quote(self._dhcp_server)}"
            )

    def update_reservation(self, old: DHCPReservation, new: DHCPReservation) -> None:
        is_v6 = _is_v6(old.scope_id)
        # The client identifier (MAC / DUID+IAID) is the reservation's key on
        # MS DHCP — Set-* cannot change it, so fall back to delete + add.
        identifier_changed = (
            (old.client_duid != new.client_duid or old.iaid != new.iaid) if is_v6
            else old.mac_address != new.mac_address
        )
        if identifier_changed:
            self.delete_reservation(old.scope_id, old.ip_address)
            new.scope_id = old.scope_id
            try:
                self.add_reservation(new)
            except Exception:
                # The delete already committed on the live server — try to
                # restore the original reservation so a failed add doesn't
                # leave it permanently gone. Re-raise either way so the
                # caller still sees the real failure and never writes the
                # (never-applied) change into IPAM's own cache.
                try:
                    self.add_reservation(old)
                except Exception as undo_exc:
                    logger.error(
                        "msdhcp: add_reservation failed AND restoring the deleted "
                        "reservation for %s/%s also failed — it is gone from the "
                        "DHCP server: %s", old.scope_id, old.ip_address, undo_exc,
                    )
                raise
            return
        if is_v6:
            self._run(
                f"Set-DhcpServerv6Reservation -IPAddress {ps_quote(old.ip_address)} "
                f"-Name {ps_quote(new.name)} "
                f"-Description {ps_quote(new.description)} "
                f"-ComputerName {ps_quote(self._dhcp_server)}"
            )
        else:
            self._run(
                f"Set-DhcpServerv4Reservation -IPAddress {ps_quote(old.ip_address)} "
                f"-Name {ps_quote(new.name)} "
                f"-Description {ps_quote(new.description)} "
                f"-ComputerName {ps_quote(self._dhcp_server)}"
            )

    # Scopes per PowerShell round trip. Large enough to amortize WinRM session
    # setup, small enough to stay well inside the 60s operation timeout. Leases
    # use a smaller batch because one scope can hold thousands of them.
    _PREFETCH_BATCH = 20
    _LEASE_BATCH = 5

    def prefetch_scope_data(self, scope_ids: list[str], force: bool = False) -> None:
        """Bulk-fetch v4 scope data so a sync pass costs a handful of WinRM
        round trips instead of several per scope (each opens its own remote
        session and calls to one server are serialized).

        Options, exclusions and lease duration rarely change, so they are
        cached for scope_config_ttl_seconds and only stale or new scopes are
        refetched (force=True refetches all). Leases are fetched every pass.
        A scope with nothing configured (DHCP 20010) is a normal empty result;
        any other error aborts that batch, so it can never be mistaken for
        "nothing configured". A failed batch leaves whatever was cached (or
        nothing, in which case the per-scope calls are used as a fallback)."""
        ids = [s for s in scope_ids if not _is_v6(s)]
        now = time.monotonic()
        for gone in set(self._config_cache) - set(ids):
            self._config_cache.pop(gone, None)
            self._config_at.pop(gone, None)
        stale = [s for s in ids
                 if force or s not in self._config_cache
                 or now - self._config_at.get(s, 0) >= self._config_ttl]
        for i in range(0, len(stale), self._PREFETCH_BATCH):
            self._prefetch_config(stale[i:i + self._PREFETCH_BATCH], now)

        self._lease_cache = {}
        for i in range(0, len(ids), self._LEASE_BATCH):
            self._prefetch_leases(ids[i:i + self._LEASE_BATCH])

    def _prefetch_config(self, batch: list[str], now: float) -> None:
        server = ps_quote(self._dhcp_server)
        ps = (
            "$ErrorActionPreference = 'Stop'\n"
            f"@({', '.join(ps_quote(s) for s in batch)}) | ForEach-Object {{\n"
            "  $sid = $_\n"
            "  $opts = @(); $excl = @(); $lease = $null\n"
            f"  try {{ $opts = @(Get-DhcpServerv4OptionValue -ScopeId $sid -ComputerName {server}) }}\n"
            "  catch { if (\"$($_.FullyQualifiedErrorId)\" -notmatch '20010') { throw } }\n"
            f"  try {{ $excl = @(Get-DhcpServerv4ExclusionRange -ScopeId $sid -ComputerName {server}) }}\n"
            "  catch { if (\"$($_.FullyQualifiedErrorId)\" -notmatch '20010') { throw } }\n"
            f"  $sc = Get-DhcpServerv4Scope -ScopeId $sid -ComputerName {server}\n"
            "  if ($sc) { $lease = [int]$sc.LeaseDuration.TotalSeconds }\n"
            "  [pscustomobject]@{ ScopeId = $sid; LeaseSeconds = $lease; Options = $opts; Exclusions = $excl }\n"
            "} | ConvertTo-Json -Depth 5"
        )
        try:
            rows = self._parse_json(self._run(ps))
        except Exception as e:
            logger.warning("msdhcp %s: bulk scope settings fetch failed for %d scopes, "
                           "using cached/per-scope data: %s", self.source, len(batch), e)
            return
        for r in rows:
            sid = r.get("ScopeId")
            if sid:
                self._config_cache[sid] = {
                    "options": r.get("Options") or [],
                    "exclusions": r.get("Exclusions") or [],
                    "lease": r.get("LeaseSeconds"),
                }
                self._config_at[sid] = now

    def _prefetch_leases(self, batch: list[str]) -> None:
        server = ps_quote(self._dhcp_server)
        ps = (
            "$ErrorActionPreference = 'Stop'\n"
            f"@({', '.join(ps_quote(s) for s in batch)}) | ForEach-Object {{\n"
            "  $sid = $_\n"
            f"  try {{ Get-DhcpServerv4Lease -ScopeId $sid -ComputerName {server} | ForEach-Object {{\n"
            "    [pscustomobject]@{ ScopeId = $sid; IPAddress = $_.IPAddress; ClientId = $_.ClientId; HostName = $_.HostName }\n"
            "  } }\n"
            "  catch { if (\"$($_.FullyQualifiedErrorId)\" -notmatch '20010') { throw } }\n"
            "} | ConvertTo-Json -Depth 3"
        )
        try:
            rows = self._parse_json(self._run(ps))
        except Exception as e:
            logger.warning("msdhcp %s: bulk lease fetch failed for %d scopes, "
                           "using per-scope calls: %s", self.source, len(batch), e)
            return
        leases: dict[str, list[DHCPReservation]] = {sid: [] for sid in batch}
        for l in rows:
            sid = l.get("ScopeId")
            if sid in leases:
                leases[sid].append(self._v4_lease(sid, l))
        self._lease_cache.update(leases)

    @staticmethod
    def _options_from(raw: list) -> list[DHCPScopeOption]:
        options = []
        for r in raw:
            code = r.get("OptionId")
            if code is None:
                continue
            value = ", ".join(str(v) for v in (r.get("Value") or []))
            options.append(DHCPScopeOption(
                code=int(code), name=option_name(int(code), r.get("Name") or ""), value=value,
            ))
        return sorted(options, key=lambda o: o.code)

    @staticmethod
    def _exclusions_from(raw: list) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        for r in raw:
            start = (r.get("StartRange") or {}).get("IPAddressToString")
            end = (r.get("EndRange") or {}).get("IPAddressToString")
            if start and end:
                out.append((start, end))
        return out

    def get_scope_gateway(self, scope_id: str) -> str | None:
        if _is_v6(scope_id):
            return None  # v4 only for this pass
        pre = self._config_cache.get(scope_id)
        if pre is not None:
            for r in pre["options"]:
                if r.get("OptionId") == 3 and r.get("Value"):
                    return r["Value"][0]
            return None
        try:
            out = self._run(
                f"Get-DhcpServerv4OptionValue -OptionId 3 -ScopeId {ps_quote(scope_id)} "
                f"-ComputerName {ps_quote(self._dhcp_server)} | ConvertTo-Json -Depth 3"
            )
        except RuntimeError as e:
            if _option_not_set(e):
                return None  # scope has no router option
            raise
        results = self._parse_json(out)
        for r in results:
            values = r.get("Value") or []
            if values:
                return values[0]
        return None

    def get_scope_config(self, scope_id: str) -> DHCPScopeConfig:
        if _is_v6(scope_id):
            return DHCPScopeConfig()  # v4 only for this pass
        pre = self._config_cache.get(scope_id)
        if pre is not None:
            lease = pre["lease"]
            return DHCPScopeConfig(
                options=self._options_from(pre["options"]),
                lease_seconds=int(lease) if lease is not None else None,
            )
        server, scope = ps_quote(self._dhcp_server), ps_quote(scope_id)
        # Without -All this returns only options set on the scope itself.
        try:
            out = self._run(
                f"Get-DhcpServerv4OptionValue -ScopeId {scope} -ComputerName {server} "
                "| ConvertTo-Json -Depth 3"
            )
        except RuntimeError as e:
            if not _option_not_set(e):
                raise
            out = "[]"  # scope defines no options
        options = self._options_from(self._parse_json(out))
        out = self._run(
            f"Get-DhcpServerv4Scope -ScopeId {scope} -ComputerName {server} "
            "| Select-Object @{n='LeaseSeconds';e={[int]$_.LeaseDuration.TotalSeconds}} "
            "| ConvertTo-Json"
        )
        lease = None
        for r in self._parse_json(out):
            if r.get("LeaseSeconds") is not None:
                lease = int(r["LeaseSeconds"])
        return DHCPScopeConfig(options=options, lease_seconds=lease)

    def get_scope_exclusions(self, scope_id: str) -> list[tuple[str, str]]:
        if _is_v6(scope_id):
            return []  # v4 only for this pass
        pre = self._config_cache.get(scope_id)
        if pre is not None:
            return self._exclusions_from(pre["exclusions"])
        out = self._run(
            f"Get-DhcpServerv4ExclusionRange -ScopeId {ps_quote(scope_id)} "
            f"-ComputerName {ps_quote(self._dhcp_server)} | ConvertTo-Json -Depth 3"
        )
        return self._exclusions_from(self._parse_json(out))
