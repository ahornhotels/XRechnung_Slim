"""
slim/core_slim/kerberos_check.py
--------------------------------
Passwortprüfung über Kerberos (nur Kanal AHORN), für Domänen, deren
Domänencontroller kein LDAPS-Zertifikat haben und unsignierte LDAP-
Anmeldungen ablehnen.

Ablauf (RFC 4120, AS-Austausch über TCP Port 88), wie bei einer Windows-
Anmeldung:
  1. Anfrage ohne Vorab-Anmeldung. Der Domänencontroller antwortet mit
     "Vorab-Anmeldung nötig" und nennt Verschlüsselung, Salz und seine Uhrzeit.
  2. Anfrage mit einem Zeitstempel, verschlüsselt mit dem Schlüssel aus dem
     Passwort. Nur mit dem richtigen Passwort stellt der Domänencontroller ein
     Ticket aus.
  3. Der mit dem Benutzerschlüssel verschlüsselte Teil der Antwort wird
     entschlüsselt und muss zur Anfrage gehören (Zufallszahl der Anfrage).

Das Passwort geht dabei nie über das Netz. Die Uhr des Slim-Rechners spielt
keine Rolle, der Zeitstempel nimmt die Uhrzeit des Domänencontrollers.

GRENZE: Slim hat kein eigenes Konto in der Domäne und kann deshalb nicht
beweisen, dass die Gegenstelle der echte Domänencontroller ist. Wer im Netz
die Antworten des Domänencontrollers fälschen kann (umgeleitete Adresse,
gefälschter Name), kann sich mit einem selbst gewählten Passwort anmelden.
Schritt 3 schützt nur davor, dass eine Gegenstelle ohne Kenntnis des
eingegebenen Passworts "ja" sagt. Denselben Schwachpunkt haben NTLM ohne
Signatur und LDAPS ohne Zertifikatsprüfung; nur LDAPS mit geprüftem Zertifikat
hat ihn nicht.

Verschlüsselungen: AES256 und AES128 (RFC 3962), ersatzweise RC4-HMAC
(RFC 4757) für alte Konten ohne AES-Schlüssel.
"""
from __future__ import annotations

import hashlib
import hmac
import math
import os
import socket
import struct
from typing import Optional

AES256, AES128, RC4 = 18, 17, 23
ETYPES = (AES256, AES128, RC4)
_KEYLEN = {AES256: 32, AES128: 16}
_TILL = "20370913024805Z"
MAX_ITERATIONEN = 1_000_000      # mehr verlangt kein Domänencontroller; schützt vor absichtlich teuren Antworten

# Fehlercodes des Domänencontrollers (RFC 4120, 7.5.9)
FEHLER_FALSCH = {
    6: "Benutzer in der Domäne unbekannt",
    18: "Konto gesperrt, deaktiviert oder abgelaufen",
    23: "Passwort abgelaufen",
    24: "Passwort falsch",
}
FEHLER_TECHNIK = {
    14: "Der Domänencontroller bietet für dieses Konto keine unterstützte Verschlüsselung an",
    37: "Uhrzeit weicht zu stark ab",
    68: "Falscher Domänenname (Realm)",
}


class KerberosFehler(Exception):
    pass


# --- DER ------------------------------------------------------------------------

def _tlv(tag: int, inhalt: bytes) -> bytes:
    n = len(inhalt)
    if n < 0x80:
        return bytes([tag, n]) + inhalt
    laenge = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([tag, 0x80 | len(laenge)]) + laenge + inhalt


