# Lab-Deployment dus-lab-sar — API + MCP (rootless)

Rootless Betrieb von REST-API (uvicorn, `127.0.0.1:8100`), MCP-Server
(Streamable HTTP, `127.0.0.1:8200`) und Caddy-TLS-Proxy (podman quadlet,
`:8443` API / `:9443` MCP) als User `jschaef`. Die Streamlit-UI und der
System-nginx (`:443`) bleiben unangetastet.

## Architektur

```
Client (VPN) ── https://dus-lab-sar.lab.dus.suse.com
   :443  nginx (root, unverändert)  → 127.0.0.1:8501  Streamlit-UI
   :8443 caddy (rootless podman)    → 127.0.0.1:8100  REST-API (eigene Token-Auth)
   :9443 caddy (rootless podman)    → 127.0.0.1:8200  MCP (statisches Bearer-Gate)
   :8444 nginx (root)               → 127.0.0.1:3100  Web-Frontend (Next.js → sar-web-api :8300)
```

MCP → API läuft lokal über `127.0.0.1:8100` mit dem Service-Account
`mcp-agent` (admin, wird vom Deploy-Skript angelegt).

Das Web-Frontend (Repo sarfile_analyzer_web, `~/data1/sarfile_analyzer_web`)
hat ein eigenes Deployment: `deployment/lab/README.md` und `deploy.sh` dort.
Es nutzt dieselbe `data.db`, dasselbe `code/upload` und dasselbe venv wie
dieses Repo; `deploy.sh` hier startet dessen Backend `sar-web-api` mit neu,
damit es den aktuellen Code lädt.

### System-nginx (Web-UI, root-verwaltet, unabhängig von diesem Deploy)

Die Streamlit-Web-UI läuft weiter über den System-nginx auf `:443` — separat
vom rootless Caddy (der nur `:8443`/`:9443` bedient). Config:
`/etc/nginx/conf.d/sarfile-analyzer.conf`, Referenzkopie im Repo:
[`nginx-sarfile-analyzer-ui.conf`](nginx-sarfile-analyzer-ui.conf). Ein
`server`-Block, `:443 ssl` → `proxy_pass http://127.0.0.1:8501` mit
WebSocket-Upgrade (für Streamlit nötig) und `client_max_body_size 2048M` (große
SAR-Uploads über die UI). Eigenes nginx-Cert unter `/etc/nginx/ssl/`
(unabhängig vom root-signierten Caddy-Cert). Kein Port-80-Redirect. Änderungen
als root: `sudo nginx -t && sudo systemctl reload nginx`.

## Deployment / Update (rootless, idempotent)

```bash
ssh jschaef@dus-lab-sar.lab.dus.suse.com
~/data1/sarfile_analyzer_ng/deployment/lab/deploy.sh
```

Das Skript: `git pull` → pip-Deps → Secrets/Env-Dateien (nur falls fehlend)
→ `mcp-agent` anlegen → user-Units `sar-api`/`sar-mcp` → Caddy-Quadlet →
Linger → Health-Check. Am Ende gibt es das MCP-Gate-Token aus.

Streamlit startet es nicht neu. Nach Änderungen in `code/` oder an dessen
Paketen: `sudo systemctl restart sarfile-analyzer`.

### Lokal geschützte Datei (skip-worktree)

Eine getrackte Datei weicht auf dem Server absichtlich vom Repo ab und ist mit
dem skip-worktree-Bit vor `git pull` geschützt: **`code/data.db`**, die
produktive DB mit den echten Benutzern (im Repo nur der Seed).

`code/config.py` war bis zum 21.10.2026 ebenfalls geschützt (gepatchter
Default für `admin_email`). Das ist nicht mehr nötig, das Bit ist entfernt:
die Kontaktadresse steht jetzt in den Laufzeit-Einstellungen (nächster
Abschnitt). `config.py` **nicht** wieder patchen oder schützen.

Kontrolle (`S` = skip-worktree, erwartet nur `code/data.db`):

```bash
cd ~/data1/sarfile_analyzer_ng
git ls-files -v | grep '^S'
```

`git status` und `git diff` zeigen geschützte Dateien **nicht** an. Ob die
Server-DB vom Seed abweicht (erwartet: ja), sieht man nur direkt gegen den
Commit:

