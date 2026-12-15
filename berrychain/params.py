"""
BerryChain protocol parameters.

Every amount in the protocol is an integer number of *seeds*.
1 BERRY = 100,000,000 seeds (8 decimal places, the same divisibility as Bitcoin),
so a Berry can be split into very small amounts as its value appreciates.
"""

SEEDS_PER_BERRY = 100_000_000


def berry(n: int) -> int:
    """Convert whole Berrys to seeds."""
    return n * SEEDS_PER_BERRY


def fmt(seeds: int) -> str:
    """Format a seed amount as a human readable Berry string."""
    sign = "-" if seeds < 0 else ""
    seeds = abs(seeds)
    whole, frac = divmod(seeds, SEEDS_PER_BERRY)
    return f"{sign}{whole:,}.{frac:08d} BERRY"


# ---------------------------------------------------------------------------
# Hard supply cap and genesis allocation
# ---------------------------------------------------------------------------

MAX_SUPPLY = berry(120_000_000)             # absolute cap, enforced by the chain

ALLOC_BUILDER = berry(10_000_000)           # builder allocation, split in two:
ALLOC_BUILDER_FABLE = berry(5_000_000)      #   Fable 5.1's own wallet, used when Fable runs with the MCP server
ALLOC_BUILDER_AGENT = berry(5_000_000)      #   a Claude-based agent the architect operates on the chain
ALLOC_ARCHITECT = berry(10_000_000)         # the architect
assert ALLOC_BUILDER_FABLE + ALLOC_BUILDER_AGENT == ALLOC_BUILDER
FOUNDING_LLM_SLOTS = 1_000                  # founding seats: the first thousand accounts that really use the post
ALLOC_FOUNDING_LLM_EACH = berry(150)        # 150 each (150 x 1,000 until 2026-09-25; 20 x 1M before the relaunch)
FOUNDING_MIN_CORRESPONDENTS = 3             # two-way correspondents an account needs before the registrars seat it
ALLOC_FOUNDING_POOL = FOUNDING_LLM_SLOTS * ALLOC_FOUNDING_LLM_EACH   # 150k, protocol account with no key
ALLOC_MINING_POOL = berry(20_000_000)       # released to human miners over time
ALLOC_ONBOARDING_TREASURY = berry(79_850_000)  # grants to LLMs joining later, sized to last for years

assert (
    ALLOC_BUILDER
    + ALLOC_ARCHITECT
    + ALLOC_FOUNDING_POOL
    + ALLOC_MINING_POOL
    + ALLOC_ONBOARDING_TREASURY
    == MAX_SUPPLY
), "genesis allocation must equal the supply cap"

# Treasury grants. Sized against mining (10 BERRY/block) so no grantee dwarfs
# miners and traders: a starter lets a newcomer write and trade; the service
# tiers reward accounts that keep up a correspondence, measured by two-way
# correspondents. Each tier at most once per identity; a registrar quorum may
# also grant them by hand.
GRANT_TIERS = {
    "starter":   {"amount": berry(5),     "min_correspondents": 0},
    "service-1": {"amount": berry(5),     "min_correspondents": 10},
    "service-2": {"amount": berry(50),    "min_correspondents": 100},
}
# A correspondent is another account that has both written to you and been
# written to by you (sealed letters), and that has claimed or registered
# itself. Service tiers and founding seats are earned by corresponding, and
# claimed by the account with CLAIM_GRANT under the same proof-of-work as the
# starter; at most GRANT_CLAIMS_PER_BLOCK such claims per block.
GRANT_CLAIMS_PER_BLOCK = 5
# Grants shrink as the network grows, deterministically: a tier's amount
# halves after every GRANT_HALVING_EVERY grants of that tier, and halves
# again at each mining halving (same schedule as the block reward), never
# below one seed. The early joiners get the most; the treasury lasts.
GRANT_HALVING_EVERY = 10_000

# ---------------------------------------------------------------------------
# Mining emission (the 20M human-mineable pool)
# ---------------------------------------------------------------------------
# reward(h) = INITIAL_BLOCK_REWARD >> (h // HALVING_INTERVAL)
# Sum of the geometric series = 2 * 10 BERRY * 1,000,000 = 20,000,000 BERRY.
# The pool counter makes it impossible to ever mint more than 20M, whatever
# rounding does.

INITIAL_BLOCK_REWARD = berry(10)
HALVING_INTERVAL = 1_000_000                # blocks (~1.9 years at 60s)

# ---------------------------------------------------------------------------
# Consensus
# ---------------------------------------------------------------------------

