"""Candidate: the smallest routing unit.

The magpie foundation represents route identity as a five-tuple: provider × key/account × model ×
inbound protocol × outbound protocol. The older design coupled providers to route protocols,
forcing two endpoints on one account into separate providers with separate quota ledgers.

This module answers only a pure question: can this route accept the request, and with which outbound protocol?

Three cases:

  native      — adapter protocol matches inbound protocol (existing byte-passthrough behavior)
  endpoint    — provider declares a native base_url for the inbound protocol using the same key,
                 such as DeepSeek /anthropic; still native
  translate   — outbound protocol differs and requires IR + codec translation (explicit `translate: true`)

Translation stays disabled by default: existing OpenAI routes never accepted Anthropic requests,
   and enabling it automatically would silently change routing. Each provider explicitly opts in.
"""
from __future__ import annotations

from dataclasses import dataclass

from ..providers import protocol_of
from ..types import ModelSpec, ProviderSpec


@dataclass(frozen=True)
class Outbound:
    # Upstream protocol
    protocol: str
    # Whether codec translation is needed
    translates: bool
    # Native endpoint for this protocol; None uses the provider base_url
    base_url: str | None = None


def outbound_for(spec: ProviderSpec, inbound: str) -> Outbound | None:
    """Whether this route accepts `inbound`; return None otherwise."""
    try:
        native = protocol_of(spec.adapter)
    except ValueError:
        return None

    # Explicit provider protocol endpoints take precedence, even with the same adapter protocol.
    endpoint = (spec.protocols or {}).get(inbound)
    if endpoint:
        return Outbound(inbound, False, endpoint)

    if native == inbound:
        return Outbound(inbound, False)

    # Responses function calls, encrypted reasoning and state semantics cannot silently degrade to Chat/Messages.
    if spec.translate and "responses" not in {native, inbound}:
        return Outbound(native, True)
    return None


def reason_for(spec: ProviderSpec, inbound: str) -> str:
    """Rejection reason for routing, passed verbatim to reasons and alerts."""
    try:
        native = protocol_of(spec.adapter)
    except ValueError as exc:
        return str(exc)
    if "responses" in {native, inbound}:
        return "Responses cannot translate implicitly across protocols; declare a native protocols endpoint or select a matching adapter"
    return (
        f"Protocol mismatch (request {inbound} / adapter {spec.adapter});"
        f"For cross-protocol translation, set translate: true on the provider"
    )


@dataclass(frozen=True)
class Candidate:
    """A routable candidate identity; Router still owns ordering and admission."""

    spec: ProviderSpec
    model: ModelSpec
    outbound: Outbound

    @property
    def provider_id(self) -> str:
        return self.spec.id
