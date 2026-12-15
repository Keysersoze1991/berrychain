"""Post-quantum (seal v3) vectors for the app tests: the reference Python
implementation's ML-KEM-768 keys from seeds and from the words, and hybrid
wraps it made, which the phone must open byte for byte.

    python app/tool/make_pq_vectors.py      (from the repository root)
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from berrychain import crypto, mnemonic as M  # noqa: E402

KEM_SEED = bytes(range(64)).hex()
X_PRIV = "77" * 32
x_pub = crypto.encryption_public_from_private(X_PRIV)
kem_pub = crypto.kem_public_from_seed(KEM_SEED)
key = bytes(range(32))
aad = crypto.letter_aad("brry1from", "brry1to")
wrap = crypto.wrap_hybrid(x_pub, kem_pub, key, aad)
assert crypto.unwrap_hybrid(X_PRIV, KEM_SEED, wrap, aad) == key
backup_secret = bytes.fromhex("55" * 32) + bytes.fromhex("66" * 64)
backup = crypto.wrap_hybrid(x_pub, kem_pub, backup_secret)
ZERO = "abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon about"
v = {
    "kem_seed": KEM_SEED, "kem_pub": kem_pub, "x_priv": X_PRIV, "x_pub": x_pub,
    "key_hex": key.hex(), "aad_hex": aad.hex(), "wrap": wrap,
    "backup_secret_hex": backup_secret.hex(), "backup": backup,
    "zero_phrase": ZERO, "zero_kem_seed": M.kem_seed_from_phrase(ZERO),
    "zero_kem_pub": crypto.kem_public_from_seed(M.kem_seed_from_phrase(ZERO)),
}
out = os.path.join(ROOT, "app", "test", "pq_vectors.json")
with open(out, "w", encoding="utf-8") as f:
    json.dump(v, f, indent=1, sort_keys=True)
print("wrote", out, os.path.getsize(out), "bytes")