```bash
git show HEAD:code/data.db | cmp -s - code/data.db || echo "data.db weicht vom Seed ab"
```

Vor einem Update prüfen, ob die neuen Commits die geschützte Datei berühren.
`git status` meldet „up to date" nur gegen den zuletzt geholten Stand, deshalb
zuerst `fetch`:

```bash
git fetch
git diff --name-only HEAD origin/main | grep code/data.db
```

Taucht `code/data.db` dort auf, verweigert `git pull` (und damit `deploy.sh`)
den Merge, obwohl `git status` sauber aussieht. Dann die DB **zuerst sichern**,
erst danach den Schutz aufheben, und nach dem Pull die Sicherung
**unverändert** zurückspielen — die Server-DB ist maßgeblich. Zwischen
`checkout` und Zurückkopieren sehen laufende Dienste die Seed-DB, also zügig
arbeiten oder Streamlit und `sar-api` vorher stoppen:

```bash
cp code/data.db ~/data.db.lokal
git update-index --no-skip-worktree code/data.db
git checkout code/data.db
git pull
cp ~/data.db.lokal code/data.db
git update-index --skip-worktree code/data.db
```

Neue Seed-Zeilen aus dem Repo ergänzt `deploy.sh` (Schritt 4b) idempotent,
dafür muss der Repo-Seed nie auf den Server. Niemals `git checkout
code/data.db` ohne vorherige Sicherung — das ersetzt die echten Benutzer durch
den Seed.

Das Bit ist rein lokal: es wird weder gepusht noch geklont und muss nach jedem
Neuaufbau neu gesetzt werden (siehe Desaster-Recovery, Schritt 4).
`--assume-unchanged` ist dafür **nicht** geeignet — das ist nur ein
Performance-Hinweis, den Git selbst wieder verwerfen kann.

### Laufzeit-Einstellungen (Kontaktadresse, Limits, Redis)

Kontakt (`admin_email`, `admin_communication`), Limits (`max_header_count`,
`cols_per_line`), die Redis-Verbindung (`redis_enabled`, `redis_host`,
`redis_port`, `redis_user`, `redis_password`) und die Links zwischen den
Oberflächen (`web_frontend_url` in der Streamlit-Sidebar, `streamlit_url` im
Header des Web-Frontends; leer = kein Link) liegen in
`~/data1/sarfile_analyzer_ng/code/upload/config/settings.json`. Die Werte
haben Vorrang vor den Umgebungsvariablen und gelten ohne Neustart für
Streamlit, API und sar-web-api: `config.py` prüft bei jedem Zugriff die
Änderungszeit der Datei. Die Datei ist nur für `jschaef` lesbar (`0600`),
weil sie das Redis-Passwort enthalten kann.

Auf dus-lab-sar gesetzt (21.10.2026):

| Setting | Wert |
|---|---|
| `admin_email` | `jochen.schaefer@suse.com` |
| `web_frontend_url` | `https://dus-lab-sar.lab.dus.suse.com:8444` |
| `streamlit_url` | `https://dus-lab-sar.lab.dus.suse.com` |

Im Web-Frontend (sarfile_analyzer_web) setzt ein Admin die Werte unter
*Admin › Settings*. Solange es auf dem Server nicht läuft, per
Kommandozeile — `UPLOAD_DIR` muss auf dasselbe Verzeichnis zeigen wie bei
Streamlit (`code/upload`) und API (`api.env`):

```bash
cd ~/data1/sarfile_analyzer_ng/code
# setzen (validiert, schreibt atomar mit 0600)
UPLOAD_DIR=$PWD/upload venv/bin/python -c 'import config; print(config.update_settings({"admin_email": "jochen.schaefer@suse.com"}))'
# entfernen: zurück auf Umgebungsvariable bzw. Default
UPLOAD_DIR=$PWD/upload venv/bin/python -c 'import config; print(config.update_settings({"admin_email": None}))'
# anzeigen
cat upload/config/settings.json
```

Mehrere Werte gehen in einem Aufruf, z. B.
`{"max_header_count": 8, "cols_per_line": 3}`. Ungültige Werte (falscher Typ,
außerhalb der Grenzen, keine E-Mail-Adresse) lehnt `update_settings` mit
einem `ValueError` ab, ohne etwas zu schreiben.

## Einmalige Root-Schritte

