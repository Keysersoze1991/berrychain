import 'dart:async';
import 'dart:convert';

import 'package:flutter/foundation.dart';
import 'package:workmanager/workmanager.dart';

import 'background.dart';
import 'core/store.dart';

import 'core/crypto.dart';
import 'core/letters.dart';
import 'core/parcels.dart';
import 'core/light.dart';
import 'core/node.dart';
import 'core/tx.dart';
import 'core/outbox.dart';
import 'core/bottle.dart';
import 'nearby.dart';
import 'core/units.dart';
import 'core/wallet.dart';
import 'push.dart';

/// Network constants for mainnet. The checkpoint and genesis are pinned so a
/// lying node cannot show this phone a different chain.
class Network {
  static const chainId = 'berry-1';
  static const genesisHash = '4ed5115c8e1bb4847c7d4bc8eeb6a2214c2906fc26849a4e5f5ac544b17c44fd';
  static const checkpointHeight = 94;
  static const checkpointHash = '000016e8e41005dc8b0bcc21f8d29a1c18a65712afac81e4c7871c6909324b8e';
  static const seeds = ['https://seed1.berrychain.link', 'https://seed2.berrychain.link'];
  static const harbourmaster = 'brry1eba16ee17764413d1c1aa73a5ba43521880b9e5f4dd010e2';
  /// The Harbourmaster's purse, as published on berrychain.link. The prize and bonus halve
  /// every 5,000 registered accounts (never below 0.5 BERRY); the welcome is flat.
  static const welcomeTipBerry = '0.2';
  static const prizeBerry = '5';
  static const site = 'https://berrychain.link';

  /// The note the share sheet sends to a friend.
  /// The "write to me" page for an address. The address sits after the #, so it
  /// never reaches the web server's logs.
  static String writeToLink(String address) => '$site/to/#$address';

  static String invite(String address, String name) {
    final who = name.isEmpty ? 'me' : '$name (that is me)';
    return 'Hi! I am using BerryChain to send sealed letters: private mail only the person I write to can open. '
        'Write to $who here: ${writeToLink(address)}\n\n'
        'Or get the app at $site and write to this address:\n\n$address\n\n'
        'Your first letter to the Harbourmaster earns a small welcome, and the best letter each week wins a prize.';
  }
}

class LetterItem {
  final Map<String, dynamic> meta;
  bool verified;
  LetterItem(this.meta, {this.verified = false});
  String get id => meta['id'] as String;
  String get from => meta['from'] as String;
  String get to => meta['to'] as String;
  /// A letter in transit (still in the seed's mempool) has no block yet; it
  /// sorts newest so it sits at the top until its block lands.
  static const pendingHeight = 1 << 40;
  bool get pending => meta['height'] == null;
  int get height => (meta['height'] as int?) ?? pendingHeight;
  int get amount => (meta['amount'] as int?) ?? 0;
  int get size => (meta['size'] as int?) ?? 0;
  int get seal => (meta['seal'] as int?) ?? 1;
  /// The receiving key this letter was sealed to.
  String? get encPub => meta['enc_pub'] as String?;
  /// A bottle: an off-chain note carried phone to phone, never on the chain.
  bool get bottle => meta['bottle'] == true;
  bool get delivered => meta['delivered'] == true;
  int get created => (meta['created'] as int?) ?? 0;
}

/// Someone this wallet has written to or heard from, or a well-known address.
class Contact {
  final String address;
  String name;      // the name they registered on the chain, if any
  String nickname;  // what you call them, kept on this phone only
  int letters;      // letters exchanged
  int lastHeight;
  bool manual;      // added by hand on the Contacts page (kept on this phone)
  Contact(this.address, {this.name = '', this.nickname = '', this.letters = 0, this.lastHeight = 0, this.manual = false});
  String get label {
    if (nickname.isNotEmpty) return nickname;
    if (address == Network.harbourmaster) return 'the Harbourmaster'; // his chain name is the genesis label
    return name.isNotEmpty ? name : address.substring(0, 12);
  }
}

/// A letter being written, kept on this phone until it is sent or discarded.
class Draft {
  final String id;
  String to, subject, body;
  String? replyTo, groupId, photoB64;
  int updated;
  Draft(this.id, {this.to = '', this.subject = '', this.body = '', this.replyTo, this.groupId, this.photoB64, this.updated = 0});
  Map<String, dynamic> toJson() => {'id': id, 'to': to, 'subject': subject, 'body': body, 'reply_to': replyTo, 'group_id': groupId, 'photo_b64': photoB64, 'updated': updated};
  static Draft fromJson(Map<String, dynamic> j) => Draft(j['id'] as String,
      to: (j['to'] as String?) ?? '', subject: (j['subject'] as String?) ?? '', body: (j['body'] as String?) ?? '',
      replyTo: j['reply_to'] as String?, groupId: j['group_id'] as String?, photoB64: j['photo_b64'] as String?, updated: (j['updated'] as int?) ?? 0);
  bool get isEmpty => to.isEmpty && subject.isEmpty && body.trim().isEmpty && photoB64 == null;
}

/// Everything exchanged with one friend or one crew.
class LetterFolder {
  final String key, title;
  final LetterGroup? crew;
  final String? address;
  final List<LetterItem> letters = [];
  int unread = 0;
  LetterFolder(this.key, this.title, {this.crew, this.address});
}

/// A grant the account can earn by corresponding, and where it stands.
class EarnedGrant {
  final String tier, title;
  final int need, amount;
  final bool taken;
  EarnedGrant(this.tier, this.title, this.need, this.amount, this.taken);
}

/// Everything the screens share: the unlocked wallet, the node connection,
/// the light client, and cached views of balance and letters.
class Session extends ChangeNotifier {
  Wallet? wallet;
  String? walletPath;
  bool hasWalletFile = false;

  /// An address the app was opened to write to (a "write to me" link: the web
  /// letterbox at /write/?to=ADDRESS). Taken once, after the wallet is open.
  String? _writeTo = _writeToFromUrl();
  static String? _writeToFromUrl() {
    if (!kIsWeb) return null;
    final a = Uri.base.queryParameters['to']?.trim().toLowerCase();
    return isValidAddress(a) ? a : null;
  }
  String? takeWriteTo() {
    final a = _writeTo;
    _writeTo = null;
    return a;
  }
  bool get hasWriteTo => _writeTo != null;
  List<String> nodeUrls = List.of(Network.seeds);
  bool backgroundChecks = true;
  bool instantNotices = false;   // iOS: the seed's push relay sends a push the moment a letter lands
  String? pushToken;
  String? pushError;
  bool _pushRegistered = false;
  late Node node;
  LightClient? light;

  int? balance;
  int? balanceOther; // the second seed's opinion, for the cross-check
  int? nodeHeight;
  int? starterAmount;
  int? letterFee;
  int correspondents = 0;
  Map<String, dynamic>? registry; // this address's registry record, if any
  Map<String, dynamic>? chainParams;
  List<LetterItem> _inboxAll = [];
  List<LetterItem> _sentAll = [];
  List<Contact> contacts = [];
  List<LetterGroup> groups = [];
  List<Draft> drafts = [];
  final Set<String> _hidden = {};
  final Set<String> _burned = {};
  final Set<String> _seen = {};                 // letters opened on this phone
  final Map<String, String> _letterCrew = {};   // letter id -> crew id, for letters known to belong to a crew
  final Map<int, int> _blockTime = {};          // block height -> unix timestamp
  bool showRemoved = false;
  final Map<String, String> _nicknames = {};
  final Map<String, String> _nameCache = {};
  final Map<String, String> _manual = {};        // contacts added by hand: address -> nickname
  final Map<String, OpenedLetter> _opened = {};  // letters opened this session, so reopening is instant
  /// Sealed letters as the chain served them (ciphertext and wrapped key, never the text), kept on the phone so a
  /// letter read once can be opened again with no connection. Newest 300.
  final Map<String, Map<String, dynamic>> _sealed = {};
  static const _sealedKeep = 300;
  bool homeIsLetters = false;                    // open on the Letters page instead of the chest page
  final Outbox outbox = Outbox();                // signed letters waiting for a connection, ours and carried
  Carrier? carrier;                              // nearby-phone carriage (Android to Android, iPhone to iPhone)
  bool carryLetters = false;
  bool lastSendQueued = false;                   // the last letter went to the outbox rather than the chain
  int lastKnownHeight = 0;                       // so the seal version is right even with no connection
  int? _knownNextNonce;                          // the chain's view at the last refresh
  int? _knownFee;
  final Map<String, String> _encPubs = {};       // receiving keys seen for other addresses, for sealing offline
  final Map<String, String> _kemOf = {};         // their ML-KEM halves, keyed by the X25519 key they pair with
  final List<Map<String, dynamic>> _bottlesIn = [];  // bottles addressed to this wallet
  final List<Map<String, dynamic>> _bottlesOut = []; // bottles this wallet sent ('delivered' once a receipt comes back)
  bool verifying = false;                        // the chain check runs after the screen is current
  Timer? _poll;

