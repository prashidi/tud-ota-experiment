import os
import time
import hmac
import hashlib
from datetime import datetime, timezone, timedelta
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.exceptions import InvalidSignature

N_WAVES = 4

# Load shared secret from environment; set VEHICLE_SECRET in runtime/Secrets Manager
_VEHICLE_SECRET = os.environ.get("VEHICLE_SECRET", "").encode()
if not _VEHICLE_SECRET:
    raise RuntimeError("VEHICLE_SECRET environment variable is not set")

# Trusted public key — loaded once at cold start from env (PEM, base64-encoded or raw PEM).
# If set, the pipeline ignores the client-supplied public_key and verifies against this.
# If unset, the pipeline falls back to the client-supplied key (dev/test only).
_TRUSTED_PUBLIC_KEY_PEM = os.environ.get("TRUSTED_PUBLIC_KEY_PEM", "").replace("\\n", "\n").encode() or None
_TRUSTED_PUBLIC_KEY = None
if _TRUSTED_PUBLIC_KEY_PEM:
    try:
        _TRUSTED_PUBLIC_KEY = serialization.load_pem_public_key(_TRUSTED_PUBLIC_KEY_PEM)
    except Exception as exc:
        raise RuntimeError(f"TRUSTED_PUBLIC_KEY_PEM is invalid: {exc}")


# Stage 1: check the vehicle is who it claims to be using HMAC-SHA256
def _authenticate_vehicle(request: dict) -> tuple[bool, str]:
    vehicle_id = request.get("vehicleId", "").encode()
    auth_token = request.get("auth_token", "")

    expected = hmac.new(_VEHICLE_SECRET, vehicle_id, hashlib.sha256).hexdigest()

    if not hmac.compare_digest(expected, auth_token):
        return False, "invalid auth_token"
    return True, ""


# Stage 2: make sure the firmware package hasn't been tampered with (ECDSA + SHA-256)
def _validate_package_signature(request: dict) -> tuple[bool, str]:
    package = request.get("package", b"")
    if isinstance(package, str):
        package = package.encode()

    signature: bytes = request.get("signature", b"")
    public_key_pem: bytes = request.get("public_key", b"")

    if isinstance(signature, str):
        signature = bytes.fromhex(signature)
    if isinstance(public_key_pem, str):
        public_key_pem = public_key_pem.encode()

    try:
        # Use server-side trusted key if configured; reject if client key doesn't match.
        if _TRUSTED_PUBLIC_KEY is not None:
            trusted_pem = _TRUSTED_PUBLIC_KEY.public_bytes(
                serialization.Encoding.PEM,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            if public_key_pem.strip() != trusted_pem.strip():
                return False, "public key is not the trusted key"
            public_key = _TRUSTED_PUBLIC_KEY
        else:
            public_key = serialization.load_pem_public_key(public_key_pem)
        public_key.verify(signature, package, ec.ECDSA(hashes.SHA256()))
    except InvalidSignature:
        return False, "invalid package signature"
    except (ValueError, TypeError) as exc:
        return False, f"malformed key or signature: {exc}"

    return True, ""


# Stage 3: assign a rollout wave and compute when to dispatch the update
def _schedule_dispatch(request: dict) -> tuple[int, str]:
    vehicle_id = request.get("vehicleId", "").encode()
    digest = hashlib.sha256(vehicle_id).hexdigest()
    wave = int(digest, 16) % N_WAVES

    dispatch_at = datetime.now(timezone.utc) + timedelta(hours=wave)
    return wave, dispatch_at.isoformat()


# Run all 3 stages in order, time each one, and bail early if any stage fails
def process_ota(request: dict) -> dict:
    timings = {}

    t0 = time.perf_counter()
    ok, reason = _authenticate_vehicle(request)
    timings["auth"] = time.perf_counter() - t0
    if not ok:
        return {"status": "rejected", "stage_failed": "auth", "reason": reason, "timings": timings}

    t0 = time.perf_counter()
    ok, reason = _validate_package_signature(request)
    timings["signature"] = time.perf_counter() - t0
    if not ok:
        return {"status": "rejected", "stage_failed": "signature", "reason": reason, "timings": timings}

    t0 = time.perf_counter()
    wave, dispatch_at = _schedule_dispatch(request)
    timings["dispatch"] = time.perf_counter() - t0

    timings["total"] = sum(timings.values())

    return {
        "status": "accepted",
        "wave": wave,
        "dispatch_at": dispatch_at,
        "timings": timings,
    }
