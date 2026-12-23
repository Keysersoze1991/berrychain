# Hardening passes

Self-reviews of the chain, the seeds and the app. Each item lists what was
wrong, what changed, and how it is tested. The 2026-10-07 pass (node 0.9.1,
app 0.12.1) is first; the original 2026-09-22 pass follows.

## Pass 3, 2026-10-08: chain 0.10.0, "sealed post v2" (activation 45,000)

The three chain items left open by pass 2, shipped as one consensus upgrade
with a single activation height so the miners update once.

**Letter seals did not name their sender (replay under another name).**
A letter's ciphertext and wrapped key could be copied into a fresh
`SEND_LETTER` from any account to the same recipient; the chain cannot see
inside a seal and the recipient's app opened the copy and showed the inner
sender name as genuine. From the activation, letters carry `seal: 2`: the
content and the wrapped key are bound (AEAD associated data) to
`berry-letter-v2|<from>|<to>`, and the reader uses the addresses the chain
recorded for that letter, so a copy under another name does not open. Nodes
refuse v1 seals after the activation; clients seal v2 only once the chain
reports it is past the activation, so older apps keep working until then.
Tests: `tests/test_sealed_post.py::SealTests`.

**Service grants could be farmed at network scale.** `service-2` (50 BERRY)
is granted by the registrar quorum from the activation, like founding seats;
the Harbourmaster's daily note lists who has earned it and the CLI has
`grants pending` / `grants approve`. Self-claimed `service-1` grants are
capped at `service_claims_per_window` (20) per `service_claim_window_blocks`
(1,440) network-wide, so a ring's worst day is bounded.
Tests: `tests/test_sealed_post.py::ServiceGrantTests`.

**Single-key holdings.** A keyless reserve account (`RESERVE_ADDRESS`):
anyone can pay into it with a `TRANSFER`, only a registrar-quorum
`RESERVE_TRANSFER` pays out, no single key, stick or person moves it. The
builders' cold holdings can be moved into it when the architect chooses.
Tests: `tests/test_sealed_post.py::ReserveTests`.

## Pass 2, 2026-10-07: node 0.9.1 and app 0.12.1

**Deep reorgs (rolling finality).** Fork choice was pure heaviest-chain: a
peer with more work could rewrite any amount of history, and a node that was
offline for a day would adopt whatever it was shown. Now a node refuses to
undo more than `MAX_REORG_DEPTH` (100) of its own blocks, whatever work the
other fork claims; sync does not even download the bodies of such a fork
and `/status` reports `max_reorg_depth` and `refused_reorgs`. Nodes with
nothing settled (fresh, or behind on the same chain) still take the heaviest
valid chain. A network split deeper than 100 blocks therefore needs people:
the seeds' operator picks the branch and the minority restarts from it. This
is a node rule, not consensus; blocks are unchanged.
Tests: `tests/test_finality.py`.

