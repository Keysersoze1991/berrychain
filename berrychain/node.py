"""
BerryChain node: JSON-over-HTTP API, peer sync and an optional local miner.

    python -m berrychain.cli node --genesis genesis.json --data data/node1 --port 8801 \
        [--peer http://host:8802] [--mine brry1...] [--admin-token SECRET]

Every response is JSON. Errors are {"error": "..."} with a 4xx status.

Public endpoints are read-only plus /tx and /block submission. The admin
endpoints (/mine, /peers POST) need the X-Admin-Token header when a token is
configured; without a token they are only accepted from the loopback address.

Sync is headers-first and incremental: a node that is behind fetches the
peer's headers from the last common block, checks proof-of-work and total
work on the headers alone, and only then downloads block bodies in pages.

The chain lives in the data directory as a block file (blocks.jsonl) with a
few state snapshots beside it; see chain.py.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import __version__, params
from .chain import BLOCKS_FILE, SNAPSHOT_EVERY, SNAPSHOTS_KEPT, BlockError, Chain, WrongGenesis
from .state import TxError
from .tx import txid as _txid

SYNC_INTERVAL = 10          # seconds between peer polls
MAX_BODY_TX = params.MAX_TX_BYTES * 2
MAX_BODY_BLOCK = params.MAX_BLOCK_BYTES + 64 * 1024
MAX_BODY_SMALL = 4 * 1024


class Node:
    def __init__(self, chain: Chain, data_dir: str | None = None, peers: list[str] | None = None,
                 admin_token: str | None = None):
        self.chain = chain
        self.data_dir = data_dir
        self.self_url: str | None = None      # how peers can reach us
        self.announce = False                 # set when --advertise gives a reachable URL
        self.peers: list[str] = []
        for p in peers or []:
            self.add_peer(p)
        self.miner_addr: str | None = None
        self.admin_token = admin_token
        self._stop = threading.Event()
        self._sync_lock = threading.Lock()
        self._refused_tips: set[str] = set()
        self.started = time.time()
        if data_dir:
            os.makedirs(data_dir, exist_ok=True)

    # --------------------------------------------------------- lifecycle
    @property
    def chain_path(self) -> str | None:
        return os.path.join(self.data_dir, "chain.json") if self.data_dir else None

    def persist(self) -> None:
        """Make what the chain holds durable. A disk that will not take the write must not end the thread that
        mines or syncs: the blocks are still in the chain, and the next call tries again."""
        try:
            if self.chain.data_dir:
                self.chain.persist()
            elif self.chain_path:                              # a chain held in memory: the whole of it, as one file
                self.chain.save(self.chain_path)
        except OSError as e:
            print(f"could not write the chain to disk: {e}", flush=True)

    def start_background(self) -> None:
        # Announce ourselves only when we have a public URL. A home miner
        # behind NAT (no --advertise) still pushes blocks and polls peers, it
        # just does not ask them to connect back to an address they cannot reach.
        if self.self_url and self.announce:
            self._broadcast("/peers", {"url": self.self_url}, admin=True)
        threading.Thread(target=self._sync_loop, daemon=True).start()
        if self.miner_addr:
            threading.Thread(target=self._mine_loop, daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    # ------------------------------------------------------------ actions
    def submit_tx(self, tx: dict, gossip: bool = True) -> str:
        with self.chain.lock:
            tid = _txid(tx) if isinstance(tx, dict) else None
            known = tid in self.chain.mempool or tid in self.chain.tx_index
            tid = self.chain.add_tx(tx)
        if gossip and not known:
            self._broadcast("/tx", tx)
        return tid

    def accept_block(self, blk: dict, gossip: bool = True) -> bool:
        """Handle a block pushed by a peer. Returns True if it extended our chain."""
        if not isinstance(blk, dict) or not isinstance(blk.get("height"), int):
            raise BlockError("malformed block")
        with self.chain.lock:
            if blk["height"] <= self.chain.height:
                return False                                   # old or already known
            if blk["height"] == self.chain.height + 1 and blk.get("prev_hash") == self.chain.hdrs[-1]["hash"]:
                self.chain.add_block(blk)
            else:
                threading.Thread(target=self._sync_once, daemon=True).start()   # we are behind / forked
                return False
        self.persist()
        if gossip:
            self._broadcast("/block", blk)
        return True

    def mine(self, miner: str, count: int = 1) -> list[dict]:
        mined = []
        for _ in range(count):
            try:
                blk = self.chain.mine_block(miner, should_stop=self._stop.is_set)
            except BlockError as e:
                print(f"miner: block rejected: {e}", flush=True)
                continue                                       # tip moved while mining; retry
            if blk is None:
                break
            mined.append(blk)
            self.persist()
            self._broadcast("/block", blk)
        return mined

    def add_peer(self, url: str) -> bool:
        if not isinstance(url, str):
            return False
        url = url.strip().rstrip("/")
        u = urlparse(url)
        if u.scheme not in ("http", "https") or not u.netloc or u.path not in ("", "/") or u.query:
            return False
        if url == self.self_url or url in self.peers or len(self.peers) >= params.MAX_PEERS:
            return False
        self.peers.append(url)
        return True

    # ------------------------------------------------------------ network
    def _http(self, url: str, data: dict | None = None, timeout: float = 5.0, admin: bool = False, max_bytes: int = 64 * 1024 * 1024):
        body = json.dumps(data).encode() if data is not None else None
        headers = {"Content-Type": "application/json"}
        if admin and self.admin_token:
            headers["X-Admin-Token"] = self.admin_token
        req = urllib.request.Request(url, data=body, headers=headers, method="POST" if body else "GET")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read(max_bytes + 1)
            if len(raw) > max_bytes:
                raise ValueError("peer response too large")
            return json.loads(raw.decode())

    def _broadcast(self, path: str, payload: dict, admin: bool = False) -> None:
        def go(peer):
            try:
                self._http(peer + path, payload, admin=admin)
            except Exception:  # noqa: BLE001
                pass
        for p in list(self.peers):
            threading.Thread(target=go, args=(p,), daemon=True).start()

    def _sync_from(self, peer: str) -> bool:
        """Headers-first incremental sync from one peer. Returns True if we adopted blocks."""
        st = self._http(peer + "/status")
        if st.get("chain_id") != self.chain.profile["chain_id"]:
            return False
        if st.get("work", 0) <= self.chain.cumulative_work():
            return False
        peer_height = int(st["height"])

        def same(h: int) -> bool:
            hdrs = self._http(f"{peer}/headers?from={h}&to={h}")["headers"]
            return bool(hdrs) and hdrs[0]["hash"] == self.chain.hdrs[h]["hash"]

        # 1. find the last common block: walk back in growing steps, always ending
        #    with a look at the genesis itself, then close in between the last two looks
        common = None
        step, h = 1, min(self.chain.height, peer_height)
        above = h + 1                                          # lowest height not known to be shared
        while True:
            if same(h):
                common = h
                break
            if h == 0:
                break
            above = h
            h, step = max(0, h - step), step * 2
        if common is None:
            return False                                       # different genesis
        while above - common > 1:
            mid = (common + above) // 2
            if same(mid):
                common = mid
            else:
                above = mid
        if self.chain.height - common > params.MAX_REORG_DEPTH:
            # Rolling finality: whatever work the peer claims, we do not undo
            # more than MAX_REORG_DEPTH of our own blocks. Logged once per peer tip.
            self.chain.refused_reorgs += 1
            tip = st.get("tip_hash", "")
            if tip not in self._refused_tips:
                self._refused_tips.add(tip)
                print(f"sync: {peer} offers a chain that forks {self.chain.height - common} blocks back "
                      f"(limit {params.MAX_REORG_DEPTH}); refusing the reorg", flush=True)
            return False

        # 2. fetch and verify headers beyond the common block (ours up to it already are)
        headers = []
        lo = common + 1
        while lo <= peer_height:
            hi = min(lo + params.MAX_HEADERS_PER_REQUEST - 1, peer_height)
            page = self._http(f"{peer}/headers?from={lo}&to={hi}")["headers"]
            if not page:
                break
            headers.extend(page)
            lo = hi + 1
        if self.chain.check_extension(common, headers) <= self.chain.cumulative_work():
            return False

        # 3. download bodies and apply
        if common == self.chain.height:
            # fast path: peer simply extends us, apply page by page
            lo = common + 1
            while lo <= peer_height:
                hi = min(lo + params.MAX_BLOCKS_PER_REQUEST - 1, peer_height)
                for b in self._http(f"{peer}/blocks?from={lo}&to={hi}", timeout=60)["blocks"]:
                    self.chain.add_block(b)
                lo = hi + 1
        else:
            # fork: fetch the other branch and let fork choice decide
            blocks = []
            lo = common + 1
            while lo <= peer_height:
                hi = min(lo + params.MAX_BLOCKS_PER_REQUEST - 1, peer_height)
                blocks.extend(self._http(f"{peer}/blocks?from={lo}&to={hi}", timeout=60)["blocks"])
                lo = hi + 1
            if not self.chain.reorg_from(common, blocks):
                return False
        self.persist()
        for p in st.get("peers", []):
            self.add_peer(p)
        return True

    def _sync_once(self) -> None:
        if not self._sync_lock.acquire(blocking=False):
            return
        try:
            for peer in list(self.peers):
                try:
                    self._sync_from(peer)
                except (urllib.error.URLError, BlockError, TxError, KeyError, ValueError, TypeError, OSError):
                    continue
        finally:
            self._sync_lock.release()

    def _sync_loop(self) -> None:
        while not self._stop.is_set():
            self._sync_once()
            self._stop.wait(SYNC_INTERVAL)

    def _mine_loop(self) -> None:
        misses = 0
        while not self._stop.is_set():
            try:
                blk = self.chain.mine_block(self.miner_addr, max_iters=200_000, should_stop=self._stop.is_set)
            except BlockError as e:
                print(f"miner: block rejected: {e}", flush=True)   # tip moved or clock trouble; retry
                continue
            if blk is None:
                misses += 1
                if misses % 50 == 0:
                    print(f"miner: {misses} rounds without a block at height {self.chain.height + 1}", flush=True)
                continue
            misses = 0
            self.persist()
            self._broadcast("/block", blk)

    # -------------------------------------------------------------- views
    def status(self) -> dict:
        c = self.chain
        tip = c.hdrs[-1]
        return {
            "chain_id": c.profile["chain_id"],
            "profile": c.profile_name,
            "height": tip["height"],
            "tip_hash": tip["hash"],
            "tip_time": tip["timestamp"],
            "next_target": f"{c.target_for_height(c.height + 1):064x}",
            "work": c.cumulative_work(),
            "mempool": len(c.mempool),
            "letter_fee": c.state.letter_fee(),
            "starter_amount": c.state.grant_amount("starter", c.height + 1),
            "peers": self.peers,
            "uptime": int(time.time() - self.started),
            "version": __version__,
            "max_reorg_depth": params.MAX_REORG_DEPTH,
            "refused_reorgs": c.refused_reorgs,
            "supply": c.supply(),
        }


def pending_letter(tx: dict) -> dict | None:
    """A SEND_LETTER still in the mempool, shaped like a confirmed letter record
    but with height None and pending True, so a reader can open it before the
    block lands (node 0.10.1: letters in transit)."""
    if not isinstance(tx, dict) or tx.get("type") != "SEND_LETTER":
        return None
    p = tx.get("payload") or {}
    try:
        raw = bytes.fromhex(p.get("ciphertext") or "")
    except ValueError:
        return None
    return {"id": _txid(tx), "from": tx.get("from"), "to": p.get("to"), "enc_pub": p.get("enc_pub"), "height": None,
            "size": len(raw), "ciphertext_hash": p.get("ciphertext_hash"), "wrapped_key": p.get("wrapped_key"),
            "amount": p.get("amount", 0), "seal": p.get("seal", 1), "pending": True}


def key_history(rec: dict) -> dict:
    """Every receiving key an account has published, oldest first, with the
    wrapped backup of each rotated key (None when the owner chose not to)."""
    first = rec.get("registration_enc_pub") or rec["enc_pub"]
    first_kem = rec.get("registration_kem_pub") or (rec.get("kem_pub") if not rec.get("rotations") else None)
    keys = [{"enc_pub": first, "height": rec.get("registered_height", 0), "backup": None, "root": True, "kem_pub": first_kem}]
    for r in rec.get("rotations", []):
        keys.append({"enc_pub": r["enc_pub"], "height": r["height"], "backup": r.get("backup"), "root": False,
                     "kem_pub": r.get("kem_pub")})
    return {"current": rec["enc_pub"], "current_kem_pub": rec.get("kem_pub"), "keys": keys}


def make_handler(node: Node):
    class Handler(BaseHTTPRequestHandler):
        server_version = f"BerryChain/{__version__}"

        def log_message(self, fmt, *args):  # quiet
            pass

        def _send(self, obj, status=200):
            body = json.dumps(obj).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self._cors()
            self.end_headers()
            self.wfile.write(body)

        def _cors(self):
            # Browsers (the letterbox at berrychain.link/write, or any web wallet) may call
            # the node directly. A POST with a JSON body is preflighted with OPTIONS first.
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Admin-Token")
            self.send_header("Access-Control-Max-Age", "86400")

        def do_OPTIONS(self):
            self.send_response(204)
            self._cors()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _error(self, msg, status=400):
            self._send({"error": str(msg)}, status)

        def _body(self, limit: int):
            n = int(self.headers.get("Content-Length") or 0)
            if n > limit:
                raise ValueError("request body too large")
            return json.loads(self.rfile.read(n).decode() or "null")

        def _is_admin(self) -> bool:
            if node.admin_token:
                return secrets.compare_digest(self.headers.get("X-Admin-Token", ""), node.admin_token)
            return self.client_address[0] in ("127.0.0.1", "::1")

        def do_GET(self):
            try:
                self._route_get()
            except (ValueError, KeyError) as e:
                self._error(e, 400)
            except Exception as e:  # noqa: BLE001
                self._error(f"{type(e).__name__}: {e}", 500)

        def do_POST(self):
            try:
                self._route_post()
            except (TxError, BlockError, ValueError, KeyError, TypeError) as e:
                self._error(e, 400)
            except Exception as e:  # noqa: BLE001
                self._error(f"{type(e).__name__}: {e}", 500)

        # ------------------------------------------------------------ GET
        def _route_get(self):
            u = urlparse(self.path)
            parts = [p for p in u.path.split("/") if p]
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            c, st = node.chain, node.chain.state
            head = parts[0] if parts else ""
            arg = parts[1] if len(parts) > 1 else None

            if head == "" or head == "status":
                return self._send(node.status())
            if head == "supply":
                return self._send(c.supply())
            if head == "params":
                return self._send({"profile": c.profile, "seeds_per_berry": params.SEEDS_PER_BERRY,
                                   "min_fee": params.MIN_FEE, "letter_fee": st.letter_fee(),
                                   "letter_fee_halving_every": params.LETTER_FEE_HALVING_EVERY,
                                   "starter_claim_work_bits": c.profile.get("starter_claim_work_bits", 0),
                                   "rotate_key_activation": c.profile.get("rotate_key_activation", 0),
                                   "seats_and_names_activation": c.profile.get("seats_and_names_activation", 0),
                                   "grant_correspondent_min_age": c.profile.get("grant_correspondent_min_age", 0),
                                   "grant_claimant_min_age": c.profile.get("grant_claimant_min_age", 0),
                                   "rename_cooldown_blocks": c.profile.get("rename_cooldown_blocks", 0),
                                   "sealed_post_activation": c.profile.get("sealed_post_activation", 0),
                                   "pq_seal_activation": c.profile.get("pq_seal_activation", 0),
                                   "service_claims_per_window": c.profile.get("service_claims_per_window", 0),
                                   "service_claim_window_blocks": c.profile.get("service_claim_window_blocks", 0),
                                   "reserve": params.RESERVE_ADDRESS,
                                   "key_grace_blocks": params.KEY_GRACE_BLOCKS,
                                   "starter_claims_per_block": params.STARTER_CLAIMS_PER_BLOCK,
                                   "grant_claims_per_block": params.GRANT_CLAIMS_PER_BLOCK,
                                   "founding_min_correspondents": params.FOUNDING_MIN_CORRESPONDENTS,
                                   "founding_seats_taken": len(st.founders),
                                   "current_amounts": {t: st.grant_amount(t, c.height + 1) for t in params.GRANT_TIERS},
                                   "starter_amount": st.grant_amount("starter", c.height + 1),
                                   "registered_accounts": len(st.llms), "grant_tiers": params.GRANT_TIERS,
                                   "treasury": params.TREASURY_ADDRESS, "founding_pool": params.FOUNDING_POOL_ADDRESS,
                                   "founding_slots": params.FOUNDING_LLM_SLOTS, "founding_grant": params.ALLOC_FOUNDING_LLM_EACH,
                                   "max_inline_bytes": params.MAX_PACKET_INLINE_BYTES})
            if head == "balance" and arg:
                return self._send({"address": arg, "balance": st.balance(arg), "nonce": st.nonce(arg),
                                   "next_nonce": st.nonce(arg) + sum(1 for t in c.pending_txs() if t.get("from") == arg)})
            if head == "account" and arg:
                return self._send({"address": arg, "balance": st.balance(arg), "nonce": st.nonce(arg),
                                   "next_nonce": st.nonce(arg) + sum(1 for t in c.pending_txs() if t.get("from") == arg),
                                   "llm": st.llms.get(arg), "reputation": st.reputation.get(arg),
                                   "correspondents": st.correspondents(arg),
                                   "is_registrar": arg in st.registrars})
            if head == "keys" and arg:
                rec = st.llms.get(arg)
                if rec is None:
                    return self._error("not registered", 404)
                return self._send(key_history(rec))
            if head == "block" and arg:
                try:
                    if arg.isdigit():
                        return self._send(c.blocks[int(arg)])
                    for h in range(c.height, -1, -1):
                        if c.hdrs[h]["hash"] == arg:
                            return self._send(c.blocks[h])
                except IndexError:                             # past the tip, or undone by a reorg a moment ago
                    pass
                return self._error("no such block", 404)
            if head == "blocks":
                lo = max(0, int(q.get("from", max(0, c.height - 20))))
                hi = min(int(q.get("to", c.height)), lo + params.MAX_BLOCKS_PER_REQUEST - 1, c.height)
                return self._send({"blocks": c.blocks[lo:hi + 1]})
            if head == "headers":
                lo = max(0, int(q.get("from", 0)))
                hi = min(int(q.get("to", c.height)), lo + params.MAX_HEADERS_PER_REQUEST - 1, c.height)
                return self._send({"headers": c.headers(lo, hi), "height": c.height})
            if head == "tx" and arg:
                r = c.get_tx(arg)
                return self._send(r) if r else self._error("unknown txid", 404)
            if head == "mempool":
                return self._send({"txs": c.pending_txs()})
            if head == "packets":
                items = list(st.packets.values())
                if q.get("seller"):
                    items = [p for p in items if p["seller"] == q["seller"]]
                if q.get("tag"):
                    items = [p for p in items if q["tag"] in p["tags"]]
                if q.get("active", "1") == "1":
                    items = [p for p in items if p["active"]]
                return self._send({"packets": items})
            if head == "packet" and arg:
                p = st.packets.get(arg)
                if not p:
                    return self._error("no such packet", 404)
                p = dict(p)
                p["ciphertext"] = c.get_ciphertext(arg) if p["inline"] else None
                p["seller_reputation"] = st.reputation.get(p["seller"])
                return self._send(p)
            if head == "escrow" and arg:
                e = st.escrows.get(arg)
                return self._send(e) if e else self._error("no such escrow", 404)
            if head == "letters":
                items = list(st.letters.values())
                for k in ("to", "from"):
                    if q.get(k):
                        items = [l for l in items if l[k] == q[k]]
                if q.get("since", "").isdigit():
                    items = [l for l in items if l["height"] >= int(q["since"])]
                if q.get("pending") == "1":
                    # letters in transit: in the mempool, not yet in a block. Read without the chain lock,
                    # so a letter check never waits behind a block being applied.
                    for l in [pending_letter(t) for t in c.pending_txs()]:
                        if l and all(not q.get(k) or l[k] == q[k] for k in ("to", "from")):
                            items.append(l)
                return self._send({"letters": items})
            if head == "letter" and arg:
                l = st.letters.get(arg)
                if l:
                    return self._send(dict(l, ciphertext=c.get_ciphertext(arg)))
                tx = c.mempool.get(arg)
                pl = pending_letter(tx) if tx else None
                if not pl:
                    return self._error("no such letter", 404)
                return self._send(dict(pl, ciphertext=tx["payload"].get("ciphertext")))
            if head == "escrows":
                items = list(st.escrows.values())
                for k in ("buyer", "seller", "status", "packet_id"):
                    if q.get(k):
                        items = [e for e in items if e[k] == q[k]]
                return self._send({"escrows": items})
            if head == "llms":
                return self._send({"llms": [{"address": a, **r, "reputation": st.reputation.get(a)} for a, r in st.llms.items()]})
            if head == "llm" and arg:
                r = st.llms.get(arg)
                return self._send({"address": arg, **r, "reputation": st.reputation.get(arg)}) if r else self._error("not a registered LLM", 404)
            if head == "registrars":
                return self._send({"registrars": st.registrars, "threshold": st.registrar_threshold,
                                   "treasury": params.TREASURY_ADDRESS, "treasury_balance": st.balance(params.TREASURY_ADDRESS),
                                   "founding_pool": params.FOUNDING_POOL_ADDRESS, "founding_pool_balance": st.balance(params.FOUNDING_POOL_ADDRESS),
                                   "reserve": params.RESERVE_ADDRESS, "reserve_balance": st.balance(params.RESERVE_ADDRESS)})
            if head == "grants":
                nxt = c.height + 1
                return self._send({"grants": st.grants, "tiers": params.GRANT_TIERS,
                                   "issued": st.grant_counts, "halving_every": params.GRANT_HALVING_EVERY,
                                   "current_amounts": {t: st.grant_amount(t, nxt) for t in params.GRANT_TIERS}})
            if head == "founders":
                return self._send({"founders": st.founders, "slots": params.FOUNDING_LLM_SLOTS,
                                   "slots_remaining": params.FOUNDING_LLM_SLOTS - len(st.founders),
                                   "pool_remaining": st.balance(params.FOUNDING_POOL_ADDRESS)})
            if head == "gifts":
                return self._send({"gifts": st.gifts})
            if head == "peers":
                return self._send({"peers": node.peers})
            return self._error("not found", 404)

        # ----------------------------------------------------------- POST
        def _route_post(self):
            parts = [p for p in urlparse(self.path).path.split("/") if p]
            head = parts[0] if parts else ""
            if head == "tx":
                body = self._body(MAX_BODY_TX)
                return self._send({"txid": node.submit_tx(body), "status": "pending"})
            if head == "block":
                body = self._body(MAX_BODY_BLOCK)
                return self._send({"accepted": node.accept_block(body), "height": node.chain.height})
            if head == "peers":
                # peer announcements are part of the protocol, so this is open;
                # add_peer validates the URL and caps the list
                body = self._body(MAX_BODY_SMALL)
                added = node.add_peer(body.get("url") if isinstance(body, dict) else None)
                return self._send({"added": added, "peers": node.peers})
            if head == "mine":
                if not self._is_admin():
                    return self._error("admin token required", 403)
                body = self._body(MAX_BODY_SMALL) or {}
                miner = body.get("miner") or node.miner_addr
                if not miner:
                    raise ValueError("miner address required")
                count = max(1, min(int(body.get("blocks", 1)), 50))
                blocks = node.mine(miner, count)
                return self._send({"mined": [{"height": b["height"], "hash": b["hash"], "txs": len(b["txs"])} for b in blocks],
                                   "height": node.chain.height})
            return self._error("not found", 404)

    return Handler


def serve(node: Node, host: str = "127.0.0.1", port: int = 8801, advertise: str | None = None) -> None:
    server = ThreadingHTTPServer((host, port), make_handler(node))
    server.daemon_threads = True
    node.self_url = (advertise or f"http://{host}:{port}").rstrip("/")
    node.announce = advertise is not None
    node.start_background()
    print(f"BerryChain node on http://{host}:{port}  chain={node.chain.profile['chain_id']} height={node.chain.height}"
          + ("" if node.admin_token else "  (admin endpoints: loopback only)"))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        node.stop()
        node.persist()
        server.server_close()


def _log(msg: str) -> None:
    print(msg, flush=True)


def _set_store_aside(data_dir: str, tag: str) -> str:
    """Move the block file out of the way and drop the state snapshots that went with it."""
    aside = os.path.join(data_dir, f"blocks-stale-{tag}.jsonl")
    os.replace(os.path.join(data_dir, BLOCKS_FILE), aside)
    for name in os.listdir(data_dir):
        if re.fullmatch(r"state-\d+\.json", name):
            os.remove(os.path.join(data_dir, name))
    return aside


def open_or_create(genesis_path: str, data_dir: str | None) -> Chain:
    """The chain a node starts with: the one kept in `data_dir` if it belongs to the genesis we were given;
    otherwise what is stored is set aside and the node starts from that genesis. A node must never silently
    keep mining a retired chain. A chain.json left by a version before 0.10.2 is taken over into the block file."""
    with open(genesis_path) as f:
        genesis = json.load(f)
    if not data_dir:
        return Chain(genesis)
    try:
        chain = Chain.open(genesis, data_dir, _log)
    except WrongGenesis as e:
        aside = _set_store_aside(data_dir, e.found[:8])
        print(f"stored chain has genesis {e.found[:8]}..., not the genesis in {genesis_path}; "
              f"moved it to {aside} and starting from the given genesis", flush=True)
        chain = Chain.open(genesis, data_dir, _log)
    legacy = os.path.join(data_dir, "chain.json")
    if os.path.exists(legacy):
        chain = _take_over_legacy(chain, genesis, genesis_path, data_dir, legacy)
    return chain


def _take_over_legacy(chain: Chain, genesis: dict, genesis_path: str, data_dir: str, legacy: str) -> Chain:
    """Bring the chain.json of a version before 0.10.2 into the block file, once. The file is then renamed
    chain-migrated.json: renaming it back is all it takes to return to the older version."""
    try:
        with open(legacy) as f:
            blocks = json.load(f)["blocks"]
        if not blocks or not all(isinstance(b, dict) and isinstance(b.get("hash"), str) for b in blocks):
            raise ValueError("no blocks")
    except (ValueError, KeyError, TypeError) as e:           # empty or truncated file: keep it, carry on, resync
        aside = os.path.join(data_dir, f"chain-corrupt-{int(time.time())}.json")
        os.replace(legacy, aside)
        print(f"stored chain at {legacy} is unreadable ({e.__class__.__name__}); moved it to {aside} "
              f"and continuing from block {chain.height}, peers will fill the gap", flush=True)
        return chain
    if blocks[0]["hash"] != chain.hdrs[0]["hash"]:
        old = blocks[0]["hash"][:8]
        aside = os.path.join(data_dir, f"chain-stale-{old}.json")
        os.replace(legacy, aside)
        print(f"stored chain has genesis {old}..., not the genesis in {genesis_path}; "
              f"moved it to {aside} and starting from the given genesis", flush=True)
        return chain

    common = chain.fork_point(blocks)
    todo = blocks[common + 1:]
    if todo and common < chain.height:
        # each holds blocks the other lacks: the one with more work is the chain, as in fork choice
        try:
            heavier = Chain.work_of(blocks) > chain.cumulative_work()
        except (ValueError, KeyError, TypeError):
            heavier = False
        if heavier:
            aside = _set_store_aside(data_dir, chain.hdrs[-1]["hash"][:8])
            print(f"{legacy} and the block file part ways after block {common} and {legacy} carries more work; "
                  f"moved the block file to {aside}", flush=True)
            chain = Chain.open(genesis, data_dir, _log)
            todo = blocks[1:]
        else:
            print(f"{legacy} and the block file part ways after block {common}; the block file carries at least "
                  f"as much work and is kept", flush=True)
            todo = []
    if todo:
        print(f"taking over {len(todo)} blocks from {legacy} (this once; later starts read the block file)", flush=True)
        last = blocks[-1]["height"] if isinstance(blocks[-1].get("height"), int) else 0
        for b in todo:
            try:
                chain.add_block(b, now=b["timestamp"])
            except (BlockError, KeyError, TypeError) as e:
                print(f"block {chain.height + 1} in {legacy} does not apply ({e}); keeping the chain up to block "
                      f"{chain.height}, peers will fill the gap", flush=True)
                break
            h = chain.height
            if h % SNAPSHOT_EVERY == 0 and last - h <= SNAPSHOT_EVERY * SNAPSHOTS_KEPT:
                chain.persist()                              # leave the last few state snapshots behind
            if h % 10000 == 0:
                print(f"  block {h}", flush=True)
        chain.persist()
    os.replace(legacy, os.path.join(data_dir, "chain-migrated.json"))
    print(f"chain at block {chain.height}; {legacy} is now chain-migrated.json and no longer read", flush=True)
    return chain
