"""HTTP views (aiohttp/HomeAssistantView) for passkey enrollment/login
ceremonies and cross-session invalidation acknowledgement.

Part of Stage 2 of the `__init__.py` decomposition (see
`integration/docs/architecture.md`). This module holds only the 6 view
classes themselves -- the shared helpers they call (config-store persistence,
guest-slot lifecycle, passkey policy/rate-limit checks, WebAuthn RP context)
live in `session_storage.py`, since those are used broadly by WS handlers too
and aren't view-specific.

Views:
- `FinestInfoView` -- `GET /api/finest/info`, unauthenticated: only the
  integration's domain and version, so the app can tell a home with this
  integration from one without it before anyone signs in.
- `FinestPasskeyEnrollBeginView` / `FinestPasskeyEnrollFinishView` -- WebAuthn
  registration ceremony (begin issues a challenge, finish verifies the
  attestation and stores the new credential).
- `FinestPasskeyLoginBeginView` / `FinestPasskeyLoginFinishView` -- WebAuthn
  authentication ceremony. Begin may omit username: the challenge then includes
  every passkey on this home so the OS sheet can pick one. Finish maps the
  asserted credential id back to a user and mints session tokens.
- `FinestAckInvalidationView` -- lets a client acknowledge it has processed a
  server-pushed session invalidation, so the server can stop re-sending it.

`__init__.py` re-imports every name from this module so any existing direct
reference keeps working unchanged.
"""

from __future__ import annotations

import logging

from homeassistant.components.http import HomeAssistantView

from . import auth_boundaries as authz
from . import config_storage as fcfg
from . import owner_resident_storage as ors
from . import passkey_auth as pkauth
from . import passkey_host_binding as pkbind
from .capabilities import integration_version
from .ws_common import (
    _norm_username,
)
from .ws_auth import (
    OWNER_REQUIRED_CODE,
    FinestAccountDisabledError,
    _get_user_entry,
    _home_has_owner,
    _load_config_store,
    _mint_finest_session_tokens,
    _session_own_names,
)
from .session_storage import (
    DOMAIN,
    _clear_user_session_mailbox,
    _consume_qr_use_if_needed,
    _invalidation_ack_matches_user,
    _log_passkey_environment_error,
    _new_finest_user_storage_row,
    _ordered_session_logins,
    _passkey_home_label_for_enroll,
    _passkey_policy_error,
    _passkey_rate_limit_block,
    _persist_config_store,
    _read_guest_settings_for_username,
    _resolve_user_storage_key_and_entry,
    _user_may_forge_token,
    _user_passkey_rows,
    _username_is_configured_owner_or_co_owner,
    _webauthn_registration_salt,
    _webauthn_rp_context,
)

_LOGGER = logging.getLogger(__name__)


def _no_invite_code(hass, server_data: dict) -> str:
    """``no_invite``, or ``owner_required`` while the home has no owner."""
    return "no_invite" if _home_has_owner(server_data, hass) else OWNER_REQUIRED_CODE



def credential_id_on_another_row(rows, username: str, credential_id: str) -> bool:
    """Whether a row other than ``username``'s already holds ``credential_id``."""
    wanted = str(credential_id or "").strip()
    me = _norm_username(username)
    if not wanted:
        return False
    for key, entry in rows:
        if _norm_username(key) == me or not isinstance(entry, dict):
            continue
        if pkauth.find_passkey(entry, wanted) is not None:
            return True
    return False

class FinestInfoView(HomeAssistantView):
    """Says this home runs the Finest integration, and which release.

    Unauthenticated on purpose: the app checks it before sign-in, both for
    homes found over mDNS and for a typed address. It answers with the domain
    and the manifest version and nothing else, since anyone who can reach the
    home can read it.
    """

    url = "/api/finest/info"
    name = "api:finest:info"
    requires_auth = False

    async def get(self, request):
        return self.json({"integration": DOMAIN, "version": integration_version()})


