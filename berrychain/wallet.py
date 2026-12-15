"""
A wallet file holds one identity: a signing key (Ed25519, gives the address),
an encryption key (X25519, used to receive packet keys) and the packet keys
this identity has listed for sale.

Plaintext form (the default for throwaway devnet keys):

    {
      "label": "architect",
      "address": "brry1...",
      "sign_priv": "...", "sign_pub": "...",
      "enc_priv": "...",  "enc_pub": "...",
      "packet_keys": {"<packet_id>": "<hex key>"}
    }

Encrypted form (use it for anything that holds value): the public fields
stay readable, the secrets are sealed under a passphrase with scrypt +
ChaCha20-Poly1305.

    {
      "label": "architect", "address": "brry1...", "sign_pub": "...", "enc_pub": "...",
      "encrypted": {"kdf": "scrypt", "n": 32768, "r": 8, "p": 1,
                    "salt": "...", "nonce": "...", "ct": "..."}
    }

Whoever holds the file *and* the passphrase controls the coins. A wallet is
unlocked with an explicit passphrase, the BERRY_WALLET_PASSPHRASE environment
variable, or an interactive prompt when a terminal is attached.
"""

from __future__ import annotations

import getpass
import json
import os
import sys

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from . import crypto, tx as T

PASSPHRASE_ENV = "BERRY_WALLET_PASSPHRASE"
SCRYPT_N, SCRYPT_R, SCRYPT_P = 1 << 15, 8, 1          # ~32 MB, ~0.1 s on a laptop
_SECRET_FIELDS = ("sign_priv", "enc_priv", "packet_keys", "mnemonic", "enc_keys", "enc_root_priv", "kem_keys", "kem_root_seed")
_AAD = b"berry-wallet-v1"


class WalletLocked(Exception):
    """The wallet is encrypted and no valid passphrase was supplied."""


