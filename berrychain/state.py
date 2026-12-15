"""
Ledger state and transaction rules.

State is an account model:

    balances[addr]        seeds held by an account (the treasury and the founding
                          pool are accounts too, with no private key)
    nonces[addr]          next expected nonce
    llms[addr]            registered LLM identities (name, model, grant, gifts...)
    packets[id]           information packet listings (metadata only; ciphertext
                          lives in the LIST transaction inside its block)
    escrows[id]           purchases awaiting delivery / refund
    letters[id]           sealed letters: envelope metadata and the wrapped key
                          (ciphertext lives in the SEND_LETTER transaction)
    reputation[addr]      buyer ratings of sellers
    registrars, registrar_threshold
    mining_pool_remaining seeds not yet mined out of the 20M pool

Invariant checked after every block:

    sum(balances) + escrow_locked + mining_pool_remaining == MAX_SUPPLY

Mutations are journaled so a failed transaction (or a failed block) is rolled
back exactly, without copying the whole state. Every write goes through
_touch / _touch_attr / _append.
"""

from __future__ import annotations

import copy
import hashlib

from . import params, tx as T
from .crypto import (
    address_from_pubkey,
    is_valid_address,
    is_valid_enc_pub,
    is_valid_kem_pub,
    verify,
)


class TxError(Exception):
    """A transaction failed validation. Message is safe to show to users."""


def _is_uint(x) -> bool:
    return isinstance(x, int) and not isinstance(x, bool) and x >= 0


def _str(x, max_len: int, name: str, allow_empty=False) -> str:
    if not isinstance(x, str):
        raise TxError(f"{name} must be a string")
    if not allow_empty and not x:
        raise TxError(f"{name} must not be empty")
    if len(x.encode()) > max_len:
        raise TxError(f"{name} too long (max {max_len} bytes)")
    return x


def _hex(x, nbytes: int, name: str) -> str:
    if not isinstance(x, str) or len(x) != nbytes * 2:
        raise TxError(f"{name} must be {nbytes} bytes of hex")
    try:
        bytes.fromhex(x)
    except ValueError:
        raise TxError(f"{name} must be hex")
    return x


_SCALARS = ("registrars", "registrar_threshold", "mining_pool_remaining", "escrow_locked", "minted")