async def _bound_host_or_refusal(hass, data) -> tuple[str, dict | None]:
    """host-v1: ("", None) when the app did not ask for it, (host, None) when
    the host is one of this home's addresses, else ("", refusal body)."""
    requested, host = pkbind.requested_host(data)
    if not requested:
        return "", None
    if host and host in await pkbind.async_accepted_hosts(hass):
        return host, None
    _LOGGER.debug("passkey ceremony asked for unknown host %r", host)
    return "", {"error": pkbind.HOST_NOT_RECOGNIZED}


def _binding_fields(bound_host: str) -> dict[str, str]:
    return {"binding": pkbind.BINDING_V1, "host": bound_host} if bound_host else {}


async def _save_row_after_sign_in(hass, server_data: dict, storage_key: str, entry: dict) -> None:
    """Write what a sign-in changed (SEC-71, SEC-82).

    The finish views read the row again after the signature check, and
    ``persist_merged`` puts only their own changes onto the stored copy, so a
    pause or a removal written meanwhile stays.
    """
    server_data[_norm_username(storage_key)] = entry
    await fcfg.persist_merged(hass, DOMAIN, server_data)


async def _mint_if_still_allowed(
    hass, username: str, credential_id: str
) -> tuple[dict | None, str]:
    """A session, and why not when the member was paused or removed meanwhile.

    Pausing saves the row and then ends the sessions there are. A session made
    between those two would have survived, so the row is read once more after.
    """
    tokens = await _mint_finest_session_tokens(hass, username)
    if tokens is None:
        return None, ""
    server_data = await _load_config_store(hass)
    entry = _get_user_entry(server_data, username)
    policy = _passkey_policy_error(hass, server_data, username, entry)
    if not policy and pkauth.find_passkey(entry, credential_id) is None:
        policy = "no_passkey"  # this phone was removed meanwhile
    if policy:
        refresh = hass.auth.async_get_refresh_token_by_token(tokens["refresh_token"])
        if refresh is not None:
            hass.auth.async_remove_refresh_token(refresh)
        return None, policy
    return tokens, ""


def _auth_request_refusal(hass, request) -> dict | None:
    """The per-address budget for unauthenticated sign-in requests (SEC-62),
    asked before the body is read."""
    allowed, retry_after = authz.record_auth_request(
        hass.data.setdefault(DOMAIN, {}), client_ip=authz.request_client_ip(request)
    )
    if allowed:
        return None
    return {"error": "too_many_attempts", "retry_after": retry_after}