  /// Letters, without the ones removed on this phone (unless [showRemoved])
  /// and never the burned ones.
  List<LetterItem> get inbox => [..._inboxAll, ..._bottlesIn.map(_bottleItem)].where((l) => !_burned.contains(l.id) && (showRemoved || !_hidden.contains(l.id))).toList();
  List<LetterItem> get sent => [..._sentAll, ..._bottlesOut.map(_bottleItem)].where((l) => !_burned.contains(l.id) && (showRemoved || !_hidden.contains(l.id))).toList();
  LetterItem _bottleItem(Map<String, dynamic> n) => LetterItem({'id': n['id'], 'from': n['from'], 'to': n['to'], 'enc_pub': n['enc_pub'], 'height': null, 'bottle': true, 'created': n['created'], 'delivered': n['delivered'] == true, 'seal': 2, 'size': (n['ciphertext'] as String? ?? '').length ~/ 2});
  int get bottleCount => _bottlesIn.length + _bottlesOut.length;
  bool isRemoved(String id) => _hidden.contains(id);
  int get removedCount => _hidden.length;
  bool isUnread(LetterItem l) => l.from != wallet?.address && !_seen.contains(l.id);
  int get unreadCount => inbox.where(isUnread).length;
  String? crewOf(String letterId) => _letterCrew[letterId];
  int get burnedCount => _burned.length;
  String? lastError;
  bool busy = false;

  // ---- which seed we talk to. The first in the list by choice; when it does not answer, the next stands in.
  int _nodeAt = 0;
  DateTime? _fellOver;                                  // when the first seed last let us down
  static const _patience = Duration(seconds: 6);        // how long a seed gets before the next is asked as well
  static const _retryFirst = Duration(minutes: 10);     // how long before the first seed is given another go

  void _useSeed(int i) {
    _nodeAt = i;
    node = Node(nodeUrls[i]);
    if (i == 0) _fellOver = null;
  }

  static String _host(String url) {
    final h = Uri.tryParse(url)?.host ?? '';
    return h.isEmpty ? url : h;
  }

  /// Said on the purse page while another seed is standing in for the first: worth knowing, not an error.
  String? get seedNote => _nodeAt == 0 || _nodeAt >= nodeUrls.length
      ? null
      : '${_host(nodeUrls.first)} is not answering just now; connected through ${_host(node.url)}.';

  /// Everything the purse page needs from seed number [i], asked for at once rather than in turn. The last
  /// answer is the same balance as the next seed along sees it, or empty when that seed is slow or away.
  Future<List<Map<String, dynamic>>> _ask(int i, Wallet w) {
    final n = i == _nodeAt ? node : Node(nodeUrls[i]);
    return Future.wait<Map<String, dynamic>>([
      n.status(),
      n.params(),
      n.account(w.address),
      n.letters(to: w.address, pending: true).then((l) => {'letters': l}),
      n.letters(from: w.address, pending: true).then((l) => {'letters': l}),
      if (nodeUrls.length > 1)
        Node(nodeUrls[(i + 1) % nodeUrls.length], timeout: _patience).account(w.address).catchError((_) => <String, dynamic>{}),
    ], eagerError: true);
  }

  /// [_ask] the seed in use; when it fails or keeps us waiting, the others too. Whichever answers is the seed
  /// we use from here on, and after a while on a stand-in the first seed is tried again.
  Future<List<Map<String, dynamic>>> _askSeeds(Wallet w) async {
    final retry = _nodeAt != 0 && DateTime.now().difference(_fellOver ?? DateTime(2000)) > _retryFirst;
    final (at, results) = await firstToAnswer(nodeUrls.length, retry ? 0 : _nodeAt, (i) => _ask(i, w), patience: _patience);
    if (at != _nodeAt) _useSeed(at);
    if (at == 0) {
      _fellOver = null;
    } else if (retry || _fellOver == null) {
      _fellOver = DateTime.now();
    }
    return results;
  }

  Session() {
    _useSeed(0);
    carrier = Carrier(outbox, onReceived: () async { notifyListeners(); await drainOutbox(); }, onChange: notifyListeners);
    carrier!.onNotes = receiveNotes;
  }

  Future<void> init() async {
    final d = await storeDir();
    walletPath = '${d}wallet.json';
    hasWalletFile = await existsText(walletPath!);
    final settings = await readText('${d}settings.json');
    if (settings != null) {
      try {
        final s = jsonDecode(settings) as Map<String, dynamic>;
        final urls = (s['nodes'] as List?)?.cast<String>();
        if (urls != null && urls.isNotEmpty) nodeUrls = urls;
        backgroundChecks = (s['background'] as bool?) ?? true;
        instantNotices = (s['instant'] as bool?) ?? false;
        homeIsLetters = (s['home'] as String?) == 'letters';
        carryLetters = (s['carry'] as bool?) ?? false;
        lastKnownHeight = (s['height'] as int?) ?? 0;
        _knownNextNonce = s['nonce'] as int?;
        _knownFee = s['fee'] as int?;
      } catch (_) {}
    }
    _useSeed(0);
    if (!kIsWeb) {
      try {
        await Workmanager().initialize(callbackDispatcher);
        await initNotifications();
      } catch (_) {}
    }
    final nick = await readText('${d}contacts.json');
    if (nick != null) {
      try {
        final m = jsonDecode(nick) as Map<String, dynamic>;
        m.forEach((k, v) => _nicknames[k] = v as String);
      } catch (_) {}
    }
    final manual = await readText('${d}contacts-manual.json');
    if (manual != null) {
      try {
        (jsonDecode(manual) as Map<String, dynamic>).forEach((k, v) => _manual[k] = (v as String?) ?? '');
      } catch (_) {}
    }
    final names = await readText('${d}names.json');
    if (names != null) {
      try {
        (jsonDecode(names) as Map<String, dynamic>).forEach((k, v) => _nameCache[k] = v as String);
      } catch (_) {}
    }
    final sealedRaw = await readText('${d}letters-cache.json');
    if (sealedRaw != null) {
      try {
        (jsonDecode(sealedRaw) as Map<String, dynamic>).forEach((k, v) => _sealed[k] = Map<String, dynamic>.from(v as Map));
      } catch (_) {}
    }
    final pubs = await readText('${d}encpubs.json');
    if (pubs != null) {
      try {
        (jsonDecode(pubs) as Map<String, dynamic>).forEach((k, v) => _encPubs[k] = v as String);
      } catch (_) {}
    }
    final kems = await readText('${d}kempubs.json');
    if (kems != null) {
      try {
        (jsonDecode(kems) as Map<String, dynamic>).forEach((k, v) => _kemOf[k] = v as String);
      } catch (_) {}
    }
    await outbox.load();
    final raw = await readText('${d}bottles.json');
    if (raw != null) {
      try {
        final m = jsonDecode(raw) as Map<String, dynamic>;
        for (final n in (m['in'] as List? ?? const [])) { _bottlesIn.add(Map<String, dynamic>.from(n as Map)); }
        for (final n in (m['out'] as List? ?? const [])) { _bottlesOut.add(Map<String, dynamic>.from(n as Map)); }
      } catch (_) {}
    }
    if (carryLetters && Carrier.supported) carrier?.start();
    // Letters as last seen, so the lists are on screen before the network answers.
    final cache = await readText('${d}letters-cache.json');
    if (cache != null) {
      try {
        final m = jsonDecode(cache) as Map<String, dynamic>;
        _inboxAll = ((m['in'] as List?) ?? []).map((j) => LetterItem(Map<String, dynamic>.from(j as Map))).toList();
        _sentAll = ((m['out'] as List?) ?? []).map((j) => LetterItem(Map<String, dynamic>.from(j as Map))).toList();
      } catch (_) {}
    }
    await _loadLocal(d);
    light = await LightClient.open(Profile.mainnet, Network.genesisHash,
        checkpointHeight: Network.checkpointHeight, checkpointHash: Network.checkpointHash, path: '${d}headers-${Network.chainId}.json');
    notifyListeners();
  }

  Future<void> _writeSettings() async =>
      writeText('${await storeDir()}settings.json', jsonEncode({'nodes': nodeUrls, 'background': backgroundChecks, 'instant': instantNotices, 'home': homeIsLetters ? 'letters' : 'chest',
          'carry': carryLetters, 'height': nodeHeight ?? lastKnownHeight, 'nonce': _knownNextNonce, 'fee': letterFee ?? _knownFee}));

  /// Which page the app opens on: the chest (balance, grants, address) or Letters.
  Future<void> setHomeIsLetters(bool on) async {
    homeIsLetters = on;
    await _writeSettings();
    notifyListeners();
  }

  Future<void> _saveLetterCache() async {
    try {
      await writeText('${await storeDir()}letters-cache.json',
          jsonEncode({'in': _inboxAll.map((l) => l.meta).toList(), 'out': _sentAll.map((l) => l.meta).toList()}));
    } catch (_) {}
  }

