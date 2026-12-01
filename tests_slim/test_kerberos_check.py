"""Tests: Passwortprüfung über Kerberos (Kanal AHORN)."""
import socket
import struct
import threading

import pytest

from slim.core_slim import ad_login, kerberos_check as k


def h(s):
    return bytes.fromhex(s.replace(" ", ""))


# --- Verschlüsselung gegen die veröffentlichten Prüfwerte --------------------------

def test_nfold_rfc3961():
    assert k._nfold(b"012345", 8).hex() == "be072631276b1955"
    assert k._nfold(b"password", 7).hex() == "78a07b6caf85fa"
    assert k._nfold(b"kerberos", 8).hex() == "6b65726265726f73"
    assert k._nfold(b"kerberos", 16).hex() == "6b65726265726f737b9b5b2b93132b93"
    assert k._nfold(b"kerberos", 32).hex() == ("6b65726265726f737b9b5b2b93132b93"
                                             "5c9bdcdad95c9899c4cae4dee6d6cae4")


@pytest.mark.parametrize("iterationen, k128, k256", [
    (1, "42263c6e89f4fc28b8df68ee09799f15",
     "fe697b52bc0d3ce14432ba036a92e65bbb52280990a2fa27883998d72af30161"),
    (2, "c651bf29e2300ac27fa469d693bdda13",
     "a2e16d16b36069c135d5e9d2e25f896102685618b95914b467c67622225824ff"),
    (1200, "4c01cd46d632d01e6dbe230a01ed642a",
     "55a6ac740ad17b4846941051e1e8b0a7548d93b0ab30a8bc3ff16280382b8c2a"),
])
def test_schluessel_aus_passwort_rfc3962(iterationen, k128, k256):
    assert k.schluessel(k.AES128, "password", "ATHENA.MIT.EDUraeburn", iterationen).hex() == k128
    assert k.schluessel(k.AES256, "password", "ATHENA.MIT.EDUraeburn", iterationen).hex() == k256


def test_ciphertext_stealing_rfc3962():
    key = b"chicken teriyaki"
    klar = b"I would like the General Gau's Chicken, please, and wonton soup."
    faelle = {17: "c6353568f2bf8cb4d8a580362da7ff7f97",
              31: "fc00783e0efdb2c1d445d4c8eff7ed2297687268d6ecccc0c07b25e25ecfe5",
              32: "39312523a78662d5be7fcbcc98ebf5a897687268d6ecccc0c07b25e25ecfe584"}
    for n, soll in faelle.items():
        assert k._cts_enc(key, klar[:n]).hex() == soll, n
        assert k._cts_dec(key, h(soll)) == klar[:n]


def test_rc4():
    assert k._rc4(b"Key", b"Plaintext").hex() == "bbf316e8d940af0ad3"


@pytest.mark.parametrize("etype", [k.AES256, k.AES128, k.RC4])
def test_ver_und_entschluesseln(etype):
    key = k.schluessel(etype, "Sommer2026!", "HAUS.LOCALACC13")
    for klar in (b"x", b"0123456789abcdef", b"ein laengerer Text mit mehr als zwei Bloecken Laenge"):
        c = k.verschluesseln(etype, key, 1, klar)
        assert k.entschluesseln(etype, key, 1, c) == klar
        assert k.entschluesseln(etype, key, 3, c) is None                       # andere Verwendung
        falsch = k.schluessel(etype, "anderes", "HAUS.LOCALACC13")
        assert k.entschluesseln(etype, falsch, 1, c) is None                    # anderes Passwort


def test_der_laengen_und_zahlen():
    assert k._int(5) == h("020105") and k._int(128) == h("02020080") and k._int(-1) == h("0201ff")
    lang = k._tlv(0x04, bytes(300))
    assert lang[:4] == h("0482012c") and k._lies(lang)[1] == bytes(300)
    with pytest.raises(k.KerberosFehler):
        k._lies(h("0405aa"))


# --- Ablauf gegen einen nachgebauten Domänencontroller ---------------------------