class FinestPasskeyEnrollBeginView(HomeAssistantView):
    url = "/api/finest/passkey/enroll_begin"
    name = "api:finest:passkey_enroll_begin"
    requires_auth = False

    async def post(self, request):
        hass = request.app["hass"]
        refused = _auth_request_refusal(hass, request)
        if refused:
            return self.json(refused, status_code=429)
        try:
            data = await request.json()
        except Exception:
            return self.json({"error": "bad_json"}, status_code=400)
        if not isinstance(data, dict):
            return self.json({"error": "bad_json"}, status_code=400)

        rp_id, _certs, _origins, _rp_salt = _webauthn_rp_context(hass)
        bound_host, refusal = await _bound_host_or_refusal(hass, data)
        if refusal:
            return self.json(refusal, status_code=401)

        if authz.login_name_too_long(data.get("username")):
            # Before any limiter keys on it (SEC-62). No login is this long.
            return self.json({"error": "invalid_enrollment_token"}, status_code=401)
        username = _norm_username(str(data.get("username") or ""))
        enrollment_token = str(data.get("enrollment_token") or "").strip()
        auth = request.headers.get("Authorization", "")
        bearer = ""
        if auth.lower().startswith("bearer "):
            bearer = auth[7:].strip()

        if enrollment_token:
            if not username:
                return self.json({"error": "missing_username"}, status_code=400)
            blocked, client_ip = _passkey_rate_limit_block(hass, request, username)
            if blocked:
                return self.json(blocked, status_code=429)
            # Unauthenticated, like login_begin: asking about many accounts
            # costs the same budget there and here (auth-4).
            probe_ok, probe_retry = authz.record_identity_probe(
                hass.data.setdefault(DOMAIN, {}),
                client_ip=client_ip,
                username=username,
                norm_username=_norm_username,
            )
            if not probe_ok:
                return self.json(
                    {"error": "too_many_attempts", "retry_after": probe_retry},
                    status_code=429,
                )
            server_data = await _load_config_store(hass)
            entry = _get_user_entry(server_data, username)
            # The ticket first: without a live one the answer is the same for
            # every name, so the roster and each member's hold or revoke state
            # cannot be read from here (auth-4). The app needs the policy codes
            # only once its ticket is valid.
            if not isinstance(entry, dict) or not any(
                pkauth.enrollment_token_matches(
                    enrollment_token, t["token_hash"]
                )
                for t in pkauth.normalize_enrollment_tickets(entry)
            ):
                authz.record_forge_token_failure(
                    hass.data.setdefault(DOMAIN, {}),
                    client_ip=authz.request_client_ip(request),
                    username=username,
                    norm_username=_norm_username,
                )
                return self.json({"error": "invalid_enrollment_token"}, status_code=401)
            policy = _passkey_policy_error(hass, server_data, username, entry)
            if policy:
                return self.json({"error": policy}, status_code=401)
            exclude = [p["credential_id"] for p in pkauth.normalize_passkeys(entry)]
            home_label = _passkey_home_label_for_enroll(hass, server_data)
            challenge_id, options = pkauth.issue_registration_challenge(
                hass.data.setdefault(DOMAIN, {}),
                username=username,
                purpose="enroll_ticket",
                rp_id=rp_id,
                exclude_credential_ids=exclude,
                rp_salt=_webauthn_registration_salt(hass),
                home_label=home_label,
                bound_host=bound_host,
                client=client_ip,
            )
            return self.json(
                {
                    "challenge_id": challenge_id,
                    "options": options,
                    "username": username,
                    "rp_id": rp_id,
                    "home_label": home_label,
                    **_binding_fields(bound_host),
                }
            )

        if bearer:
            refresh = hass.auth.async_validate_access_token(bearer)
            if refresh is None:
                return self.json({"error": "unauthorized"}, status_code=401)
            session_user = refresh.user
            # The login itself first: an email login's short name can be the
            # login of another member (SEC-74).
            candidates = _ordered_session_logins(
                await _session_own_names(hass, session_user)
            )
            resolved = ""
            for cand in candidates:
                nc = _norm_username(cand)
                if nc:
                    resolved = nc
                    break
            if not resolved:
                return self.json({"error": "unauthorized"}, status_code=401)
            blocked, _ = _passkey_rate_limit_block(hass, request, resolved)
            if blocked:
                return self.json(blocked, status_code=429)
            server_data = await _load_config_store(hass)
            entry = _get_user_entry(server_data, resolved)
            policy = _passkey_policy_error(hass, server_data, resolved, entry)
            if policy and policy != "no_invite":
                return self.json({"error": policy}, status_code=401)
            if not _user_may_forge_token(
                server_data, hass, resolved, entry if isinstance(entry, dict) else None
            ):
                return self.json(
                    {"error": _no_invite_code(hass, server_data)}, status_code=401
                )
            exclude = [
                p["credential_id"]
                for p in pkauth.normalize_passkeys(
                    entry if isinstance(entry, dict) else None
                )
            ]
            home_label = _passkey_home_label_for_enroll(hass, server_data)
            challenge_id, options = pkauth.issue_registration_challenge(
                hass.data.setdefault(DOMAIN, {}),
                username=resolved,
                purpose="enroll_session",
                rp_id=rp_id,
                exclude_credential_ids=exclude,
                rp_salt=_webauthn_registration_salt(hass),
                home_label=home_label,
                bound_host=bound_host,
                client=authz.request_client_ip(request),
            )
            return self.json(
                {
                    "challenge_id": challenge_id,
                    "options": options,
                    "username": resolved,
                    "rp_id": rp_id,
                    "home_label": home_label,
                    **_binding_fields(bound_host),
                }
            )

        return self.json(
            {"error": "missing_enrollment_proof"},
            status_code=400,
        )