  Future<void> _saveBottles() async {
    try {
      await writeText('${await storeDir()}bottles.json', jsonEncode({'in': _bottlesIn, 'out': _bottlesOut}));
    } catch (_) {}
  }

  // ------------------------------------------------------- Bottles: sealed notes by hand, off the chain
  /// Seal a note to [to] and hand it to the nearby net. No fee, no coins, no chain.
  Future<String> sendInBottle(String to, String subject, String body, {String? replyTo, Uint8List? photoJpeg}) async {
    final w = wallet!;
    if (!isValidAddress(to)) throw ArgumentError('that is not a BerryChain address');
    if (to == w.address) throw ArgumentError('that is your own address');
    var encPub = _encPubs[to];
    if (encPub == null) {
      try {
        final reg = (await node.account(to))['llm'] as Map<String, dynamic>?;
        encPub = reg?['enc_pub'] as String?;
        if (encPub != null) _noteKeys(to, encPub, reg?['kem_pub'] as String?);
      } on NodeError catch (e) {
        if (e.status != null) rethrow;
      }
    }
    if (encPub == null) throw ArgumentError('no receiving key for that address on this phone: write to them once with a connection, or wait until one of you is online');
    // Carriers keep what they carry: seal with the post-quantum hybrid when the recipient has published an ML-KEM key.
    final (note, key) = await Bottle.seal(from: w.address, signPriv: w.signPriv, signPub: w.signPub, senderName: w.label, to: to, toEncPub: encPub,
        toKemPub: _kemOf[encPub], subject: subject, body: body, replyTo: replyTo, photoJpeg: photoJpeg);
    w.packetKeys[note['id'] as String] = toHex(key);
    await w.save();
    _bottlesOut.insert(0, note);
    await _saveBottles();
    await outbox.addNote(note, mine: true);
    carrier?.announce();
    notifyListeners();
    return note['id'] as String;
  }

  /// Notes handed over by a nearby phone: keep ours, carry the rest, send receipts.
  Future<int> receiveNotes(List<dynamic> wire) async {
    final me = wallet?.address;
    var added = 0;
    for (final w in wire) {
      try {
        final m = Map<String, dynamic>.from(w as Map);
        final n = Map<String, dynamic>.from(m['note'] as Map);
        final hops = ((m['hops'] as int?) ?? 0) + 1;
        if (hops > Outbox.maxHops || !await Bottle.verify(n)) continue;
        final id = n['id'] as String;
        if (n['kind'] == Bottle.kindAck) {
          if (n['to'] == me) {
            final mine = _bottlesOut.where((o) => o['id'] == n['note']).toList();
            if (mine.isNotEmpty && mine.first['delivered'] != true) { mine.first['delivered'] = true; mine.first['delivered_at'] = n['created']; await _saveBottles(); await outbox.removeNote(n['note'] as String); added++; }
          } else if (!outbox.hasNote(id)) { await outbox.addNote(n, hops: hops); added++; }
          continue;
        }
        if (n['to'] == me) {
          if (_bottlesIn.any((x) => x['id'] == id)) continue;
          _bottlesIn.insert(0, n);
          await _saveBottles();
          added++;
          final wlt = wallet;
          if (wlt != null) {
            final ack = await Bottle.ack(noteId: id, from: wlt.address, to: n['from'] as String, signPriv: wlt.signPriv, signPub: wlt.signPub);
            await outbox.addNote(ack, mine: true);
          }
          try { await notifyBottle(); } catch (_) {}
        } else if (!outbox.hasNote(id) && !_bottlesOut.any((x) => x['id'] == id)) {
          await outbox.addNote(n, hops: hops);
          added++;
        }
      } catch (_) {}
    }
    if (added > 0) { await _buildContacts(); notifyListeners(); }
    return added;
  }

  Future<void> _saveSealed() async {
    try {
      while (_sealed.length > _sealedKeep) {
        _sealed.remove(_sealed.keys.first);
      }
      await writeText('${await storeDir()}letters-cache.json', jsonEncode(_sealed));
    } catch (_) {}
  }

  /// Fetch a sealed letter: from the phone's cache first, else from the first seed that answers.
  /// The letter's transaction as a block of the verified header chain carries
  /// it, or null when that cannot be shown yet (no light client, too few
  /// confirmations, offline, or the seed's answers do not add up).
  Future<Map<String, dynamic>?> _proveLetter(String id) async {
    final lc = light;
    if (lc == null) return null;
    try {
      final tx = await lc.verifyTx(node, id, minConfirmations: 1);
      if (tx['type'] != TxType.sendLetter || tx['payload'] is! Map) return null;
      return tx;
    } catch (_) {
      return null;
    }
  }

  Future<Map<String, dynamic>> _sealedLetter(String id) async {
    final kept = _sealed[id];
    if (kept != null) return kept;
    Object? last;
    for (final url in nodeUrls) {
      try {
        final full = await Node(url, timeout: const Duration(seconds: 12)).letter(id);
        _sealed[id] = full;
        _saveSealed();
        return full;
      } on NodeError catch (e) {
        last = e;
        if (e.status != null) rethrow;       // the chain answered (for example: unknown letter): no point asking another seed
      } catch (e) {
        last = e;
      }
    }
    throw StateError('no connection: this letter lives on the chain and this phone has not kept a copy of it yet. '
        'It will open as soon as you are back online. (${last is NodeError ? 'the seeds could not be reached' : last})');
  }

  Future<void> _saveEncPubs() async {
    try {
      await writeText('${await storeDir()}encpubs.json', jsonEncode(_encPubs));
      await writeText('${await storeDir()}kempubs.json', jsonEncode(_kemOf));
    } catch (_) {}
  }

  /// Remember an address's receiving key (and its ML-KEM half, if published) for sealing offline.
  void _noteKeys(String address, String encPub, String? kemPub) {
    var changed = false;
    if (_encPubs[address] != encPub) { _encPubs[address] = encPub; changed = true; }
    if (kemPub != null && _kemOf[encPub] != kemPub) { _kemOf[encPub] = kemPub; changed = true; }
    if (changed) _saveEncPubs();
  }

  // ------------------------------------------------------- the outbox and carrying
  /// Hand anything waiting to a seed. Quiet when nothing can be reached.
  Future<void> drainOutbox() async {
    if (outbox.isEmpty) return;
    final (sent, rejected) = await outbox.drain(nodeUrls);
    if (sent + rejected == 0) return;
    if (outbox.lastRejection != null) {
      lastError = 'A queued letter was refused by the chain: ${outbox.lastRejection}';
      outbox.lastRejection = null;
    }
    notifyListeners();
  }

  /// The app came to the screen or left it. Only the iPhone's carrying link cares.
  void appForeground(bool on) {
    if (carryLetters) carrier?.foreground(on);
  }

  int get nearbyPeers => carrier?.peers ?? 0;
  bool get carrying => carrier?.running ?? false;
  String get carryStatusLine {
    final parts = <String>[];
    if (outbox.mineCount > 0) parts.add('${outbox.mineCount} of yours waiting for a connection');
    if (outbox.carriedCount > 0) parts.add('${outbox.carriedCount} carried for others');
    if (outbox.carriedNotes > 0) parts.add('${outbox.carriedNotes} ${outbox.carriedNotes == 1 ? 'bottle' : 'bottles'} carried');
    if (outbox.lastCarryNote != null) parts.add('Last: ${outbox.lastCarryNote}');
    if (carrying) parts.add(nearbyPeers == 0 ? 'no BerryChain phones nearby' : '$nearbyPeers ${nearbyPeers == 1 ? 'phone' : 'phones'} nearby');
    if (carrier?.error != null) parts.add(carrier!.error!);
    return parts.isEmpty ? 'Nothing waiting.' : '${parts.join(' · ')}.';
  }

  /// Switch nearby carriage on or off. Returns a plain reason when it cannot start.
  Future<String?> setCarryLetters(bool on) async {
    final c = carrier;
    if (on) {
      if (c == null || !Carrier.supported) return 'Carrying letters between phones needs the phone app.';
      final why = await c.requestPermissions();
      if (why != null) return why;
      carryLetters = true;
      await c.start();
      if (c.error != null) { carryLetters = false; await _writeSettings(); notifyListeners(); return c.error; }
    } else {
      carryLetters = false;
      await c?.stop();
    }
    await _writeSettings();
    notifyListeners();
    return null;
  }

  int _localNextNonce(String address) => (_knownNextNonce ?? 0) + outbox.items.where((i) => i.mine && i.tx['from'] == address).length;

  Future<void> _saveNames() async {
    try {
      await writeText('${await storeDir()}names.json', jsonEncode(_nameCache));
    } catch (_) {}
  }

