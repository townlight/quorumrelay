"""Atomic, fail-closed AgentAccessStore for scoped Bearer tokens, policy, and audit."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import shutil
import threading
import time
from collections import deque
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from civic_data_connectors.transports.agent_ready.policy import (
    DEFAULT_RATE_LIMIT_PER_MINUTE,
    MAX_RATE_LIMIT_PER_MINUTE,
    AgentAccessPolicy,
)

LOGGER = logging.getLogger("quorumrelay.agent_ready")

TOKEN_PREFIX = "tl_agent_"
MAX_AUDIT_ENTRIES = 250
MAX_ACTIVE_TOKENS = 64
MAX_RETAINED_INACTIVE_TOKENS = 128
INVALID_AUTH_LIMIT_PER_MINUTE = 30
WINDOW_MS = 60_000
MAX_RATE_LIMIT_AUDIT_KEYS = 1024


class AgentStoreError(Exception):
    """Validation or storage error raised by AgentAccessStore."""

    def __init__(self, message: str, *, kind: str = "validation") -> None:
        super().__init__(message)
        self.kind = kind


@dataclass(frozen=True)
class BearerAuthFailure:
    status: int
    code: str
    message: str
    retry_after_secs: int | None = None


@dataclass(frozen=True)
class VerifiedAgentPrincipal:
    token_id: str
    token_name: str
    scopes: frozenset[str]


@dataclass
class AgentTokenSummary:
    id: str
    name: str
    scopes: list[str]
    created_at_unix_ms: int
    expires_at_unix_ms: int | None
    revoked_at_unix_ms: int | None
    created_by: str


@dataclass
class _StoredToken:
    id: str
    name: str
    scopes: list[str]
    secret_sha256: str
    created_at_unix_ms: int
    expires_at_unix_ms: int | None
    revoked_at_unix_ms: int | None
    created_by: str

    def summary(self) -> AgentTokenSummary:
        return AgentTokenSummary(
            id=self.id,
            name=self.name,
            scopes=list(self.scopes),
            created_at_unix_ms=self.created_at_unix_ms,
            expires_at_unix_ms=self.expires_at_unix_ms,
            revoked_at_unix_ms=self.revoked_at_unix_ms,
            created_by=self.created_by,
        )


@dataclass
class AgentAuditEntry:
    timestamp_unix_ms: int
    token_id: str | None
    token_name: str | None
    method: str
    path_or_tool: str
    outcome: str
    status_code: int


@dataclass
class RejectedCallSummary:
    total: int = 0
    disabled_403: int = 0
    auth_failed_401: int = 0
    revoked_401: int = 0
    expired_401: int = 0
    rate_limited_429: int = 0
    human_only_gate: int = 0
    last_rejected_unix_ms: int | None = None


@dataclass
class _PersistedState:
    policy: AgentAccessPolicy = field(default_factory=AgentAccessPolicy)
    tokens: list[_StoredToken] = field(default_factory=list)
    audit: list[AgentAuditEntry] = field(default_factory=list)


def _closed_state() -> _PersistedState:
    return _PersistedState(
        policy=AgentAccessPolicy(
            public_agents_enabled=False,
            ai_training_allowed=False,
            delegated_agents_enabled=False,
            rate_limit_per_minute=DEFAULT_RATE_LIMIT_PER_MINUTE,
        ),
        tokens=[],
        audit=[],
    )


def _ensure_utf8_text(value: str, label: str) -> str:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{label} must be valid UTF-8 text.") from exc
    return value


def _now_ms() -> int:
    return int(time.time() * 1000)


def _sha256_hex(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _truncate(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[:limit]


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    import secrets

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}")
    raw = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
    try:
        with open(tmp, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        last_err: OSError | None = None
        for attempt in range(10):
            try:
                os.replace(tmp, path)
                last_err = None
                break
            except PermissionError as exc:
                last_err = exc
                time.sleep(0.01 * (attempt + 1))
        if last_err is not None:
            raise last_err
        if os.name != "nt":
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


@contextmanager
def _interprocess_lock(lock_path: Path, timeout_s: float = 5.0) -> Iterator[None]:
    """Serialize sidecar reads and writes across processes without wiping busy files."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+b") as handle:
        deadline = time.monotonic() + timeout_s
        if os.name == "nt":
            import msvcrt

            while True:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out acquiring lock {lock_path}") from None
                    time.sleep(0.005)
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out acquiring lock {lock_path}") from None
                    time.sleep(0.005)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt

                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            else:
                import fcntl

                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass


def _state_to_dict(state: _PersistedState) -> dict[str, Any]:
    return {
        "policy": asdict(state.policy),
        "tokens": [asdict(t) for t in state.tokens],
        "audit": [asdict(a) for a in state.audit],
    }


def _require_bool(mapping: dict[str, Any], key: str, default: bool) -> bool:
    if key not in mapping:
        return default
    value = mapping[key]
    if not isinstance(value, bool):
        raise TypeError(f"Agent policy field '{key}' must be a boolean.")
    return value


def _state_from_dict(raw: Any) -> _PersistedState:
    if not isinstance(raw, dict):
        raise TypeError("Agent access state root must be a JSON object.")
    if "policy" in raw and not isinstance(raw["policy"], dict):
        raise ValueError("Agent access policy must be a JSON object.")
    pol_raw = raw.get("policy", {})
    rate_raw = pol_raw.get("rate_limit_per_minute", DEFAULT_RATE_LIMIT_PER_MINUTE)
    if isinstance(rate_raw, bool) or not isinstance(rate_raw, int):
        raise TypeError("Agent policy field 'rate_limit_per_minute' must be an integer.")
    policy = AgentAccessPolicy(
        public_agents_enabled=_require_bool(pol_raw, "public_agents_enabled", True),
        ai_training_allowed=_require_bool(pol_raw, "ai_training_allowed", False),
        delegated_agents_enabled=_require_bool(pol_raw, "delegated_agents_enabled", False),
        rate_limit_per_minute=rate_raw,
    ).clamped()

    if "tokens" in raw and not isinstance(raw["tokens"], list):
        raise ValueError("Agent access tokens must be a JSON list.")
    tokens_raw = raw.get("tokens", [])
    tokens: list[_StoredToken] = []
    for item in tokens_raw:
        if not isinstance(item, dict):
            raise TypeError("Agent token entry must be a JSON object.")
        scopes_raw = item.get("scopes", [])
        if not isinstance(scopes_raw, list) or not all(isinstance(s, str) for s in scopes_raw):
            raise ValueError("Agent token scopes must be a JSON list of strings.")
        tokens.append(
            _StoredToken(
                id=str(item["id"]),
                name=_ensure_utf8_text(str(item["name"]), "Agent token name"),
                scopes=list(scopes_raw),
                secret_sha256=str(item["secret_sha256"]),
                created_at_unix_ms=int(item["created_at_unix_ms"]),
                expires_at_unix_ms=int(item["expires_at_unix_ms"])
                if item.get("expires_at_unix_ms") is not None
                else None,
                revoked_at_unix_ms=int(item["revoked_at_unix_ms"])
                if item.get("revoked_at_unix_ms") is not None
                else None,
                created_by=_ensure_utf8_text(str(item.get("created_by", "")), "Agent token created_by"),
            )
        )

    if "audit" in raw and not isinstance(raw["audit"], list):
        raise ValueError("Agent access audit must be a JSON list.")
    audit_raw = raw.get("audit", [])
    audit: list[AgentAuditEntry] = []
    for item in audit_raw[-MAX_AUDIT_ENTRIES:]:
        if not isinstance(item, dict):
            raise TypeError("Agent audit entry must be a JSON object.")
        audit.append(
            AgentAuditEntry(
                timestamp_unix_ms=int(item["timestamp_unix_ms"]),
                token_id=str(item["token_id"]) if item.get("token_id") is not None else None,
                token_name=str(item["token_name"]) if item.get("token_name") is not None else None,
                method=str(item["method"]),
                path_or_tool=str(
                    item["path_or_tool"] if "path_or_tool" in item else item["target"]
                ),
                outcome=str(item["outcome"]),
                status_code=int(item["status_code"]),
            )
        )
    return _PersistedState(policy=policy, tokens=tokens, audit=audit)


def _prune_inactive_tokens(tokens: list[_StoredToken], now_ms: int) -> list[_StoredToken]:
    inactive: list[tuple[int, int]] = []
    for idx, tok in enumerate(tokens):
        is_inactive = tok.revoked_at_unix_ms is not None or (
            tok.expires_at_unix_ms is not None and now_ms >= tok.expires_at_unix_ms
        )
        if is_inactive:
            ts = tok.revoked_at_unix_ms if tok.revoked_at_unix_ms is not None else (tok.expires_at_unix_ms or 0)
            inactive.append((idx, ts))
    if len(inactive) <= MAX_RETAINED_INACTIVE_TOKENS:
        return tokens
    inactive.sort(key=lambda pair: pair[1])
    drop = {idx for idx, _ in inactive[: len(inactive) - MAX_RETAINED_INACTIVE_TOKENS]}
    return [tok for idx, tok in enumerate(tokens) if idx not in drop]