class Kdc:
    """Antwortet wie ein Domänencontroller auf AS-Anfragen. Kennt ein Konto."""

    def __init__(self, benutzer="ACC13", passwort="Sommer2026!", etype=k.AES256, salz="HAUS.LOCALacc13",
                 ohne_vorab=False, fehler=None, fremd=False):
        self.benutzer, self.passwort, self.etype, self.salz = benutzer, passwort, etype, salz
        self.ohne_vorab, self.fehler, self.fremd = ohne_vorab, fehler, fremd
        self.alte_nonce, self.iterationen = None, None
        self.anfragen = 0
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._lauf, daemon=True).start()

    def _lauf(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            with c:
                try:
                    n = struct.unpack(">I", k._genau(c, 4))[0]
                    antwort = self._antwort(k._genau(c, n))
                    c.sendall(struct.pack(">I", len(antwort)) + antwort)
                except Exception:
                    pass

    def _key(self):
        return k.schluessel(self.etype, self.passwort, self.salz)

    def _fehler(self, code, edata=b""):
        teile = [k._ctx(0, k._int(5)), k._ctx(1, k._int(30)), k._ctx(4, k._tlv(0x18, b"20261201101500Z")),
                 k._ctx(5, k._int(123456)), k._ctx(6, k._int(code)), k._ctx(9, k._gstr("HAUS.LOCAL")),
                 k._ctx(10, k._name(2, "krbtgt", "HAUS.LOCAL"))]
        if edata:
            teile.append(k._ctx(12, k._tlv(0x04, edata)))
        return k._tlv(0x7E, k._seq(*teile))

    def _ticket(self, nonce):
        key = k.schluessel(self.etype, "ganz anderes", self.salz) if self.fremd else self._key()
        teil = k._tlv(0x79, k._seq(k._ctx(0, k._seq()), k._ctx(1, k._seq()),
                                   k._ctx(2, k._int(self.alte_nonce if self.alte_nonce is not None else nonce))))
        chiffrat = k.verschluesseln(self.etype, key, 8 if self.etype == k.RC4 else 3, teil)
        enc = k._seq(k._ctx(0, k._int(self.etype)), k._ctx(1, k._int(2)), k._ctx(2, k._tlv(0x04, chiffrat)))
        return k._tlv(0x6B, k._seq(k._ctx(0, k._int(5)), k._ctx(1, k._int(11)), k._ctx(3, k._gstr("HAUS.LOCAL")),
                                    k._ctx(4, k._name(1, self.benutzer)), k._ctx(5, k._seq()), k._ctx(6, enc)))

    def _antwort(self, anfrage):
        self.anfragen += 1
        tag, inhalt, _ = k._lies(anfrage)
        assert tag == 0x6A
        f = k._felder(k._lies(inhalt)[1])
        body = k._felder(f[4])
        name = k._kinder(k._felder(body[1])[1])[0][1].decode()
        nonce = k._zahl(body[7])
        assert body[2] == b"HAUS.LOCAL"
        if self.fehler:
            return self._fehler(self.fehler)
        if name.upper() != self.benutzer.upper():
            return self._fehler(6)
        if self.ohne_vorab:
            return self._ticket(nonce)
        if 3 not in f:
            info = k._seq(k._seq(k._ctx(0, k._int(self.etype)), k._ctx(1, k._gstr(self.salz))))
            if self.iterationen:
                info = k._seq(k._seq(k._ctx(0, k._int(self.etype)), k._ctx(1, k._gstr(self.salz)),
                                     k._ctx(2, k._tlv(0x04, self.iterationen.to_bytes(4, "big")))))
            if self.etype == k.RC4:
                info = k._seq(k._seq(k._ctx(0, k._int(self.etype))))
            return self._fehler(25, k._seq(k._seq(k._ctx(1, k._int(19)), k._ctx(2, k._tlv(0x04, info)))))
        pa = k._felder(k._kinder(f[3])[0][1])
        assert k._zahl(pa[1]) == 2
        enc = k._felder(k._lies(pa[2])[1])
        klar = k.entschluesseln(k._zahl(enc[0]), self._key(), 1, enc[2])
        if klar is None:
            return self._fehler(24)
        zeit = k._felder(k._lies(klar)[1])
        assert zeit[0] == b"20261201101500Z" and k._zahl(zeit[1]) == 123456       # Uhrzeit des Servers
        return self._ticket(nonce)


def _pruefe(kdc, benutzer="ACC13", passwort="Sommer2026!"):
    return k.pruefe("127.0.0.1", kdc.port, "haus.local", benutzer, passwort, timeout=5)


@pytest.mark.parametrize("etype", [k.AES256, k.AES128, k.RC4])
def test_richtiges_passwort(etype):
    kdc = Kdc(etype=etype)
    assert _pruefe(kdc) == ("ok", "") and kdc.anfragen == 2


def test_falsches_passwort_und_unbekannter_benutzer():
    kdc = Kdc()
    assert _pruefe(kdc, passwort="falsch") == ("falsch", "Passwort falsch")
    assert _pruefe(kdc, benutzer="FO7") == ("falsch", "Benutzer in der Domäne unbekannt")


def test_salz_kommt_vom_domaenencontroller_nicht_aus_der_schreibweise():
    # Im AD heisst das Konto acc13, angemeldet wird mit ACC13.
    assert _pruefe(Kdc(salz="HAUS.LOCALacc13"), benutzer="ACC13")[0] == "ok"


def test_gesperrtes_konto_und_abgelaufenes_passwort_sind_kein_technischer_fehler():
    assert _pruefe(Kdc(fehler=18)) == ("falsch", "Konto gesperrt, deaktiviert oder abgelaufen")
    assert _pruefe(Kdc(fehler=23)) == ("falsch", "Passwort abgelaufen")


def test_technische_fehler():
    assert _pruefe(Kdc(fehler=68)) == ("fehler", "Falscher Domänenname (Realm)")
    assert _pruefe(Kdc(fehler=99))[0] == "fehler"


def test_gegenstelle_die_das_eingegebene_passwort_nicht_kennt_wird_abgelehnt():
    status, grund = _pruefe(Kdc(fremd=True))
    assert status == "fehler" and "passt nicht" in grund


def test_antwort_muss_zur_anfrage_gehoeren():
    kdc = Kdc()
    kdc.alte_nonce = 4711                                 # wieder eingespielte alte Antwort
    assert _pruefe(kdc)[0] == "fehler"


def test_absichtlich_teure_schluesselableitung_wird_abgelehnt():
    kdc = Kdc()
    kdc.iterationen = 0x7FFFFFFF
    status, grund = _pruefe(kdc)
    assert status == "fehler" and "unzulässige" in grund and kdc.anfragen == 1
    kdc2 = Kdc()
    kdc2.iterationen = 4096
    assert _pruefe(kdc2)[0] == "ok"


def test_konto_ohne_vorab_anmeldung():
    kdc = Kdc(ohne_vorab=True, salz="HAUS.LOCALACC13")
    assert _pruefe(kdc) == ("ok", "")
    assert _pruefe(kdc, passwort="falsch")[0] == "falsch"


def test_nicht_erreichbar_ist_ein_netzfehler():
    with pytest.raises(OSError):
        k.pruefe("127.0.0.1", 1, "haus.local", "ACC13", "x", timeout=2)


def test_erreichbar():
    kdc = Kdc()
    assert k.erreichbar("127.0.0.1", kdc.port, "haus.local", timeout=5)[0] is True
    assert k.erreichbar("127.0.0.1", Kdc(fehler=68).port, "haus.local", timeout=5)[0] is False


# --- Einbindung in die AD-Anmeldung ---------------------------------------------

def _cfg(kdc, **zusatz):
    return ad_login.einstellungen({"ad_enabled": True, "ad_verfahren": "kerberos", "ad_server": ["127.0.0.1"],
                                   "ad_domain": "haus.local", "ad_port": kdc.port, "ad_namen_ansehen": ["ACC"],
                                   **zusatz})


def test_ad_anmeldung_ueber_kerberos():
    kdc = Kdc()
    assert ad_login.anmelden("ACC13", "Sommer2026!", _cfg(kdc)) == ("ok", "")
    assert ad_login.anmelden("ACC13", "falsch", _cfg(kdc))[0] == "falsch"
    assert ad_login.verbindung_testen(_cfg(kdc))["ok"] is True


def test_kerberos_braucht_den_vollen_domaenennamen_und_port_88():
    assert ad_login.einstellungen({"ad_verfahren": "kerberos"})["port"] == 88
    assert ad_login.einstellungen({"ad_verfahren": "kerberos", "ad_port": 636})["port"] == 88
    status, grund = ad_login.anmelden("ACC13", "x", _cfg(Kdc(), ad_domain="HAUS"))
    assert status == "fehler" and "vollen Domänennamen" in grund


def test_kerberos_nicht_erreichbar():
    cfg = ad_login.einstellungen({"ad_enabled": True, "ad_verfahren": "kerberos", "ad_server": ["127.0.0.1"],
                                  "ad_domain": "haus.local", "ad_port": 1, "ad_namen_ansehen": ["ACC"]})
    assert ad_login.anmelden("ACC13", "x", cfg)[0] == "fehler"
    assert ad_login.verbindung_testen(cfg)["ok"] is False
