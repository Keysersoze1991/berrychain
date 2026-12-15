"""Chain 0.11.0, "sealed post v3": receiving keys may carry an ML-KEM-768
(FIPS 203) key beside their X25519 key, and letters may be sealed with the
X25519 + ML-KEM-768 hybrid, so a letter kept on the public chain today cannot
be opened later by a quantum computer that breaks elliptic curves. Seal v2
stays valid for older apps. Devnet activates it at height 0; tests that need
the old rules push the activation out of reach."""

import hashlib
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from cryptography.exceptions import InvalidTag  # noqa: E402

from berrychain import crypto, params, tx as T  # noqa: E402
from berrychain.client import compose_letter, open_letter  # noqa: E402
from berrychain.mnemonic import kem_seed_from_phrase, new_phrase  # noqa: E402
from berrychain.node import key_history  # noqa: E402
from berrychain.state import TxError  # noqa: E402
from berrychain.wallet import Wallet  # noqa: E402
from test_chain import Harness  # noqa: E402
from test_client import FakeNode  # noqa: E402


class HybridWrapTests(unittest.TestCase):
    """The primitive on its own."""

    def setUp(self):
        self.x_priv, self.x_pub = crypto.generate_encryption_keypair()
        self.kem_seed = crypto.new_kem_seed()
        self.kem_pub = crypto.kem_public_from_seed(self.kem_seed)

    def test_round_trip_and_sizes(self):
        blob = crypto.wrap_hybrid(self.x_pub, self.kem_pub, b"k" * 32, b"aad")
        self.assertEqual(set(blob), {"epk", "kem_ct", "nonce", "ct"})
        self.assertEqual(len(bytes.fromhex(blob["kem_ct"])), crypto.KEM_CT_BYTES)
        self.assertEqual(len(bytes.fromhex(self.kem_pub)), crypto.KEM_PUB_BYTES)
        self.assertEqual(crypto.unwrap_hybrid(self.x_priv, self.kem_seed, blob, b"aad"), b"k" * 32)

    def test_every_part_is_bound_in(self):
        blob = crypto.wrap_hybrid(self.x_pub, self.kem_pub, b"k" * 32, b"aad")
        with self.assertRaises(InvalidTag):
            crypto.unwrap_hybrid(self.x_priv, self.kem_seed, blob, b"other aad")
        for field in ("epk", "kem_ct", "nonce", "ct"):
            raw = bytearray(bytes.fromhex(blob[field]))
            raw[0] ^= 1
            with self.assertRaises(Exception, msg=field):
                crypto.unwrap_hybrid(self.x_priv, self.kem_seed, dict(blob, **{field: raw.hex()}), b"aad")

    def test_both_halves_are_needed(self):
        blob = crypto.wrap_hybrid(self.x_pub, self.kem_pub, b"secret", b"")
        other_x, _ = crypto.generate_encryption_keypair()
        with self.assertRaises(InvalidTag):       # right ML-KEM key, wrong X25519 key
            crypto.unwrap_hybrid(other_x, self.kem_seed, blob)
        with self.assertRaises(InvalidTag):       # right X25519 key, wrong ML-KEM key
            crypto.unwrap_hybrid(self.x_priv, crypto.new_kem_seed(), blob)

    def test_kem_pub_check(self):
        self.assertTrue(crypto.is_valid_kem_pub(self.kem_pub))
        self.assertFalse(crypto.is_valid_kem_pub(self.kem_pub[:-2]))
        self.assertFalse(crypto.is_valid_kem_pub("zz" * crypto.KEM_PUB_BYTES))
        self.assertFalse(crypto.is_valid_kem_pub(None))

    def test_words_derive_the_root_kem_key(self):
        phrase = new_phrase()
        w1, w2 = Wallet.create(phrase=phrase), Wallet.create(phrase=phrase)
        self.assertEqual(w1.kem_root_seed, kem_seed_from_phrase(phrase))
        self.assertEqual(w1.root_kem_pub, w2.root_kem_pub)
        self.assertEqual(w1.kem_pub, w1.root_kem_pub)          # a fresh wallet receives on its root pair
        self.assertNotEqual(Wallet.create(phrase="new").root_kem_pub, w1.root_kem_pub)

    def test_a_wallet_keeps_its_kem_keys_through_a_sealed_save(self):
        with tempfile.TemporaryDirectory() as d:
            w = Wallet.create("x", passphrase="correct horse")          # no words: a random root KEM seed
            w.save(os.path.join(d, "w.json"))
            back = Wallet.load(os.path.join(d, "w.json"), passphrase="correct horse")
            self.assertEqual(back.kem_root_seed, w.kem_root_seed)
            self.assertEqual(back.kem_pub, w.kem_pub)


class PqChainTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness(founders=3)
        self.alice, self.bob, self.carol = self.h.founders     # genesis founders: classic keys only
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.node = FakeNode(self.h.chain, headers_path=os.path.join(self.tmp.name, "h.json"))

    def newcomer(self, name, phrase=None):
        w = Wallet.create(name, phrase=phrase or "new")
        self.node.claim_starter(w, name)
        self.h.mine()
        return w

    def test_registration_publishes_the_kem_key_and_letters_seal_v3(self):
        dana, eli = self.newcomer("dana"), self.newcomer("eli")
        st = self.h.chain.state
        self.assertEqual(st.llms[dana.address]["kem_pub"], dana.kem_pub)
        lid = self.node.send_letter(dana, eli.address, compose_letter("Beyond the reach of tomorrow's machines.", sender_name="dana"))
        self.assertEqual(self.node.submitted[-1]["payload"]["seal"], 3)
        self.assertIn("kem_ct", self.node.submitted[-1]["payload"]["wrapped_key"])
        self.h.mine()
        self.assertEqual(st.letters[lid]["seal"], 3)
        self.assertEqual(open_letter(self.node.read_letter(eli, lid))["body"], "Beyond the reach of tomorrow's machines.")
        self.assertEqual(open_letter(self.node.read_letter(dana, lid))["body"], "Beyond the reach of tomorrow's machines.")

    def test_a_classic_recipient_still_gets_seal_v2(self):
        dana = self.newcomer("dana")
        lid = self.node.send_letter(dana, self.bob.address, compose_letter("hello"))
        self.assertEqual(self.node.submitted[-1]["payload"]["seal"], 2)
        self.h.mine()
        self.assertEqual(open_letter(self.node.read_letter(self.bob, lid))["body"], "hello")

    def test_chain_refuses_seal_v3_to_a_key_without_ml_kem(self):
        key = crypto.new_packet_key()
        aad = crypto.letter_aad(self.alice.address, self.bob.address)
        ct = crypto.encrypt_packet(key, b"x", aad)
        fake_kem = crypto.kem_public_from_seed(crypto.new_kem_seed())
        p = {"to": self.bob.address, "enc_pub": self.bob.enc_pub, "ciphertext": ct.hex(),
             "ciphertext_hash": hashlib.sha256(ct).hexdigest(), "seal": 3,
             "wrapped_key": crypto.wrap_hybrid(self.bob.enc_pub, fake_kem, key, aad)}
        with self.assertRaises(TxError) as cm:
            self.h.send(self.alice, T.SEND_LETTER, p, fee=self.h.chain.state.letter_fee())
        self.assertIn("ML-KEM", str(cm.exception))

    def test_chain_checks_the_shape_of_a_v3_wrap(self):
        dana, eli = self.newcomer("dana"), self.newcomer("eli")
        self.node.send_letter(dana, eli.address, compose_letter("x"))
        good = dict(self.node.submitted[-1]["payload"])
        st, cid, h = self.h.chain.state, self.h.chain.profile["chain_id"], self.h.chain.height + 1

        def tx_with(wk):
            tx = T.build(T.SEND_LETTER, dana.address, st.nonce(dana.address), st.letter_fee(), dict(good, wrapped_key=wk), cid)
            return dana.sign(tx)

        st.copy().apply_tx(tx_with(good["wrapped_key"]), h)                               # the real one is fine
        for bad in ({k: v for k, v in good["wrapped_key"].items() if k != "kem_ct"},       # v2 shape under seal 3
                    dict(good["wrapped_key"], kem_ct=good["wrapped_key"]["kem_ct"][:-2])):  # short KEM ciphertext
            with self.assertRaises(TxError) as cm:
                st.copy().apply_tx(tx_with(bad), h)
            self.assertIn("wrapped_key", str(cm.exception))

    def test_before_activation_kem_keys_and_v3_are_refused_and_the_client_seals_v2(self):
        self.h.chain.profile["pq_seal_activation"] = 10 ** 9
        dana = self.newcomer("dana")                          # registers without a KEM key
        self.assertNotIn("kem_pub", self.h.chain.state.llms[dana.address])
        payload = {"name": "eve", "kind": "person", "enc_pub": crypto.generate_encryption_keypair()[1],
                   "kem_pub": crypto.kem_public_from_seed(crypto.new_kem_seed())}
        with self.assertRaises(TxError):
            self.h.chain.state.copy().apply_tx(T.sign_tx(T.build(T.REGISTER_LLM, self.carol.address, 0, params.MIN_FEE, payload,
                                                                    self.h.chain.profile["chain_id"]), self.carol.sign_priv),
                                               self.h.chain.height + 1)
        lid = self.node.send_letter(self.alice, dana.address, compose_letter("old rules"))
        self.assertEqual(self.node.submitted[-1]["payload"]["seal"], 2)
        self.h.mine()
        self.assertEqual(open_letter(self.node.read_letter(dana, lid))["body"], "old rules")
        self.assertFalse(self.node.needs_pq_key(dana))

    def test_an_old_account_rotates_once_to_go_post_quantum_and_the_words_restore_it(self):
        phrase = new_phrase()
        self.h.chain.profile["pq_seal_activation"] = 10 ** 9
        fay = self.newcomer("fay", phrase=phrase)             # registered before the upgrade
        self.h.chain.profile["pq_seal_activation"] = 0         # the upgrade arrives
        self.assertTrue(self.node.needs_pq_key(fay))
        self.node.rotate_key(fay)
        self.h.mine()
        rec = self.h.chain.state.llms[fay.address]
        self.assertEqual(rec["kem_pub"], fay.kem_pub)
        self.assertFalse(self.node.needs_pq_key(fay))
        hist = key_history(rec)
        self.assertEqual(hist["current_kem_pub"], fay.kem_pub)
        self.assertTrue(crypto.is_hybrid_wrap(hist["keys"][-1]["backup"]))
        # any sender seals v3 to fay now, whatever keys the sender has
        lid = self.node.send_letter(self.alice, fay.address, compose_letter("after the turn"))
        self.assertEqual(self.node.submitted[-1]["payload"]["seal"], 3)
        dana = self.newcomer("dana")
        lid3 = self.node.send_letter(dana, fay.address, compose_letter("sealed for the long haul"))
        self.assertEqual(self.node.submitted[-1]["payload"]["seal"], 3)
        self.h.mine()
        # a phone lost: the words alone bring back both halves of the rotated key
        again = Wallet.create("fay", phrase=phrase)
        restored, missing = self.node.recover_keys(again)
        self.assertEqual((len(restored), missing), (1, []))
        self.assertEqual(again.kem_pub, fay.kem_pub)
        self.assertEqual(open_letter(self.node.read_letter(again, lid3))["body"], "sealed for the long haul")
        self.assertEqual(open_letter(self.node.read_letter(again, lid))["body"], "after the turn")

    def test_a_letter_sealed_to_the_previous_pair_inside_the_grace_window_opens(self):
        dana, eli = self.newcomer("dana"), self.newcomer("eli")
        old_x, old_kem = eli.enc_pub, eli.kem_pub
        key = crypto.new_packet_key()
        aad = crypto.letter_aad(dana.address, eli.address)
        ct = crypto.encrypt_packet(key, compose_letter("written before the turn"), aad)
        payload = {"to": eli.address, "enc_pub": old_x, "ciphertext": ct.hex(), "ciphertext_hash": hashlib.sha256(ct).hexdigest(),
                   "wrapped_key": crypto.wrap_hybrid(old_x, old_kem, key, aad), "amount": 0, "seal": 3}
        self.node.rotate_key(eli)
        self.h.mine()
        self.assertEqual(self.h.chain.state.llms[eli.address]["prev_kem_pub"], old_kem)
        lid = self.h.send(dana, T.SEND_LETTER, payload, fee=self.h.chain.state.letter_fee())
        self.h.mine()
        self.assertEqual(open_letter(self.node.read_letter(eli, lid))["body"], "written before the turn")

    def test_the_largest_v3_letter_fits_in_a_transaction(self):
        dana, eli = self.newcomer("dana"), self.newcomer("eli")
        body = "x" * (params.MAX_PACKET_INLINE_BYTES - 200)
        lid = self.node.send_letter(dana, eli.address, compose_letter(body))
        tx = self.node.submitted[-1]
        self.assertEqual(tx["payload"]["seal"], 3)
        self.assertLess(len(crypto.canonical_json(tx)), params.MAX_TX_BYTES)
        self.h.mine()
        self.assertIn(lid, self.h.chain.state.letters)


if __name__ == "__main__":
    unittest.main()
