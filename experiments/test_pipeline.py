"""Local test for shared.pipeline.process_ota: run BEFORE any AWS deploy."""

# NOTE: run from the repo root so 'shared' is importable, e.g.:
#   python -m experiments.test_pipeline

import os
import hmac
import hashlib
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

# Must be set before importing pipeline
_TEST_SECRET = b"test-vehicle-secret"
os.environ["VEHICLE_SECRET"] = _TEST_SECRET.decode()

from shared.pipeline import process_ota  # noqa: E402

# Generate a one-time ECDSA key pair for the test session
_PRIVATE_KEY = ec.generate_private_key(ec.SECP256R1())
_PUBLIC_KEY_PEM = _PRIVATE_KEY.public_key().public_bytes(
    serialization.Encoding.PEM,
    serialization.PublicFormat.SubjectPublicKeyInfo,
)


def make_valid_request() -> dict:
    """Build a well-formed request whose auth_token + signature are valid."""
    vehicle_id = "vehicle-001"
    package = b"firmware-v2.0.bin"

    auth_token = hmac.new(_TEST_SECRET, vehicle_id.encode(), hashlib.sha256).hexdigest()
    signature = _PRIVATE_KEY.sign(package, ec.ECDSA(hashes.SHA256()))

    return {
        "vehicleId": vehicle_id,
        "package": package,
        "auth_token": auth_token,
        "signature": signature,
        "public_key": _PUBLIC_KEY_PEM,
    }


def main():
    # 1) valid request -> expect status == "accepted", 3 timings present
    req = make_valid_request()
    result = process_ota(req)
    assert result["status"] == "accepted", f"Expected accepted, got: {result}"
    assert {"auth", "signature", "dispatch"}.issubset(result["timings"]), "Missing timings"
    print("Test 1 passed:", result)

    # 2) tampered signature -> expect status == "rejected", stage_failed == "signature"
    req = make_valid_request()
    req["signature"] = b"\x00" * 64  # invalid signature bytes
    result = process_ota(req)
    assert result["status"] == "rejected", f"Expected rejected, got: {result}"
    assert result["stage_failed"] == "signature", f"Expected stage_failed=signature, got: {result}"
    print("Test 2 passed:", result)

    # 3) bad auth_token -> expect stage_failed == "auth"
    req = make_valid_request()
    req["auth_token"] = "badtoken" * 8
    result = process_ota(req)
    assert result["status"] == "rejected", f"Expected rejected, got: {result}"
    assert result["stage_failed"] == "auth", f"Expected stage_failed=auth, got: {result}"
    print("Test 3 passed:", result)

    print("\nAll tests passed.")


if __name__ == "__main__":
    main()