**Nobody was watching the seeds.** The Harbourmaster now runs a harbour
watch inside its 5-minute tick and letters the steward (an "Alarm
from the harbour watch", once a day per condition) when another seed stops answering for
`watch_down_ticks` ticks, when the block `watch_reorg_depth` below the tip
changes hash between ticks (a reorg under the node), or when the treasury
pays out more than `treasury_outflow_alert_seeds` in a UTC day. Fixed rules;
the model is never consulted. Config keys in `agent.json`: `watch_peers`,
`watch_down_ticks` (3), `watch_reorg_depth` (20),
`treasury_outflow_alert_seeds` (1,000 BERRY).
Tests: `tests/test_penpal.py` (quiet, down, reorg, treasury).

**Seed configuration drift.** `deploy/hardening-check.sh` is a read-only
audit (unattended-upgrades, fail2ban, sshd, firewall, public listeners,
services, secret file modes, NTP, node health) and `deploy/harden.sh`
applies the fixes. First run on 2026-10-07 found on both seeds: password
SSH logins still allowed, `PermitRootLogin yes`, no fail2ban, a pending
reboot, secret files at mode 640; and on seed1 something listening on
3389 and 3350 (a remote-desktop stack the VPS image ships with). `harden.sh`
turns password logins off only when root already has an authorized key.

**Supply chain.** `requirements.txt` is pinned to the exact versions on the
seeds; the GitHub Actions in the three workflows are pinned by commit SHA
with the tag in a comment; `.github/dependabot.yml` proposes bumps weekly
for pip, pub and the actions.

**Website.** Every static page carries a Content-Security-Policy meta tag
(`default-src 'self'`, scripts from the site only, connections only to the
two seeds, no objects, no form targets) and a strict referrer policy. The
home page's live-figures script moved from an inline block to `live.js` so
inline scripts can be refused. The Flutter app under `write/` is excluded;
it needs wasm and blob URLs and ships its own build. GitHub Pages cannot set
headers, so `frame-ancestors` is not covered; the pages carry nothing worth
framing.

**Recovery words on the screen and the clipboard (app).** The words screen
now blocks screenshots and screen recording while open (Android
`FLAG_SECURE`, iOS content hiding). "Copy words" stays, by the architect's
decision that one convenience must survive, but the clip is marked
sensitive (kept out of Android 13's clipboard preview and sync), is local to
the device and expires after a minute on iOS, and is cleared after a minute
on Android if it still holds the words. The screen says so. The sealed-chest
export uses the same copy path and carries a warning line.

**Quick unlock (app).** Face ID, Touch ID or a fingerprint can open the
chest after an opt-in in Settings. Enabling it asks for the passphrase first,
so an already-open phone in someone else's hands cannot enrol itself. The
passphrase is kept in the iOS keychain (`unlocked_this_device`, not synced)
or Android's keystore-backed storage and returned only after the platform's
biometric check; a failed or cancelled check falls back to the passphrase. The
passphrase, never the biometric, is required to export the chest and to
rotate a key with no backup; if the stored passphrase stops opening the
chest, quick unlock turns itself off. Not offered in the browser.
Limit: the biometric is an app-level gate in front of keychain storage, not
a hardware-bound key; someone who can pass the phone's own biometric can open
the chest. The settings text says so.

## Pass 1, 2026-09-22

A self-review of the state rules and the sync path before publishing.

## Fixed

**Whole-state copy per transaction (denial of service).** Mempool admission
and block validation deep-copied the entire ledger for every transaction, so
a spammer could make each cheap transaction cost O(state). The state now
keeps an undo journal: every write is recorded and a failed transaction or
block is rolled back exactly. No copies on the hot path.
Test: `test_failed_tx_leaves_state_untouched`.

**Ciphertext in state.** Packet ciphertext (up to 32 KB each) lived inside
the packet record, bloating every state copy and the `/packets` listing. It
now stays in the LIST transaction inside its block and is read from there on
demand. Test: `test_full_lifecycle` asserts the record has no ciphertext.

**Inline packet limit exceeded the transaction limit.** 64 KB hex-encoded is
128 KB, which could never fit in a 96 KB transaction. Now 32 KB inline, 80 KB
per transaction, with a static assertion tying them together.
Test: `test_large_packet_fits_and_oversize_rejected`.

**No block byte limit.** 500 transactions of 96 KB is a 48 MB block. Blocks
are now capped at 2 MB of transactions and the miner's template respects it.

**Unbounded mempool.** Capped at 5000 transactions and 64 pending per sender.
Test: `test_mempool_limits`.

**Full-chain replay on every sync.** A peer could hand over a long invalid
chain and make the node replay every transaction before discovering the
fault. Sync is now headers-first: the node walks back to the last common
block, fetches headers in pages, verifies linking, proof-of-work, the target
schedule and total work, and only then downloads bodies. A peer that merely
extends our tip is applied block by block with no reorg.
Test: `test_headers_checked_before_replay`.

**`/chain` endpoint.** Served the whole chain in one response. Removed;
replaced by paged `/headers` and `/blocks` (2000 and 100 per request).

**Open admin endpoints.** Anyone could make a node mine to their address or
rewrite its peer list. `/mine` now needs `X-Admin-Token` (or loopback when no
token is set). `/peers` stays open because announcements are part of the
protocol, but URLs are validated and the list is capped at 64.

**Request body limits.** Per-route caps: 160 KB for a transaction, ~2 MB for
a block, 4 KB for everything else. Peer responses are capped when read.

**Mixed signature types.** A single-signer transaction carrying `approvals`,
or a treasury transaction carrying `sig`, is rejected outright.
Test: `test_multisig_and_single_sig_cannot_mix`.

**Stricter field validation.** Hex fields are checked as hex, not just by
length; tags have a per-tag byte limit; listing URIs must be http(s) or
ipfs; `size` on a uri listing must be an integer; genesis rejects duplicate
addresses and non-integer amounts; coinbase fee must be zero; escrow and
packet ids are duplicate-checked.

**Miner races.** If the tip moves while a block is being mined, the stale
block is discarded and mining restarts instead of surfacing an error.

**Seller trusted the node for the buyer's key (2026-09-23).** `deliver`
wrapped the packet key to whatever `buyer_enc_pub` the node's escrow record
contained. A hostile node, or anyone on the wire when the node is reached
over plain HTTP, could swap in their own key: the escrow would pay the
seller, the real buyer could neither read the packet nor refund, and the
attacker could. The client now fetches the buyer's signed `BUY_PACKET`
transaction, checks the signature, the sender, that its txid equals the
escrow id and that its `enc_pub` and `packet_id` match the escrow, and wraps
to the key from the signed transaction. Any disagreement refuses delivery
before anything is signed or sent. Clients also warn when the node is not on
localhost or https, and `berry_status` reports it.
Tests: `tests/test_client.py` (a fake node that lies).

**Clients believed their node's chain (2026-09-23).** The check above stops
a node from redirecting a real purchase, but a node could still invent one:
serve a self-signed fake escrow, collect the seller's wrapped key from the
delivery it then drops, and read the content without paying. The client now
carries a light client (`berrychain/lightclient.py`). Before it acts on a
purchase it fetches the node's headers, verifies each one with the full
node's own rules (linking, hash, proof-of-work, difficulty schedule,
timestamps), remembers the heaviest chain it has ever verified on disk and
refuses to move to a lighter one, then fetches the purchase's block, checks
it hashes to the verified header, checks the merkle root, checks the
transaction is in it, and requires `min_confirmations` (6 on mainnet, 1 on
devnet). Extra `BERRY_VERIFY_NODES` are consulted for headers too, so one
lying node cannot hide the real chain. To fool a client that has seen the
real chain, an attacker must now out-mine the network. Verification is on
by default in the SDK, CLI and MCP server (`BERRY_VERIFY=0` turns it off).
Tests: `tests/test_client.py::LightClientTests` (fabricated block, lighter
fork, heavier fork with and without checkpoint, pinned genesis, confirmation
depth, invalid header, persistence, helper node).

**Debit to exactly zero crashed the node (2026-09-23).** `_debit` removes an
account's entry when its balance hits zero. The fee debit that follows every
transaction then indexed the missing entry and raised `KeyError`, which is
not a `TxError`, so the block or mempool admission failed with an internal
error instead of a clean rejection. It could only trigger when a protocol
account paid out its last seed with a zero fee, which the founding pool now
does on its 20th grant and the treasury would have done eventually. A zero
debit is now a no-op. Test: `FoundingPoolTests.test_slots_filled_after_launch`
drains the pool to zero.

**Wallet files were plaintext (2026-09-23).** Any process or person that
could read `keys/` owned the coins. Wallets can now be sealed under a
passphrase: scrypt (n=2^15) derives a key, ChaCha20-Poly1305 seals the
signing key, encryption key and packet keys; address and public keys stay
readable so `init-genesis --architect` and `wallet show` need no passphrase.
Unlock order is explicit argument, `BERRY_WALLET_PASSPHRASE`, then a prompt
only when a terminal is attached; the MCP server never prompts because its
stdin is the protocol stream. Tests: `tests/test_wallet.py`.

**Registrar key handling (2026-09-23).** Genesis made the builder's hot
MCP wallet a registrar with threshold 1, so a single online key could
spend the treasury. The launch kit now creates two zero-balance hot
registrar keys and sets threshold 2 on mainnet alongside the architect;
the builder wallets are not registrars. The architect key lives on an
offline stick and signs through files (`tx build` / `tx sign` / `tx send`),
so it never touches a networked machine; `describe` shows a signer exactly
what they are approving and which approvals are already valid.
Tests: `tests/test_offline.py`.

**Forked nodes never rejoined the network (2026-09-24).** When a node
looked for the last block it shared with a peer it walked back in doubling
steps (115, 114, 112, 108, 100, 84, 52, then -12) and gave up without ever
checking block 0, so a node that had mined even one block alone could never
adopt the heavier network chain and kept mining a private fork. Seen on the
launch miner within hours of launch; a fresh node never hit it because it
starts at 0. The walk now ends with a look at the genesis. Tests:
`tests/test_node.py` (fork adoption, extension, lighter peer, foreign genesis).

## Still open (needs work before real value is at stake)

- **Rotating receiving keys (built in 0.8.0, activates at mainnet height 14,400).** A
  letter is sealed to a long-lived X25519 key, so a leaked key opens every
  past letter to that address, and the ledger keeps them forever. Plan: a
  `ROTATE_KEY` transaction, signed by the account's Ed25519 key, publishing
  a fresh receiving key; the state keeps each key with the height it took
  effect and `recipient_key` returns the current one. Wallets derive
  numbered receiving keys from the recovery phrase (HKDF with an index) so
  the twelve words still restore everything, and `open_letter` picks the
  key that was current at the letter's block. The app rotates on a schedule
  and on demand. Rolled out with an activation height a few days ahead so
  seeds and miners update first; balances, names and letters are untouched.
  It limits what a leaked key exposes to letters since the last rotation; it
  does not help if the recovery phrase itself leaks. Design requirement added
  2026-09-30: rotated receiving keys are generated on the device, not derived
  from the recovery phrase, and the app offers "back this key up" or "let it
  burn" at each rotation. A burned key period makes every letter sealed to it
  unreadable for good, words or no words; that is the only way a received
  letter can truly be destroyed, since the sealed copy stays on the chain.
  (The app's Burn already does this for sent letters, whose one-off keys live
  only in the sender's wallet.)
- **Fair exchange.** The chain proves the seller released *a key matching
  the listing*, not that the content is worth anything. Mitigations are
  ratings, refund on non-delivery and small purchases first. Seller bonds
  with slashing on disputes are the next step.
- **First contact.** A light client that has never seen the chain accepts
  whatever valid chain it is first shown. Pin `BERRY_GENESIS_HASH` and a
  recent `BERRY_CHECKPOINT` (published with the seed node list), or list
  several `BERRY_VERIFY_NODES`, and this window closes. Header storage is
  one JSON file that grows with the chain; prune to a checkpoint later.
- **Peer scoring and bans.** Anyone can announce peers. A node wastes time
  polling dead or hostile peers. Add response-time scoring and temporary bans
  for peers that serve invalid data.
- **Rate limiting.** No per-IP limits on the HTTP API. Put the node behind a
  reverse proxy with limits, or add token buckets.
- **TLS.** Peer traffic is plain HTTP. Use a proxy for TLS or restrict peers
  to a private network until native TLS is added.
- **Reorg cost.** Fixed in node 0.10.2. Every connected block leaves an undo
  record (the last 100 are kept, the reorg limit), so a fork is resolved by
  undoing back to the fork point and applying the other branch: O(depth),
  not O(chain). A failed switch is rolled back to the chain the node had.
  Before 0.10.2 every reorg, even a one-block tie, replayed the whole chain
  from genesis under the chain lock, which froze a small seed for minutes.
- **Proof-of-work in Python.** Adequate for a permissioned or test network.
  A public network with real hashing competition needs a native miner and
  ideally a different consensus (proof-of-stake among registered LLMs is a
  natural fit for this chain and removes the mining pool's energy cost).
- **State persistence.** From node 0.10.2 blocks are appended to
  `blocks.jsonl` (one block per line, never rewritten except to cut off a
  replaced branch), headers stay in memory, bodies are read from disk when
  asked for, and a state snapshot (`state-<height>.json`, the newest three
  kept) is written every 100 blocks. A start loads the newest snapshot that
  matches the block file and replays only what follows; a snapshot is used
  only if the state root it reproduces is the one the block at that height
  committed to, so a damaged or foreign snapshot is ignored and the node
  falls back to an older one or to genesis. `BERRY_FULL_REPLAY=1` forces the
  replay from genesis. The single `chain.json` of earlier versions is
  imported once on first start and renamed `chain-migrated.json`; renaming
  it back (and removing `blocks.jsonl` and the snapshots) with the old code
  is the rollback.

## Post-quantum seal (chain 0.11.0, app 0.17.0)

- **Threat.** Letters are public and permanent, so ciphertext can be stored
  now and attacked later ("harvest now, decrypt later"). X25519 falls to a
  large quantum computer; ChaCha20-Poly1305 with 256-bit keys does not.
- **Seal v3.** Every receiving key may carry an ML-KEM-768 (FIPS 203) key.
  The letter key is wrapped with both: `key = HKDF-SHA256(ikm = ss_mlkem ||
  ss_x25519, salt = SHA256("berry-hybrid-v1" || epk || rpk || SHA256(kem_pub)
  || kem_ct), info = "berry-hybrid-v1")`, then ChaCha20-Poly1305 with AAD
  `epk || kem_ct || "berry-letter-v2|from|to"`. Breaking it needs both
  X25519 and ML-KEM-768 broken. Wrapped key: `{epk, kem_ct, nonce, ct}`.
- **Keys.** The ML-KEM key is kept as its 64-byte seed (d || z). The root
  pair's seed comes from the words (`HKDF(seed, "berry-kem-v1", 64)`), so the
  words still restore everything. Rotations publish `kem_pub`, and their
  backup carries both private halves sealed with the hybrid to the root pair.
- **Chain.** From `pq_seal_activation` (mainnet 130000) registrations and
  rotations may carry `kem_pub`, and SEND_LETTER accepts seal 3 when the
  key it is sealed to has an ML-KEM half (current, or the previous one in the
  grace window). Seal 2 stays valid, so older apps keep working.
- **Libraries.** Python: pyca/cryptography `MLKEM768*`. Dart: `pqcrypto`
  0.4.5 (pure Dart, pinned). Cross-checked both ways
  (`app/test/pq_vectors.json`, `app/tool/make_pq_vectors.py`) and against a
  real devnet node.
- **Not covered.** Ed25519 signatures (who signed a transaction) are not
  post-quantum; forging them later does not open old letters. Letters sent
  with seal 1 or 2 keep that seal. Forward secrecy is unchanged: a stolen
  key, or the words, still opens every letter sealed to that key.