class AgentAccessStore:
    """Thread-safe, fail-closed store for agent policy, Bearer tokens, and audit logs."""

    def __init__(
        self,
        state_path: Path,
        *,
        valid_scopes: Sequence[str] = ("read", "schedule_read"),
        default_policy: AgentAccessPolicy | None = None,
        force_public_agents_disabled: bool = False,
    ) -> None:
        self._path = Path(state_path)
        self._lock_path = self._path.with_name(f"{self._path.name}.lock")
        self._valid_scopes = frozenset(valid_scopes)
        self._force_public_agents_disabled = force_public_agents_disabled
        self._storage_unavailable = False
        self._lock = threading.Lock()
        self._rate_windows: dict[str, deque[int]] = {}
        self._rate_limit_audit_last: dict[str, int] = {}
        self._invalid_auth_window: deque[int] = deque()
        self._rejected = RejectedCallSummary()
        self._ping_count = 0
        self._last_ping_unix_ms: int | None = None
        self._audit_persist_failures = 0
        self._last_raw_sha256: str | None = None
        try:
            with _interprocess_lock(self._lock_path):
                self._state = self._load_initial(default_policy or AgentAccessPolicy())
        except (OSError, TimeoutError) as exc:
            LOGGER.warning(
                "Unable to initialize agent access sidecar lock %s (%s); failing closed in memory.",
                self._lock_path,
                exc,
            )
            self._storage_unavailable = True
            self._state = _closed_state()

    def _forced_policy(self, policy: AgentAccessPolicy) -> AgentAccessPolicy:
        """Apply the environment forced-OFF override at read time only.

        The override is never written back over an existing sidecar policy, so
        removing the environment setting restores the operator's persisted
        policy. When no sidecar exists yet, the environment value is also the
        default for the new sidecar (see ``load_policy_from_env``), so a new
        file created while forced off persists ``public_agents_enabled=false``.
        """
        if not self._force_public_agents_disabled or not policy.public_agents_enabled:
            return policy
        return AgentAccessPolicy(
            public_agents_enabled=False,
            ai_training_allowed=policy.ai_training_allowed,
            delegated_agents_enabled=policy.delegated_agents_enabled,
            rate_limit_per_minute=policy.rate_limit_per_minute,
        )

    def _lock_guard(self, timeout_s: float = 5.0):
        if self._storage_unavailable:
            return nullcontext()
        return _interprocess_lock(self._lock_path, timeout_s=timeout_s)

    @staticmethod
    def _mono_ms() -> int:
        return int(time.monotonic() * 1000)

    def _read_bytes_with_retry(self) -> bytes:
        last_err: OSError | None = None
        for attempt in range(10):
            try:
                return self._path.read_bytes()
            except FileNotFoundError:
                raise
            except OSError as exc:
                last_err = exc
                time.sleep(0.01 * (attempt + 1))
        assert last_err is not None
        raise last_err

    def _quarantine_and_close_locked(
        self, exc: Exception, *, corrupt_digest: str | None = None
    ) -> _PersistedState:
        import secrets

        stamp = f"{_now_ms()}.{secrets.token_hex(3)}"
        backup = self._path.with_name(f"{self._path.name}.corrupt.{stamp}")
        try:
            # Copy corrupt file for forensics FIRST so that if writing the closed
            # fallback fails (e.g. disk full), the corrupt file stays in place and
            # subsequent restarts continue failing closed instead of reopening defaults.
            shutil.copy2(self._path, backup)
            LOGGER.warning("Backed up corrupt agent access sidecar to %s", backup)
        except OSError as copy_exc:
            LOGGER.warning(
                "Failed to back up corrupt agent access sidecar %s -> %s: %s",
                self._path,
                backup,
                copy_exc,
            )
        LOGGER.warning(
            "Corrupt agent access state (%s) at %s; failing closed across restarts.",
            exc,
            self._path,
        )
        closed = _closed_state()
        closed_dict = _state_to_dict(closed)
        closed_text = json.dumps(closed_dict, indent=2, sort_keys=True)
        try:
            _atomic_write_json(self._path, closed_dict)
            self._last_raw_sha256 = _sha256_hex(closed_text)
        except OSError as write_exc:
            LOGGER.warning(
                "Failed to persist closed fallback state to %s (corrupt file kept in place): %s",
                self._path,
                write_exc,
            )
            self._last_raw_sha256 = corrupt_digest
        return closed

    def _sync_from_disk_locked(self, *, fail_on_io: bool = False) -> None:
        """Reload state from disk under self._lock + _interprocess_lock.

        Never treats transient OSError/PermissionError or missing files as corruption.
        """
        if self._storage_unavailable:
            return
        try:
            raw_bytes = self._read_bytes_with_retry()
        except FileNotFoundError:
            return
        except OSError as exc:
            LOGGER.warning("Transient error reading agent access sidecar %s: %s", self._path, exc)
            if fail_on_io:
                raise AgentStoreError(f"Failed to read agent access state: {exc}", kind="storage") from exc
            return
        digest = hashlib.sha256(raw_bytes).hexdigest()
        if digest == self._last_raw_sha256:
            return
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
            state = _state_from_dict(parsed)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError, KeyError, TypeError) as exc:
            self._state = self._quarantine_and_close_locked(exc, corrupt_digest=digest)
            return
        self._state = state
        self._last_raw_sha256 = digest

    def _load_initial(self, default_policy: AgentAccessPolicy) -> _PersistedState:
        try:
            raw_bytes = self._read_bytes_with_retry()
        except FileNotFoundError:
            self._last_raw_sha256 = None
            return _PersistedState(policy=default_policy.clamped())
        except OSError as exc:
            LOGGER.warning(
                "Unable to read agent access sidecar %s on boot (%s); failing closed in memory without modifying file.",
                self._path,
                exc,
            )
            self._last_raw_sha256 = None
            return _closed_state()
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
            state = _state_from_dict(parsed)
            self._last_raw_sha256 = hashlib.sha256(raw_bytes).hexdigest()
            return state
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError, KeyError, TypeError) as exc:
            return self._quarantine_and_close_locked(
                exc, corrupt_digest=hashlib.sha256(raw_bytes).hexdigest()
            )

    def _persist_locked(self, nxt_state: _PersistedState, action: str) -> None:
        if self._storage_unavailable:
            raise AgentStoreError("Agent access storage is unavailable.", kind="storage")
        raw_text = json.dumps(_state_to_dict(nxt_state), indent=2, sort_keys=True)
        try:
            _atomic_write_json(self._path, _state_to_dict(nxt_state))
        except Exception as exc:
            raise AgentStoreError(f"Failed to persist {action}: {exc}", kind="storage") from exc
        self._state = nxt_state
        self._last_raw_sha256 = _sha256_hex(raw_text)

    def policy(self) -> AgentAccessPolicy:
        with self._lock, self._lock_guard():
            self._sync_from_disk_locked()
            return self._forced_policy(self._state.policy)

    def update_policy(
        self,
        *,
        public_agents_enabled: bool | None = None,
        ai_training_allowed: bool | None = None,
        delegated_agents_enabled: bool | None = None,
        rate_limit_per_minute: int | None = None,
    ) -> AgentAccessPolicy:
        with self._lock, self._lock_guard():
            self._sync_from_disk_locked(fail_on_io=True)
            cur = self._state.policy
            limit = cur.rate_limit_per_minute if rate_limit_per_minute is None else rate_limit_per_minute
            if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= MAX_RATE_LIMIT_PER_MINUTE):
                raise AgentStoreError(
                    f"rate_limit_per_minute must be between 1 and {MAX_RATE_LIMIT_PER_MINUTE}.",
                    kind="validation",
                )
            if (
                self._force_public_agents_disabled
                and public_agents_enabled is True
            ):
                raise AgentStoreError(
                    "public_agents_enabled is forced off by an environment setting.",
                    kind="validation",
                )
            nxt_policy = AgentAccessPolicy(
                public_agents_enabled=cur.public_agents_enabled if public_agents_enabled is None else bool(public_agents_enabled),
                ai_training_allowed=cur.ai_training_allowed if ai_training_allowed is None else bool(ai_training_allowed),
                delegated_agents_enabled=cur.delegated_agents_enabled if delegated_agents_enabled is None else bool(delegated_agents_enabled),
                rate_limit_per_minute=limit,
            )
            nxt_state = _PersistedState(
                policy=nxt_policy,
                tokens=list(self._state.tokens),
                audit=list(self._state.audit),
            )
            self._persist_locked(nxt_state, "policy")
            return self._forced_policy(nxt_policy)

    def list_tokens(self) -> list[AgentTokenSummary]:
        with self._lock, self._lock_guard():
            self._sync_from_disk_locked()
            return [t.summary() for t in self._state.tokens]

    def create_token(
        self,
        *,
        name: str,
        scopes: Sequence[str] = (),
        ttl_seconds: int | None = None,
        created_by: str = "operator",
        now_ms: int | None = None,
    ) -> tuple[AgentTokenSummary, str]:
        ts = _now_ms() if now_ms is None else now_ms
        clean_name = name.strip()
        if not clean_name or len(clean_name) > 80:
            raise AgentStoreError("Token name must be 1..=80 characters.", kind="validation")
        try:
            clean_name.encode("utf-8")
            created_by.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise AgentStoreError("Token name and creator must be valid UTF-8 text.", kind="validation") from exc
        if not scopes:
            norm_scopes = ["read"] if "read" in self._valid_scopes else sorted(self._valid_scopes)[:1]
        else:
            seen: set[str] = set()
            for raw_scope in scopes:
                s = raw_scope.strip()
                if s not in self._valid_scopes:
                    raise AgentStoreError(
                        f"Unsupported scope '{s}'. Allowed: {', '.join(sorted(self._valid_scopes))}",
                        kind="validation",
                    )
                seen.add(s)
            norm_scopes = sorted(seen)
        expires_at: int | None = None
        if ttl_seconds is not None:
            if (
                isinstance(ttl_seconds, bool)
                or not isinstance(ttl_seconds, int)
                or ttl_seconds <= 0
                or ttl_seconds > 315_360_000
            ):
                raise AgentStoreError(
                    "ttl_seconds must be a positive integer up to 315360000 (10 years).",
                    kind="validation",
                )
            expires_at = ts + ttl_seconds * 1000

        import secrets

        token_id = secrets.token_hex(8)
        secret_part = base64.urlsafe_b64encode(secrets.token_bytes(24)).decode("ascii").rstrip("=")
        bearer = f"{TOKEN_PREFIX}{token_id}.{secret_part}"
        stored = _StoredToken(
            id=token_id,
            name=clean_name,
            scopes=norm_scopes,
            secret_sha256=_sha256_hex(secret_part),
            created_at_unix_ms=ts,
            expires_at_unix_ms=expires_at,
            revoked_at_unix_ms=None,
            created_by=created_by,
        )
        with self._lock, self._lock_guard():
            self._sync_from_disk_locked(fail_on_io=True)
            active_count = sum(
                1
                for t in self._state.tokens
                if t.revoked_at_unix_ms is None and (t.expires_at_unix_ms is None or ts < t.expires_at_unix_ms)
            )
            if active_count >= MAX_ACTIVE_TOKENS:
                raise AgentStoreError(f"Maximum of {MAX_ACTIVE_TOKENS} active agent tokens reached.", kind="validation")
            tokens = _prune_inactive_tokens([*self._state.tokens, stored], ts)
            nxt_state = _PersistedState(policy=self._state.policy, tokens=tokens, audit=list(self._state.audit))
            self._persist_locked(nxt_state, "token")
            return stored.summary(), bearer

    def revoke_token(self, token_id: str, *, now_ms: int | None = None) -> AgentTokenSummary | None:
        ts = _now_ms() if now_ms is None else now_ms
        with self._lock, self._lock_guard():
            self._sync_from_disk_locked(fail_on_io=True)
            idx = next((i for i, t in enumerate(self._state.tokens) if t.id == token_id), None)
            if idx is None:
                return None
            tokens = list(self._state.tokens)
            cur = tokens[idx]
            if cur.revoked_at_unix_ms is None:
                cur = _StoredToken(
                    id=cur.id,
                    name=cur.name,
                    scopes=list(cur.scopes),
                    secret_sha256=cur.secret_sha256,
                    created_at_unix_ms=cur.created_at_unix_ms,
                    expires_at_unix_ms=cur.expires_at_unix_ms,
                    revoked_at_unix_ms=ts,
                    created_by=cur.created_by,
                )
                tokens[idx] = cur
                tokens = _prune_inactive_tokens(tokens, ts)
                nxt_state = _PersistedState(policy=self._state.policy, tokens=tokens, audit=list(self._state.audit))
                self._persist_locked(nxt_state, "revocation")
            return cur.summary()

    def _invalid_auth_failure(self, mono_ms: int, code: str, message: str) -> BearerAuthFailure:
        cutoff = mono_ms - WINDOW_MS
        while self._invalid_auth_window and self._invalid_auth_window[0] <= cutoff:
            self._invalid_auth_window.popleft()
        if len(self._invalid_auth_window) >= INVALID_AUTH_LIMIT_PER_MINUTE:
            oldest = self._invalid_auth_window[0]
            retry_after = max(1, (oldest + WINDOW_MS - mono_ms + 999) // 1000)
            return BearerAuthFailure(
                status=429,
                code="agent_auth_rate_limited",
                message="Too many invalid agent authentication attempts.",
                retry_after_secs=retry_after,
            )
        self._invalid_auth_window.append(mono_ms)
        return BearerAuthFailure(status=401, code=code, message=message)

    def authenticate_bearer(
        self,
        auth_header: str | None,
        *,
        now_ms: int | None = None,
    ) -> VerifiedAgentPrincipal | BearerAuthFailure:
        """Verify Authorization: Bearer tl_agent_... without locking out valid tokens."""
        ts = _now_ms() if now_ms is None else now_ms
        mono_ts = self._mono_ms() if now_ms is None else now_ms
        with self._lock, self._lock_guard():
            self._sync_from_disk_locked()
            if not self._state.policy.delegated_agents_enabled:
                return BearerAuthFailure(
                    status=403,
                    code="delegated_agents_disabled",
                    message="Delegated agent access is disabled by the operator.",
                )
            # Missing Authorization header does NOT consume invalid-auth throttle.
            if not auth_header or not auth_header.strip():
                return BearerAuthFailure(
                    status=401,
                    code="agent_token_required",
                    message="Missing Authorization: Bearer <agent-token> header.",
                )
            raw = auth_header.strip()
            if len(raw) < 7 or raw[:7].lower() != "bearer ":
                return self._invalid_auth_failure(
                    mono_ts, "invalid_agent_token", "Authorization header must use Bearer <agent-token>."
                )
            token_str = raw[7:].strip()
            if not token_str.startswith(TOKEN_PREFIX):
                return self._invalid_auth_failure(mono_ts, "invalid_agent_token", "Invalid agent token format.")
            rest = token_str[len(TOKEN_PREFIX) :]
            if "." not in rest:
                return self._invalid_auth_failure(mono_ts, "invalid_agent_token", "Invalid agent token format.")
            token_id, secret_part = rest.split(".", 1)
            if not token_id or not secret_part:
                return self._invalid_auth_failure(mono_ts, "invalid_agent_token", "Invalid agent token format.")

            matched = next((t for t in self._state.tokens if t.id == token_id), None)
            if matched is None:
                return self._invalid_auth_failure(mono_ts, "invalid_agent_token", "Unknown or invalid agent token.")
            candidate_hash = _sha256_hex(secret_part)
            if not hmac.compare_digest(matched.secret_sha256, candidate_hash):
                return self._invalid_auth_failure(mono_ts, "invalid_agent_token", "Unknown or invalid agent token.")
            if matched.revoked_at_unix_ms is not None:
                return BearerAuthFailure(
                    status=401, code="agent_token_revoked", message="Agent token has been revoked."
                )
            if matched.expires_at_unix_ms is not None and ts >= matched.expires_at_unix_ms:
                return BearerAuthFailure(
                    status=401, code="agent_token_expired", message="Agent token has expired."
                )
            return VerifiedAgentPrincipal(
                token_id=matched.id,
                token_name=matched.name,
                scopes=frozenset(matched.scopes),
            )

    def check_rate_limit(self, token_id: str, *, now_ms: int | None = None) -> int | None:
        """Return Retry-After seconds if rate-limited, else None."""
        mono_ts = self._mono_ms() if now_ms is None else now_ms
        cutoff = mono_ts - WINDOW_MS
        with self._lock, self._lock_guard():
            self._sync_from_disk_locked()
            limit = self._state.policy.rate_limit_per_minute
            stale = [k for k, dq in self._rate_windows.items() if not dq or dq[-1] <= cutoff]
            for k in stale:
                del self._rate_windows[k]
            dq = self._rate_windows.setdefault(token_id, deque())
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= limit:
                return max(1, (dq[0] + WINDOW_MS - mono_ts + 999) // 1000)
            dq.append(mono_ts)
            return None

    def record_ping(self, *, now_ms: int | None = None) -> None:
        ts = _now_ms() if now_ms is None else now_ms
        with self._lock:
            self._ping_count += 1
            self._last_ping_unix_ms = ts

    def record_rejected(self, code: str, *, now_ms: int | None = None) -> None:
        ts = _now_ms() if now_ms is None else now_ms
        with self._lock:
            self._rejected.total += 1
            if code == "delegated_agents_disabled":
                self._rejected.disabled_403 += 1
            elif code == "agent_token_revoked":
                self._rejected.revoked_401 += 1
            elif code == "agent_token_expired":
                self._rejected.expired_401 += 1
            elif code in {"agent_rate_limited", "agent_auth_rate_limited"}:
                self._rejected.rate_limited_429 += 1
            elif code == "human_only_gate":
                self._rejected.human_only_gate += 1
            else:
                self._rejected.auth_failed_401 += 1
            self._rejected.last_rejected_unix_ms = ts

    def record_audit(
        self,
        *,
        token_id: str | None,
        token_name: str | None,
        method: str,
        outcome: str,
        status_code: int,
        path_or_tool: str | None = None,
        target: str | None = None,
        now_ms: int | None = None,
        lock_timeout_s: float = 5.0,
    ) -> None:
        resolved = path_or_tool if path_or_tool is not None else target
        if resolved is None:
            raise ValueError("record_audit requires path_or_tool (or legacy target).")
        ts = _now_ms() if now_ms is None else now_ms
        entry = AgentAuditEntry(
            timestamp_unix_ms=ts,
            token_id=token_id,
            token_name=token_name,
            method=method,
            path_or_tool=_truncate(resolved, 256),
            outcome=_truncate(outcome, 64),
            status_code=status_code,
        )
        with self._lock:
            try:
                with self._lock_guard(lock_timeout_s):
                    self._sync_from_disk_locked(fail_on_io=True)
                    audit = [*self._state.audit, entry][-MAX_AUDIT_ENTRIES:]
                    nxt_state = _PersistedState(policy=self._state.policy, tokens=list(self._state.tokens), audit=audit)
                    self._persist_locked(nxt_state, "audit")
            except (AgentStoreError, TimeoutError, OSError) as exc:
                self._audit_persist_failures += 1
                LOGGER.warning("Failed to persist agent audit entry to %s: %s", self._path, exc)

    def record_rate_limited_audit(
        self,
        *,
        token_id: str,
        token_name: str,
        now_ms: int | None = None,
    ) -> bool:
        """Persist at most one ``mcp:rate_limited`` audit entry per token per minute.

        Additional rate-limited calls within the same window are counted only in
        memory via :meth:`record_rejected` so an agent cannot flood the bounded
        audit log and evict tool-read records.
        """
        mono_ts = self._mono_ms() if now_ms is None else now_ms
        cutoff = mono_ts - WINDOW_MS
        with self._lock:
            stale = [k for k, ts in self._rate_limit_audit_last.items() if ts <= cutoff]
            for k in stale:
                del self._rate_limit_audit_last[k]
            if (
                len(self._rate_limit_audit_last) >= MAX_RATE_LIMIT_AUDIT_KEYS
                and token_id not in self._rate_limit_audit_last
            ):
                oldest = next(iter(self._rate_limit_audit_last))
                del self._rate_limit_audit_last[oldest]
            last = self._rate_limit_audit_last.get(token_id)
            if last is not None and mono_ts - last < WINDOW_MS:
                return False
            self._rate_limit_audit_last[token_id] = mono_ts
        self.record_audit(
            token_id=token_id,
            token_name=token_name,
            method="POST",
            path_or_tool="mcp:rate_limited",
            outcome="rate_limited",
            status_code=429,
            now_ms=now_ms,
        )
        return True

    def audit_snapshot(self) -> dict[str, Any]:
        with self._lock, self._lock_guard():
            self._sync_from_disk_locked()
            return {
                "entries": [asdict(e) for e in reversed(self._state.audit)],
                "rejected_summary": asdict(self._rejected),
                "ping_count": self._ping_count,
                "last_ping_unix_ms": self._last_ping_unix_ms,
                "audit_persist_failures": self._audit_persist_failures,
            }