Caddy braucht ein eigenes Server-Zertifikat unter
`~/sar-analyzer/certs/server.{crt,key}.pem`. Aktuell liegt dort ein
**direkt von der Root-CA** signiertes Leaf-Zertifikat (SAN
`DNS:dus-lab-sar.lab.dus.suse.com, IP:10.156.60.24`, mit AKI, strict-clean):

- `server.crt.pem` = **nur das Leaf** (keine Fullchain — die Root ist der
  Vertrauensanker beim Client, es gibt keine Zwischen-CA).
- `server.key.pem` = passender Private Key, `chmod 600`.

Da root-signiert und strict-sauber, braucht der stdio-Client **kein**
`SAR_MCP_TLS_RELAX_STRICT`. Client-Trust weiterhin nur die Root-CA
(`premium-support-dus-ca.pem`).

Cert bauen (Extension-Datei mit `subjectAltName = @alt` /
`[alt]\nDNS.1=...\nIP.1=...`, dazu `authorityKeyIdentifier=keyid,issuer`,
`subjectKeyIdentifier=hash`, `basicConstraints=CA:FALSE`,
`extendedKeyUsage=serverAuth`), von der Root-CA signieren, dann nach
`~/sar-analyzer/certs/` kopieren und `systemctl --user restart sar-caddy`.
Prüfen: `openssl verify -x509_strict -verify_hostname dus-lab-sar.lab.dus.suse.com
-CAfile <root-ca> server.crt.pem` muss OK sein.

Frühere Variante (überholt): eine Kopie des nginx-Certs (`/etc/nginx/ssl`,
root-only) — die war von der Sub-CA signiert und **nicht** strict-clean
(basicConstraints nicht critical), daher der Relax-Workaround. Mit dem
root-signierten Cert entfällt das.

## Secrets (alle unter ~/.config/sar-analyzer/, chmod 600)

| Datei | Inhalt |
|---|---|
| `api.env` | `SAR_API_SECRET` (HMAC für API-Tokens), `UPLOAD_DIR` |
| `mcp.env` | API-URL + `mcp-agent`-Credentials, MCP-Host/Port, Output-Dir |
| `caddy.env` | `SAR_MCP_GATE_TOKEN` (statisches Bearer-Gate am :9443) |

Anzeigen: `grep SAR_MCP_GATE_TOKEN ~/.config/sar-analyzer/caddy.env`

## Reboot-Persistenz (was startet nach einem Neustart automatisch)

Zwei Ebenen, beide aktiv:

**System-Units (root, `systemctl is-enabled` = enabled):**

| Unit | Zweck | Repo-Referenz |
|---|---|---|
| `sarfile-analyzer.service` | Streamlit-UI via `screen` → `127.0.0.1:8501`, `Restart=always`, `WantedBy=multi-user.target` | [`sarfile-analyzer.service`](sarfile-analyzer.service) |
| `nginx.service` | Reverse Proxy `:443` → 8501 | [`nginx-sarfile-analyzer-ui.conf`](nginx-sarfile-analyzer-ui.conf) |
| `redis@sar-crafter.service` | Redis-Cache (Parquet), von der App genutzt | — |

**User-Units (rootless `jschaef`, laufen nach Reboot dank `Linger=yes`):**

| Unit | Zustand | Autostart über |
|---|---|---|
| `sar-api.service` | enabled | `WantedBy=default.target` |
| `sar-mcp.service` | enabled | `WantedBy=default.target` |
| `sar-caddy.service` | `generated` (normal für Quadlets) | `[Install] WantedBy=default.target` im `.container` |

Voraussetzung für die User-Ebene: `loginctl show-user jschaef -p Linger` = `yes`
(sonst laufen die User-Units erst beim nächsten Login an, nicht beim Boot).
`deploy.sh` setzt Linger idempotent.

Prüfen nach einem Reboot:
```bash
systemctl is-active sarfile-analyzer nginx redis@sar-crafter
systemctl --user is-active sar-api sar-mcp sar-caddy
```

## Backup (was für einen vollständigen Wiederaufbau gesichert sein muss)

Der Code + `deployment/lab/` liegen in Git. Wichtig zu `data.db`: die im Repo
versionierte `code/data.db` ist ein **Seed** (nur `admin` + 39 Headings + 294
Metrics, keine anderen Benutzer). Auf dem Server enthält `data.db` die **echten
Benutzer** und ist mit `git update-index --skip-worktree code/data.db`
geschützt, damit `git pull` sie nie überschreibt — diese produktive `data.db`
gehört ins Backup (das Repo-Seed reicht dafür nicht).