class FinestPasskeyEnrollFinishView(HomeAssistantView):
    url = "/api/finest/passkey/enroll_finish"
    name = "api:finest:passkey_enroll_finish"
    requires_auth = False

    async def post(self, request):
        hass = request.app["hass"]
        refused = _auth_request_refusal(hass, request)
        if refused:
            return self.json(refused, status_code=429)
        try:
            data = await request.json()
        except Exception:
            return self.json({"error": "bad_json"}, status_code=400)
        if not isinstance(data, dict):
            return self.json({"error": "bad_json"}, status_code=400)

        challenge_id = str(data.get("challenge_id") or "").strip()
        credential = data.get("credential")
        device_label = str(data.get("device_label") or "").strip()
        device_id = str(data.get("device_id") or "").strip()[:64]
        enrollment_token = str(data.get("enrollment_token") or "").strip()

        if not challenge_id or not isinstance(credential, dict):
            return self.json({"error": "missing_fields"}, status_code=400)

        domain_data = hass.data.setdefault(DOMAIN, {})
        peek = pkauth.peek_challenge(domain_data, challenge_id)
        if not isinstance(peek, dict):
            return self.json({"error": "invalid_challenge"}, status_code=401)
        purpose = str(peek.get("purpose") or "")
        username = str(peek.get("username") or "")
        # One attempt per challenge (SEC-13): the challenge is spent here,
        # before the verify, whatever the outcome. Until now it was popped only
        # after a success, so one begin gave 300 s of unlimited tries against
        # the same challenge, each costing an ECDSA verify.
        rec = pkauth.take_challenge(
            domain_data, challenge_id, purpose=purpose, username=username
        )
        if rec is None:
            return self.json({"error": "invalid_challenge"}, status_code=401)
        # The lockout the begin view enforces applies here too; failures were
        # recorded but never checked on this leg.
        blocked, _ = _passkey_rate_limit_block(hass, request, username)
        if blocked:
            return self.json(blocked, status_code=429)
        challenge_b64 = pkauth.challenge_to_verify(rec)
        rp_id = str(rec.get("rp_id") or "")
        _, android_certs, extra_origins, _rp_salt = _webauthn_rp_context(hass)

        try:
            verified = await hass.async_add_executor_job(
                lambda: pkauth.verify_registration(
                    credential=credential,
                    challenge_b64=challenge_b64,
                    rp_id=rp_id,
                    android_sha256_certs=android_certs,
                    extra_https_origins=extra_origins,
                )
            )
        except pkauth.PasskeyEnvironmentError as err:
            _log_passkey_environment_error(err, ceremony="enroll", rp_id=rp_id)
            return self.json({"error": err.code}, status_code=401)
        except Exception:
            authz.record_forge_token_failure(
                domain_data,
                client_ip=authz.request_client_ip(request),
                username=username,
                norm_username=_norm_username,
            )
            _LOGGER.debug("webauthn enroll verify failed", exc_info=True)
            return self.json({"error": "invalid_attestation"}, status_code=401)

        # One sign-in at a time from here: a ticket is spent once.
        async with fcfg.sign_in_lock(hass, DOMAIN):
            server_data = await _load_config_store(hass)
            entry = _get_user_entry(server_data, username)
            if purpose == "enroll_ticket":
                if not enrollment_token:
                    return self.json({"error": "missing_enrollment_token"}, status_code=400)
                if not isinstance(entry, dict) or not pkauth.consume_enrollment_ticket(
                    entry, enrollment_token
                ):
                    return self.json({"error": "invalid_enrollment_token"}, status_code=401)
            elif purpose == "enroll_session":
                auth = request.headers.get("Authorization", "")
                if not auth.lower().startswith("bearer "):
                    return self.json({"error": "unauthorized"}, status_code=401)
                refresh = hass.auth.async_validate_access_token(auth[7:].strip())
                if refresh is None:
                    return self.json({"error": "unauthorized"}, status_code=401)
                candidates = await _session_own_names(hass, refresh.user)
                if username not in candidates:
                    return self.json({"error": "forbidden"}, status_code=403)
                if not isinstance(entry, dict):
                    if _username_is_configured_owner_or_co_owner(server_data, hass, username):
                        server_data[username] = _new_finest_user_storage_row(privileged=True)
                        entry = server_data[username]
                    else:
                        return self.json(
                            {"error": _no_invite_code(hass, server_data)}, status_code=401
                        )
            else:
                return self.json({"error": "invalid_challenge"}, status_code=401)

            policy = _passkey_policy_error(hass, server_data, username, entry)
            if policy and not (
                purpose == "enroll_session"
                and policy == "no_invite"
                and _username_is_configured_owner_or_co_owner(server_data, hass, username)
            ):
                return self.json({"error": policy}, status_code=401)

            # A credential id another row holds is refused (auth-3): a member who
            # registered someone else's id (a software authenticator chooses it)
            # shadowed that person's usernameless sign-in, which takes the first
            # row holding the id.
            if credential_id_on_another_row(
                _user_passkey_rows(server_data), username, verified["credential_id"]
            ):
                return self.json({"error": "invalid_attestation"}, status_code=401)

            # Hard cutover: drop leftover app-bound Ed25519 records (32-byte pubkeys).
            existing = pkauth.normalize_passkeys(entry)
            if any(
                len(pkauth.b64decode(k.get("public_key") or "")) == 32 for k in existing
            ):
                pkauth.clear_passkeys(entry)
            pkauth.upsert_passkey(
                entry,
                credential_id=verified["credential_id"],
                public_key=verified["public_key"],
                device_label=device_label,
                device_id=device_id,
                sign_count=verified["sign_count"],
                transports=verified.get("transports"),
            )
            await _save_row_after_sign_in(hass, server_data, username, entry)
            await _clear_user_session_mailbox(hass, username)
            authz.clear_forge_token_failures(
                domain_data,
                client_ip=authz.request_client_ip(request),
                username=username,
                norm_username=_norm_username,
            )

            # Ticket enroll: mint tokens so onboarding can proceed without a second round-trip.
            if purpose == "enroll_ticket":
                try:
                    tokens, policy = await _mint_if_still_allowed(
                        hass, username, verified["credential_id"]
                    )
                except FinestAccountDisabledError:
                    return self.json({"error": "account_disabled"}, status_code=401)
                if policy:
                    return self.json({"error": policy}, status_code=401)
                if tokens is None:
                    return self.json({"error": "user_not_found"}, status_code=500)
                if ors.is_user_invite_storage_row(username, entry):
                    person_id = f"person.{username}"
                    slot = _read_guest_settings_for_username(server_data, username, person_id)
                    await _consume_qr_use_if_needed(
                        hass, server_data, username, person_id, slot
                    )
                return self.json({"status": "ok", **tokens})

            return self.json({"status": "ok", "username": username})


