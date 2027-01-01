"""Agent-Ready policy defaults, fail-closed env parsing, and discovery text renderers."""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass

LOGGER = logging.getLogger("quorumrelay.agent_ready")

DEFAULT_RATE_LIMIT_PER_MINUTE = 60
MAX_RATE_LIMIT_PER_MINUTE = 600
MAX_RATE_LIMIT_KEYS = 1024

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})


@dataclass(frozen=True)
class AgentAccessPolicy:
    """Operator-controlled agent access policy for a QuorumRelay service."""

    public_agents_enabled: bool = True
    ai_training_allowed: bool = False
    delegated_agents_enabled: bool = False
    rate_limit_per_minute: int = DEFAULT_RATE_LIMIT_PER_MINUTE

    def clamped(self) -> AgentAccessPolicy:
        limit = self.rate_limit_per_minute
        if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= MAX_RATE_LIMIT_PER_MINUTE):
            LOGGER.warning(
                "Invalid agent rate_limit_per_minute=%r; resetting to default %d.",
                limit,
                DEFAULT_RATE_LIMIT_PER_MINUTE,
            )
            limit = DEFAULT_RATE_LIMIT_PER_MINUTE
        return AgentAccessPolicy(
            public_agents_enabled=bool(self.public_agents_enabled),
            ai_training_allowed=bool(self.ai_training_allowed),
            delegated_agents_enabled=bool(self.delegated_agents_enabled),
            rate_limit_per_minute=limit,
        )


