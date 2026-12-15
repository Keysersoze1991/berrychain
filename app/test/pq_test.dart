import 'dart:convert';
import 'dart:io';

import 'package:berrychain_app/core/bottle.dart';
import 'package:berrychain_app/core/crypto.dart';
import 'package:berrychain_app/core/mnemonic.dart';
import 'package:berrychain_app/core/wallet.dart';
import 'package:flutter_test/flutter_test.dart';

/// Seal v3 (X25519 + ML-KEM-768 hybrid). Every value in pq_vectors.json was
/// produced by the reference Python implementation (app/tool/make_pq_vectors.py):
/// if the phone disagrees, letters sealed on a PC would not open on the phone.
void main() {
  final v = jsonDecode(File('test/pq_vectors.json').readAsStringSync()) as Map<String, dynamic>;

  test('ML-KEM-768 public key from a seed matches the reference', () {
    expect(kemPublicFromSeed(v['kem_seed'] as String), v['kem_pub']);
    expect(isValidKemPub(v['kem_pub'] as String), isTrue);
  });

  test('the words derive the same root ML-KEM key as the reference', () async {
    final seed = await kemSeedFromPhrase(v['zero_phrase'] as String);
    expect(seed, v['zero_kem_seed']);
    expect(kemPublicFromSeed(seed), v['zero_kem_pub']);
  });

  test('a hybrid wrap made by the reference opens on the phone', () async {
    final key = await unwrapHybrid(v['x_priv'] as String, v['kem_seed'] as String, Map<String, dynamic>.from(v['wrap'] as Map),
        aad: fromHex(v['aad_hex'] as String));
    expect(toHex(key), v['key_hex']);
    final secret = await unwrapHybrid(v['x_priv'] as String, v['kem_seed'] as String, Map<String, dynamic>.from(v['backup'] as Map));
    expect(toHex(secret), v['backup_secret_hex']);
  });

  test('the wrong associated data, or a tampered KEM ciphertext, does not open', () async {
    final wrap = Map<String, dynamic>.from(v['wrap'] as Map);
    expect(() => unwrapHybrid(v['x_priv'] as String, v['kem_seed'] as String, wrap, aad: utf8.encode('other')), throwsA(anything));
    final ct = fromHex(wrap['kem_ct'] as String)..[0] ^= 1;
    expect(() => unwrapHybrid(v['x_priv'] as String, v['kem_seed'] as String, {...wrap, 'kem_ct': toHex(ct)}, aad: fromHex(v['aad_hex'] as String)),
        throwsA(anything));
  });

  test('a phone-made hybrid wrap round-trips, and needs both halves', () async {
    final (xPriv, xPub) = await newEncryptionKeypair();
    final seed = newKemSeed();
    final blob = await wrapHybrid(xPub, kemPublicFromSeed(seed), utf8.encode('both halves'), aad: [1, 2, 3]);
    expect(fromHex(blob['kem_ct']!).length, kemCtBytes);
    expect(utf8.decode(await unwrapHybrid(xPriv, seed, blob, aad: [1, 2, 3])), 'both halves');
    final (otherX, _) = await newEncryptionKeypair();
    expect(() => unwrapHybrid(otherX, seed, blob, aad: [1, 2, 3]), throwsA(anything));
    expect(() => unwrapHybrid(xPriv, newKemSeed(), blob, aad: [1, 2, 3]), throwsA(anything));
    // the reference opens it too: written out for test/pq_cross.py
    File('build/pq_cross.json')
      ..createSync(recursive: true)
      ..writeAsStringSync(jsonEncode({'x_priv': xPriv, 'kem_seed': seed, 'blob': blob, 'aad_hex': toHex([1, 2, 3])}));
  });

  test('a wallet from the words carries the reference root ML-KEM key, and keeps its keys through a sealed save', () async {
    final w = await Wallet.fromPhrase(v['zero_phrase'] as String);
    expect(w.kemRootSeed, v['zero_kem_seed']);
    expect(w.rootKemPub, v['zero_kem_pub']);
    expect(w.kemPub, v['zero_kem_pub']);                       // a fresh wallet receives on its root pair
    final (priv, pub) = await newEncryptionKeypair();
    final seed = newKemSeed();
    w.addKey(priv, pub, kemSeed: seed);
    w.passphrase = 'correct horse';
    final back = await Wallet.fromJson(await w.toJson(), passphrase: 'correct horse');
    expect(back.kemFor(pub), seed);
    expect(back.kemPub, kemPublicFromSeed(seed));
    expect(back.kemRootSeed, w.kemRootSeed);
    expect(back.burnKey(v['x_pub'] as String), isFalse);
  });

  test('a bottle to a post-quantum key is sealed v3 and opens with both halves', () async {
    final sender = await Wallet.create();
    final to = await Wallet.create();
    final (note, key) = await Bottle.seal(from: sender.address, signPriv: sender.signPriv, signPub: sender.signPub, senderName: 's',
        to: to.address, toEncPub: to.encPub, toKemPub: to.kemPub, subject: 'hi', body: 'carried by hand');
    expect(note['seal'], 3);
    expect(await Bottle.verify(note), isTrue);
    final o = await Bottle.open(note, recipientEncPriv: to.encPriv, recipientKemSeed: to.kemFor(to.encPub));
    expect(o.body, 'carried by hand');
    expect(() => Bottle.open(note, recipientEncPriv: to.encPriv), throwsA(anything));
    expect((await Bottle.open(note, packetKey: key)).body, 'carried by hand');
  });
}