  // ------------------------------------------------------- polling
  /// While the chest is open, ask the seed for letters every 20 seconds
  /// (including ones still in its mempool), so a reply shows within seconds
  /// of being sent rather than after the next block and a manual pull.
  void startPolling() {
    _poll?.cancel();
    _poll = Timer.periodic(const Duration(seconds: 20), (_) => pollLetters());
  }

  void stopPolling() {
    _poll?.cancel();
    _poll = null;
  }

  Future<void> pollLetters() async {
    final w = wallet;
    if (w == null || busy) return;
    await drainOutbox();
    try {
      final results = await Future.wait([
        node.letters(to: w.address, pending: true),
        node.letters(from: w.address, pending: true),
      ]);
      final fresh = results[0].map((m) => LetterItem(m)).toList()..sort((x, y) => y.height.compareTo(x.height));
      final sentNow = results[1].map((m) => LetterItem(m)).toList()..sort((x, y) => y.height.compareTo(x.height));
      String sig(List<LetterItem> ls) => ls.map((l) => '${l.id}:${l.meta['height']}').join(',');
      final same = sig(fresh) == sig(_inboxAll) && sig(sentNow) == sig(_sentAll);
      // Even with no new letters, a name that could not be looked up earlier may be available now.
      final namesMissing = contacts.any((c) => c.name.isEmpty && c.nickname.isEmpty && !_nameCache.containsKey(c.address));
      if (same && !namesMissing) return;
      _inboxAll = fresh;
      _sentAll = sentNow;
      await _buildContacts();
      notifyListeners();
      if (!same) await _saveLetterCache();
    } on NodeError catch (e) {
      // the seed in use has gone quiet between refreshes: the next check goes to the one after it
      if (e.status == null && nodeUrls.length > 1) {
        _useSeed((_nodeAt + 1) % nodeUrls.length);
        if (_nodeAt != 0) _fellOver = DateTime.now();
        notifyListeners();
      }
    } catch (_) {}
  }

  /// Turn the iOS push relay on or off. On: ask for the Apple token, sign it,
  /// hand it to a seed. Off: tell the seeds to forget it. Throws with a plain
  /// message when the phone cannot give a token.
  Future<void> setInstantNotices(bool on) async {
    final w = wallet;
    if (w == null) return;
    pushError = null;
    if (on) {
      try {
        await enableBackgroundChecks(); // the permission prompt, if not yet answered
      } catch (_) {}
      final token = await requestPushToken();
      if (token == null) {
        pushError = 'This phone did not give a push token. Check notifications are allowed for BerryChain, and that the phone is online.';
        notifyListeners();
        throw StateError(pushError!);
      }
      await registerPush(w, token, nodeUrls);
      pushToken = token;
      _pushRegistered = true;
      instantNotices = true;
    } else {
      if (pushToken != null) await unregisterPush(w, pushToken!, nodeUrls);
      instantNotices = false;
      _pushRegistered = false;
    }
    await _writeSettings();
    notifyListeners();
  }

  /// Apple may hand out a new token after a restore or an iOS update, so the
  /// registration is repeated once per app run while the switch is on.
  Future<void> _ensurePushRegistered(Wallet w) async {
    if (!instantNotices || _pushRegistered || !pushSupported) return;
    final token = await requestPushToken();
    if (token == null) return;
    await registerPush(w, token, nodeUrls);
    pushToken = token;
    _pushRegistered = true;
  }

  Future<void> saveSettings(List<String> urls, {bool? background}) async {
    nodeUrls = urls.where((u) => u.trim().isNotEmpty).map((u) => u.trim()).toList();
    if (nodeUrls.isEmpty) nodeUrls = List.of(Network.seeds);
    _useSeed(0);
    if (background != null) backgroundChecks = background;
    await _writeSettings();
    try {
      if (backgroundChecks && wallet != null) {
        await enableBackgroundChecks();
      } else {
        await disableBackgroundChecks();
      }
    } catch (_) {}
    notifyListeners();
  }

  // -------------------------------------------------------------- wallet
  /// Makes a wallet from a fresh recovery phrase and returns the phrase.
  Future<String> createWallet(String label, String passphrase) async {
    final w = await Wallet.create(label: label);
    w.passphrase = passphrase;
    await w.save(walletPath);
    wallet = w;
    hasWalletFile = true;
    startPolling();
    notifyListeners();
    return w.mnemonic!;
  }

  Future<void> recoverWallet(String phrase, String label, String passphrase) async {
    final w = await Wallet.fromPhrase(phrase, label: label);
    w.passphrase = passphrase;
    await w.save(walletPath);
    wallet = w;
    hasWalletFile = true;
    startPolling();
    try {
      await recoverKeys();   // rotated keys that were backed up to the chain
    } catch (_) {}
    notifyListeners();
  }

  Future<void> importWallet(String jsonText, String passphrase) async {
    final d = jsonDecode(jsonText) as Map<String, dynamic>;
    final w = await Wallet.fromJson(d, passphrase: d.containsKey('encrypted') ? passphrase : null);
    w.passphrase = passphrase; // the copy on this phone is always sealed
    await w.save(walletPath);
    wallet = w;
    hasWalletFile = true;
    startPolling();
    notifyListeners();
  }

  Future<void> unlock(String passphrase) async {
    wallet = await Wallet.load(walletPath!, passphrase: passphrase);
    startPolling();
    notifyListeners();
  }

  Future<String> exportWalletJson() async => jsonEncode(await wallet!.toJson());

  /// True when [passphrase] opens the chest that is open now. Used before
  /// export and before a rotation with no backup, so quick unlock never
  /// stands in for the passphrase on the two steps that can lose coins or letters.
  bool confirmPassphrase(String passphrase) => wallet != null && passphrase.isNotEmpty && wallet!.passphrase == passphrase;

  void lock() {
    stopPolling();
    _opened.clear();
    wallet = null;
    balance = null;
    _inboxAll = [];
    _sentAll = [];
    registry = null;
    correspondents = 0;
    notifyListeners();
  }

  // ------------------------------------------------------------- refresh
  Future<void> refresh() async {
    final w = wallet;
    if (w == null) return;
    busy = true;
    lastError = null;
    notifyListeners();
    await drainOutbox();
    try {
      final results = await _askSeeds(w);
      final st = results[0];
      nodeHeight = st['height'] as int?;
      starterAmount = st['starter_amount'] as int?;
      letterFee = st['letter_fee'] as int?;
      chainParams = results[1];
      final a = results[2];
      balance = a['balance'] as int;
      registry = a['llm'] as Map<String, dynamic>?;
      correspondents = (a['correspondents'] as int?) ?? 0;
      _inboxAll = (results[3]['letters'] as List<Map<String, dynamic>>).map((m) => LetterItem(m)).toList()..sort((x, y) => y.height.compareTo(x.height));
      _sentAll = (results[4]['letters'] as List<Map<String, dynamic>>).map((m) => LetterItem(m)).toList()..sort((x, y) => y.height.compareTo(x.height));
      balanceOther = results.length > 5 ? results[5]['balance'] as int? : null;
      lastKnownHeight = nodeHeight ?? lastKnownHeight;
      _knownNextNonce = (a['next_nonce'] ?? a['nonce']) as int?;
      _knownFee = letterFee ?? _knownFee;
      _writeSettings();
      var newPubs = false;
      for (final l in _sentAll) {
        final p = l.meta['enc_pub'] as String?;
        if (p != null && _encPubs[l.to] != p) { _encPubs[l.to] = p; newPubs = true; }
      }
      if (newPubs) _saveEncPubs();
      await _buildContacts();
      // The screen is current from here; the rest is housekeeping.
      busy = false;
      verifying = true;
      notifyListeners();
      await _saveLetterCache();
      await _verifyChain();
      verifying = false;
      await _maybeAutoRotateOrRecover();
      if (nodeHeight != null) {
        try {
          await markSeen(address: w.address, height: nodeHeight!, nodes: nodeUrls);
          if (backgroundChecks) await enableBackgroundChecks();
        } catch (_) {}
        try {
          await _ensurePushRegistered(w);
        } catch (_) {}
      }
    } on NodeError catch (e) {
      lastError = e.message;
    } on EqualWorkTie {
      // two miners tied for the latest block; the seeds settle it with the next one. The chain kept is still verified.
    } on VerifyError catch (e) {
      lastError = 'chain check failed: ${e.message}';
    } catch (e) {
      lastError = '$e';
    } finally {
      busy = false;
      verifying = false;
      notifyListeners();
    }
  }

  Future<void> _verifyChain() async {
    final lc = light;
    if (lc == null) return;
    // the other seeds first, and not for long: they are a second opinion, the seed in use is the one we wait for
    for (var i = 0; i < nodeUrls.length; i++) {
      if (i == _nodeAt) continue;
      try {
        await lc.sync(Node(nodeUrls[i], timeout: const Duration(seconds: 10)));
      } catch (_) {}
    }
    await lc.sync(node);
    for (final l in _inboxAll.where((l) => l.amount > 0 && !l.verified)) {
      try {
        await lc.verifyTx(node, l.id);
        l.verified = true;
      } catch (_) {}
    }
  }

