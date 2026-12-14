"""Account pool: expand **one channel template** into "one copy per account".

Why it exists
------------
In `config/providers.live.yaml` a channel has only one key (`api_key_env`),
i.e. one account and one quota. OpenCode Go quotas are granted **per account**
(5h = 20% of the monthly limit / weekly 50% / monthly 100%), so multiple accounts mean multiple quotas.

The gateway's routing, stickiness and quota ledger are already organized **per provider**, so the only
action "multi-account" needs here is: copy the same template channel N times, giving each copy its own key
and its own cache_domain.

Why cache_domain must vary per account
------------------------------
Upstream prompt caches are **isolated per account**: if two accounts share a domain, the gateway
assumes the cache is shared when in fact every request misses, and stickiness uses the domain as its key
(`router.py` writes `sticky:{cache_domain}` into `x-gateway-reason`).
Sharing one domain disguises "switched account" as "did not switch account".

Why quota_key is the slug and not the expanded id
----------------------------------------
One account may have several **protocol legs**: the same base_url exposes both an openai and an anthropic
entry point (Go does exactly this), so the config must hold two template channels. Expanding each separately gives the same account
two provider ids (`...__opencode-go2` and `..._anthropic__opencode-go2`),
while **upstream grants only one quota**.

So expansion fills `quota_key=a.slug`: each leg records its usage under the "account" key
(`ProviderSpec.ledger_key`), and both legs share one ledger. This is not fussiness: when booked separately
each leg sees only its own half of the usage and **both underestimate**, the gate closes late, and in the end the upstream
402 is the backstop (measured: go2's anthropic leg booked 0.2566, its openai leg 0.0000,
while the real consumption is the sum of the two).

WARNING: the two fields point in **opposite** directions; do not align them casually: cache_domain is **per leg** (the two legs are
two upstream entry points and their prompt caches are not shared), while quota is **per account** (one subscription, one quota).

Who writes the accounts file
----------------
Now `accounts_md.import_accounts` (`cli import-accounts`): it merges the rows that have a key from the manual ledger
`GITHUB_ACCOUNTS.md`, de-duplicating by key character for character.
Previously `OpenCode-Register/backend/export_gateway_pool.py` (exporting from that master-password-encrypted
`accounts.db`) -- that tool was retired when registration became manual work.

WARNING: this file **holds plaintext keys**; per user policy it lives at `toolbox/secret/opencodego/accounts.json` with mode 0600; each service's environment variables are kept in its own directory.

Failure direction (chosen deliberately)
--------------------
If `pool:` is configured but the file does not exist, or the file has no active account, **raise**;
never silently fall back to the template channel. Reason: falling back means answering with an account the pool does not know about,
while this request's quota, stickiness and ledger are all booked on the wrong entity, which is this repo's most
forbidden "silently answering from a different channel". To fall back, **delete the `pool:` section**; that is an explicit action.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from pathlib import Path

from .types import ProviderSpec, parse_moment

# The provider id goes into the `x-gateway-provider` response header (see app.ascii_header),
# so the slug must be pure ASCII. 32 characters is long enough and readable at a glance.
SLUG_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")

ACTIVE = "active"


class PoolError(ValueError):
    """The account pool file is invalid.

    Kept separate from ConfigError so callers can give this class of error a concrete remedy
    ("run the export script"); other config errors have no such action.
    """


@dataclass(frozen=True)
class PoolAccount:
    """One account in the pool.

    The slug doubles as: the provider id suffix, the cache_domain suffix, the **quota ledger key** (`quota_key`),
    and the readable label on the dashboard.
    It must be **stable**: use `opencode_provider_name` (`opencode-go`,
    `opencode-go2`, ...) rather than a row number or uuid, otherwise once an account changes the ledger history can no longer be read.
    """

    slug: str
    api_key: str
    label: str = ""
    workspace_id: str = ""
    status: str = ""
    # The moment this account's subscription expires (epoch seconds). None => inherit the template provider's expires_at.
    # It must be stored **per account**: accounts expanded from the same template are bought separately and expire on different dates;
    # covering all accounts with one date on the template would let the earliest expiry drag the whole channel down.
    expires_at: float | None = None


def load_accounts(path: str | Path) -> list[PoolAccount]:
    """Read the accounts file, **without filtering** by status.

    Filtering is left to the caller, which needs to know both "how many in the file" and "how many active",
    otherwise "the pool is empty" and "the file is gone" would look identical in the readings.

    :param path (str | Path): accounts file path

    :return list: all accounts in the file, in file order

    :raises PoolError: the file is missing, is not valid JSON, or its structure or fields are invalid
    """

    p = Path(path).expanduser()
    if not p.is_file():
        raise PoolError(
            f"Account pool file does not exist: {p}\n"
            f"  Generate it: python -m orchestra.cli import-accounts --accounts {p}\n"
            f"  To stop using the pool: delete the pool: section from the config (falls back to the template channel's own api_key_env)"
        )
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise PoolError(f"{p}: not valid JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise PoolError(f"{p}: top level must be an object")
    entries = raw.get("accounts")
    if not isinstance(entries, list):
        raise PoolError(f"{p}: missing accounts array")

    out: list[PoolAccount] = []
    seen: set[str] = set()
    active_keys: dict[str, str] = {}
    for idx, item in enumerate(entries):
        if not isinstance(item, dict):
            raise PoolError(f"{p}: accounts[{idx}] must be an object")
        slug = item.get("slug")
        key = item.get("api_key")
        if not isinstance(slug, str) or SLUG_PATTERN.fullmatch(slug) is None:
            raise PoolError(
                f"{p}: accounts[{idx}].slug must match {SLUG_PATTERN.pattern} and be pure ASCII, got {slug!r}"
            )
        if not isinstance(key, str) or not key.strip():
            raise PoolError(f"{p}: accounts[{idx}] ({slug}) has an empty api_key")
        if slug in seen:
            # A duplicate name would make two accounts share the id and cache_domain => the ledger would blend two quotas into one,
            # and the dashboard could not tell they are two accounts. This must be blocked hard.
            raise PoolError(f"{p}: duplicate slug {slug!r} -- id and cache_domain would both collide")
        seen.add(slug)
        if item.get("status") == ACTIVE:
            # Different slugs must not turn the same effective credential into two capacities; historical non-active records are kept.
            normalized_key = key.strip()
            if normalized_key in active_keys:
                raise PoolError(
                    f"{p}: active accounts {active_keys[normalized_key]!r} and {slug!r} use a duplicate credential; "
                    "the same credential cannot be counted as two accounts' capacity"
                )
            active_keys[normalized_key] = slug
        try:
            expires_at = parse_moment(item.get("expires_at"))
        except ValueError as exc:
            raise PoolError(
                f"{p}: accounts[{idx}] ({slug}).expires_at cannot be parsed: {exc}"
            ) from exc
        out.append(
            PoolAccount(
                slug=slug,
                api_key=key.strip(),
                label=str(item.get("label") or ""),
                workspace_id=str(item.get("workspace_id") or ""),
                status=str(item.get("status") or ""),
                expires_at=expires_at,
            )
        )
    return out


def build_variants(template: ProviderSpec, accounts: list[PoolAccount]) -> dict[str, ProviderSpec]:
    """Copy a template channel into "one copy per account".

    Four things change: id, api_key, cache_domain, **quota_key**, plus the **account's own** expiry time.
    Everything else (base_url / outbound headers / unit prices / quota windows / model table) is inherited **verbatim**,
    since those are channel attributes, not account attributes.

    `quota_key=a.slug`: the multiple protocol legs of one account (openai leg + anthropic leg)
    get different ids and cache_domains after expansion, but the **same** ledger key => they share one quota ledger.
    Setting it on a single-leg channel (template expanded only once) is harmless: the key is still this account, one-to-one with the id.
    See the module docstring for the reason.

    The expiry time is computed last: use the one written in the accounts file if present, inherit the template's only if absent. The direction cannot be reversed:
    the date on the template is the default for "when we know nothing about individual accounts"; what the account itself says is the fact.

    :param template (ProviderSpec): the template channel written in the config
    :param accounts (list): the pool accounts to expand

    :return dict: variant id => variant spec
    """

    return {
        f"{template.id}__{a.slug}": replace(
            template,
            id=f"{template.id}__{a.slug}",
            api_key=a.api_key,
            cache_domain=f"{template.cache_domain}__{a.slug}",
            quota_key=a.slug,
            expires_at=a.expires_at if a.expires_at is not None else template.expires_at,
        )
        for a in accounts
    }
