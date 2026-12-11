"""QuickBooks Online adapter: OAuth with rotating refresh tokens, query/CDC snapshots,
SyncToken-checked write-back, webhook verification.

Factory: ``build_qbo_gateway(settings, *, transport=None, clock)``.
"""

from ledger.integrations.qbo.gateway import QboHttpGateway, build_qbo_gateway

__all__ = ["QboHttpGateway", "build_qbo_gateway"]