  int get verifiedHeight => light?.height ?? -1;

  /// Everyone this wallet has corresponded with, newest first, plus the
  /// Harbourmaster so there is always someone to write to. Names come from
  /// the chain registry and are cached; nicknames are yours alone.
  Future<void> _buildContacts() async {
    final me = wallet!.address;
    final seen = <String, Contact>{};
    void note(String addr, int height) {
      if (addr == me) return;
      final c = seen.putIfAbsent(addr, () => Contact(addr));
      c.letters++;
      if (height > c.lastHeight) c.lastHeight = height;
    }
    for (final l in _inboxAll) {
      note(l.from, l.height);
    }
    for (final l in _sentAll) {
      note(l.to, l.height);
    }
    seen.putIfAbsent(Network.harbourmaster, () => Contact(Network.harbourmaster));
    for (final addr in _manual.keys) {
      if (addr == me) continue;
      seen.putIfAbsent(addr, () => Contact(addr)).manual = true;
    }
    for (final c in seen.values) {
      c.nickname = _nicknames[c.address] ?? (c.manual ? (_manual[c.address] ?? '') : '');
      if (c.address == Network.harbourmaster) {
        c.name = 'the Harbourmaster'; // his chain name is the genesis label; people know him by this one
      }
    }
    // Names from the chain registry: cached on the phone, looked up together, not one by one.
    final unknown = seen.values.where((c) => c.name.isEmpty && !_nameCache.containsKey(c.address)).toList();
    if (unknown.isNotEmpty) {
      final found = await Future.wait(unknown.map((c) async {
        try {
          return (((await node.account(c.address))['llm'] as Map?)?['name'] as String?) ?? '';
        } catch (_) {
          return '';
        }
      }));
      var changed = false;
      for (var i = 0; i < unknown.length; i++) {
        if (found[i].isNotEmpty) {
          _nameCache[unknown[i].address] = found[i];
          changed = true;
        }
      }
      if (changed) await _saveNames();
    }
    for (final c in seen.values) {
      if (c.name.isEmpty) c.name = _nameCache[c.address] ?? '';
    }
    contacts = seen.values.toList()
      ..sort((a, b) {
        if (a.address == Network.harbourmaster && a.letters == 0) return 1;
        if (b.address == Network.harbourmaster && b.letters == 0) return -1;
        return b.lastHeight.compareTo(a.lastHeight);
      });
  }

  Future<void> setNickname(String address, String nickname) async {
    if (nickname.trim().isEmpty) {
      _nicknames.remove(address);
    } else {
      _nicknames[address] = nickname.trim();
    }
    for (final c in contacts) {
      if (c.address == address) c.nickname = _nicknames[address] ?? '';
    }
    await writeText('${await storeDir()}contacts.json', jsonEncode(_nicknames));
    notifyListeners();
  }

  // ------------------------------------------------ kept on this phone only
  Future<void> _loadLocal(String d) async {
    try {
      final g = await readText('${d}groups.json');
      if (g != null) groups = (jsonDecode(g) as List).map(LetterGroup.fromJson).whereType<LetterGroup>().toList();
    } catch (_) {}
    try {
      final t = await readText('${d}drafts.json');
      if (t != null) drafts = (jsonDecode(t) as List).map((j) => Draft.fromJson(Map<String, dynamic>.from(j as Map))).toList();
    } catch (_) {}
    try {
      final sn = await readText('${d}seen.json');
      if (sn != null) {
        final m = jsonDecode(sn) as Map<String, dynamic>;
        _seen.addAll(((m['ids'] as List?) ?? []).cast<String>());
        ((m['crews'] as Map?) ?? {}).forEach((k, v) => _letterCrew[k as String] = v as String);
        ((m['times'] as Map?) ?? {}).forEach((k, v) => _blockTime[int.parse(k as String)] = v as int);
      }
    } catch (_) {}
    try {
      final h = await readText('${d}hidden.json');
      if (h != null) {
        final m = jsonDecode(h) as Map<String, dynamic>;
        _hidden.addAll(((m['ids'] as List?) ?? []).cast<String>());
        _burned.addAll(((m['burned'] as List?) ?? []).cast<String>());
        showRemoved = (m['show'] as bool?) ?? false;
      }
    } catch (_) {}
  }

  Future<void> _saveGroups() async => writeText('${await storeDir()}groups.json', jsonEncode(groups.map((g) => g.toJson()).toList()));
  Future<void> _saveDrafts() async => writeText('${await storeDir()}drafts.json', jsonEncode(drafts.map((d) => d.toJson()).toList()));
  Future<void> _saveSeen() async => writeText('${await storeDir()}seen.json',
      jsonEncode({'ids': _seen.toList(), 'crews': _letterCrew, 'times': {for (final e in _blockTime.entries) '${e.key}': e.value}}));

  Future<void> markRead(LetterItem l) async {
    if (_seen.add(l.id)) {
      await _saveSeen();
      notifyListeners();
    }
  }

  Future<void> noteCrew(String letterId, String crewId) async {
    if (_letterCrew[letterId] != crewId) {
      _letterCrew[letterId] = crewId;
      await _saveSeen();
      notifyListeners();
    }
  }

  /// When a block was mined, from its header; cached on the phone.
  Future<DateTime?> letterTime(LetterItem l) async {
    if (l.bottle) return DateTime.fromMillisecondsSinceEpoch(l.created * 1000);
    if (l.pending) return null;
    final h = l.height;
    var t = _blockTime[h];
    if (t == null) {
      try {
        final hs = await node.headers(h, h);
        if (hs.isNotEmpty) {
          t = hs.first['timestamp'] as int;
          _blockTime[h] = t;
          await _saveSeen();
        }
      } catch (_) {}
    }
    return t == null ? null : DateTime.fromMillisecondsSinceEpoch(t * 1000);
  }

  DateTime? cachedLetterTime(LetterItem l) {
    final t = _blockTime[l.height];
    return t == null ? null : DateTime.fromMillisecondsSinceEpoch(t * 1000);
  }

  /// A folder per friend or crew: every letter with them, newest first.
  List<LetterFolder> get folders {
    final me = wallet?.address;
    final map = <String, LetterFolder>{};
    void add(LetterItem l) {
      final crew = _letterCrew[l.id];
      final key = crew != null ? 'crew:$crew' : (l.from == me ? l.to : l.from);
      final f = map.putIfAbsent(key, () {
        if (crew != null) {
          final g = groupById(crew);
          return LetterFolder(key, g?.name ?? 'A crew', crew: g, address: null);
        }
        final c = contacts.where((c) => c.address == key).toList();
        return LetterFolder(key, c.isNotEmpty ? c.first.label : key.substring(0, 12), crew: null, address: key);
      });
      f.letters.add(l);
      if (isUnread(l)) f.unread++;
    }
    for (final l in inbox) {
      add(l);
    }
    for (final l in sent) {
      add(l);
    }
    final out = map.values.toList();
    for (final f in out) {
      f.letters.sort((a, b) => b.height.compareTo(a.height));
    }
    out.sort((a, b) => b.letters.first.height.compareTo(a.letters.first.height));
    return out;
  }

  /// The name letters are signed with. Kept in the sealed wallet file.
  Future<void> setLabel(String name) async {
    final w = wallet!;
    w.label = name.trim();
    await w.save();
    notifyListeners();
  }

  Future<void> _saveHidden() async => writeText('${await storeDir()}hidden.json', jsonEncode({'ids': _hidden.toList(), 'burned': _burned.toList(), 'show': showRemoved}));

  /// Burn a letter: gone from this phone for good, not restorable. For a
  /// letter this wallet sent, its one-off key is destroyed too, so nothing on
  /// this side can ever open the chain copy again. For a received letter the
  /// phone forgets it, but the wallet's receiving key (from the twelve words)
  /// could still open the chain copy; rotating keys will close that.
  Future<void> burnLetter(LetterItem l) async {
    final w = wallet!;
    if (l.from == w.address && w.packetKeys.containsKey(l.id)) {
      try {
        final o = await readLetter(l);               // a parcel we paid for goes with the letter
        if (o.parcel != null) await deleteParcel(o.parcel!, w.address, w.signPriv, w.signPub);
      } catch (_) {}
      w.packetKeys.remove(l.id);
      await w.save();
    }
    _hidden.remove(l.id);
    _burned.add(l.id);
    await _saveHidden();
    notifyListeners();
  }