class FinestPasskeyLoginBeginView(HomeAssistantView):
    url = "/api/finest/passkey/login_begin"
    name = "api:finest:passkey_login_begin"
    requires_auth = False

    async def post(self, request):
        hass = request.app["hass"]
        refused = _auth_request_refusal(hass, request)
        if refused:
            return self.json(refused, status_code=429)
        try:
            data = await request.json()
        except Exception:
            return self.json({"error": "bad_json"}, status_code=400)
        if not isinstance(data, dict):
            return self.json({"error": "bad_json"}, status_code=400)
        if authz.login_name_too_long(data.get("username")):
            # Before any limiter keys on it (SEC-62). No login is this long,
            # so it is answered like any name the home does not have.
            return self.json({"error": "no_invite"}, status_code=401)
        username = _norm_username(str(data.get("username") or ""))
        blocked, client_ip = _passkey_rate_limit_block(
            hass, request, username or "__home_login__"
        )
        if blocked:
            return self.json(blocked, status_code=429)
        if username:
            # This endpoint is unauthenticated and its replies distinguish "no such
            # account" from "account on hold" from "account without a passkey". The
            # app needs those distinctions, so instead of flattening them the cost
            # of asking about many different accounts is capped here.
            probe_ok, probe_retry = authz.record_identity_probe(
                hass.data.setdefault(DOMAIN, {}),
                client_ip=client_ip,
                username=username,
                norm_username=_norm_username,
            )
            if not probe_ok:
                _LOGGER.warning(
                    "Finest: %s tried to sign in to more than %d different "
                    "accounts within %d seconds, so sign-in requests from that "
                    "address are paused for a while. Someone may be guessing "
                    "account names.",
                    client_ip,
                    authz.IDENTITY_PROBE_DISTINCT_LIMIT,
                    authz.IDENTITY_PROBE_WINDOW_SEC,
                )
                return self.json(
                    {"error": "too_many_attempts", "retry_after": probe_retry},
                    status_code=429,
                )

        rp_id, _certs, _origins, _rp_salt = _webauthn_rp_context(hass)
        bound_host, refusal = await _bound_host_or_refusal(hass, data)
        if refusal:
            return self.json(refusal, status_code=401)

        server_data = await _load_config_store(hass)
        if username:
            storage_key, entry = _resolve_user_storage_key_and_entry(
                server_data, hass, username
            )
            if not storage_key:
                storage_key = username
            policy = _passkey_policy_error(hass, server_data, storage_key, entry)
            if policy:
                return self.json({"error": policy}, status_code=401)
            passkeys = pkauth.normalize_passkeys(entry)
            if not passkeys:
                return self.json({"error": "no_passkey"}, status_code=401)
            allow_ids = [p["credential_id"] for p in passkeys]
            challenge_username = storage_key
        else:
            rows = _user_passkey_rows(server_data)
            allow_ids = pkauth.credential_ids_from_entries([entry for _, entry in rows])
            if not allow_ids:
                # A home without an owner has nobody who could have a passkey
                # yet; say what is actually missing.
                if not _home_has_owner(server_data, hass):
                    return self.json({"error": OWNER_REQUIRED_CODE}, status_code=401)
                return self.json({"error": "no_passkey"}, status_code=401)
            challenge_username = ""

        challenge_id, options = pkauth.issue_authentication_challenge(
            hass.data.setdefault(DOMAIN, {}),
            username=challenge_username,
            rp_id=rp_id,
            allow_credential_ids=allow_ids,
            bound_host=bound_host,
            client=client_ip,
        )
        payload = {
            "challenge_id": challenge_id,
            "options": options,
            "rp_id": rp_id,
            **_binding_fields(bound_host),
        }
        if challenge_username:
            payload["username"] = challenge_username
        return self.json(payload)


