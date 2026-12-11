#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
karmazyn_listener.py — most KarmazynOs ↔ Karmin_Ae przez Karmin_DB (Cynober).

Start:
  cd C:\\Users\\drwis\\Karmin_Ae
  python karmazyn_listener.py --host 127.0.0.1 --port 7777

  albo z domyślnym profilem Cynober:
  python karmazyn_listener.py

Pętla:
  1. Połącz z cynober_server.py (ten sam host:port co KarmazynOs w QEMU)
  2. Co POLL_SEC sprawdź ZNAJDŹ GDZIE "typ" = "karmazyn_zapytanie" ORAZ "status" = "oczekuje"
  3. Dla każdego zapytania: wyślij do Holona, zapisz odpowiedź, ustaw status = "gotowe"
  4. Błąd LLM → status = "błąd", odpowiedź = opis błędu

Wyjście: Ctrl+C lub kill.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.chdir(ROOT)

DBASE = os.environ.get("HOLON_KARMIN_PATH") or os.environ.get("DBASE_ROOT") or r"C:\Users\drwis\DBase"
if DBASE not in sys.path:
    sys.path.insert(0, DBASE)

POLL_SEC = float(os.environ.get("KM_POLL_SEC", "3"))
MAX_TEKST = 8000  # limit treści pytania
# Wspólny świat z płytą (KARMAZYN_AGENT_WORLD w shellu). Bez świata każde
# połączenie ma własny, efemeryczny magazyn i pytania płyty są niewidoczne.
KM_WORLD = os.environ.get("KM_WORLD", "").strip() or "karmin_ae"


def _esc(val: str) -> str:
    return (
        (val or "")
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", " ")
        .replace("\n", " ")
    )[:MAX_TEKST]


def _unesc(val: str) -> str:
    """Odwrotność `_esc`: KarminQL zapisuje `\\"` i `\\\\` w wartości dosłownie."""
    out = []
    it = iter(val or "")
    for ch in it:
        if ch == "\\":
            nxt = next(it, None)
            if nxt in ('"', "\\"):
                out.append(nxt)
            else:
                out.append("\\" + (nxt or ""))
        else:
            out.append(ch)
    return "".join(out)


# Podpis odpowiedzi kluczem węzła (Ed25519, karmazyn_identity z DBase). Płyta
# odrzuca odpowiedź bez ważnego podpisu zaufanego węzła: bez tego każdy klient
# świata szyny mógł wpisać status "gotowe" i dowolną odpowiedź.
ANSWER_DOMAIN = b"karmazyn-agent-answer-v1\0"


def answer_message(world: str, bubble: str, question: str, status: str, answer: str) -> bytes:
    """Treść podpisu: domena, potem pola z długością (u32 BE) w UTF-8.

    Pola są w postaci, którą płyta odczyta: pytanie i odpowiedź po `_unesc`
    tego, co leży w Karmin_DB. Nazwa bąbla i pytanie w podpisie wiążą
    odpowiedź z tym jednym zapytaniem.
    """
    out = bytearray(ANSWER_DOMAIN)
    for field in (world, bubble, question, status, answer):
        b = field.encode("utf-8")
        out += len(b).to_bytes(4, "big") + b
    return bytes(out)


def _identity():
    from karmazyn_identity import load_or_create_identity
    return load_or_create_identity()


def write_signed(client, ident, bname: str, question: str, status: str, text: str) -> None:
    """Zapisuje odpowiedź, klucz i podpis, a status na końcu (płyta czyta
    odpowiedź dopiero przy statusie końcowym)."""
    bn = _esc(bname)
    stored = _esc(text)
    seen = _unesc(stored)  # dokładnie to, co płyta odczyta
    sig = ident.sign(answer_message(KM_WORLD, bname, question, status, seen))
    q(client, f'ZAKTUALIZUJ "odpowiedź" = "{stored}" W "{bn}"')
    q(client, f'ZAKTUALIZUJ "klucz" = "{ident.pk.hex()}" W "{bn}"')
    q(client, f'ZAKTUALIZUJ "podpis" = "{sig.hex()}" W "{bn}"')
    q(client, f'ZAKTUALIZUJ "status" = "{_esc(status)}" W "{bn}"')