def _derive(passphrase: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return Scrypt(salt=salt, length=32, n=n, r=r, p=p).derive(passphrase.encode("utf-8"))


def seal(secrets: dict, passphrase: str) -> dict:
    if not passphrase:
        raise ValueError("passphrase must not be empty")
    salt, nonce = os.urandom(16), os.urandom(12)
    key = _derive(passphrase, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P)
    ct = ChaCha20Poly1305(key).encrypt(nonce, crypto.canonical_json(secrets), _AAD)
    return {"kdf": "scrypt", "n": SCRYPT_N, "r": SCRYPT_R, "p": SCRYPT_P,
            "salt": salt.hex(), "nonce": nonce.hex(), "ct": ct.hex()}


def unseal(blob: dict, passphrase: str) -> dict:
    if blob.get("kdf") != "scrypt":
        raise WalletLocked(f"unsupported wallet kdf {blob.get('kdf')!r}")
    key = _derive(passphrase, bytes.fromhex(blob["salt"]), int(blob["n"]), int(blob["r"]), int(blob["p"]))
    try:
        pt = ChaCha20Poly1305(key).decrypt(bytes.fromhex(blob["nonce"]), bytes.fromhex(blob["ct"]), _AAD)
    except InvalidTag:
        raise WalletLocked("wrong passphrase") from None
    return json.loads(pt)


def _resolve_passphrase(passphrase: str | None, path: str | None, confirm: bool = False, interactive: bool | None = None) -> str:
    """Explicit argument, then environment, then an interactive prompt."""
    if passphrase:
        return passphrase
    env = os.environ.get(PASSPHRASE_ENV)
    if env:
        return env
    if interactive is None:
        interactive = sys.stdin is not None and sys.stdin.isatty()
    if interactive:
        what = os.path.basename(path) if path else "wallet"
        p = getpass.getpass(f"passphrase for {what}: ")
        if confirm and getpass.getpass("again: ") != p:
            raise WalletLocked("passphrases did not match")
        if not p:
            raise WalletLocked("empty passphrase")
        return p
    raise WalletLocked(f"wallet {path or ''} is encrypted; set {PASSPHRASE_ENV} or pass a passphrase")


class Wallet:
    def __init__(self, d: dict, path: str | None = None, passphrase: str | None = None, interactive: bool | None = None):
        self.label = d.get("label", "")
        self.path = path
        self.passphrase: str | None = None            # remembered so saves stay encrypted
        if "encrypted" in d:
            self.passphrase = _resolve_passphrase(passphrase, path, interactive=interactive)
            secrets = unseal(d["encrypted"], self.passphrase)
            d = {**d, **secrets}
        self.sign_priv = d["sign_priv"]
        self.sign_pub = d.get("sign_pub") or crypto.public_from_private(self.sign_priv)
        self.enc_priv = d["enc_priv"]
        self.enc_pub = d.get("enc_pub") or crypto.encryption_public_from_private(self.enc_priv)
        self.mnemonic: str | None = d.get("mnemonic")      # recovery phrase, if the wallet was made from one
        self.address = crypto.address_from_pubkey(self.sign_pub)
        self.packet_keys: dict[str, str] = dict(d.get("packet_keys", {}))
        # Receiving keys. The root key is the one the words derive (or the one the
        # wallet was created with); rotated keys are random and live here, mapped
        # public -> private. `enc_priv`/`enc_pub` are whichever key is current.
        self.enc_root_priv: str = d.get("enc_root_priv") or self.enc_priv
        self.enc_keys: dict[str, str] = dict(d.get("enc_keys", {}))
        self.enc_keys.setdefault(crypto.encryption_public_from_private(self.enc_root_priv), self.enc_root_priv)
        self.enc_keys.setdefault(self.enc_pub, self.enc_priv)
        # Post-quantum halves (ML-KEM-768 seeds), keyed by the X25519 public key they
        # pair with. The root pair's KEM seed comes from the words when there are
        # some; an older wallet without words gets a random one, kept on save.
        self.kem_keys: dict[str, str] = dict(d.get("kem_keys", {}))
        root_kem = d.get("kem_root_seed")
        if not root_kem and self.mnemonic:
            from .mnemonic import kem_seed_from_phrase
            root_kem = kem_seed_from_phrase(self.mnemonic)
        self.kem_root_seed: str = root_kem or crypto.new_kem_seed()
        self.kem_keys.setdefault(self.root_enc_pub, self.kem_root_seed)

    @property
    def root_enc_pub(self) -> str:
        return crypto.encryption_public_from_private(self.enc_root_priv)

    @property
    def root_kem_pub(self) -> str:
        return crypto.kem_public_from_seed(self.kem_root_seed)

    def kem_for(self, enc_pub: str) -> str | None:
        """The ML-KEM seed paired with one of this wallet's receiving keys, if any."""
        return self.kem_keys.get(enc_pub)

    @property
    def kem_pub(self) -> str | None:
        """The ML-KEM public key paired with the current receiving key, if any."""
        s = self.kem_for(self.enc_pub)
        return crypto.kem_public_from_seed(s) if s else None

    def key_for(self, enc_pub: str) -> str | None:
        """The private half of one of this wallet's receiving keys, or None if
        the wallet does not hold it (rotated elsewhere without a backup, burned,
        or not yet recovered from the chain)."""
        return self.enc_keys.get(enc_pub)

    def add_key(self, enc_priv: str, enc_pub: str | None = None, current: bool = True, kem_seed: str | None = None) -> str:
        """Remember a receiving key (and its ML-KEM half); by default it becomes the current one."""
        enc_pub = enc_pub or crypto.encryption_public_from_private(enc_priv)
        self.enc_keys[enc_pub] = enc_priv
        if kem_seed:
            self.kem_keys[enc_pub] = kem_seed
        if current:
            self.enc_priv, self.enc_pub = enc_priv, enc_pub
        return enc_pub

    def burn_key(self, enc_pub: str) -> bool:
        """Forget a receiving key for good. The root key cannot be burned (the
        words would just bring it back); the current key cannot be burned
        either, rotate first."""
        if enc_pub in (self.root_enc_pub, self.enc_pub):
            return False
        self.kem_keys.pop(enc_pub, None)
        return self.enc_keys.pop(enc_pub, None) is not None

    # ------------------------------------------------------------ files
    @classmethod
    def create(cls, label: str = "", passphrase: str | None = None, phrase: str | None = None) -> "Wallet":
        """A new wallet. With `phrase` (or phrase="new"), the keys are derived
        from a twelve-word recovery phrase and the phrase is kept in the
        sealed secrets, so the wallet can be rebuilt anywhere from the words."""
        if phrase == "new":
            from .mnemonic import new_phrase
            phrase = new_phrase()
        if phrase:
            from .mnemonic import keys_from_phrase, validate
            phrase = validate(phrase)
            sp, ep = keys_from_phrase(phrase)
            spub, epub = crypto.public_from_private(sp), crypto.encryption_public_from_private(ep)
        else:
            sp, spub = crypto.generate_signing_keypair()
            ep, epub = crypto.generate_encryption_keypair()
        w = cls({"label": label, "sign_priv": sp, "sign_pub": spub, "enc_priv": ep, "enc_pub": epub, "mnemonic": phrase})
        w.passphrase = passphrase or None
        return w

    @classmethod
    def load(cls, path: str, passphrase: str | None = None, interactive: bool | None = None) -> "Wallet":
        """`interactive=False` never prompts (servers, tests); None means prompt only on a terminal."""
        with open(path) as f:
            return cls(json.load(f), path, passphrase, interactive)

    @staticmethod
    def read_public(path: str) -> dict:
        """Public fields of a wallet file, no passphrase needed even if encrypted."""
        with open(path) as f:
            d = json.load(f)
        if "encrypted" in d:
            return {"label": d.get("label", ""), "address": d["address"], "sign_pub": d["sign_pub"],
                    "enc_pub": d["enc_pub"], "encrypted": True}
        w = Wallet(d)
        return {**w.public_info(), "encrypted": False}

    @staticmethod
    def is_encrypted(path: str) -> bool:
        with open(path) as f:
            return "encrypted" in json.load(f)

    def to_dict(self) -> dict:
        pub = {"label": self.label, "address": self.address, "sign_pub": self.sign_pub, "enc_pub": self.enc_pub}
        secrets = {"sign_priv": self.sign_priv, "enc_priv": self.enc_priv, "packet_keys": self.packet_keys,
                   "enc_keys": self.enc_keys, "enc_root_priv": self.enc_root_priv,
                   "kem_keys": self.kem_keys, "kem_root_seed": self.kem_root_seed}
        if self.mnemonic:
            secrets["mnemonic"] = self.mnemonic
        if self.passphrase:
            return {**pub, "encrypted": seal(secrets, self.passphrase)}
        return {**pub, **secrets}

    def public_info(self) -> dict:
        return {"label": self.label, "address": self.address, "sign_pub": self.sign_pub, "enc_pub": self.enc_pub}

    def encrypt(self, passphrase: str) -> None:
        """Seal this wallet under `passphrase` on its next save."""
        if not passphrase:
            raise ValueError("passphrase must not be empty")
        self.passphrase = passphrase

    def save(self, path: str | None = None) -> None:
        path = path or self.path
        if not path:
            raise ValueError("no path to save wallet to")
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.to_dict(), f, indent=2)
        os.replace(tmp, path)
        self.path = path

    # convenience wrappers
    def sign(self, tx: dict) -> dict:
        return T.sign_tx(tx, self.sign_priv)

    def approve(self, tx: dict) -> dict:
        return T.add_approval(tx, self.sign_priv)