class FinestPasskeyLoginFinishView(HomeAssistantView):
    url = "/api/finest/passkey/login_finish"
    name = "api:finest:passkey_login_finish"
    requires_auth = False

    async def post(self, request):
        hass = request.app["hass"]
        refused = _auth_request_refusal(hass, request)
        if refused:
            return self.json(refused, status_code=429)
        try:
            data = await request.json()
        except Exception:
            return self.json({"error": "bad_json"}, status_code=400)
        if not isinstance(data, dict):
            return self.json({"error": "bad_json"}, status_code=400)

        challenge_id = str(data.get("challenge_id") or "").strip()
        credential = data.get("credential")
        device_id = str(data.get("device_id") or "").strip()[:64]
        # A QR is claimed by whichever device it let in, and that is not always
        # an enrolment: when the phone already holds a passkey for this account
        # the server excludes it from ``create()``, so the app signs in with the
        # key it already has instead (``enrollPasskeyWithTicket`` in the app).
        # Carrying the ticket into the login is how that still burns the QR --
        # without it the token stays live for its whole window and the account
        # keeps listing a pending invite beside a device that is already in.
        enrollment_token = str(data.get("enrollment_token") or "").strip()
        if not challenge_id or not isinstance(credential, dict):
            return self.json({"error": "missing_fields"}, status_code=400)

        domain_data = hass.data.setdefault(DOMAIN, {})
        peek = pkauth.peek_challenge(domain_data, challenge_id)
        if not isinstance(peek, dict):
            return self.json({"error": "invalid_challenge"}, status_code=401)
        username = str(peek.get("username") or "")
        # Spent before the verify, one attempt per challenge, and the begin
        # view's lockout enforced on this leg too (SEC-13; see enroll_finish).
        rec = pkauth.take_challenge(
            domain_data, challenge_id, purpose="login", username=username
        )
        if rec is None:
            return self.json({"error": "invalid_challenge"}, status_code=401)
        blocked, _ = _passkey_rate_limit_block(
            hass, request, username or "__home_login__"
        )
        if blocked:
            return self.json(blocked, status_code=429)
        challenge_b64 = pkauth.challenge_to_verify(rec)
        rp_id = str(rec.get("rp_id") or "")
        _, android_certs, extra_origins, _rp_salt = _webauthn_rp_context(hass)

        server_data = await _load_config_store(hass)
        credential_id = str(
            credential.get("id") or credential.get("rawId") or ""
        ).strip()
        if username:
            storage_key, entry = _resolve_user_storage_key_and_entry(
                server_data, hass, username
            )
            if not storage_key:
                storage_key = username
            pk = pkauth.find_passkey(entry, credential_id)
        else:
            found = pkauth.find_passkey_among_users(
                _user_passkey_rows(server_data), credential_id
            )
            if found is None:
                storage_key, entry, pk = "", None, None
            else:
                storage_key, entry, pk = found

        if username:
            policy = _passkey_policy_error(hass, server_data, storage_key, entry)
            if policy:
                return self.json({"error": policy}, status_code=401)
        elif not storage_key:
            authz.record_forge_token_failure(
                domain_data,
                client_ip=authz.request_client_ip(request),
                username="__home_login__",
                norm_username=_norm_username,
            )
            return self.json({"error": "no_passkey"}, status_code=401)
        else:
            policy = _passkey_policy_error(hass, server_data, storage_key, entry)
            if policy:
                return self.json({"error": policy}, status_code=401)

        if pk is None:
            authz.record_forge_token_failure(
                domain_data,
                client_ip=authz.request_client_ip(request),
                username=storage_key or "__home_login__",
                norm_username=_norm_username,
            )
            return self.json({"error": "no_passkey"}, status_code=401)

        try:
            new_count = await hass.async_add_executor_job(
                lambda: pkauth.verify_authentication(
                    credential=credential,
                    challenge_b64=challenge_b64,
                    rp_id=rp_id,
                    credential_public_key_b64=pk["public_key"],
                    credential_current_sign_count=int(pk.get("sign_count") or 0),
                    android_sha256_certs=android_certs,
                    extra_https_origins=extra_origins,
                )
            )
        except pkauth.PasskeyEnvironmentError as err:
            _log_passkey_environment_error(err, ceremony="login", rp_id=rp_id)
            return self.json({"error": err.code}, status_code=401)
        except Exception:
            authz.record_forge_token_failure(
                domain_data,
                client_ip=authz.request_client_ip(request),
                username=storage_key,
                norm_username=_norm_username,
            )
            _LOGGER.debug("webauthn login verify failed", exc_info=True)
            return self.json({"error": "invalid_assertion"}, status_code=401)

        # The check above ran in the executor, and the row was read before
        # it. Read it again: whoever was paused, removed or had this passkey
        # taken away meanwhile is not signed in, and is not written back as
        # they were (SEC-71).
        async with fcfg.sign_in_lock(hass, DOMAIN):
            server_data = await _load_config_store(hass)
            entry = _get_user_entry(server_data, storage_key)
            policy = _passkey_policy_error(hass, server_data, storage_key, entry)
            if policy:
                return self.json({"error": policy}, status_code=401)
            if not isinstance(entry, dict) or pkauth.find_passkey(entry, credential_id) is None:
                return self.json({"error": "no_passkey"}, status_code=401)

            pkauth.update_passkey_sign_count(entry, credential_id, new_count)
            if device_id:
                pkauth.set_passkey_device_id(entry, credential_id, device_id)
            if enrollment_token:
                # Best effort by design: the assertion is already verified, so a
                # token that is stale, spent, or minted for another row must not
                # turn a good login into a failure.
                pkauth.consume_enrollment_ticket(entry, enrollment_token)
            await _save_row_after_sign_in(hass, server_data, storage_key, entry)
            await _clear_user_session_mailbox(hass, storage_key)

        try:
            tokens, policy = await _mint_if_still_allowed(
                hass, storage_key, credential_id
            )
        except FinestAccountDisabledError:
            # A verified passkey for a switched-off account: the assertion was
            # good, so this is not a credential failure and must not count
            # toward the enumeration/brute-force counters.
            return self.json({"error": "account_disabled"}, status_code=401)
        if policy:
            return self.json({"error": policy}, status_code=401)
        if tokens is None:
            return self.json({"error": "user_not_found"}, status_code=500)
        authz.clear_forge_token_failures(
            domain_data,
            client_ip=authz.request_client_ip(request),
            username=storage_key,
            norm_username=_norm_username,
        )
        # Proof of a real credential retires the enumeration suspicion for this
        # address, so a household behind one NAT address never accumulates.
        authz.clear_identity_probes(
            domain_data, client_ip=authz.request_client_ip(request)
        )
        return self.json(tokens)