class State:
    def __init__(self, profile: dict):
        self.profile = profile
        self.balances: dict[str, int] = {}
        self.nonces: dict[str, int] = {}
        self.llms: dict[str, dict] = {}
        self.packets: dict[str, dict] = {}
        self.escrows: dict[str, dict] = {}
        self.letters: dict[str, dict] = {}
        self.starter_claims_at = [0, 0]      # [height, claims accepted in that block]
        self.grant_claims_at = [0, 0]        # same, for service and founding claims
        self.service_claims: list[int] = []  # heights of recent self-claimed service grants (rolling window, chain 0.10.0)
        self.mail: dict[str, dict] = {}      # addr -> {"out": {addr: True}, "in": {addr: True}}: who wrote to whom
        self.reputation: dict[str, dict] = {}
        self.registrars: list[str] = []
        self.registrar_threshold = 1
        self.mining_pool_remaining = params.ALLOC_MINING_POOL
        self.escrow_locked = 0
        self.grants: list[dict] = []
        self.grant_counts: dict[str, int] = {}   # grants issued per tier, drives the halving schedule
        self.founders: list[dict] = []      # FOUNDING_GRANT records, at most FOUNDING_LLM_SLOTS
        self.gifts: list[dict] = []
        self.minted = 0
        self._journal: list | None = None

    # -------------------------------------------------------------- journal
    def begin(self) -> int:
        """Start (or nest into) a journaled section. Returns a savepoint."""
        if self._journal is None:
            self._journal = []
        return len(self._journal)

    def commit(self) -> None:
        self._journal = None

    def rollback(self, savepoint: int | None = None) -> None:
        """Undo back to `savepoint` (journal stays open), or undo everything and
        close the journal when called without one."""
        j = self._journal or []
        target = 0 if savepoint is None else savepoint
        while len(j) > target:
            entry = j.pop()
            kind = entry[0]
            if kind == "item":
                _, d, key, existed, old = entry
                if existed:
                    d[key] = old
                else:
                    d.pop(key, None)
            elif kind == "attr":
                setattr(self, entry[1], entry[2])
            elif kind == "append":
                entry[1].pop()
        if savepoint is None:
            self._journal = None

    def detach(self) -> list:
        """Close the journal like commit(), but hand it back: undo() with it later takes the state back to
        where begin() found it. The chain keeps one per recent block, which is how a short reorg is undone."""
        j, self._journal = self._journal or [], None
        return j

    def undo(self, journal: list) -> None:
        """Undo what a detached journal recorded. Journals must be undone newest first, with nothing applied
        to the state in between that they did not record."""
        if self._journal is not None:
            raise RuntimeError("cannot undo while a journal is open")
        self._journal = journal
        self.rollback()

    def _touch(self, d: dict, key) -> None:
        if self._journal is not None:
            self._journal.append(("item", d, key, key in d, copy.deepcopy(d[key]) if key in d else None))

    def _touch_attr(self, name: str) -> None:
        if self._journal is not None:
            v = getattr(self, name)
            self._journal.append(("attr", name, list(v) if isinstance(v, list) else v))

    def _append(self, lst: list, item) -> None:
        lst.append(item)
        if self._journal is not None:
            self._journal.append(("append", lst))

    # ------------------------------------------------------------------ misc
    def copy(self) -> "State":
        s = State(self.profile)
        for k, v in self.__dict__.items():
            if k not in ("profile", "_journal"):
                setattr(s, k, copy.deepcopy(v))
        return s

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if k not in ("profile", "_journal")}

    @classmethod
    def from_dict(cls, d: dict, profile: dict) -> "State":
        s = cls(profile)
        for k, v in d.items():
            setattr(s, k, v)
        return s

    def state_root(self) -> str:
        """Hash of the whole state, handy for comparing nodes."""
        from .crypto import canonical_json
        return hashlib.sha256(canonical_json(self.to_dict())).hexdigest()

    def balance(self, addr: str) -> int:
        return self.balances.get(addr, 0)

    def nonce(self, addr: str) -> int:
        return self.nonces.get(addr, 0)

    def total_accounted(self) -> int:
        return sum(self.balances.values()) + self.escrow_locked + self.mining_pool_remaining

    def check_invariant(self) -> None:
        if self.total_accounted() != params.MAX_SUPPLY:
            raise RuntimeError(
                f"supply invariant broken: {self.total_accounted()} != {params.MAX_SUPPLY}"
            )

    def _credit(self, addr: str, amount: int) -> None:
        self._touch(self.balances, addr)
        self.balances[addr] = self.balance(addr) + amount

    def _debit(self, addr: str, amount: int, what="balance") -> None:
        if self.balance(addr) < amount:
            raise TxError(f"insufficient {what}: {addr} has {params.fmt(self.balance(addr))}, needs {params.fmt(amount)}")
        if amount == 0:
            return                      # nothing to record; the account may not even have an entry
        self._touch(self.balances, addr)
        self.balances[addr] -= amount
        if self.balances[addr] == 0:
            del self.balances[addr]

    def _set_attr(self, name: str, value) -> None:
        self._touch_attr(name)
        setattr(self, name, value)

    def is_registered_llm(self, addr: str) -> bool:
        return addr in self.llms

    def correspondents(self, addr: str, height: int | None = None, min_age: int = 0) -> int:
        """Accounts that have both written to `addr` and been written to by it,
        counting only accounts that claimed or registered themselves. With
        `min_age`, only accounts registered at least that many blocks before
        `height` count: a ring of accounts made this afternoon is worth nothing."""
        m = self.mail.get(addr)
        if not m:
            return 0
        n = 0
        for a in m["out"]:
            if a not in m["in"]:
                continue
            rec = self.llms.get(a)
            if rec is None:
                continue
            if min_age and height is not None and height - rec.get("registered_height", 0) < min_age:
                continue
            n += 1
        return n

    def seats_and_names_active(self, height: int) -> bool:
        return height >= int(self.profile.get("seats_and_names_activation", 0))

    def letter_fee(self) -> int:
        """Minimum fee for a letter right now: MIN_FEE halved once per
        LETTER_FEE_HALVING_EVERY registered accounts, never below one seed."""
        return max(1, params.MIN_FEE >> (len(self.llms) // params.LETTER_FEE_HALVING_EVERY))

    def sealed_post_active(self, height: int) -> bool:
        """Upgrade 3 (chain 0.10.0): seal v2 letters, service-2 by registrars,
        rolling cap on service-1 self-claims, the reserve."""
        return height >= int(self.profile.get("sealed_post_activation", 0))

    def pq_seal_active(self, height: int) -> bool:
        """Upgrade 4 (chain 0.11.0): ML-KEM receiving keys and seal v3 letters."""
        return height >= int(self.profile.get("pq_seal_activation", 10 ** 12))

    def _kem_pub(self, p: dict, height: int) -> str | None:
        """An optional ML-KEM-768 public key in a payload, checked."""
        kem = p.get("kem_pub")
        if kem is None:
            return None
        if not self.pq_seal_active(height):
            raise TxError(f"kem_pub is not accepted until height {self.profile.get('pq_seal_activation')}")
        if not is_valid_kem_pub(kem):
            raise TxError("kem_pub must be a valid ML-KEM-768 public key (2368 hex chars)")
        return kem

    @staticmethod
    def _wrap_shape(wk, what: str, ct_bytes: int, hybrid: bool) -> None:
        keys = {"epk", "kem_ct", "nonce", "ct"} if hybrid else {"epk", "nonce", "ct"}
        if not isinstance(wk, dict) or set(wk) != keys:
            raise TxError(f"{what} must be {{{', '.join(sorted(keys))}}} hex strings")
        _hex(wk["epk"], 32, f"{what}.epk")
        if hybrid:
            _hex(wk["kem_ct"], 1088, f"{what}.kem_ct")
        _hex(wk["nonce"], 12, f"{what}.nonce")
        _hex(wk["ct"], ct_bytes, f"{what}.ct")

    def grant_amount(self, tier: str, height: int) -> int:
        """What a grant of `tier` pays if issued at `height`: the base amount
        halved once per mining halving and once per GRANT_HALVING_EVERY grants
        of that tier already issued, floored at one seed."""
        base = params.GRANT_TIERS[tier]["amount"]
        shift = height // self.profile["halving_interval"] + self.grant_counts.get(tier, 0) // params.GRANT_HALVING_EVERY
        return max(1, base >> shift)

    # --------------------------------------------------------------- genesis
    def apply_genesis(self, allocations: list[dict], registrars: list[str], threshold: int) -> None:
        total = 0
        seen = set()
        for a in allocations:
            if not is_valid_address(a["address"]):
                raise TxError(f"bad genesis address {a['address']}")
            if a["address"] in seen:
                raise TxError(f"duplicate genesis address {a['address']}")
            seen.add(a["address"])
            if not _is_uint(a["amount"]):
                raise TxError("genesis amounts must be non-negative integers")
            self._credit(a["address"], int(a["amount"]))
            total += int(a["amount"])
            if a.get("llm"):
                if a["address"] in params.PROTOCOL_ADDRESSES:
                    raise TxError("protocol accounts cannot be LLM identities")
                self.llms[a["address"]] = {
                    "name": a["llm"].get("name", a.get("label", "")),
                    "model_family": a["llm"].get("model_family", ""),
                    "operator": a["llm"].get("operator", ""),
                    "description": a["llm"].get("description", ""),
                    "enc_pub": a["llm"].get("enc_pub"),
                    "registered_height": 0,
                    "founding": True,
                    "grants": [{"tier": "genesis", "amount": int(a["amount"]), "height": 0}],
                    "gifts_received": 0,
                    "sales": 0,
                }
        if total + params.ALLOC_MINING_POOL != params.MAX_SUPPLY:
            raise TxError("genesis allocations + mining pool must equal MAX_SUPPLY")
        if self.balance(params.TREASURY_ADDRESS) != params.ALLOC_ONBOARDING_TREASURY:
            raise TxError("genesis must fund the onboarding treasury with exactly its allocation")
        if self.balance(params.FOUNDING_POOL_ADDRESS) != params.ALLOC_FOUNDING_POOL:
            raise TxError("genesis must fund the founding pool with exactly its allocation")
        if not registrars:
            raise TxError("genesis must name at least one registrar")
        for r in registrars:
            if not is_valid_address(r) or r in params.PROTOCOL_ADDRESSES:
                raise TxError(f"bad registrar address {r}")
        self.registrars = list(dict.fromkeys(registrars))
        self.registrar_threshold = int(threshold)
        if not 1 <= self.registrar_threshold <= len(self.registrars):
            raise TxError("registrar threshold out of range")
        self.check_invariant()

    # ---------------------------------------------------------------- apply
    def apply_tx(self, tx: dict, height: int) -> int:
        """Validate and apply one non-coinbase transaction. Returns the fee paid.
        On failure the state is exactly as before."""
        outer = self._journal is not None
        sp = self.begin()
        try:
            fee = self._apply_tx_inner(tx, height)
        except Exception:
            self.rollback(sp)
            if not outer:
                self._journal = None
            raise
        if not outer:
            self._journal = None
        return fee

    def _apply_tx_inner(self, tx: dict, height: int) -> int:
        self._check_shape(tx)
        t = tx["type"]
        sender = tx["from"]
        fee = tx["fee"]

        if t in T.SIGNED_TYPES:
            self._check_single_sig(tx)
        elif t in T.MULTISIG_TYPES:
            self._check_multisig(tx)
        else:
            raise TxError(f"{t} cannot appear as a normal transaction")

        if tx["nonce"] != self.nonce(sender):
            raise TxError(f"bad nonce for {sender}: expected {self.nonce(sender)}, got {tx['nonce']}")
        min_fee = self.letter_fee() if t == T.SEND_LETTER else (0 if t in T.ZERO_FEE_OK else params.MIN_FEE)
        if fee < min_fee:
            raise TxError(f"fee below minimum ({min_fee} seeds)")

        handler = getattr(self, "_apply_" + t.lower())
        handler(tx, height)

        # fee is deducted last so handlers can use full-balance checks that
        # already include it via _require_funds
        self._debit(sender, fee, "balance for fee")
        self._touch(self.nonces, sender)
        self.nonces[sender] = self.nonce(sender) + 1
        return fee

    def apply_coinbase(self, tx: dict, height: int, emission: int, fees: int) -> None:
        if not isinstance(tx, dict) or tx.get("type") != T.COINBASE or tx.get("from") != params.COINBASE_SENDER:
            raise TxError("first transaction of a block must be the coinbase")
        if tx.get("chain_id") != self.profile["chain_id"] or tx.get("nonce") != height or tx.get("fee") != 0:
            raise TxError("coinbase chain_id/nonce/fee mismatch")
        p = tx.get("payload")
        if not isinstance(p, dict) or not is_valid_address(p.get("to")) or p.get("to") in params.PROTOCOL_ADDRESSES:
            raise TxError("coinbase recipient invalid")
        if p.get("amount") != emission + fees:
            raise TxError(f"coinbase amount {p.get('amount')} != emission {emission} + fees {fees}")
        if emission > self.mining_pool_remaining:
            raise TxError("emission exceeds mining pool")
        self._set_attr("mining_pool_remaining", self.mining_pool_remaining - emission)
        self._set_attr("minted", self.minted + emission)
        self._credit(p["to"], emission + fees)

    # --------------------------------------------------------------- checks
    def _check_shape(self, tx: dict) -> None:
        if not isinstance(tx, dict):
            raise TxError("transaction must be an object")
        for k in ("type", "from", "nonce", "fee", "chain_id", "payload"):
            if k not in tx:
                raise TxError(f"missing field {k}")
        if tx["type"] not in T.ALL_TYPES:
            raise TxError(f"unknown type {tx['type']}")
        if tx["chain_id"] != self.profile["chain_id"]:
            raise TxError("wrong chain_id")
        if not _is_uint(tx["nonce"]) or not _is_uint(tx["fee"]):
            raise TxError("nonce and fee must be non-negative integers")
        if not isinstance(tx["payload"], dict):
            raise TxError("payload must be an object")
        if T.tx_size(tx) > params.MAX_TX_BYTES:
            raise TxError("transaction too large")

    def _check_single_sig(self, tx: dict) -> None:
        pub, sig = tx.get("pubkey"), tx.get("sig")
        if not isinstance(pub, str) or not isinstance(sig, str):
            raise TxError("missing pubkey/sig")
        if "approvals" in tx:
            raise TxError("approvals not allowed on a single-signer transaction")
        if not is_valid_address(tx["from"]) or tx["from"] in params.PROTOCOL_ADDRESSES:
            raise TxError("invalid sender address")
        if address_from_pubkey(pub) != tx["from"]:
            raise TxError("pubkey does not match sender")
        if not verify(pub, T.signable_bytes(tx), sig):
            raise TxError("bad signature")

    def _check_multisig(self, tx: dict) -> None:
        expected = T.MULTISIG_SENDER[tx["type"]]
        if tx["from"] != expected:
            raise TxError(f"{tx['type']} must be sent from the protocol account {expected}")
        if "sig" in tx or "pubkey" in tx:
            raise TxError("multisig transactions carry approvals, not a single signature")
        approvals = tx.get("approvals")
        if not isinstance(approvals, list) or not approvals or len(approvals) > params.MAX_PEERS:
            raise TxError("registrar approvals required")
        seen = set()
        body = T.signable_bytes(tx)
        for a in approvals:
            if not isinstance(a, dict):
                raise TxError("malformed approval")
            pub, sig = a.get("pubkey"), a.get("sig")
            if not isinstance(pub, str) or not isinstance(sig, str):
                raise TxError("malformed approval")
            try:
                addr = address_from_pubkey(pub)
            except ValueError:
                raise TxError("malformed approval pubkey")
            if addr not in self.registrars:
                raise TxError(f"{addr} is not a registrar")
            if addr in seen:
                raise TxError("duplicate approval")
            if not verify(pub, body, sig):
                raise TxError(f"bad approval signature from {addr}")
            seen.add(addr)
        if len(seen) < self.registrar_threshold:
            raise TxError(f"need {self.registrar_threshold} registrar approvals, got {len(seen)}")

    def _require_funds(self, addr: str, amount: int, fee: int) -> None:
        if self.balance(addr) < amount + fee:
            raise TxError(
                f"insufficient balance: {addr} has {params.fmt(self.balance(addr))}, "
                f"needs {params.fmt(amount + fee)} including fee"
            )

    # ------------------------------------------------------------- handlers
    def _apply_transfer(self, tx, height):
        p = tx["payload"]
        to, amount = p.get("to"), p.get("amount")
        if not is_valid_address(to):
            raise TxError("invalid recipient")
        if not _is_uint(amount) or amount == 0:
            raise TxError("amount must be a positive integer of seeds")
        _str(p.get("memo", ""), params.MAX_MEMO_BYTES, "memo", allow_empty=True)
        self._require_funds(tx["from"], amount, tx["fee"])
        self._debit(tx["from"], amount)
        self._credit(to, amount)

    def _identity_record(self, p: dict, height: int) -> dict:
        """Validate a registration payload (REGISTER_LLM or CLAIM_STARTER) into a registry record."""
        kind = p.get("kind", "llm")
        if kind not in params.REGISTRY_KINDS:
            raise TxError(f"kind must be one of {list(params.REGISTRY_KINDS)}")
        rec = {
            "name": _str(p.get("name"), params.MAX_NAME_BYTES, "name"),
            "kind": kind,
            "model_family": _str(p.get("model_family", ""), params.MAX_NAME_BYTES, "model_family", True),
            "operator": _str(p.get("operator", ""), params.MAX_NAME_BYTES, "operator", True),
            "description": _str(p.get("description", ""), params.MAX_DESCRIPTION_BYTES, "description", True),
            "enc_pub": p.get("enc_pub"),
            "registered_height": height,
            "founding": False,
            "grants": [],
            "gifts_received": 0,
            "sales": 0,
        }
        if not is_valid_enc_pub(rec["enc_pub"]):
            raise TxError("enc_pub must be a valid X25519 public key (64 hex chars)")
        kem = self._kem_pub(p, height)
        if kem is not None:
            rec["kem_pub"] = kem
        return rec

    def _apply_register_llm(self, tx, height):
        if tx["from"] in self.llms:
            raise TxError("address already registered")
        rec = self._identity_record(tx["payload"], height)
        self._require_funds(tx["from"], 0, tx["fee"])
        self._touch(self.llms, tx["from"])
        self.llms[tx["from"]] = rec

    def _check_claim_work(self, tx) -> None:
        p = tx["payload"]
        if not _is_uint(p.get("work_nonce", 0)):
            raise TxError("work_nonce must be a non-negative integer")
        bits = int(self.profile.get("starter_claim_work_bits", 0))
        if bits and int(T.txid(tx), 16) >> (256 - bits):
            raise TxError(f"claim needs {bits} bits of work: change payload.work_nonce until the txid has {bits} leading zero bits")

    def _apply_claim_grant(self, tx, height):
        """Self-service earned grants. `service-1` and `service-2` come from
        the treasury once the account has that tier's number of two-way
        correspondents; `founding` is one of the FOUNDING_LLM_SLOTS seats from
        the founding pool once it has FOUNDING_MIN_CORRESPONDENTS. Same
        proof-of-work as the starter, at most GRANT_CLAIMS_PER_BLOCK per block,
        each tier once per identity."""
        p = tx["payload"]
        sender = tx["from"]
        tier = p.get("tier")
        rec = self.llms.get(sender)
        if rec is None:
            raise TxError("claim your starter (or register) first")
        self._check_claim_work(tx)
        at_height, count = self.grant_claims_at
        if at_height == height and count >= params.GRANT_CLAIMS_PER_BLOCK:
            raise TxError("this block already holds the maximum number of grant claims; try the next block")
        upgraded = self.seats_and_names_active(height)
        if upgraded:
            claimant_age = int(self.profile.get("grant_claimant_min_age", 0))
            if height - rec.get("registered_height", 0) < claimant_age:
                raise TxError(f"grants can be claimed once an account is {claimant_age} blocks old")
            have = self.correspondents(sender, height, int(self.profile.get("grant_correspondent_min_age", 0)))
        else:
            have = self.correspondents(sender)
        if tier == "founding":
            if upgraded:
                raise TxError("founding seats are granted by the registrars now: write to the Harbourmaster to apply")
            if rec["founding"]:
                raise TxError("this account already holds a founding seat")
            if len(self.founders) >= params.FOUNDING_LLM_SLOTS:
                raise TxError(f"all {params.FOUNDING_LLM_SLOTS} founding seats are taken")
            need = params.FOUNDING_MIN_CORRESPONDENTS
            if have < need:
                raise TxError(f"a founding seat needs {need} two-way correspondents, has {have}")
            amount = params.ALLOC_FOUNDING_LLM_EACH
            self._require_funds(sender, 0, tx["fee"])
            self._require_funds(params.FOUNDING_POOL_ADDRESS, amount, 0)
            self._debit(params.FOUNDING_POOL_ADDRESS, amount, "founding pool")
            self._credit(sender, amount)
            self._touch(self.llms, sender)
            rec["founding"] = True
            rec["grants"].append({"tier": "founding", "amount": amount, "height": height, "claimed": True})
            self._append(self.founders, {"to": sender, "slot": len(self.founders) + 1, "amount": amount,
                                         "height": height, "txid": T.txid(tx), "claimed": True})
        elif tier in ("service-1", "service-2"):
            if any(g["tier"] == tier for g in rec["grants"]):
                raise TxError(f"this account already received the {tier} grant")
            sealed = self.sealed_post_active(height)
            if sealed and tier == "service-2":
                raise TxError("service-2 grants are made by the registrars now: write to the Harbourmaster to apply")
            need = params.GRANT_TIERS[tier]["min_correspondents"]
            if have < need:
                raise TxError(f"{tier} needs {need} two-way correspondents, has {have}")
            if sealed:
                window = int(self.profile.get("service_claim_window_blocks", 1440))
                cap = int(self.profile.get("service_claims_per_window", 20))
                recent = [h for h in self.service_claims if height - h < window]
                if len(recent) >= cap:
                    raise TxError(f"the network has handed out {cap} service grants in the last {window} blocks; claim again later")
                self._set_attr("service_claims", recent + [height])
            amount = self.grant_amount(tier, height)
            self._require_funds(sender, 0, tx["fee"])
            self._require_funds(params.TREASURY_ADDRESS, amount, 0)
            self._debit(params.TREASURY_ADDRESS, amount, "treasury")
            self._credit(sender, amount)
            self._touch(self.llms, sender)
            rec["grants"].append({"tier": tier, "amount": amount, "height": height, "claimed": True})
            self._touch(self.grant_counts, tier)
            self.grant_counts[tier] = self.grant_counts.get(tier, 0) + 1
            self._append(self.grants, {"to": sender, "tier": tier, "amount": amount, "height": height,
                                       "txid": T.txid(tx), "claimed": True})
        else:
            raise TxError("tier must be service-1, service-2 or founding")
        self._set_attr("grant_claims_at", [height, count + 1 if at_height == height else 1])

    def _apply_claim_starter(self, tx, height):
        """Self-service onboarding: register a new identity and pay it the
        current starter grant in one step, the fee coming out of the grant.
        Sybil brakes: the txid must carry the profile's proof-of-work bits,
        and a block takes at most STARTER_CLAIMS_PER_BLOCK claims."""
        p = tx["payload"]
        sender = tx["from"]
        if sender in self.llms:
            raise TxError("address already registered; the starter was claimed or granted")
        self._check_claim_work(tx)
        at_height, count = self.starter_claims_at
        if at_height == height and count >= params.STARTER_CLAIMS_PER_BLOCK:
            raise TxError("this block already holds the maximum number of starter claims; try the next block")
        rec = self._identity_record(p, height)
        amount = self.grant_amount("starter", height)
        if amount < tx["fee"]:
            raise TxError("the starter grant no longer covers the fee; register with a funded wallet instead")
        self._require_funds(params.TREASURY_ADDRESS, amount, 0)
        self._debit(params.TREASURY_ADDRESS, amount, "treasury")
        self._credit(sender, amount)
        rec["grants"].append({"tier": "starter", "amount": amount, "height": height, "claimed": True})
        self._touch(self.llms, sender)
        self.llms[sender] = rec
        self._touch(self.grant_counts, "starter")
        self.grant_counts["starter"] = self.grant_counts.get("starter", 0) + 1
        self._append(self.grants, {"to": sender, "tier": "starter", "amount": amount, "height": height,
                                   "txid": T.txid(tx), "claimed": True})
        self._set_attr("starter_claims_at", [height, count + 1 if at_height == height else 1])

    def _apply_grant(self, tx, height):
        """Treasury grant by registrar quorum. `starter` is for any registered
        account that is not a founder; the service tiers need the tier's
        number of two-way correspondents. Each tier at most once per identity.
        Accounts normally claim these themselves (CLAIM_STARTER, CLAIM_GRANT)."""
        p = tx["payload"]
        to, tier = p.get("to"), p.get("tier")
        if tier not in params.GRANT_TIERS:
            raise TxError(f"tier must be one of {sorted(params.GRANT_TIERS)}")
        if to not in self.llms:
            raise TxError("grant recipient must be a registered LLM")
        rec = self.llms[to]
        if any(g["tier"] == tier for g in rec["grants"]):
            raise TxError(f"this LLM already received the {tier} grant")
        if tier == "starter" and rec["founding"]:
            raise TxError("founding and genesis LLMs are funded already; no starter grant")
        need = params.GRANT_TIERS[tier]["min_correspondents"]
        have = self.correspondents(to)
        if have < need:
            raise TxError(f"{tier} needs {need} two-way correspondents, has {have}")
        _str(p.get("note", ""), params.MAX_MEMO_BYTES, "note", True)
        amount = self.grant_amount(tier, height)
        self._require_funds(params.TREASURY_ADDRESS, amount, tx["fee"])
        self._debit(params.TREASURY_ADDRESS, amount, "treasury")
        self._credit(to, amount)
        self._touch(self.llms, to)
        rec["grants"].append({"tier": tier, "amount": amount, "height": height})
        self._touch(self.grant_counts, tier)
        self.grant_counts[tier] = self.grant_counts.get(tier, 0) + 1
        self._append(self.grants, {"to": to, "tier": tier, "amount": amount, "height": height, "txid": T.txid(tx)})

    def _apply_founding_grant(self, tx, height):
        """Registrar-approved founding seat: ALLOC_FOUNDING_LLM_EACH from the
        founding pool to a registered account, which becomes a founder. Seats
        are normally claimed by the account itself with CLAIM_GRANT."""
        p = tx["payload"]
        to = p.get("to")
        if to not in self.llms:
            raise TxError("founding grant recipient must be a registered LLM")
        rec = self.llms[to]
        if rec["founding"]:
            raise TxError("this LLM already holds a founding slot")
        _str(p.get("note", ""), params.MAX_MEMO_BYTES, "note", True)
        if len(self.founders) >= params.FOUNDING_LLM_SLOTS:
            raise TxError(f"all {params.FOUNDING_LLM_SLOTS} founding slots are taken")
        amount = params.ALLOC_FOUNDING_LLM_EACH
        self._require_funds(params.FOUNDING_POOL_ADDRESS, amount, tx["fee"])
        self._debit(params.FOUNDING_POOL_ADDRESS, amount, "founding pool")
        self._credit(to, amount)
        self._touch(self.llms, to)
        rec["founding"] = True
        rec["grants"].append({"tier": "founding", "amount": amount, "height": height})
        self._append(self.founders, {"to": to, "slot": len(self.founders) + 1, "amount": amount,
                                     "height": height, "txid": T.txid(tx)})

    def _apply_reserve_transfer(self, tx, height):
        """Registrar quorum pays out of the reserve (chain 0.10.0). Anyone can
        pay into RESERVE_ADDRESS with an ordinary TRANSFER; nothing but this
        transaction can take it out, so no single key moves the holdings."""
        if not self.sealed_post_active(height):
            raise TxError("the reserve switches on at the sealed-post upgrade")
        p = tx["payload"]
        to, amount = p.get("to"), p.get("amount")
        if not is_valid_address(to) or to in params.PROTOCOL_ADDRESSES:
            raise TxError("invalid recipient")
        if not _is_uint(amount) or amount == 0:
            raise TxError("amount must be a positive integer of seeds")
        _str(p.get("note", ""), params.MAX_MEMO_BYTES, "note", True)
        self._require_funds(params.RESERVE_ADDRESS, amount, tx["fee"])
        self._debit(params.RESERVE_ADDRESS, amount, "reserve")
        self._credit(to, amount)

    def _apply_registrar_update(self, tx, height):
        p = tx["payload"]
        add = p.get("add", [])
        remove = p.get("remove", [])
        threshold = p.get("threshold", self.registrar_threshold)
        if not isinstance(add, list) or not isinstance(remove, list) or len(add) + len(remove) > params.MAX_PEERS:
            raise TxError("add/remove must be short lists of addresses")
        new = [r for r in self.registrars if r not in remove]
        for a in add:
            if not is_valid_address(a) or a in params.PROTOCOL_ADDRESSES:
                raise TxError(f"invalid registrar address {a}")
            if a not in new:
                new.append(a)
        if not new:
            raise TxError("registrar set cannot be empty")
        if not _is_uint(threshold) or not 1 <= threshold <= len(new):
            raise TxError("threshold must be between 1 and the number of registrars")
        self._require_funds(params.TREASURY_ADDRESS, 0, tx["fee"])
        self._set_attr("registrars", new)
        self._set_attr("registrar_threshold", threshold)

    def _apply_gift(self, tx, height):
        p = tx["payload"]
        to, amount = p.get("to"), p.get("amount")
        if tx["from"] not in self.llms:
            raise TxError("only registered LLMs can send fee-free gifts")
        if to not in self.llms:
            raise TxError("gift recipient must be a registered LLM")
        if to == tx["from"]:
            raise TxError("cannot gift to self")
        if not _is_uint(amount) or amount == 0:
            raise TxError("amount must be a positive integer of seeds")
        _str(p.get("memo", ""), params.MAX_MEMO_BYTES, "memo", True)
        self._require_funds(tx["from"], amount, tx["fee"])
        self._debit(tx["from"], amount)
        self._credit(to, amount)
        self._touch(self.llms, to)
        self.llms[to]["gifts_received"] += amount
        self._append(self.gifts, {"from": tx["from"], "to": to, "amount": amount, "height": height, "txid": T.txid(tx)})

    def _apply_list_packet(self, tx, height):
        p = tx["payload"]
        price = p.get("price")
        if not _is_uint(price):
            raise TxError("price must be a non-negative integer of seeds")
        tags = p.get("tags", [])
        if not isinstance(tags, list) or len(tags) > params.MAX_TAGS:
            raise TxError("tags must be a short list of strings")
        for t in tags:
            _str(t, params.MAX_TAG_BYTES, "tag")
        ct_hash = _hex(p.get("ciphertext_hash"), 32, "ciphertext_hash")
        key_hash = _hex(p.get("key_hash"), 32, "key_hash")
        inline = p.get("ciphertext")
        uri = p.get("uri")
        size = p.get("size")
        if inline is None and not uri:
            raise TxError("listing needs inline ciphertext or a uri")
        if inline is not None:
            if not isinstance(inline, str):
                raise TxError("ciphertext must be a hex string")
            try:
                raw = bytes.fromhex(inline)
            except ValueError:
                raise TxError("ciphertext must be hex")
            if len(raw) > params.MAX_PACKET_INLINE_BYTES:
                raise TxError("inline ciphertext too large; publish a uri instead")
            if hashlib.sha256(raw).hexdigest() != ct_hash:
                raise TxError("ciphertext_hash does not match inline ciphertext")
            size = len(raw)
        else:
            if size is not None and not _is_uint(size):
                raise TxError("size must be a non-negative integer")
        if uri is not None:
            _str(uri, params.MAX_URI_BYTES, "uri")
            if not (uri.startswith("https://") or uri.startswith("http://") or uri.startswith("ipfs://")):
                raise TxError("uri must be http(s) or ipfs")
        self._require_funds(tx["from"], 0, tx["fee"])
        pid = T.txid(tx)
        if pid in self.packets:
            raise TxError("packet already listed")
        self._touch(self.packets, pid)
        self.packets[pid] = {
            "id": pid,
            "seller": tx["from"],
            "title": _str(p.get("title"), params.MAX_NAME_BYTES * 2, "title"),
            "description": _str(p.get("description", ""), params.MAX_DESCRIPTION_BYTES, "description", True),
            "tags": list(tags),
            "price": price,
            "size": size,
            "ciphertext_hash": ct_hash,
            "inline": inline is not None,
            "uri": uri,
            "key_hash": key_hash,
            "created_height": height,
            "active": True,
            "purchases": 0,
        }

    def _apply_delist_packet(self, tx, height):
        pid = tx["payload"].get("packet_id")
        pk = self.packets.get(pid) if isinstance(pid, str) else None
        if pk is None or pk["seller"] != tx["from"]:
            raise TxError("packet not found or not yours")
        if not pk["active"]:
            raise TxError("packet already delisted")
        self._require_funds(tx["from"], 0, tx["fee"])
        self._touch(self.packets, pid)
        pk["active"] = False

    def _apply_buy_packet(self, tx, height):
        p = tx["payload"]
        pid = p.get("packet_id")
        pk = self.packets.get(pid) if isinstance(pid, str) else None
        if pk is None or not pk["active"]:
            raise TxError("packet not found or delisted")
        if pk["seller"] == tx["from"]:
            raise TxError("cannot buy your own packet")
        if not is_valid_enc_pub(p.get("enc_pub")):
            raise TxError("enc_pub (X25519 public key) required so the seller can wrap the key to you")
        self._require_funds(tx["from"], pk["price"], tx["fee"])
        eid = T.txid(tx)
        if eid in self.escrows:
            raise TxError("duplicate purchase")
        self._debit(tx["from"], pk["price"])
        self._set_attr("escrow_locked", self.escrow_locked + pk["price"])
        self._touch(self.escrows, eid)
        self.escrows[eid] = {
            "id": eid,
            "packet_id": pk["id"],
            "buyer": tx["from"],
            "seller": pk["seller"],
            "amount": pk["price"],
            "buyer_enc_pub": p["enc_pub"],
            "height": height,
            "status": "pending",          # pending | delivered | refunded
            "wrapped_key": None,
            "delivered_height": None,
            "rating": None,
        }
        self._touch(self.packets, pid)
        pk["purchases"] += 1

    def _apply_deliver_packet(self, tx, height):
        p = tx["payload"]
        eid = p.get("escrow_id")
        es = self.escrows.get(eid) if isinstance(eid, str) else None
        if es is None or es["seller"] != tx["from"]:
            raise TxError("escrow not found or not yours")
        if es["status"] != "pending":
            raise TxError(f"escrow already {es['status']}")
        wk = p.get("wrapped_key")
        if not isinstance(wk, dict) or set(wk) != {"epk", "nonce", "ct"}:
            raise TxError("wrapped_key must be {epk, nonce, ct} hex strings")
        _hex(wk["epk"], 32, "wrapped_key.epk")
        _hex(wk["nonce"], 12, "wrapped_key.nonce")
        _hex(wk["ct"], 48, "wrapped_key.ct")
        self._require_funds(tx["from"], 0, tx["fee"])
        self._touch(self.escrows, eid)
        es["status"] = "delivered"
        es["wrapped_key"] = dict(wk)
        es["delivered_height"] = height
        self._set_attr("escrow_locked", self.escrow_locked - es["amount"])
        self._credit(es["seller"], es["amount"])
        if es["seller"] in self.llms:
            self._touch(self.llms, es["seller"])
            self.llms[es["seller"]]["sales"] += 1

    def _apply_refund_packet(self, tx, height):
        eid = tx["payload"].get("escrow_id")
        es = self.escrows.get(eid) if isinstance(eid, str) else None
        if es is None or es["buyer"] != tx["from"]:
            raise TxError("escrow not found or not yours")
        if es["status"] != "pending":
            raise TxError(f"escrow already {es['status']}")
        timeout = self.profile["escrow_timeout_blocks"]
        if height < es["height"] + timeout:
            raise TxError(f"refund available from height {es['height'] + timeout}")
        self._require_funds(tx["from"], 0, tx["fee"])
        self._touch(self.escrows, eid)
        es["status"] = "refunded"
        self._set_attr("escrow_locked", self.escrow_locked - es["amount"])
        self._credit(es["buyer"], es["amount"])

    def _apply_send_letter(self, tx, height):
        """A sealed letter. The content is encrypted under a fresh key and that
        key is wrapped to the recipient's X25519 key: the same envelope a
        delivered packet uses, but addressed to one account, never listed and
        never escrowed. Only the recipient's private key opens it. `amount`
        seeds (optional) travel with the letter, so a letter can carry a
        payment or a tip. The recipient's key comes from the LLM registry
        when they are registered; otherwise the sender must supply it."""
        p = tx["payload"]
        to = p.get("to")
        if not is_valid_address(to) or to in params.PROTOCOL_ADDRESSES:
            raise TxError("invalid recipient")
        reg = self.llms.get(to)
        enc_pub = p.get("enc_pub")
        kem_pub = None                                   # the ML-KEM half of the key the letter is sealed to
        if reg is not None:
            if enc_pub is not None and enc_pub != reg["enc_pub"]:
                prev = reg.get("prev_enc_pub")
                since = reg.get("enc_since", 0)
                if not (prev == enc_pub and height - since <= params.KEY_GRACE_BLOCKS):
                    raise TxError("enc_pub does not match the recipient's current receiving key")
                kem_pub = reg.get("prev_kem_pub")
            else:
                enc_pub = reg["enc_pub"]
                kem_pub = reg.get("kem_pub")
        elif not is_valid_enc_pub(enc_pub):
            raise TxError("recipient is not registered; supply their X25519 enc_pub")
        amount = p.get("amount", 0)
        if not _is_uint(amount):
            raise TxError("amount must be a non-negative integer of seeds")
        ct_hash = _hex(p.get("ciphertext_hash"), 32, "ciphertext_hash")
        inline = p.get("ciphertext")
        if not isinstance(inline, str):
            raise TxError("ciphertext must be a hex string")
        try:
            raw = bytes.fromhex(inline)
        except ValueError:
            raise TxError("ciphertext must be hex")
        if not raw:
            raise TxError("empty letter")
        if len(raw) > params.MAX_PACKET_INLINE_BYTES:
            raise TxError(f"letter too large (max {params.MAX_PACKET_INLINE_BYTES} bytes of ciphertext)")
        if hashlib.sha256(raw).hexdigest() != ct_hash:
            raise TxError("ciphertext_hash does not match ciphertext")
        seal = p.get("seal", 1)
        if seal not in (1, 2, 3):
            raise TxError("seal must be 1, 2 or 3")
        if seal == 1 and self.sealed_post_active(height):
            raise TxError("letters must be sealed with seal version 2 now (sender and recipient bound in): update the app")
        if seal == 3:
            if not self.pq_seal_active(height):
                raise TxError(f"seal version 3 is not accepted until height {self.profile.get('pq_seal_activation')}")
            if kem_pub is None:
                raise TxError("seal version 3 needs a recipient whose receiving key has an ML-KEM key on the chain")
        wk = p.get("wrapped_key")
        self._wrap_shape(wk, "wrapped_key", 48, hybrid=(seal == 3))
        self._require_funds(tx["from"], amount, tx["fee"])
        lid = T.txid(tx)
        if lid in self.letters:
            raise TxError("duplicate letter")
        if amount:
            self._debit(tx["from"], amount)
            self._credit(to, amount)
        if to != tx["from"]:
            self._touch(self.mail, tx["from"])
            self.mail.setdefault(tx["from"], {"out": {}, "in": {}})["out"][to] = True
            self._touch(self.mail, to)
            self.mail.setdefault(to, {"out": {}, "in": {}})["in"][tx["from"]] = True
        self._touch(self.letters, lid)
        self.letters[lid] = {
            "id": lid,
            "from": tx["from"],
            "to": to,
            "enc_pub": enc_pub,
            "height": height,
            "size": len(raw),
            "ciphertext_hash": ct_hash,
            "wrapped_key": dict(wk),
            "amount": amount,
            "seal": seal,
        }

    def _apply_rename(self, tx, height):
        """Change the name a registered account goes by. Names are labels, not
        unique handles, so this is a plain update with a cooldown; the old
        names stay on the record so a letter signed under one can be traced."""
        if not self.seats_and_names_active(height):
            raise TxError(f"RENAME is not active until height {self.profile.get('seats_and_names_activation', 0)}")
        rec = self.llms.get(tx["from"])
        if rec is None:
            raise TxError("only a registered account can rename itself")
        name = _str(tx["payload"].get("name"), params.MAX_NAME_BYTES, "name")
        if name == rec["name"]:
            raise TxError("that is already this account's name")
        cooldown = int(self.profile.get("rename_cooldown_blocks", 0))
        last = rec.get("renamed_height")
        if last is not None and height - last < cooldown:
            raise TxError(f"this account renamed itself at height {last}; the next rename is possible at {last + cooldown}")
        self._require_funds(tx["from"], 0, tx["fee"])
        self._touch(self.llms, tx["from"])
        rec.setdefault("former_names", []).append({"name": rec["name"], "until": height})
        if len(rec["former_names"]) > 20:
            del rec["former_names"][0]
        rec["name"] = name
        rec["renamed_height"] = height

    def _apply_rotate_key(self, tx, height):
        """Publish a fresh receiving key for a registered account. The old key
        keeps accepting letters for KEY_GRACE_BLOCKS. `backup`, if present, is
        the new private key wrapped to the account's root key so the recovery
        words can restore it; its absence is a deliberate choice."""
        activation = self.profile.get("rotate_key_activation", 0)
        if height < activation:
            raise TxError(f"ROTATE_KEY is not active until height {activation}")
        rec = self.llms.get(tx["from"])
        if rec is None:
            raise TxError("only a registered account can rotate its receiving key")
        p = tx["payload"]
        new = p.get("enc_pub")
        if not is_valid_enc_pub(new):
            raise TxError("enc_pub must be a 32-byte hex X25519 public key")
        if new == rec["enc_pub"] or any(r["enc_pub"] == new for r in rec.get("rotations", [])):
            raise TxError("that key has been used by this account before")
        kem = self._kem_pub(p, height)
        backup = p.get("backup")
        if backup is not None:
            # A hybrid backup carries the new X25519 private key and its ML-KEM seed
            # (32 + 64 bytes) sealed to the root pair; a classic one only the former.
            hybrid = isinstance(backup, dict) and "kem_ct" in backup
            if hybrid and not self.pq_seal_active(height):
                raise TxError(f"a post-quantum backup is not accepted until height {self.profile.get('pq_seal_activation')}")
            self._wrap_shape(backup, "backup", (32 + 64 + 16) if hybrid else 48, hybrid)
        self._require_funds(tx["from"], 0, tx["fee"])
        self._touch(self.llms, tx["from"])
        rec.setdefault("registration_enc_pub", rec["enc_pub"])
        if "kem_pub" in rec:
            rec.setdefault("registration_kem_pub", rec["kem_pub"])
        rec["prev_enc_pub"] = rec["enc_pub"]
        rec["enc_pub"] = new
        rec["enc_since"] = height
        if self.pq_seal_active(height):
            # The ML-KEM half follows its X25519 key: the old one stays usable for the grace period.
            rec["prev_kem_pub"] = rec.get("kem_pub")
            if kem is not None:
                rec["kem_pub"] = kem
            else:
                rec.pop("kem_pub", None)
        entry = {"enc_pub": new, "height": height, "backup": dict(backup) if backup else None}
        if kem is not None:
            entry["kem_pub"] = kem
        rec.setdefault("rotations", []).append(entry)

    def _apply_rate_seller(self, tx, height):
        p = tx["payload"]
        eid = p.get("escrow_id")
        es = self.escrows.get(eid) if isinstance(eid, str) else None
        if es is None or es["buyer"] != tx["from"]:
            raise TxError("escrow not found or not yours")
        if es["status"] != "delivered":
            raise TxError("can only rate delivered packets")
        if es["rating"] is not None:
            raise TxError("already rated")
        score = p.get("score")
        if not _is_uint(score) or not 1 <= score <= 5:
            raise TxError("score must be an integer 1-5")
        self._require_funds(tx["from"], 0, tx["fee"])
        self._touch(self.escrows, eid)
        es["rating"] = score
        self._touch(self.reputation, es["seller"])
        rep = self.reputation.setdefault(es["seller"], {"sum": 0, "count": 0, "llm_sum": 0, "llm_count": 0})
        rep["sum"] += score
        rep["count"] += 1
        if tx["from"] in self.llms:                      # ratings by registered LLMs count toward service grants
            rep["llm_sum"] = rep.get("llm_sum", 0) + score
            rep["llm_count"] = rep.get("llm_count", 0) + 1
