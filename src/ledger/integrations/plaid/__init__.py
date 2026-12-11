"""Plaid adapter: Link tokens, ``/transactions/sync`` drains, webhook verification, item removal.

Factory: ``build_plaid_gateway(settings, *, transport=None, clock)``.
"""

from ledger.integrations.plaid.gateway import PlaidHttpGateway, build_plaid_gateway

__all__ = ["PlaidHttpGateway", "build_plaid_gateway"]