class FinestAckInvalidationView(HomeAssistantView):
    """POST /api/finest/ack_invalidation — target user acknowledges pre-revoke notification."""

    url = "/api/finest/ack_invalidation"
    name = "api:finest:ack_invalidation"
    requires_auth = False

    async def post(self, request):
        hass = request.app["hass"]
        auth = request.headers.get("Authorization", "")
        if not auth.lower().startswith("bearer "):
            return self.json({"error": "unauthorized"}, status_code=401)
        token = auth[7:].strip()
        refresh = hass.auth.async_validate_access_token(token)
        if refresh is None:
            return self.json({"error": "invalid_token"}, status_code=401)
        user = refresh.user
        try:
            data = await request.json()
        except Exception:
            return self.json({"error": "bad_json"}, status_code=400)
        inv_id = str(data.get("invalidation_id") or "").strip()
        if not inv_id:
            return self.json({"error": "missing_id"}, status_code=400)
        waits = hass.data.get(DOMAIN, {}).get("invalidation_waits") or {}
        rec = waits.get(inv_id)
        if not rec:
            return self.json({"status": "ok", "matched": False})
        target = str(rec.get("username") or "")
        if not await _invalidation_ack_matches_user(hass, target, user):
            return self.json({"error": "forbidden"}, status_code=403)
        rec["event"].set()
        return self.json({"status": "ok", "matched": True})
