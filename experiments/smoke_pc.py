import os, json, hmac, hashlib, urllib.request, urllib.error
from pathlib import Path
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

API    = os.environ["OTA_API_URL"]
SECRET = os.environ["VEHICLE_SECRET"].encode()

priv = serialization.load_pem_private_key(
    json.loads(Path(".trusted_key_pair.json").read_text())["priv"].encode(), password=None)
pub_pem = priv.public_key().public_bytes(
    serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()

vid = "vehicle-smoke-001"
pkg = b"firmware-v2.0.bin"
payload = json.dumps({
    "vehicleId":  vid,
    "auth_token": hmac.new(SECRET, vid.encode(), hashlib.sha256).hexdigest(),
    "package":    pkg.decode(),
    "signature":  priv.sign(pkg, ec.ECDSA(hashes.SHA256())).hex(),
    "public_key": pub_pem,
}).encode()

req = urllib.request.Request(API, data=payload,
                            headers={"Content-Type": "application/json"}, method="POST")
try:
    with urllib.request.urlopen(req, timeout=10) as r:
        print("HTTP", r.status); print(r.read().decode())
except urllib.error.HTTPError as e:
    print("HTTP", e.code); print(e.read().decode())