def q(client, kql: str) -> dict:
    """Kwerenda w świecie szyny; WYBIERZ ŚWIAT w każdej (przeżywa ponowne połączenie)."""
    # Serwer rozpoznaje WYBIERZ ŚWIAT tylko jako osobne zapytanie, nie linię skryptu.
    for text in (f'WYBIERZ ŚWIAT "{_esc(KM_WORLD)}"', kql):
        res = client.query(text)
        for r in res.get("results", []):
            if r.get("status") == "error":
                raise RuntimeError(f"Karmin_DB: {r.get('message')}")
    return res


def build_llm() -> object | None:
    try:
        from holon_llm import build_llm_client
        return build_llm_client()
    except Exception as e:
        print(f"[listener] brak LLM: {e}", flush=True)
        return None


def ask_llm(llm, tekst: str) -> str:
    if llm is None:
        return "(brak LLM — ustaw HOLON_LLM_BACKEND / API key)"
    try:
        return llm.chat_completion(
            [{"role": "user", "content": tekst}],
            temperature=0.7,
            max_tokens=2048,
        )
    except Exception as e:
        raise RuntimeError(f"LLM error: {e}") from e


def process_request(client, llm, bname: str, tekst: str, ident) -> None:
    """Przetworz jedno zapytanie i zapisz podpisaną odpowiedź do Karmin_DB."""
    bn = _esc(bname)
    # oznacz jako "przetwarza" żeby inne instancje go nie wzięły
    q(client, f'ZAKTUALIZUJ "status" = "przetwarza" W "{bn}"')

    try:
        odpowiedź = ask_llm(llm, tekst)
        write_signed(client, ident, bname, tekst, "gotowe", odpowiedź)
        print(f"[listener] ✓ {bname[:24]}… → {len(odpowiedź)} znaków (podpisane)", flush=True)
    except Exception as e:
        err = str(e)[:500]
        write_signed(client, ident, bname, tekst, "błąd", err)
        print(f"[listener] ✗ {bname[:24]}… błąd: {err[:80]}", flush=True)


def find_pending(client) -> list[tuple[str, str]]:
    """Zwraca listę (bąbel, tekst) dla oczekujących zapytań."""
    try:
        res = q(
            client,
            'WYPISZ "BĄBEL", "tekst" GDZIE "typ" = "karmazyn_zapytanie" ORAZ "status" = "oczekuje"',
        )
    except Exception as e:
        print(f"[listener] błąd poll: {e}", flush=True)
        return []

    # WYPISZ … GDZIE → jeden wynik PROJECT_WHERE, wiersze w "rows"
    out = []
    for result in res.get("results", []):
        if result.get("status") == "error":
            print(f"[listener] błąd poll: {result.get('message')}", flush=True)
            continue
        for r in result.get("rows") or []:
            bname = r.get("BĄBEL") or r.get("bąbel") or r.get("bubble") or ""
            tekst = r.get("tekst") or ""
            if bname and tekst:
                out.append((str(bname), _unesc(str(tekst))))
    return out


def run(host: str, port: int) -> None:
    from cynober_client import CynoberClient

    print(f"[listener] łączę z {host}:{port}…", flush=True)
    client = CynoberClient(host=host, port=port).connect()
    print(f"[listener] połączono (świat {KM_WORLD}). Nasłuchuję zapytań z KarmazynOs…", flush=True)

    ident = _identity()
    print(f"[listener] podpis odpowiedzi: {ident.fingerprint} (node {ident.node_id})", flush=True)

    llm = build_llm()
    if llm is not None:
        print(f"[listener] LLM: {getattr(llm, 'model', '?')}", flush=True)

    try:
        while True:
            pending = find_pending(client)
            for bname, tekst in pending:
                print(f"[listener] zapytanie: {bname[:24]}… \"{tekst[:60]}\"", flush=True)
                try:
                    process_request(client, llm, bname, tekst, ident)
                except Exception as e:
                    print(f"[listener] wyjątek przy {bname}: {e}", flush=True)
            time.sleep(POLL_SEC)
    except KeyboardInterrupt:
        print("\n[listener] zatrzymano", flush=True)
    finally:
        client.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="KarmazynOs ↔ Karmin_Ae listener przez Cynober"
    )
    parser.add_argument("--host", default=os.environ.get("KARMAZYN_DB_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("KARMAZYN_DB_PORT", "7777")))
    args = parser.parse_args()
    run(args.host, args.port)


if __name__ == "__main__":
    main()