def _int(n: int) -> bytes:
    return _tlv(0x02, n.to_bytes(n.bit_length() // 8 + 1, "big", signed=True))


def _seq(*teile: bytes) -> bytes:
    return _tlv(0x30, b"".join(teile))


def _ctx(n: int, inhalt: bytes) -> bytes:
    return _tlv(0xA0 | n, inhalt)


def _gstr(s: str) -> bytes:
    return _tlv(0x1B, s.encode("utf-8"))


def _lies(d: bytes, pos: int = 0) -> tuple:
    """(Tag, Inhalt, Position dahinter) des Elements ab `pos`."""
    try:
        tag, n = d[pos], d[pos + 1]
        pos += 2
        if n & 0x80:
            k = n & 0x7F
            n = int.from_bytes(d[pos:pos + k], "big")
            pos += k
        if pos + n > len(d):
            raise IndexError
        return tag, d[pos:pos + n], pos + n
    except IndexError:
        raise KerberosFehler("Antwort des Domänencontrollers ist unvollständig")


def _kinder(inhalt: bytes) -> list:
    out, pos = [], 0
    while pos < len(inhalt):
        tag, wert, pos = _lies(inhalt, pos)
        out.append((tag, wert))
    return out


def _felder(seq_inhalt: bytes) -> dict:
    """Felder einer SEQUENCE mit [n]-Marken: {n: Inhalt des Elements darin}."""
    return {tag & 0x1F: _lies(wert)[1] for tag, wert in _kinder(seq_inhalt) if tag & 0xE0 == 0xA0}


def _zahl(b: bytes) -> int:
    return int.from_bytes(b, "big", signed=True)


# --- Verschlüsselung --------------------------------------------------------------

def _nfold(daten: bytes, nbytes: int) -> bytes:
    """n-fold aus RFC 3961, 5.1."""
    def rot(b: bytes, bits: int) -> bytes:
        l = len(b) * 8
        bits %= l
        v = int.from_bytes(b, "big")
        return (((v >> bits) | (v << (l - bits))) & ((1 << l) - 1)).to_bytes(len(b), "big")

    def plus(a: bytes, b: bytes) -> bytes:
        n = len(a) * 8
        v = int.from_bytes(a, "big") + int.from_bytes(b, "big")
        while v >> n:
            v = (v & ((1 << n) - 1)) + (v >> n)
        return v.to_bytes(len(a), "big")

    kgv = len(daten) * nbytes // math.gcd(len(daten), nbytes)
    lang = b"".join(rot(daten, 13 * i) for i in range(kgv // len(daten)))
    out = bytes(nbytes)
    for i in range(0, kgv, nbytes):
        out = plus(out, lang[i:i + nbytes])
    return out


def _aes(key: bytes, daten: bytes, entschluesseln: bool = False, cbc: bool = True) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    c = Cipher(algorithms.AES(key), modes.CBC(bytes(16)) if cbc else modes.ECB())
    op = c.decryptor() if entschluesseln else c.encryptor()
    return op.update(daten) + op.finalize()


def _cts_enc(key: bytes, klar: bytes) -> bytes:
    """AES-CBC mit Ciphertext Stealing (RFC 3962, 5), IV = 0."""
    if len(klar) <= 16:
        return _aes(key, klar.ljust(16, b"\x00"), cbc=False)
    c = _aes(key, klar + bytes(-len(klar) % 16))
    rest = len(klar) - (len(c) - 16)
    return c[:-32] + c[-16:] + c[-32:-16][:rest]


def _cts_dec(key: bytes, chiffrat: bytes) -> bytes:
    if len(chiffrat) <= 16:
        return _aes(key, chiffrat, entschluesseln=True, cbc=False)
    n = -(-len(chiffrat) // 16)
    rest = len(chiffrat) - (n - 1) * 16
    kopf, cn, cn1 = chiffrat[:(n - 2) * 16], chiffrat[(n - 2) * 16:(n - 1) * 16], chiffrat[(n - 1) * 16:]
    cn1 += _aes(key, cn, entschluesseln=True, cbc=False)[rest:]
    return _aes(key, kopf + cn1 + cn, entschluesseln=True)[:len(chiffrat)]


def _dk(key: bytes, konstante: bytes) -> bytes:
    block, out = _nfold(konstante, 16), b""
    while len(out) < len(key):
        block = _aes(key, block, cbc=False)
        out += block
    return out[:len(key)]


def _rc4(key: bytes, daten: bytes) -> bytes:
    s, j = list(range(256)), 0
    for i in range(256):
        j = (j + s[i] + key[i % len(key)]) & 0xFF
        s[i], s[j] = s[j], s[i]
    out, i, j = bytearray(), 0, 0
    for b in daten:
        i = (i + 1) & 0xFF
        j = (j + s[i]) & 0xFF
        s[i], s[j] = s[j], s[i]
        out.append(b ^ s[(s[i] + s[j]) & 0xFF])
    return bytes(out)


def schluessel(etype: int, passwort: str, salz: str, iterationen: int = 4096) -> bytes:
    """Schlüssel des Benutzers aus dem Passwort (string-to-key)."""
    if etype == RC4:
        from slim.core_slim.ad_login import _md4
        return _md4(passwort.encode("utf-16-le"))
    roh = hashlib.pbkdf2_hmac("sha1", passwort.encode("utf-8"), salz.encode("utf-8"), iterationen, _KEYLEN[etype])
    return _dk(roh, b"kerberos")


def verschluesseln(etype: int, key: bytes, verwendung: int, klar: bytes) -> bytes:
    if etype == RC4:
        k1 = hmac.new(key, struct.pack("<I", verwendung), "md5").digest()
        daten = os.urandom(8) + klar
        summe = hmac.new(k1, daten, "md5").digest()
        return summe + _rc4(hmac.new(k1, summe, "md5").digest(), daten)
    nr = struct.pack(">I", verwendung)
    daten = os.urandom(16) + klar
    return _cts_enc(_dk(key, nr + b"\xAA"), daten) + hmac.new(_dk(key, nr + b"\x55"), daten, "sha1").digest()[:12]


def entschluesseln(etype: int, key: bytes, verwendung: int, chiffrat: bytes) -> Optional[bytes]:
    """Klartext oder None, wenn die Prüfsumme nicht stimmt (falscher Schlüssel)."""
    if etype == RC4:
        if len(chiffrat) < 24:
            return None
        k1 = hmac.new(key, struct.pack("<I", verwendung), "md5").digest()
        summe = chiffrat[:16]
        daten = _rc4(hmac.new(k1, summe, "md5").digest(), chiffrat[16:])
        return daten[8:] if hmac.compare_digest(hmac.new(k1, daten, "md5").digest(), summe) else None
    if len(chiffrat) < 16 + 12:
        return None
    nr = struct.pack(">I", verwendung)
    daten = _cts_dec(_dk(key, nr + b"\xAA"), chiffrat[:-12])
    summe = hmac.new(_dk(key, nr + b"\x55"), daten, "sha1").digest()[:12]
    return daten[16:] if hmac.compare_digest(summe, chiffrat[-12:]) else None


# --- Nachrichten ------------------------------------------------------------------

def _name(art: int, *teile: str) -> bytes:
    return _seq(_ctx(0, _int(art)), _ctx(1, _seq(*[_gstr(t) for t in teile])))


def as_req(realm: str, benutzer: str, etypes: tuple, padata: bytes = b"", nonce: Optional[int] = None) -> bytes:
    if nonce is None:
        nonce = neue_nonce()
    body = _seq(
        _ctx(0, _tlv(0x03, b"\x00" + bytes(4))),                      # kdc-options: keine
        _ctx(1, _name(1, benutzer)),
        _ctx(2, _gstr(realm)),
        _ctx(3, _name(2, "krbtgt", realm)),
        _ctx(5, _tlv(0x18, _TILL.encode())),
        _ctx(7, _int(nonce)),
        _ctx(8, _seq(*[_int(e) for e in etypes])),
    )
    teile = [_ctx(1, _int(5)), _ctx(2, _int(10))]
    if padata:
        teile.append(_ctx(3, _seq(padata)))
    return _tlv(0x6A, _seq(*teile, _ctx(4, body)))


def neue_nonce() -> int:
    return int.from_bytes(os.urandom(4), "big") >> 1


def pa_zeitstempel(etype: int, key: bytes, zeit: str, mikro: int) -> bytes:
    """PA-ENC-TIMESTAMP (Typ 2), Schlüsselverwendung 1."""
    klar = _seq(_ctx(0, _tlv(0x18, zeit.encode())), _ctx(1, _int(mikro)))
    daten = _seq(_ctx(0, _int(etype)), _ctx(2, _tlv(0x04, verschluesseln(etype, key, 1, klar))))
    return _seq(_ctx(1, _int(2)), _ctx(2, _tlv(0x04, daten)))


def _antwort(d: bytes) -> dict:
    """Zerlegt AS-REP bzw. KRB-ERROR."""
    tag, inhalt, _ = _lies(d)
    f = _felder(_lies(inhalt)[1])
    if tag == 0x7E:                                                    # KRB-ERROR
        out = {"art": "fehler", "code": _zahl(f.get(6, b"\x00")),
               "zeit": f.get(4, b"").decode("ascii", "replace"), "mikro": _zahl(f[5]) if 5 in f else 0,
               "angebote": []}
        if out["code"] == 25 and 12 in f:
            try:
                for _, pa in _kinder(_lies(f[12])[1]):                 # METHOD-DATA
                    p = _felder(pa)
                    if _zahl(p.get(1, b"\x00")) != 19:                 # ETYPE-INFO2
                        continue
                    for _, eintrag in _kinder(_lies(p[2])[1]):
                        e = _felder(eintrag)
                        out["angebote"].append({
                            "etype": _zahl(e[0]),
                            "salz": e[1].decode("utf-8") if 1 in e else None,
                            "iterationen": int.from_bytes(e[2], "big") if 2 in e and len(e[2]) == 4 else 4096})
                        if not 1 <= out["angebote"][-1]["iterationen"] <= MAX_ITERATIONEN:
                            raise KerberosFehler("Der Domänencontroller verlangt eine unzulässige Schlüsselableitung")
            except KeyError:
                pass
        return out
    if tag == 0x6B:                                                    # AS-REP
        enc = _felder(f[6])
        return {"art": "ticket", "etype": _zahl(enc[0]), "chiffrat": enc[2]}
    raise KerberosFehler("Unerwartete Antwort des Domänencontrollers")


def _senden(host: str, port: int, nachricht: bytes, timeout: float) -> bytes:
    with socket.create_connection((host, port), timeout=timeout) as s:
        s.settimeout(timeout)
        s.sendall(struct.pack(">I", len(nachricht)) + nachricht)
        kopf = _genau(s, 4)
        n = struct.unpack(">I", kopf)[0]
        if n > 1_000_000:
            raise KerberosFehler("Antwort des Domänencontrollers ist zu groß")
        return _genau(s, n)


def _genau(s: socket.socket, n: int) -> bytes:
    out = b""
    while len(out) < n:
        teil = s.recv(n - len(out))
        if not teil:
            raise KerberosFehler("Der Domänencontroller hat die Verbindung geschlossen")
        out += teil
    return out


def _ticket_echt(antwort: dict, passwort: str, salz: str, iterationen: int, nonce: int) -> bool:
    """Der verschlüsselte Teil der Antwort lässt sich mit dem Schlüssel aus dem
    Passwort öffnen und trägt die Zufallszahl dieser Anfrage."""
    if antwort["etype"] not in ETYPES:
        return False
    key = schluessel(antwort["etype"], passwort, salz, iterationen)
    verwendung = 8 if antwort["etype"] == RC4 else 3
    klar = entschluesseln(antwort["etype"], key, verwendung, antwort["chiffrat"])
    if klar is None:
        return False
    try:
        tag, inhalt, _ = _lies(klar)                       # EncASRepPart (Windows: EncTGSRepPart)
        if tag not in (0x79, 0x7A):
            return False
        return _zahl(_felder(_lies(inhalt)[1])[2]) == nonce
    except (KerberosFehler, KeyError):
        return False


def pruefe(host: str, port: int, domain: str, benutzer: str, passwort: str, timeout: float = 8.0) -> tuple:
    """("ok", "") | ("falsch", Grund) | ("fehler", Grund). Netzfehler kommen als OSError."""
    realm = domain.upper()
    standardsalz = realm + benutzer
    try:
        nonce = neue_nonce()
        a = _antwort(_senden(host, port, as_req(realm, benutzer, ETYPES, nonce=nonce), timeout))
        if a["art"] == "ticket":
            # Konto ohne Vorab-Anmeldung: Das Ticket kommt sofort, das Passwort
            # zeigt sich erst beim Entschlüsseln.
            return ("ok", "") if _ticket_echt(a, passwort, standardsalz, 4096, nonce) else ("falsch", "Passwort falsch")
        if a["code"] != 25:
            return _fehlercode(a["code"])
        angebot = next((x for x in a["angebote"] if x["etype"] in ETYPES), None)
        if not angebot:
            return "fehler", FEHLER_TECHNIK[14]
        salz = angebot["salz"] if angebot["salz"] is not None else standardsalz
        key = schluessel(angebot["etype"], passwort, salz, angebot["iterationen"])
        pa = pa_zeitstempel(angebot["etype"], key, a["zeit"], a["mikro"])
        nonce = neue_nonce()
        b = _antwort(_senden(host, port, as_req(realm, benutzer, (angebot["etype"],), pa, nonce), timeout))
        if b["art"] == "fehler":
            return _fehlercode(b["code"])
        if not _ticket_echt(b, passwort, salz, angebot["iterationen"], nonce):
            return "fehler", "Die Antwort des Domänencontrollers passt nicht zu Passwort und Anfrage"
        return "ok", ""
    except KerberosFehler as e:
        return "fehler", str(e)


def _fehlercode(code: int) -> tuple:
    if code in FEHLER_FALSCH:
        return "falsch", FEHLER_FALSCH[code]
    return "fehler", FEHLER_TECHNIK.get(code, f"Der Domänencontroller meldet Kerberos-Fehler {code}")


def erreichbar(host: str, port: int, domain: str, timeout: float = 8.0) -> tuple:
    """Fragt den Domänencontroller nach dem Konto krbtgt, das es in jeder Domäne
    gibt. (True, Text), wenn er als Kerberos-Server dieser Domäne antwortet."""
    try:
        a = _antwort(_senden(host, port, as_req(domain.upper(), "krbtgt", ETYPES), timeout))
    except KerberosFehler as e:
        return False, str(e)
    if a["art"] == "fehler" and a["code"] == 68:
        return False, f"antwortet, kennt die Domäne {domain.upper()} aber nicht (Domänenname prüfen)"
    return True, "Kerberos antwortet für die Domäne " + domain.upper()