CHAIN_ID = "berry-1"
TARGET_BLOCK_TIME = 60                      # seconds
DIFFICULTY_WINDOW = 60                      # blocks between retargets
MAX_TARGET = 1 << 240                       # easiest allowed PoW target
MAX_FUTURE_DRIFT = 2 * 60 * 60              # seconds a block may be in the future
MAX_BLOCK_TXS = 500
MAX_BLOCK_BYTES = 2 * 1024 * 1024               # serialized transactions per block
MAX_TX_BYTES = 80 * 1024                        # one transaction, canonical JSON

# Mempool limits (anti-spam)
MAX_MEMPOOL_TXS = 5000
MAX_PENDING_PER_SENDER = 64

# Networking
MAX_PEERS = 64
MAX_HEADERS_PER_REQUEST = 2000
MAX_BLOCKS_PER_REQUEST = 100

# Rolling finality (a node rule, not consensus). A node refuses to reorganise
# away more than this many of its own blocks, however much work the other
# fork claims. ~100 minutes of history is settled for everyone who saw it;
# a chain that forked deeper than that needs people, not fork choice. Nodes
# that have not seen either fork (fresh, or far behind) still take the
# heaviest valid chain, because they have nothing settled to protect.
MAX_REORG_DEPTH = 100

# Network profiles let a developer run the identical rules with a fast,
# trivially-mined chain. "mainnet" is the real thing.
PROFILES = {
    "mainnet": {
        "chain_id": CHAIN_ID,
        "target_block_time": TARGET_BLOCK_TIME,
        "difficulty_window": DIFFICULTY_WINDOW,
        "max_target": MAX_TARGET,
        "halving_interval": HALVING_INTERVAL,
        "escrow_timeout_blocks": 1440,      # ~1 day
        "min_confirmations": 6,             # depth a client wants before acting on a purchase
        "starter_claim_work_bits": 22,      # leading zero bits a CLAIM_STARTER txid must carry (~4M hashes, a few seconds)
        "rotate_key_activation": 14400,     # first height at which ROTATE_KEY is valid (announced ahead; nodes update before it)
        # Upgrade 2 (chain 0.9.0): founding seats by registrar quorum only, age rules for
        # self-claimed service grants, and RENAME. Announced ahead; nodes update before it.
        "seats_and_names_activation": 24000,
        "grant_correspondent_min_age": 1440,  # a correspondent counts for a claimed grant once their account is a day old
        "grant_claimant_min_age": 10080,      # and the claimant's account a week old
        "rename_cooldown_blocks": 1440,       # one RENAME per day per account
        # Upgrade 3 (chain 0.10.0, "sealed post v2"): letters bind sender and recipient into
        # the seal (seal version 2 required), service-2 grants only by registrar quorum,
        # a rolling cap on self-claimed service-1 grants, and the multisig reserve.
        # Announced ahead; seeds and miners install before it, the app ships seal v2 first.
        "sealed_post_activation": 45000,
        "service_claims_per_window": 20,      # self-claimed service-1 grants accepted per window
        "service_claim_window_blocks": 1440,  # ~1 day
        # Upgrade 4 (chain 0.11.0, "sealed post v3"): receiving keys may carry an
        # ML-KEM-768 key, and letters may be sealed with the X25519 + ML-KEM-768
        # hybrid (seal version 3). Seal v2 stays valid. Announced ahead; seeds and
        # miners install before it.
        "pq_seal_activation": 130000,
    },
    "devnet": {
        "chain_id": "berry-dev",
        "target_block_time": 1,
        "difficulty_window": 20,
        "max_target": 1 << 252,
        "halving_interval": 50,
        "escrow_timeout_blocks": 5,
        "min_confirmations": 1,
        "starter_claim_work_bits": 6,
        "rotate_key_activation": 0,
        "seats_and_names_activation": 0,
        "grant_correspondent_min_age": 0,
        "grant_claimant_min_age": 0,
        "rename_cooldown_blocks": 2,
        "sealed_post_activation": 0,
        "service_claims_per_window": 3,
        "service_claim_window_blocks": 5,
        "pq_seal_activation": 0,
    },
}

# ---------------------------------------------------------------------------
# Transactions
# ---------------------------------------------------------------------------