def env_flag(name: str, *, default: bool) -> bool:
    """Parse a boolean env var, failing closed (False) with a warning on typos."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    norm = raw.strip().lower()
    if norm in _TRUTHY:
        return True
    if norm in _FALSY:
        return False
    LOGGER.warning(
        "Unrecognized boolean value %r for %s; failing closed to False.",
        raw,
        name,
    )
    return False


def env_public_agents_forced_off(prefix: str = "QUORUMRELAY") -> bool:
    """Return True when the environment explicitly disables public agent access.

    An explicit falsy value (or an unrecognized value, which fails closed) wins
    over a persisted sidecar policy that says public agent access is on.
    """
    p = prefix.rstrip("_")
    raw = os.getenv(f"{p}_PUBLIC_AGENTS_ENABLED")
    if raw is None or not raw.strip():
        return False
    return raw.strip().lower() not in _TRUTHY


def load_policy_from_env(prefix: str = "QUORUMRELAY") -> AgentAccessPolicy:
    """Load default AgentAccessPolicy from prefixed environment variables."""
    p = prefix.rstrip("_")
    public_enabled = env_flag(f"{p}_PUBLIC_AGENTS_ENABLED", default=True)
    ai_training = env_flag(f"{p}_AI_TRAINING_ALLOWED", default=False)
    delegated_enabled = env_flag(f"{p}_DELEGATED_AGENTS_ENABLED", default=False)
    raw_limit = os.getenv(f"{p}_AGENT_RATE_LIMIT_PER_MINUTE")
    limit = DEFAULT_RATE_LIMIT_PER_MINUTE
    if raw_limit and raw_limit.strip():
        try:
            limit = int(raw_limit.strip())
        except ValueError:
            LOGGER.warning(
                "Invalid integer %r for %s_AGENT_RATE_LIMIT_PER_MINUTE; using default %d.",
                raw_limit,
                p,
                DEFAULT_RATE_LIMIT_PER_MINUTE,
            )
    return AgentAccessPolicy(
        public_agents_enabled=public_enabled,
        ai_training_allowed=ai_training,
        delegated_agents_enabled=delegated_enabled,
        rate_limit_per_minute=limit,
    ).clamped()


class SlidingWindowRateLimiter:
    """Bounded in-memory per-client sliding-window rate limiter (monotonic clock)."""

    def __init__(
        self,
        *,
        limit_per_minute: int = DEFAULT_RATE_LIMIT_PER_MINUTE,
        window_seconds: float = 60.0,
        max_keys: int = MAX_RATE_LIMIT_KEYS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._limit = max(1, limit_per_minute)
        self._window = max(1.0, window_seconds)
        self._max_keys = max(1, max_keys)
        self._clock = clock
        self._lock = threading.Lock()
        self._buckets: OrderedDict[str, deque[float]] = OrderedDict()

    def check(self, key: str, *, limit_per_minute: int | None = None) -> tuple[bool, int]:
        """Return ``(allowed, retry_after_seconds)`` for ``key``."""
        now = self._clock()
        cutoff = now - self._window
        limit = self._limit
        if (
            limit_per_minute is not None
            and not isinstance(limit_per_minute, bool)
            and isinstance(limit_per_minute, int)
            and 1 <= limit_per_minute <= MAX_RATE_LIMIT_PER_MINUTE
        ):
            limit = limit_per_minute
        with self._lock:
            if key in self._buckets:
                self._buckets.move_to_end(key)
            elif len(self._buckets) >= self._max_keys:
                self._evict_stale(cutoff)
                if len(self._buckets) >= self._max_keys:
                    self._evict_one(limit)
            bucket = self._buckets.setdefault(key, deque())
            self._buckets.move_to_end(key)
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= limit:
                retry_after = max(1, math.ceil(self._window - (now - bucket[0])))
                return False, retry_after
            bucket.append(now)
            return True, 0

    def _evict_stale(self, cutoff: float) -> None:
        stale = [k for k, dq in self._buckets.items() if not dq or dq[-1] <= cutoff]
        for k in stale:
            del self._buckets[k]

    def _evict_one(self, limit: int) -> None:
        # Prefer evicting the least-recently-used client that is still under its
        # limit so an actively rate-limited client is not reset by key pressure.
        victim = next((k for k, dq in self._buckets.items() if len(dq) < limit), None)
        if victim is None:
            victim = next(iter(self._buckets))
        del self._buckets[victim]


def render_content_signal(policy: AgentAccessPolicy) -> str:
    """Return Content-Signal directive values matching the active policy."""
    search_val = "yes" if policy.public_agents_enabled else "no"
    input_val = "yes" if policy.public_agents_enabled else "no"
    train_val = "yes" if policy.ai_training_allowed else "no"
    return f"search={search_val}, ai-input={input_val}, ai-train={train_val}"


def render_robots_txt(
    policy: AgentAccessPolicy,
    *,
    allow_paths: Sequence[str] = ("/api/v1/public/", "/health", "/llms.txt"),
    disallow_paths: Sequence[str] = ("/api/v1/agent/", "/api/staff/", "/api/admin/"),
    sitemap_url: str | None = None,
) -> str:
    """Render /robots.txt emitting Content-Signal with Allow rules before Disallow."""
    signal = render_content_signal(policy)
    lines = [
        "# ForkCommons Agent-Ready Standard v1.0",
        "User-agent: *",
        f"Content-Signal: {signal}",
    ]
    if not policy.public_agents_enabled:
        lines.append("Disallow: /")
    else:
        for path in allow_paths:
            lines.append(f"Allow: {path}")
        for path in disallow_paths:
            lines.append(f"Disallow: {path}")
    if sitemap_url and policy.public_agents_enabled:
        lines.append(f"Sitemap: {sitemap_url}")
    return "\n".join(lines) + "\n"


def render_llms_txt(
    *,
    product_name: str,
    version: str,
    summary: str,
    public_routes: Sequence[str],
    openapi_path: str = "/api/v1/public/openapi.json",
    mcp_path: str | None = "/api/v1/agent/mcp",
    operator_routes: Sequence[str] = (
        "/api/v1/agent/policy",
        "/api/v1/agent/tokens",
        "DELETE /api/v1/agent/tokens/{id}",
        "/api/v1/agent/audit",
    ),
    human_only_notes: Sequence[str] = (
        "Municipal publication windows, policy changes, and token administration require an authenticated human operator session and are blocked for agent Bearer tokens.",
    ),
    docs_url: str | None = None,
    repository_url: str | None = None,
    policy: AgentAccessPolicy | None = None,
    status_section: str | None = None,
) -> str:
    """Render plain Markdown /llms.txt describing public and operator surfaces."""
    lines = [
        f"# {product_name}",
        "",
        f"> {summary}",
        "",
        f"Version: {version}",
        "Standard: ForkCommons Agent-Ready Standard v1.0",
    ]
    if policy is not None:
        lines.extend(
            [
                f"- Public agent read access (ai-input): {'on' if policy.public_agents_enabled else 'off'}",
                f"- AI model training crawlers (ai-train): {'on' if policy.ai_training_allowed else 'off'}",
            ]
        )
    lines.extend(
        [
            "",
            "## Public Read-Only & Discovery",
            f"- OpenAPI (public routes only): `{openapi_path}`",
            "- Crawler policy: `/robots.txt`",
        ]
    )
    for route in public_routes:
        lines.append(f"- `{route}`")
    if mcp_path:
        lines.extend(
            [
                "",
                "## Delegated Agent Access (Operator-Controlled, Default Off)",
                f"- MCP JSON-RPC endpoint: `POST {mcp_path}` (requires scoped `Authorization: Bearer tl_agent_...` token and operator opt-in; host module supplies operator UI controls).",
                f"- Operator controls (human operator session only): {', '.join(f'`{r}`' for r in operator_routes)}.",
            ]
        )
    if human_only_notes:
        lines.extend(["", "## Human-Only Gates"])
        for note in human_only_notes:
            lines.append(f"- {note}")
    if status_section:
        lines.extend(["", status_section.strip("\n")])
    if docs_url or repository_url:
        lines.extend(["", "## References"])
        if repository_url:
            lines.append(f"- Repository: {repository_url}")
        if docs_url:
            lines.append(f"- Documentation: {docs_url}")
    return "\n".join(lines) + "\n"