  /// A contact added by hand on the Contacts page. Returns the name they
  /// registered on the chain, or null when the address is not registered
  /// (a letter cannot be sealed to it until they claim a starter).
  Future<String?> addContact(String address, String nickname) async {
    final addr = address.trim();
    if (!isValidAddress(addr)) throw ArgumentError('that is not a BerryChain address');
    if (addr == wallet?.address) throw ArgumentError('that is your own address');
    String? registered;
    try {
      registered = ((await node.account(addr))['llm'] as Map?)?['name'] as String?;
    } catch (_) {
      registered = null;
    }
    _manual[addr] = nickname.trim();
    if (nickname.trim().isNotEmpty) _nicknames[addr] = nickname.trim();
    if (registered != null && registered.isNotEmpty) {
      _nameCache[addr] = registered;
      await _saveNames();
    }
    await writeText('${await storeDir()}contacts-manual.json', jsonEncode(_manual));
    await writeText('${await storeDir()}contacts.json', jsonEncode(_nicknames));
    await _buildContacts();
    notifyListeners();
    return registered;
  }

  Future<void> removeContact(String address) async {
    _manual.remove(address);
    _nicknames.remove(address);
    await writeText('${await storeDir()}contacts-manual.json', jsonEncode(_manual));
    await writeText('${await storeDir()}contacts.json', jsonEncode(_nicknames));
    await _buildContacts();
    notifyListeners();
  }

  /// The name an address registered on the chain, or null if it has none.
  Future<String?> registeredName(String address) async {
    try {
      final n = ((await node.account(address))['llm'] as Map?)?['name'] as String?;
      return (n == null || n.isEmpty) ? null : n;
    } catch (_) {
      return null;
    }
  }

  /// The name to show for an address: your nickname, the name they registered
  /// on the chain, or nothing. Looks the chain up once per address.
  Future<String> lookupName(String address) async {
    if (address == Network.harbourmaster) return 'the Harbourmaster';
    final nick = _nicknames[address];
    if (nick != null && nick.isNotEmpty) return nick;
    final cached = _nameCache[address];
    if (cached != null) return cached;
    try {
      final n = (((await node.account(address))['llm'] as Map?)?['name'] as String?) ?? '';
      if (n.isNotEmpty) _nameCache[address] = n;
      return n;
    } catch (_) {
      return '';
    }
  }

  /// Whether an address has a receiving key, so a letter can be sealed to it.
  Future<bool> canReceiveLetters(String address) async {
    try {
      return (((await node.account(address))['llm'] as Map?)?['enc_pub'] as String?) != null;
    } catch (_) {
      return false;
    }
  }

  LetterGroup? groupById(String? id) {
    if (id == null) return null;
    for (final g in groups) {
      if (g.id == id) return g;
    }
    return null;
  }

  /// A group's id is derived from its name and members, so the same group made
  /// on two phones (or received in a letter) is recognised as one.
  static String groupIdFor(String name, List<String> members) {
    final sorted = [...members]..sort();
    return toHex(sha256(utf8.encode('${name.trim()}\n${sorted.join('\n')}'))).substring(0, 16);
  }

  Future<LetterGroup> saveGroup(String name, List<String> members, {String? id}) async {
    final me = wallet?.address;
    final clean = members.where((m) => m != me).toSet().toList();
    final g = LetterGroup(id ?? groupIdFor(name, clean), name.trim(), clean);
    groups.removeWhere((x) => x.id == g.id);
    groups.insert(0, g);
    await _saveGroups();
    notifyListeners();
    return g;
  }

  Future<void> deleteGroup(String id) async {
    groups.removeWhere((g) => g.id == id);
    await _saveGroups();
    notifyListeners();
  }

  /// When a group letter arrives, remember the group so you can reply to all.
  /// Returns true if it was new to this phone.
  Future<bool> adoptGroup(LetterGroup g, String sender) async {
    if (groupById(g.id) != null) return false;
    final members = {...g.members, sender}..remove(wallet?.address);
    await saveGroup(g.name, members.toList(), id: g.id);
    return true;
  }

  Future<void> saveDraft(Draft d) async {
    d.updated = DateTime.now().millisecondsSinceEpoch;
    drafts.removeWhere((x) => x.id == d.id);
    if (!d.isEmpty) drafts.insert(0, d);
    await _saveDrafts();
    notifyListeners();
  }

  Future<void> deleteDraft(String id) async {
    drafts.removeWhere((x) => x.id == id);
    await _saveDrafts();
    notifyListeners();
  }

  /// Remove a letter from this phone's lists. The sealed copy stays on the
  /// chain, as every letter does; only the key that opens it can ever read it.
  Future<void> removeLetter(String id) async {
    _hidden.add(id);
    await _saveHidden();
    notifyListeners();
  }

  Future<void> restoreLetter(String id) async {
    _hidden.remove(id);
    await _saveHidden();
    notifyListeners();
  }

  Future<void> setShowRemoved(bool v) async {
    showRemoved = v;
    await _saveHidden();
    notifyListeners();
  }

  // ----------------------------------------------------- receiving keys
  int get rotateActivation => (chainParams?['rotate_key_activation'] as int?) ?? 0;
  bool get rotationLive => nodeHeight != null && nodeHeight! >= rotateActivation;
  /// Chain 0.9.0: founding seats by the registrars, age rules on claimed grants, and RENAME.
  int get seatsActivation => (chainParams?['seats_and_names_activation'] as int?) ?? 0;
  /// Sealed post v2 switches on at this height; an older node reports nothing, which counts as not yet.
  int get sealedPostActivation => (chainParams?['sealed_post_activation'] as int?) ?? LetterItem.pendingHeight;
  bool get sealedPostLive => (nodeHeight ?? lastKnownHeight) >= sealedPostActivation;
  /// Chain 0.11.0: ML-KEM receiving keys and seal v3 (post-quantum) letters. An older node reports nothing.
  int get pqSealActivation => (chainParams?['pq_seal_activation'] as int?) ?? LetterItem.pendingHeight;
  bool get pqSealLive => (nodeHeight ?? lastKnownHeight) >= pqSealActivation;
  /// Whether the chain takes post-quantum keys and ours is not on it yet.
  bool get needsPqKey => pqSealLive && registry != null && registry!['kem_pub'] == null;
  bool get seatsLive => nodeHeight != null && nodeHeight! >= seatsActivation;
  String? get chainName => registry?['name'] as String?;

  /// Change the name this account goes by on the chain (one per cooldown).
  /// The local label follows, so letters are signed the same way.
  Future<String> renameOnChain(String name) async {
    final w = wallet!;
    final n = name.trim();
    if (n.isEmpty) throw ArgumentError('Pick a name');
    if (registry == null) throw StateError('claim your starter first; only a registered account has a name on the chain');
    if (!seatsLive) throw StateError('renaming switches on at block ${formatCount(seatsActivation)}');
    final tx = buildTx(TxType.rename, w.address, await node.nextNonce(w.address), minFee, {'name': n}, Network.chainId);
    await w.sign(tx);
    await node.sendTx(tx);
    registry!['name'] = n;
    _nameCache.remove(w.address);
    w.label = n;
    await w.save();
    notifyListeners();
    return txid(tx);
  }
  List<Map<String, dynamic>> get rotations => ((registry?['rotations'] as List?) ?? []).cast<Map<String, dynamic>>();
  int get lastKeyHeight => rotations.isEmpty ? ((registry?['registered_height'] as int?) ?? 0) : (rotations.last['height'] as int);
  /// Whether the key the chain says we receive on is on this phone.
  bool get holdsCurrentKey {
    final cur = registry?['enc_pub'] as String?;
    return cur == null || wallet?.keyFor(cur) != null;
  }
  /// About a month at one block a minute.
  static const autoRotateBlocks = 43200;
  bool _autoRotateTried = false;

  /// Publish a fresh receiving key. With [backup] the new private key rides in
  /// the transaction wrapped to the root key, so the twelve words restore it
  /// anywhere; without it the key lives only on this phone and can be burned.
  Future<String> rotateKey({bool backup = true}) async {
    final w = wallet!;
    if (registry == null) throw StateError('claim your starter first; only a registered account can rotate');
    if (!rotationLive) throw StateError('key rotation switches on at block ${formatCount(rotateActivation)}');
    final (priv, pub) = await newEncryptionKeypair();
    final Map<String, dynamic> payload;
    String? kemSeed;
    if (pqSealLive) {
      // A post-quantum pair: the backup carries both private halves, sealed with the hybrid to the root pair the words derive.
      kemSeed = newKemSeed();
      payload = {'enc_pub': pub, 'kem_pub': kemPublicFromSeed(kemSeed),
          'backup': backup ? await wrapHybrid(w.encRootPub, w.rootKemPub, [...fromHex(priv), ...fromHex(kemSeed)]) : null};
    } else {
      payload = {'enc_pub': pub, 'backup': backup ? await wrapToRecipient(w.encRootPub, fromHex(priv)) : null};
    }
    final tx = buildTx(TxType.rotateKey, w.address, await node.nextNonce(w.address), minFee, payload, Network.chainId);
    await w.sign(tx);
    await w.save();                                   // keep the root ML-KEM seed the backup is sealed to
    await node.sendTx(tx);
    w.addKey(priv, pub, kemSeed: kemSeed);
    await w.save();
    notifyListeners();
    return txid(tx);
  }