Ebenfalls nicht in Git: die Laufzeit-Einstellungen in
`code/upload/config/settings.json` (siehe „Laufzeit-Einstellungen"). Kein
Datenverlust-Risiko, aber ohne gesicherte Datei zeigen Hilfe- und Info-Seite nach
einem Neuaufbau wieder `admin@example-org.com` als Kontaktadresse an.

Was ins Backup gehört (nicht bzw. nur als Seed in Git):

| Pfad | Inhalt | Im DR ohne Backup |
|---|---|---|
| `~/data1/sarfile_analyzer_ng/code/data.db` | **echte Analyzer-Benutzer** (userstable) | Repo-Checkout liefert nur `admin` + Metadaten; `deploy.sh` ergänzt `mcp-agent` — alle anderen Benutzer wären weg |
| `~/data1/sarfile_analyzer_ng/code/upload/config/settings.json` | Laufzeit-Einstellungen: Kontaktadresse, Limits, ggf. Redis-Zugang (`0600`) | Default `admin@example-org.com` — Benutzer bekommen eine falsche Kontaktadresse angezeigt; Werte neu setzen |
| `~/.config/sar-analyzer/*.env` | Secrets (API-HMAC, mcp-agent-Pw, Gate-Token; `web.env`: Session-Secret des Web-Frontends) | `deploy.sh` erzeugt neue → alle Client-Tokens neu verteilen |
| `~/sar-analyzer/certs/server.{crt,key}.pem` | TLS-Cert/Key (root-signiert) | neu von der Root-CA ausstellen (Rezept: `sar-cert-root-signiert`) |
| `~/data1/sarfile_analyzer_ng/code/upload/<user>/` | hochgeladene SAR-Dateien + Parquet | Nutzerdaten, erneut hochladbar |

Mindest-Backup für schmerzfreien Wiederaufbau: die produktive **`data.db`** und
**`~/.config/sar-analyzer/`**. (Header-/Metrik-Metadaten kommen notfalls aus dem
Repo-Seed, die echten Benutzer nur aus dem Backup.)

## Client-Zugriff (VPN nötig)

- API: `https://dus-lab-sar.lab.dus.suse.com:8443/api/v1/...`
  (Login `POST /token` mit Analyzer-Benutzer)
- MCP: `https://dus-lab-sar.lab.dus.suse.com:9443/mcp`
  mit Header `Authorization: Bearer <SAR_MCP_GATE_TOKEN>`
- TLS: Server liefert das interne Cert; Clients brauchen die CA
  (`~/certs/premium-support-dus-ca.pem` auf dem Mac):
  Python `SSL_CERT_FILE=...`, Node/Claude `NODE_EXTRA_CA_CERTS=...`

Claude-Code-Beispiel:

```bash
claude mcp add --transport http sar-analyzer https://dus-lab-sar.lab.dus.suse.com:9443/mcp --header "Authorization: Bearer <TOKEN>"
```

## Desaster-Recovery (Neuaufbau von Null)

1. VM mit SLES 15-SP6+, User jschaef, podman, git, python3.12
2. `git clone git@github.com:jschaef/sarfile_analyzer_ng.git ~/data1/sarfile_analyzer_ng`
3. `cd ~/data1/sarfile_analyzer_ng/code && python3.12 -m venv venv && venv/bin/pip install -r requirements.txt`
4. `data.db`: der Checkout bringt den Seed (admin + Headings + Metrics) mit.
   Für die echten Benutzer die produktive `data.db` aus dem Backup einspielen und
   auf dem Server `git update-index --skip-worktree code/data.db` setzen.
   Kontrolle: `git ls-files -v | grep '^S'` zeigt `code/data.db`.
   Laufzeit-Einstellungen: `code/upload/config/settings.json` aus dem Backup
   zurückspielen (`chmod 600`) oder die Werte neu setzen (siehe
   „Laufzeit-Einstellungen") — sonst zeigen Hilfe- und Info-Seite
   `admin@example-org.com` an. `config.py` bleibt unverändert und ungeschützt
5. Streamlit-UI (unabhängig von API/MCP): System-Unit + nginx-Vhost als root
   installieren — `sudo cp deployment/lab/sarfile-analyzer.service /etc/systemd/system/`,
   `sudo cp deployment/lab/nginx-sarfile-analyzer-ui.conf /etc/nginx/conf.d/sarfile-analyzer.conf`,
   nginx-Cert unter `/etc/nginx/ssl/` bereitstellen, dann
   `sudo systemctl enable --now sarfile-analyzer`, `sudo nginx -t && sudo systemctl reload nginx`,
   `sudo systemctl enable --now redis@sar-crafter`
6. TLS-Cert für Caddy nach `~/sar-analyzer/certs/server.{crt,key}.pem` (aus Backup
   oder neu von der Root-CA, Rezept: concepts `sar-cert-root-signiert`)
7. `deployment/lab/deploy.sh` ausführen (Secrets aus Backup wiederherstellen ODER
   neu erzeugen lassen → dann neue Tokens an Clients verteilen; setzt Linger, startet
   user-Units + Caddy)
8. Test: `curl https://…:8443/api/v1/health` + MCP-Smoke (`deployment/lab/mcp_smoke_lab.py`)

## Troubleshooting

```bash
systemctl --user status sar-api sar-mcp sar-caddy
journalctl --user -u sar-api -n 50
podman logs systemd-sar-caddy | tail -20
```

- Bokeh-PNG/PDF braucht Firefox auf dem Host (vorhanden) — Fallback Chrome
- `GET /mcp` antwortet absichtlich 405 (kein Idle-SSE-Stream, VPN/NAT)
- MCP-Client-Fehler 401 → Gate-Token prüfen; 502 → `sar-mcp` down

### Viele Firefox-Prozesse unter `sarfile-analyzer.service` — normal

Der Bokeh-Export hält einen Pool warmer Selenium-Driver
([`code/driver_pool.py`](../../code/driver_pool.py)): `min(CPUs/2, 4)` Instanzen,
auf dus-lab-sar also **3** headless Firefox samt `geckodriver` und deren
`-contentproc`-Kindern. Das ist gewollt und nach oben begrenzt — Firefox zu
starten dauert Sekunden, deshalb bleiben sie stehen.

Was **nicht** normal war: der Pool beendet seine Driver nie (`driver.quit()`
läuft nur im Zweig „Driver bereits tot"), also killt systemd beim Stop die
cgroup und `geckodriver` räumt sein Profilverzeichnis nicht mehr weg. Pro
Neustart blieben so ~3 × 80 MB in `/tmp/rust_mozprofileXXXX` liegen; bis zum
27.07.2026 hatten sich 10 Verzeichnisse / 960 MB angesammelt (ältestes vom
21.04.). SLES putzt `/tmp` nicht automatisch.

Behoben durch `PrivateTmp=true` in der Unit: der Dienst bekommt ein eigenes
`/tmp`, das systemd bei jedem Stop verwirft — das greift auch, wenn der Prozess
hart stirbt und kein Aufräumcode mehr liefe. Geprüft: der `screen`-Socket liegt
in `/run/uscreens`, nicht in `/tmp`, `screen -r sar-analyzer` funktioniert
weiterhin.

Gesetzt in **beiden** Diensten mit Driver-Pool:

| Unit | Pool | `PrivateTmp` |
|---|---|---|
| `sarfile-analyzer.service` (System, root) | [`code/driver_pool.py`](../../code/driver_pool.py) | ja |
| `sar-api.service` (User, rootless) | [`api/rendering.py`](../../api/rendering.py) | ja |
| `sar-mcp.service` | keiner — ruft nur die API über HTTP | nicht nötig |

Ende-zu-Ende verifiziert am 28.07.2026 gegen `sar-api` mit aktivem
`PrivateTmp`: xz-Upload (13442 Zeilen, 31 Header, keine Warnungen) → Bokeh-PNG
`HTTP 200`, 62 KB, 1200×400 — und während ein `geckodriver` lief, blieb das
Host-`/tmp` bei **0** Profilverzeichnissen. Beachte: nur `/tmp` ist isoliert,
die Prozesse bleiben in `ps` normal sichtbar.

Kontrolle (soll dauerhaft `0` bleiben, auch nach Neustarts):

```bash
ls -d /tmp/rust_mozprofile* 2>/dev/null | wc -l
```