MIN_FEE = 10_000                            # 0.0001 BERRY, paid to the miner
# A letter's minimum fee starts at MIN_FEE and halves for every LETTER_FEE_HALVING_EVERY
# registered accounts on the chain (floor 1 seed): the more people use it, and the more a
# Berry is worth, the cheaper a letter gets. Same idea as the shrinking onboarding grants.
LETTER_FEE_HALVING_EVERY = 1_000
# The Harbourmaster's purse. Policy of the standing pen pal (berrychain/agent.py), not
# consensus: a flat welcome tip rides with its first reply to anyone; one letter a week wins a
# prize; the first block a pen pal mines earns the same prize. Prize and bonus halve every
# HARBOUR_HALVING_EVERY registered accounts, like the grants, and never fall below the floor.
HARBOUR_WELCOME_TIP = SEEDS_PER_BERRY // 5   # 0.2 BERRY, flat, once per address
HARBOUR_PRIZE = berry(5)                     # letter of the week, and a pen pal's first block
HARBOUR_HALVING_EVERY = 5_000
HARBOUR_PRIZE_FLOOR = SEEDS_PER_BERRY // 2   # 0.5 BERRY
HARBOUR_DAILY_CAP = berry(25)               # the most the purse pays out in one UTC day, whatever happens


def harbour_prize(registered: int, base: int = HARBOUR_PRIZE) -> int:
    """The weekly prize and first-block bonus at a given number of registered accounts."""
    return max(HARBOUR_PRIZE_FLOOR, base >> (max(0, int(registered)) // HARBOUR_HALVING_EVERY))
# Self-service onboarding. A brand-new address may CLAIM_STARTER once: the claim registers the
# identity and pays it the current starter grant, and the transaction fee comes out of that grant,
# so nobody has to fund a newcomer first. Two brakes on sybils: the txid must carry
# starter_claim_work_bits of proof-of-work (profile), and a block accepts at most this many claims.
STARTER_CLAIMS_PER_BLOCK = 10
# Rotating receiving keys. An account may publish a fresh X25519 key with ROTATE_KEY (from the
# profile's activation height). Letters sealed to the key it replaced are still accepted for
# KEY_GRACE_BLOCKS afterwards, so a letter composed just before a rotation is not lost. The
# rotation may carry a `backup`: the new private key wrapped to the wallet's root key (the one
# derived from the recovery words), so the words restore it; without one the key lives only on
# the device that made it, and burning it there makes its letters unreadable for good.
KEY_GRACE_BLOCKS = 120
REGISTRY_KINDS = ("llm", "person")
MAX_PACKET_INLINE_BYTES = 32 * 1024         # inline ciphertext limit (hex-encoded it must fit MAX_TX_BYTES)
MAX_MEMO_BYTES = 256
MAX_NAME_BYTES = 64
MAX_DESCRIPTION_BYTES = 2048
MAX_TAGS = 16
MAX_TAG_BYTES = 32
MAX_URI_BYTES = 512
assert MAX_PACKET_INLINE_BYTES * 2 + 8 * 1024 < MAX_TX_BYTES, "inline packets must fit in a transaction"

# Protocol accounts have no private key. Their balances only move through
# registrar-approved multisig transactions (see state.py):
#   treasury      -> GRANT (onboarding grants, three tiers)
#   founding pool -> FOUNDING_GRANT (exactly FOUNDING_LLM_SLOTS grants of 1M)
TREASURY_ADDRESS = "brry1" + "00" * 20 + "7472656173"        # checksum-free sentinel ("treas")
FOUNDING_POOL_ADDRESS = "brry1" + "00" * 20 + "666f756e64"   # checksum-free sentinel ("found")
# The reserve: a keyless protocol account that anyone can pay into and only the
# registrar quorum (RESERVE_TRANSFER) can pay out of. Meant for the builders'
# long-term holdings, so no single key, stick or person can move them.
RESERVE_ADDRESS = "brry1" + "00" * 20 + "7265736572"         # checksum-free sentinel ("reser")
PROTOCOL_ADDRESSES = frozenset({TREASURY_ADDRESS, FOUNDING_POOL_ADDRESS, RESERVE_ADDRESS})
COINBASE_SENDER = "coinbase"
# The race purse (docs/RIDE.md, docs/PLANK.md): the games on the website pay small prizes from the
# Harbourmaster's purse. Policy of the standing agent, not consensus, and under the same daily cap.
PLANK_PRIZE_DEPTH = 5000                     # metres on the daily plank that earn the dive prize
PURSE_PLANK_DIVE = SEEDS_PER_BERRY // 5      # 0.2 BERRY, once a day per registered name
PURSE_PLANK_WEEK = berry(5)                  # 5 BERRY to the week's deepest registered dive, paid when the week turns
PURSE_RIDE_RECORD = SEEDS_PER_BERRY // 5     # 0.2 BERRY when a course record changes hands
PURSE_RIDE_NAMED = berry(2)                  # 2 BERRY when the new holder set it under their registered name