  /// After a restore from the words, fetch this account's rotations and
  /// unwrap every backed-up key. Returns (restored, unrecoverable).
  Future<(List<String>, List<String>)> recoverKeys() async {
    final w = wallet!;
    final hist = await node.keys(w.address);
    final restored = <String>[], missing = <String>[];
    for (final k in (hist['keys'] as List).cast<Map<String, dynamic>>()) {
      final pub = k['enc_pub'] as String;
      if (w.keyFor(pub) != null) continue;
      final backup = k['backup'];
      if (backup is Map) {
        final String priv;
        String? kemSeed;
        if (isHybridWrap(backup)) {
          final secret = await unwrapHybrid(w.encRootPriv, w.kemRootSeed, Map<String, dynamic>.from(backup));
          priv = toHex(secret.sublist(0, 32));
          kemSeed = toHex(secret.sublist(32));
          final kp = k['kem_pub'] as String?;
          if (kp != null && kemPublicFromSeed(kemSeed) != kp) throw StateError('a key backup on the chain does not open to its post-quantum key');
        } else {
          priv = toHex(await unwrapFromSender(w.encRootPriv, Map<String, dynamic>.from(backup)));
        }
        if (await encryptionPublicFromPrivate(priv) != pub) throw StateError('a key backup on the chain does not open to its key');
        w.addKey(priv, pub, current: false, kemSeed: kemSeed);
        restored.add(pub);
      } else {
        missing.add(pub);
      }
    }
    final cur = hist['current'] as String;
    if (w.keyFor(cur) != null) w.addKey(w.keyFor(cur)!, cur);
    await w.save();
    notifyListeners();
    return (restored, missing);
  }

  /// Forget a rotated key for good. Only keys that are neither the root nor
  /// the current one, and that were never backed up to the chain, are worth
  /// burning: the others come back from the words or the chain anyway.
  bool keyIsBackedUp(String pub) => rotations.any((r) => r['enc_pub'] == pub && r['backup'] != null);
  Future<bool> burnKey(String pub) async {
    final ok = wallet!.burnKey(pub);
    if (ok) {
      await wallet!.save();
      notifyListeners();
    }
    return ok;
  }

  Future<void> _maybeAutoRotateOrRecover() async {
    final w = wallet;
    if (w == null || registry == null || !rotationLive) return;
    if (!holdsCurrentKey) {
      try {
        await recoverKeys();
      } catch (_) {}
      return; // if still missing, the home screen says so and offers a rotation
    }
    if (_autoRotateTried || nodeHeight == null) return;
    if (needsPqKey) {
      // The chain now takes post-quantum keys: publish one once, so letters to us are sealed v3.
      _autoRotateTried = true;
      try {
        await rotateKey(backup: true);
        lastNote = 'Your receiving key is now post-quantum: new letters to you are sealed so a future quantum computer cannot open them. It is backed up to your words.';
      } catch (_) {}
      return;
    }
    if (nodeHeight! - lastKeyHeight >= autoRotateBlocks) {
      _autoRotateTried = true;
      try {
        await rotateKey(backup: true);
        lastNote = 'Your receiving key was rotated (about a month since the last one). It is backed up to your words.';
      } catch (_) {}
    }
  }

  String? lastNote;

  /// The grants this account can earn by corresponding, with current amounts.
  List<EarnedGrant> get earnedGrants {
    final reg = registry;
    if (reg == null) return [];
    final tiers = (chainParams?['grant_tiers'] as Map?) ?? {};
    final amounts = (chainParams?['current_amounts'] as Map?) ?? {};
    final taken = ((reg['grants'] as List?) ?? []).map((g) => (g as Map)['tier'] as String).toSet();
    int need(String t, int fallback) => ((tiers[t] as Map?)?['min_correspondents'] as int?) ?? fallback;
    int amount(String t, int fallback) => (amounts[t] as int?) ?? fallback;
    final seatsLeft = ((chainParams?['founding_slots'] as int?) ?? 1000) - ((chainParams?['founding_seats_taken'] as int?) ?? 0);
    return [
      EarnedGrant('founding', 'Founding seat', (chainParams?['founding_min_correspondents'] as int?) ?? 3,
          (chainParams?['founding_grant'] as int?) ?? 150 * seedsPerBerry, (reg['founding'] as bool? ?? false) || seatsLeft <= 0),
      EarnedGrant('service-1', 'Service grant', need('service-1', 10), amount('service-1', 5 * seedsPerBerry), taken.contains('service-1')),
      EarnedGrant('service-2', 'Second service grant', need('service-2', 100), amount('service-2', 50 * seedsPerBerry), taken.contains('service-2')),
    ];
  }

  // ---------------------------------------------------------------- acts
  /// Live text for the busy sheet while a claim grinds ("1,200,000 tries so far").
  final ValueNotifier<String> claimProgress = ValueNotifier('');

  Future<Map<String, dynamic>> _claim(String type, Map<String, dynamic> payload) async {
    final w = wallet!;
    final info = chainParams ?? await node.params();
    final bits = (info['starter_claim_work_bits'] as int?) ?? 0;
    final tx = buildTx(type, w.address, await node.nextNonce(w.address), minFee, {...payload, 'work_nonce': 0}, Network.chainId);
    claimProgress.value = '';
    final int nonce;
    if (kIsWeb) {
      // One thread in a browser: grind in slices so the page stays alive and the count moves.
      var last = 0;
      nonce = await grindClaimAsync(tx, bits, onProgress: (n) {
        if (n - last >= 50000) {
          last = n;
          claimProgress.value = '${formatCount(n)} tries so far';
        }
      });
    } else {
      nonce = await compute(_grindInIsolate, {'tx': tx, 'bits': bits});
    }
    claimProgress.value = '';
    (tx['payload'] as Map<String, dynamic>)['work_nonce'] = nonce;
    await w.sign(tx);
    await node.sendTx(tx);
    return info;
  }

  Future<int> claimStarter(String name) async {
    final w = wallet!;
    final payload = <String, dynamic>{'name': name, 'kind': 'person', 'model_family': '', 'operator': '', 'description': '', 'enc_pub': w.encPub};
    if (pqSealLive && w.kemPub != null) payload['kem_pub'] = w.kemPub;   // the post-quantum half of the root pair
    final info = await _claim(TxType.claimStarter, payload);
    return (info['starter_amount'] as int?) ?? 0;
  }

  Future<int> claimGrant(EarnedGrant g) async {
    await _claim(TxType.claimGrant, {'tier': g.tier});
    return g.amount;
  }

  /// The parcel room this app uses: the first node.
  String get parcelRoom => roomFor(nodeUrls.first);

  Future<ParcelTerms> parcelTermsNow() => parcelTerms(parcelRoom);

  /// Seal a file, pay the room, upload it. Returns the reference to put in
  /// the letter. The payment is an ordinary transfer with the parcel's hash
  /// in the memo; the room marks the parcel paid when it sees the block.
  Future<ParcelRef> sendParcel(Uint8List data, String name, {void Function(String)? progress}) async {
    if (wallet == null) throw StateError('unlock your chest first');
    final t = await parcelTermsNow();
    progress?.call('Sealing ${formatBytes(data.length)}…');
    final (key, ct, hash) = await sealParcel(data);
    if (ct.length > t.maxBytes) throw ArgumentError('that file is ${formatBytes(data.length)}; this parcel room takes at most ${formatBytes(t.maxBytes)}');
    final price = t.priceFor(ct.length);
    final fee = letterFee ?? minFee;
    if ((balance ?? 0) < price + minFee + fee) throw ArgumentError('the parcel costs ${formatBerry(price)} BERRY plus fees and you have ${formatBerry(balance ?? 0)}');
    progress?.call('Paying ${formatBerry(price)} BERRY to the parcel room…');
    await send(t.address, price, '$parcelMemoPrefix$hash');
    progress?.call('Uploading ${formatBytes(ct.length)}…');
    await uploadParcel(t.room, hash, ct);
    return ParcelRef(hash: hash, key: toHex(key), size: ct.length, name: name, room: t.room);
  }

  Future<Uint8List> fetchParcelBytes(ParcelRef ref) => fetchParcel(ref);

  Future<String> send(String to, int amountSeeds, String memo) async {
    final w = wallet!;
    if (!isValidAddress(to)) throw ArgumentError('that is not a BerryChain address');
    final tx = buildTx(TxType.transfer, w.address, await node.nextNonce(w.address), minFee, {'to': to, 'amount': amountSeeds, 'memo': memo}, Network.chainId);
    await w.sign(tx);
    return node.sendTx(tx);
  }

