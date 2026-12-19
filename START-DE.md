# Memecoin-Paper: Schnellstart

Nur Simulation. Kein Börsenkonto, keine Wallet-Verbindung, kein privater Schlüssel.
Python 3.10+; keine Drittanbieterpakete.

```sh
python -B -m unittest -v
python paper.py init
python paper.py status
python scout.py
```

Der lokale Saldo startet bei 200 USD, je 100 USD für Scout und Copy. Mehrfaches
`init` setzt die Datenbank nicht zurück. Der Scout meldet Kandidaten aus öffentlichen
Marktdaten, erzeugt aber keine Käufe. Der Simulator bucht nur aus geprüften,
zeitnahen zweiseitigen Quotes und belegten Risikodaten. Die automatische
Beschaffung sämtlicher Risikodaten und ein dauerhafter Ausführungsdienst sind
in diesem Starter noch nicht vorhanden.

## Helius erst nach HTTPS-Deployment umstellen

- **Webhook URL**: `https://<deine-öffentliche-domain>/helius`.
  Das ist ein Formatbeispiel, keine einsatzfähige URL.
- **Authentication Header**: Ein neu erzeugter zufälliger Wert, exakt derselbe
  wie in der geheimen Server-Variable `PAPER_HELIUS_AUTH`. Kein `Bearer`-Präfix
  hinzufügen. Erzeugung direkt in einer sicheren Umgebung, etwa mit Python:
  `python -c "import secrets; print(secrets.token_urlsafe(32))"`.
  Nicht in Chat, Repositories, Logdateien oder URLs kopieren.
- **Typ**: Enhanced, Mainnet, nur SWAP und nur die gewünschten öffentlichen
  Quell-Wallet-Adressen. Dieselben Adressen in `PAPER_WATCH_WALLETS` mit Komma
  trennen. Keine privaten Schlüssel, Helius-API-Keys oder Seed-Phrasen nötig.
- Den Dienst mit `python paper.py serve` im Host starten. Er bindet nur
  `127.0.0.1:8790`. Einen echten HTTPS-Reverse-Proxy vorschalten und nur
  POST /helius weiterleiten; Limits und Überwachung im Proxy setzen.
  SQLite muss auf persistentem Speicher liegen. Keine Testdatenbank veröffentlichen.
- Erst nach einem Test mit korrektem und falschem Header auf die öffentliche
  URL umstellen. Den Header nicht in den Proxy-Logs speichern. Der Empfänger
  quittiert nur dauerhaft aufgenommene Daten. Abgelehnte, alte oder nicht
  eindeutig zuordenbare Transaktionen führen zu keinem Paper-Einstieg.

Siehe Helius: https://www.helius.dev/docs/faqs/webhooks