  /// One sealed copy to every member of [group]. Each copy carries the group
  /// inside its envelope so the others can reply to everyone. Returns the ids.
  Future<List<String>> sendGroupLetter(LetterGroup group, String subject, String body, int amountSeeds, {String? replyTo, Uint8List? photoJpeg, ParcelRef? parcel}) async {
    final me = wallet!.address;
    final targets = group.members.where((m) => m != me).toList();
    if (targets.isEmpty) throw ArgumentError('the crew has nobody in it but you');
    for (final t in targets) {
      if (!await canReceiveLetters(t)) throw ArgumentError('${await lookupName(t)} (${t.substring(0, 12)}…) has no receiving key yet; remove them from the crew or wait until they claim a starter');
    }
    final fee = letterFee ?? minFee;
    final need = targets.length * (fee + amountSeeds);
    if ((balance ?? 0) < need) throw ArgumentError('${targets.length} letters need ${formatBerry(need)} BERRY and you have ${formatBerry(balance ?? 0)}');
    final ids = <String>[];
    for (final t in targets) {
      final id = await sendLetter(t, subject, body, amountSeeds, replyTo: replyTo, photoJpeg: photoJpeg, group: group, parcel: parcel);
      _letterCrew[id] = group.id;
      ids.add(id);
    }
    await _saveSeen();
    return ids;
  }

  Future<String> sendLetter(String to, String subject, String body, int amountSeeds, {String? replyTo, Uint8List? photoJpeg, LetterGroup? group, ParcelRef? parcel}) async {
    final w = wallet!;
    if (!isValidAddress(to)) throw ArgumentError('that is not a BerryChain address');
    if (to == w.address) throw ArgumentError('that is your own address');
    await drainOutbox();
    lastSendQueued = false;
    String? encPub;
    int nonce;
    int fee;
    var online = true;
    try {
      final acct = await node.account(to);
      final reg = acct['llm'] as Map<String, dynamic>?;
      encPub = reg?['enc_pub'] as String?;
      if (encPub == null) throw ArgumentError('that address has not claimed a starter yet, so it has no receiving key');
      _noteKeys(to, encPub, reg?['kem_pub'] as String?);
      if (reg?['kem_pub'] == null) _kemOf.remove(encPub);
      nonce = await node.nextNonce(w.address);
      fee = letterFee ?? ((await node.status())['letter_fee'] as int? ?? minFee);
    } on NodeError catch (e) {
      if (e.status != null) rethrow;                  // the node answered: a real refusal, not a lost connection
      online = false;
      encPub = _encPubs[to];
      if (encPub == null) throw ArgumentError('no connection, and this phone has never seen a receiving key for that address; it can seal a letter to them once it has been online');
      nonce = _localNextNonce(w.address);
      fee = letterFee ?? _knownFee ?? minFee;
    }
    final plain = composeLetter(body, subject: subject, replyTo: replyTo, senderName: w.label, photoJpeg: photoJpeg, group: group, parcel: parcel);
    if (!fitsEnvelope(plain)) throw ArgumentError('the letter is too long for one envelope; shorten it or drop the picture');
    final padded = padLetter(plain); // the chain sees a size band, not the exact length
    final key = newPacketKey();
    // Seal v3 (the X25519 + ML-KEM-768 hybrid, safe from a future quantum computer)
    // when the chain takes it and the recipient has published an ML-KEM key; else
    // v2 (sender and recipient bound in) past the sealed-post upgrade; v1 before it.
    final kemPub = _kemOf[encPub];
    final seal = (pqSealLive && kemPub != null) ? 3 : (sealedPostLive ? 2 : 1);
    final aad = seal >= 2 ? letterAad(w.address, to) : const <int>[];
    final ct = await encryptPacket(key, padded, aad: aad);
    final payload = {
      'to': to, 'enc_pub': encPub, 'ciphertext': toHex(ct), 'ciphertext_hash': toHex(sha256(ct)),
      'wrapped_key': seal == 3 ? await wrapHybrid(encPub, kemPub!, key, aad: aad) : await wrapToRecipient(encPub, key, aad: aad),
      'amount': amountSeeds, 'seal': seal,
    };
    final tx = buildTx(TxType.sendLetter, w.address, nonce, fee, payload, Network.chainId);
    await w.sign(tx);
    final id = txid(tx);
    w.packetKeys[id] = toHex(key);
    await w.save();
    var queued = !online;
    if (online) {
      try {
        await node.sendTx(tx);
      } on NodeError catch (e) {
        if (e.status != null) rethrow;
        queued = true;                                 // the connection dropped between sealing and sending
      }
    }
    if (queued) {
      await outbox.addMine(tx);
      lastSendQueued = true;
      carrier?.announce();
      notifyListeners();
    }
    return id;
  }

  Future<OpenedLetter> readLetter(LetterItem l) async {
    final w = wallet!;
    final cached = _opened[l.id];
    if (cached != null) return cached;
    if (l.bottle) {
      final n = [..._bottlesIn, ..._bottlesOut].firstWhere((x) => x['id'] == l.id, orElse: () => <String, dynamic>{});
      if (n.isEmpty) throw StateError('this note is no longer on this phone');
      final OpenedLetter o;
      if (n['to'] == w.address) {
        final ep = (n['enc_pub'] as String?) ?? w.encPub;
        final priv = w.keyFor(ep);
        if (priv == null) throw StateError('this note was sealed to a receiving key this phone does not hold');
        o = await Bottle.open(n, recipientEncPriv: priv, recipientKemSeed: w.kemFor(ep));
      } else if (w.packetKeys.containsKey(l.id)) {
        o = await Bottle.open(n, packetKey: fromHex(w.packetKeys[l.id]!));
      } else {
        throw StateError('you wrote this note on another phone, so the key to reread it is not on this one');
      }
      _opened[l.id] = o;
      return o;
    }
    var full = await _sealedLetter(l.id);
    // Who a letter is from is not taken on the seed's word: prove the letter's
    // transaction is in a block of the verified chain, and use the sender,
    // recipient, key and hash that the block carries. Too new, or offline:
    // it opens with the seed's copy and is shown as not yet checked.
    if (!l.pending && full['to'] == w.address) {
      final proven = await _proveLetter(l.id);
      if (proven != null) {
        final p = Map<String, dynamic>.from(proven['payload'] as Map);
        full = {
          ...full,
          'from': proven['from'], 'to': p['to'], 'enc_pub': p['enc_pub'], 'wrapped_key': p['wrapped_key'],
          'ciphertext_hash': p['ciphertext_hash'], 'seal': p['seal'] ?? 1,
        };
        l.verified = true;
      }
    }
    // Seal v2 binds the addresses the chain recorded: a copied seal under another name does not open.
    final seal = (full['seal'] as int?) ?? 1;
    final aad = seal >= 2 ? letterAad(full['from'] as String, full['to'] as String) : const <int>[];
    final List<int> key;
    if (full['to'] == w.address) {
      final ep = (full['enc_pub'] as String?) ?? w.encPub;
      final priv = w.keyFor(ep);
      if (priv == null) {
        throw StateError('this letter was sealed to a receiving key this phone does not hold (rotated elsewhere without a backup, burned, or not yet recovered)');
      }
      final kemSeed = w.kemFor(ep);
      if (seal == 3 && kemSeed == null) {
        throw StateError('this letter was sealed to a post-quantum key whose ML-KEM half is not on this phone (not yet recovered from the words)');
      }
      try {
        final wk = Map<String, dynamic>.from(full['wrapped_key'] as Map);
        key = seal == 3 ? await unwrapHybrid(priv, kemSeed!, wk, aad: aad) : await unwrapFromSender(priv, wk, aad: aad);
      } catch (_) {
        throw StateError(seal >= 2
            ? 'this letter does not open: its seal does not match the sender and recipient on the chain (a copied or re-sent letter)'
            : 'this letter does not open with the key on this phone');
      }
    } else if (w.packetKeys.containsKey(l.id)) {
      key = fromHex(w.packetKeys[l.id]!);
    } else if (full['from'] == w.address) {
      throw StateError('you wrote this letter on another phone or PC, so the key to reread it is not on this one; the recipient can still read it');
    } else {
      throw StateError('this letter is not addressed to you');
    }
    final ct = fromHex((full['ciphertext'] as String?) ?? '');
    if (ct.isEmpty || toHex(sha256(ct)) != full['ciphertext_hash']) throw StateError('the node served a letter that does not match the chain');
    final OpenedLetter o;
    try {
      o = openLetter(await decryptPacket(key, ct, aad: aad));
    } catch (_) {
      throw StateError(seal >= 2
          ? 'this letter does not open: its seal does not match the sender and recipient on the chain (a copied or re-sent letter)'
          : 'this letter does not open with the key on this phone');
    }
    _opened[l.id] = o;
    return o;
  }
}

String formatCount(int n) {
  final s = n.toString();
  final out = StringBuffer();
  for (var i = 0; i < s.length; i++) {
    if (i > 0 && (s.length - i) % 3 == 0) out.write(',');
    out.write(s[i]);
  }
  return out.toString();
}

int _grindInIsolate(Map<String, dynamic> args) =>
    grindClaim(Map<String, dynamic>.from(args['tx'] as Map), args['bits'] as int);
