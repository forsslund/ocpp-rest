# Loggbok

Nyaste posten sist. Historiken före 2026-10-15 finns i labbrepots
(`ocpplab`) `LOGBOOK.md`, framför allt 2026-08-26 till 2026-09-02.

## 2026-10-15 — eget repo

Koden flyttad hit från `ocpplab/ocpp-rest` med ren historik, version 0.2.

- Boxarnas riktiga id i tester, fixturer och README är utbytta mot
  `SIM-AURA-6` och `SIM-DAWN-1`. Alla 39 tester går igenom efter bytet.
- Licensfältet `AGPL-3.0-or-later` är borttaget ur `pyproject.toml`.
  Gatewayn ska ha en öppnare licens än LeanCPMS; vilken är inte vald.
- Hårdvaruanteckningarna (`ocpp-rest-underlag.md`) ligger kvar i labbrepot.
  De innehåller labbservrar, nätadresser och riktiga id och behöver rensas
  innan de kan flyttas hit.
- Inför publicering: README nämner labbservern (storboxen) och
  WireGuard-adresser i avsnittet om hårdvarutest.

Nästa steg enligt byggordningen: köra gatewayn obevakat på en riktig box.
Kvar att visa på hårdvara: dödmansgreppet, paus på 0 A, långa sessioner och
flappandet vid profilsändning.

## 2026-10-19 — PRD-skiva 0 utan hårdvara: SQLite, wire-loggen som filer, `--sim`, färre profilsändningar

Gjort (gren `slice0-sqlite-sim`, version 0.3.0):

- **SQLite i stället för Postgres** (architecture §4.3). En fil,
  `DATABASE_PATH` (standard `./ocpp-rest.sqlite3`), WAL och
  `synchronous=FULL`. Alla satser körs på en egen tråd, så event-loopen
  blockeras inte och det finns bara en skrivare. `seq` är AUTOINCREMENT:
  ökar alltid, återanvänds aldrig och får inga luckor med en skrivare.
  FULL i stället för den vanliga NORMAL: vid strömavbrott kan NORMAL tappa
  de sista commitarna, och en konsument som redan läst de `seq`-numren
  skulle hoppa över de nya händelser som får samma nummer. Migreringarna
  börjar om på 0001; labbdatabaserna migreras inte. Postgres är helt
  borttaget (psycopg ut), `DATABASE_URL` ignoreras med en varning. Testerna
  behöver ingen databasserver längre: varje test får en egen fil.
- **Wire-loggen är filer**: `WIRE_LOG_DIR/<laddbox>/<datum>.jsonl`
  (standard `./wire`, UTC-datum), samma radformat som replay-fixturerna,
  så en inspelad dag kan spelas upp direkt (testat). `WIRE_LOG_RETENTION_DAYS`
  raderar gamla dagfiler varje timme. `GET /wire` läser filerna; raderna har
  samma fält som förut utom det interna `id`. Laddbox-id kodas till en säker
  katalog, så ett id från en okänd box kan inte ta sig ut ur katalogen.
- **`--sim`-läge**: `ocpp-rest --sim scenario.yaml` (eller `OCPP_REST_SIM`)
  kör scenariots simboxar i samma process. De ansluter via loopback till
  gatewayns egen OCPP-lyssnare, så allt ovanför websocketen är samma kod som
  för riktiga boxar och alla egenheter finns kvar. Styrning under `/sim/...`
  (plug, unplug, car, drop-link, restore-link), monterat bara i sim-läge.
  Id måste börja med `SIM-`. Simboxen har ingen tidsacceleration.
  `tools/simbox.py` har flyttat till `ocpp_rest/simbox.py`; den gamla vägen
  finns kvar som kommandorad.
- **Färre profilsändningar** (labbfyndet 2026-09-02: Aura fw 155 flappar
  Charging ↔ SuspendedEVSE i ~6 s vid varje SetChargingProfile, ~25 %
  energiförlust). En `PUT …/limit`, `DELETE …/limit` eller TTL-utgång som
  inte ändrar amps, faser, stackLevel eller fönster skickar ingenting. Bara
  TTL:en förnyas, och svaret säger det i `note`. Det enda periodiska
  omskicket är dödmansgreppets refresh. Den kontrollerar var
  `REFRESH_INTERVAL_S/4` och skickar bara profiler som annars skulle bli
  äldre än intervallet. En nyss skickad ändring följs därför inte av en
  onödig refresh. Nya standardvärden: `SAFETY_WINDOW_S` 600 → 900 och
  `REFRESH_INTERVAL_S` 120 → 600, en fjärdedel så många omskick. Villkoret
  refresh < fönster håller med 300 s marginal för en refresh som går i
  timeout och nästa försök. Priset: om ocpp-rest dör går bilarna på sin
  senaste gräns i upp till 15 minuter i stället för 10.

Mätt: 49 tester gröna (`uv run pytest`, ~30 s), utan Postgres. `--sim
examples/sim.yaml` provkört från kommandoraden på lediga portar: tre boxar
ansluter, `plug` fungerar och de stängs rent vid SIGTERM. Ingen riktig box
och inte storboxen har rörts.

Vad det betyder: LeanCPMS kan byggas mot `ocpp-rest --sim` utan att starta
egna simboxar, och gatewayn kan köras på en Raspberry Pi utan databasserver.
REST-API:t och händelseloggens format är oförändrade. `/sim`-endpointsen och
`note` vid oförändrad gräns är tillägg.

Öppet:

- **Behöver Jonas OK:** architecture §5 säger att `--sim` ska fungera "with
  no websocket involved". Här finns websocketen, men bara inne i processen.
  LeanCPMS ser aldrig någon websocket, och det är det minsta sättet att hålla
  sim och hårdvara lika. Antingen ändras formuleringen i §5, eller så byggs
  en simulering utan OCPP senare.
- Att färre omskick verkligen tar bort flappandet måste visas på en Aura. Ta
  också med en upprepad `PUT` med samma värden i hårdvarutestet.
- Dödmansgreppet är fortfarande ovisat på hårdvara. Fönstret är nu 15 min
  som standard; hårdvarutestet i README använder fortfarande 180/60 s.

## 2026-10-19 — publik adress, skannrar och proxy

ocpp-rest v0.3 kör på storboxen under pm2 (tunneln `10.10.10.1:9000`) och
nås också som `wss://ocpp.leancpms.com/OCPP16/<id>` via Apache. Inom en
minut efter att certifikatet syntes i de publika certifikatloggarna kom
skannrar och frågade efter `/.env`, `/login` och ett fyrtiotal andra
sökvägar. Varje anrop blev en oclaimad laddbox, och eftersom alla kom från
proxyns adress tog spärren på nya id per adress och timme slut, så att en
riktig box också hade fått 429.

Åtgärder: Apache släpper bara websocket-uppgraderingar under `/OCPP16/`
fram. Gatewayn svarar 426 på vanliga HTTP-anrop före admission (ingen rad,
inget event), och tar boxens adress ur `X-Forwarded-For` när anropet kommer
från en adress i `TRUSTED_PROXIES`. Tre nya tester, 52 totalt.

## 2026-10-20 — färsk mätning efter en ny gräns (TriggerMessage)

Sett live på en Aura: LeanCPMS-balanseraren jämför stationens huvudmätare
med boxarnas egna strömmar. När gatewayn skickar en ny gräns (`limit_sent`)
ändrar bilen sin ström inom några sekunder och huvudmätaren ser det direkt,
men boxen rapporterar `MeterValues` bara var `MeterValueSampleInterval`
(30 s på Auran). I upp till 30 s räknade balanseraren därför vår egen bils
nya ström som någon annans last och sänkte den, så det pendlade (och Auran
pausar ~7 s vid varje gränsändring, vilket gör det värre).

Åtgärd: när en *ändrad* gräns har fått `Accepted` på en pågående
transaktion skickar gatewayn `TriggerMessage(MeterValues, connectorId)`
`METER_TRIGGER_DELAY_S` (standard 20 s, 0 = av) senare, så att bilen hunnit
ändra sig. Bara till boxar som har `RemoteTrigger` i
`SupportedFeatureProfiles`. Flera ändringar i rad ger en enda trigger efter
den sista; en refresh av oförändrad gräns triggar aldrig. Triggern går
aldrig i vägen för gränsen: avslag, fel och timeout loggas och syns som ett
`command`-event (`caller: "ocpp-rest"`), inget mer. Mätningen boxen skickar
går den vanliga vägen som `meter_values`. Simboxen svarar nu på triggern med
en riktig `MeterValues` för den kontakten (context `Trigger`, utan att räkna
energi två gånger) och kan konfigureras utan `RemoteTrigger`.

Mätt: 56 tester gröna (`uv run pytest`), fyra nya: ändrad gräns ger
trigger och färsk `meter_values` långt före boxens 30 s, oförändrad gräns
och refresh ger ingen, ingen trigger utan `RemoteTrigger` eller med 0.
Ingen riktig box och inte storboxen har rörts.

Öppet:

- **Behöver Jonas OK:** `command`-eventet beskrevs som "every
  REST-initiated OCPP call"; nu kommer också gatewayns egen
  `TriggerMessage` där, med `caller: "ocpp-rest"`. Det är en liten ändring
  i händelseloggens kontrakt.
- Standard 20 s, inte 8: Auran pausar ~7 s vid varje gränsändring och bilen
  ramp:ar sedan upp, och en mätning mitt i pausen vore lika missvisande som
  en gammal. Om 20 s räcker ska ses på hårdvara.
- En triggad mätning räknas i verifieringen som vilken som helst. Kommer den
  innan bilen ramp:at kan den ge `under`/`over` och räknas mot
  `DIVERGENCE_SAMPLES` lite tidigare än förut.

## 2026-10-20 — Aura (fw 155) och gränsändringar, uppmätt på SBG-6

Manuell testserie via REST på SBG-6 uttag 2 med Jonas Leaf (enfasbil, max
28,2 A), balancern avstängd, en minut per steg. Pauser = `SuspendedEVSE`
~7 s; strömmen enligt boxens MeterValues.

| Steg | Paus? | Bilen drog |
|---|---|---|
| start med 32 A 3-fas som första profil (önskad gräns satt före start) | nej | 28,2 A |
| 32 → 16 → 32 A, 3-fas | nej | 15,9 / 28,2 A |
| 32 → 6 → 32 A, 3-fas | nej | 5,95 / 28,2 A |
| 3-fas → 1-fas 16 A | **ja** | 15,9 A |
| 1-fas 16 → 24 A | **ja** | 24,0 A |
| 1-fas → 3-fas 24 A | **ja** | 24,3 A |
| 0 A (paus) | går till SuspendedEVSE och stannar | 0 A |
| 0 → 32 A, 3-fas | laddar igen efter 2 s | 28,1 A |

Slutsatser:

- **Med 3-fasprofil pausar strömändringar inte**, åt något håll, inte heller
  från 6 A. Pausen vid 6 → 32 A i dagens betalda sessioner kom när gränsen
  ändrades sekunder efter start; startar sessionen direkt på rätt gräns
  (LeanCPMS startgränser) blir det ingen.
- **Med 1-fasprofil pausar varje ny profil**, liksom fasbyte åt båda hållen
  och (tidigare i dag) en oförändrad omsändning. Enfasbilar behåller därför
  sin 3-fasprofil (LeanCPMS PR #9).
- **`amps: 0` fungerar som paus på Auran** (tidigare oprovat på hårdvara):
  bilen går till SuspendedEVSE och kommer tillbaka på 2 s när gränsen höjs.
- **TriggerMessage** besvaras direkt; boxens ordinarie MeterValues kommer var
  30:e sekund (:15/:45), triggern efter 20 s landade här 1–2 s efter en
  ordinarie, så nyttan beror på var i intervallet ändringen sker.

Testsessionen (tagg `LABB`, 699 Wh, ingen betalning) finns i Kvartersels
sessioner i LeanCPMS.

## 2026-10-20 — skyddsnätet fungerar på hårdvara

Testet som README:s steg 5 beskrivit sedan v0.2. SBG-6 uttag 2, Leafen på
24 A 3-fas (drar 24,1 A på en fas), `SAFETY_WINDOW_S=180` och
`REFRESH_INTERVAL_S=60` tillfälligt, balancern avstängd. Sista profilen
(en refresh) skickades 10:29:20; ocpp-rest stoppades 10:29:25. Huvudmätarens
L3 (där Leafen drar):

| Tid (UTC) | L3 | |
|---|---|---|
| 10:29–10:32:19 | 39 A | Leafen 24 A + övriga 15 A |
| 10:32:24 | 15 A | paus: boxen byter till andra perioden (1 fas) |
| 10:32:39–10:38:49 | 21 A | Leafen 6 A |
| 10:39:04 | 15 A | sessionen stoppad |

Reservläget slog till inom mätarens 5 s-upplösning av exakt 180 s efter
sista profilen, utan någon server, och bilen fortsatte ladda på 6 A.
Boxen höll transaktionen genom avbrottet och anslöt själv när ocpp-rest
startades igen (efter 3 min 40 s). Inställningarna är återställda
(900/600 s); env-filen före testet ligger kvar som `ocpp-rest.env.bak-safety`.

Därmed är skyddsnätet verifierat, inte bara de två delarna (profilen
överlever, boxen tickar ett schema). Öppet: bilar som inte laddar på 6 A
(`leancpms/docs/LATER.md`).

## 2026-10-21 — keys over OCPP, first rotation on hardware

`POST /chargers/{id}/auth/rotate` (#4) deployed. SBG-6 had a hand-set
test key from the morning's Basic Auth trial; the rotation replaced it.
13:14:06 UTC: ChangeConfiguration AuthorizationKey (hex) → `Accepted`,
event `auth_key` `pending`; the Aura closed the socket and reconnected with
the new password at 13:14:51, event `auth_key` `active`, nothing pending.
The whole swap took 45 s, most of it the box's own reconnect.
SBG-6 has connected over `wss://` through the public endpoint since that
morning, so the Basic Auth trial and the rotation ran over TLS on the
internet.

Checked afterwards: the `command` event and the wire file carry
`<redacted>` for the value; the box's GetConfiguration answers
AuthorizationKey with an empty value, so reading it back leaks nothing.
Wire files from before the deploy still hold the earlier test keys in
hex; those keys are dead now.

## 2026-10-21 — admission window and the `superseded` event (PR, not deployed)

Production runs `OCPP_ADMISSION=open` behind a public `wss://` endpoint, so
bots and anyone who knows a serial number can create rows, and a newer
connection for an id always takes over the live one. Additions, all in the
README's contract:

- **Admission window.** `GET /admission`, `POST /admission/open
  {"for_s": …}`, `POST /admission/close`. With `OCPP_ADMISSION=closed`, a
  window admits unknown ids exactly as open mode does, spam limits
  included, until its deadline (`OCPP_ADMISSION_WINDOW_MAX_S`, an hour by
  default). The window is one deadline in memory with no timer; a restart
  closes it. Event `admission` on `opened` (with `until`) and on `closed`
  by command; what a window let in is in `unknown_chargepoint` events
  with `reason: "window"`.
- **Closed means claimed** (decided by Jonas the same day). Under
  `closed`, without a window, only claimed boxes are admitted. An unclaimed
  row (a bot's, from the `open` days, or one an earlier window let in) gets
  404 and `unknown_chargepoint {admitted: false, reason: "unclaimed"}`;
  during a window it is admitted, with `reason: "window"`. A box connected
  and unclaimed when the window ends is left connected and refused at its
  next handshake: simpler than tracking connections, and a box being
  commissioned does not drop mid-session when the clock runs out.
- **`superseded`.** Every supersede of a live connection emits the old and
  new remote address (through `TRUSTED_PROXIES`), the old connection's
  silence and the box's `auth_key_status`. Registration is serialised per
  id, so a third racing connection cannot leave the wrong address stored.
  An `X-Forwarded-For` from a peer not in `TRUSTED_PROXIES` is logged once.

Simplified before merge, by Jonas's decision, after asking what was
overkill: a ping-pong alarm on `superseded` (every box in production is an
Aura with Basic Auth, which cannot be superseded without its key; it is in
LeanCPMS's `docs/LATER.md`), a `has_auth_key` flag on `superseded`, a
window object with an expiry task, `expired` and `lost` events and a list
of admitted ids. The README's "Keys over OCPP" now lists two known limits
of pending keys (behaviour unchanged). 75 tests.

Open: production should set `TRUSTED_PROXIES` so `superseded` shows real
addresses, and the bots' unclaimed rows should be deleted before the
switch to `closed`, since a window would let them in and they count
against `OCPP_MAX_UNCLAIMED`.

## 2026-10-21 — production runs closed admission

Deployed #6 and switched storboxen to `OCPP_ADMISSION=closed` (the old env
file is kept as `ocpp-rest.env.bak-admission-open`). All twelve rows were
claimed beforehand, so nothing was cleaned up. An unknown id through the
public endpoint now gets 404; SBG-6 came back with its key in about three
minutes. New boxes are commissioned with `cpms admission open --for 15m`.

## 2026-10-22 — `openapi.yaml` is the contract

PR #7 adds `openapi.yaml`, an OpenAPI 3.1 description of the REST API and
the event log, written from the code: all 31 operations (7 of them
`/sim`, marked `x-sim-only`), bearer auth with the public paths, every
request and response shape, and all 19 event types with a `data` schema
each. `tests/test_openapi.py` holds it to the code: the spec validates, the
routes match `make_app` in both directions, the sim-only and public paths
match, the event types and fields match `EVENT_FIELDS`, the examples match
their schemas, and real responses (and every event they produce) from an
in-process gateway and its simulated boxes match the spec.

Decided by Jonas the same day: **`openapi.yaml` is the contract** with
LeanCPMS and anyone else, not the README's tables any more. The README now
gives an overview of the API and the event log, keeps the explanations the
spec cannot carry (admission, keys over OCPP, the safety net, the hardware
notes), and points to the spec for every route, field and event type.
`CLAUDE.md` says the same: changes to the spec go to Jonas first.

Writing the spec found four places where the README and the code
disagreed. The code stands in all four, and the README now says so:

- `PUT …/limit`: `phases` is optional and defaults to `DEFAULT_PHASES`.
- Not every error is JSON: an unmatched path gets aiohttp's plain-text 404
  (so does every `/sim` path outside sim mode), a wrong method a plain-text
  405, and `/` is HTML.
- `auth/rotate` answers 502/504 `{error}` on a CALLERROR or timeout; the
  key stays pending and the `auth_key {change: "pending"}` event carries
  `box_status: "error: …"`.
- `PUT /chargers/{id}` with `auth_key: ""` clears every key, like `null`.

The cursor rule, now stated in both: advance the cursor to the `seq` of the
last event returned, never to `latest_seq`. `latest_seq` ignores the
filters and is read after the page, so it can be ahead of it. Also written
down for the first time: `limit` and `since` are clamped, not rejected;
`PUT /authorizations/{id_tag}` replaces the whole record; `?claimed=` takes
`1`/`true`/`yes` for claimed and any other value for unclaimed; `{n}` is
not checked against the box's connectors.

Open: no route serves the spec (that would mean a deploy); LeanCPMS's
`reads.py` should be checked against the cursor rule.

## 2026-11-18 — CI: tests on every push, production deploys after them (PR, not merged)

The repository had no CI. `.github/workflows/test.yml` runs `pytest` on
every push and pull request, with Python 3.14 as on the production server
(87 passed locally). On `main`, once the tests pass, the job `deploy`
starts the `deploy-prod` workflow in the operator's private repository
(fs-power-division) for this commit, which deploys ocpp-rest alone;
LeanCPMS is not touched. This repository holds only
`DEPLOY_TRIGGER_TOKEN`, a token that may start workflows there and nothing
else.

Every deploy of a new commit restarts the gateway, and the boxes are blind
for minutes. So a push that touches only Markdown files runs neither tests
nor a deploy; a docs change goes out with the next code change. A newer
push to a branch cancels the older run, so `main` is deployed in order.

## 2026-11-23 — the gateway serves its own documentation (PR, not merged)

`openapi.yaml` has been the contract since 2026-10-22, but nothing showed
it as a readable page and no route served it (left open that day). Decided
by Jonas: the gateway serves its own docs, the way LeanCPMS serves
`/api/v1/docs`, and the same docs go on GitHub when the repository is
released.

Added: `GET /openapi.yaml` (the file of the running checkout), `GET /docs`
(`web/docs.html`, which renders it) and `GET /docs/redoc.standalone.js`
(the page's script). The status page links to `/docs`.

Choices:

- **Redoc 2.5.4** (MIT) renders the page. It handles OpenAPI 3.1, reads
  well with a long spec (menu, search, the event variants), and it has no
  console that sends requests, unlike Swagger UI and Scalar, so the page
  cannot be used to make the gateway do anything. 2.5.4 rather than the
  3.x line: 3.2.0 was four days old, 2.5.4 ten weeks.
- **Vendored, not from a CDN**: `web/vendor/redoc.standalone.js`, 1.1 MB,
  taken from the npm tarball (integrity checked against the registry),
  SHA-256 recorded and checked by `tests/test_docs.py`. A gateway may run
  on a station computer with poor or no internet, and a CDN script would
  be a third party that can change what the page runs and sees who reads
  it. The cost is one large file in the repository. The page carries a
  Content-Security-Policy that allows its own origin only; it blocks the
  one outside request Redoc makes by itself (the Redocly logo).
- **Public, like `/health` and `/`**: the three paths are in
  `PUBLIC_PATHS`. They are static, `GET` only, and hold nothing secret.
- **In the spec**: the test demands every registered route in
  `openapi.yaml`, and `/` (HTML) is already there, so the three routes
  are described too, under a new tag `docs`, with `security: []`. This is
  a change to the contract (three public `GET`s added, nothing else
  touched) and goes to Jonas with the pull request.
- **GitHub Pages, prepared and off**: `.github/workflows/pages.yml`
  copies the page, the spec and the script into a site. Its job runs only
  when the repository is public, so today it is skipped. At release:
  set Pages' source to "GitHub Actions" and run the workflow once
  (README, "Rendered documentation").

Verified: 91 tests pass. A gateway started locally with
`--sim examples/sim.yaml` and a key set answered 200 on all three paths
without the key, with the right content types, and 401 on `/chargers`.
Headless Chrome rendered the page with every outside host unresolvable,
both from the gateway and from a plain file server laid out like the
Pages site under `/ocpp-rest/`; the only console message was the blocked
logo.

Open: the Pages workflow has never run (it cannot while the repository
is private), so the first run at release is its first test. A deploy of
this change restarts the gateway, as every code change does.

## 2026-11-24 — the documentation page is Swagger UI, not Redoc (PR, not merged)

Decided by Jonas: `/docs` is rendered with Swagger UI instead of Redoc,
the same renderer as LeanCPMS's `/docs` and the one most readers know.
Everything else about the page from 2026-11-23 is kept: vendored, served
by the gateway, public, `GET` only, nothing from other hosts, one HTML
file for the gateway and GitHub Pages.

Changed:

- **Vendored**: `swagger-ui-dist` 5.34.1 (Apache-2.0, published
  2026-10-30; the newest, 5.36.0, was one day old), from the npm tarball
  with the integrity checked against the registry. Two files,
  `swagger-ui-bundle.js` (1.69 MB) and `swagger-ui.css` (0.19 MB), plus
  the licence files: 1.9 MB in all, where Redoc was 1.1 MB. The standalone
  preset (top bar) and the favicon are left out. Both SHA-256 values are
  in `web/vendor/README.md` and checked by `tests/test_docs.py`.
- **Routes**: `/docs/redoc.standalone.js` is gone. New:
  `/docs/swagger-ui-bundle.js`, `/docs/swagger-ui.css` and
  `/docs/swagger-initializer.js` (`DOCS_ASSETS` in `rest.py`, all in
  `PUBLIC_PATHS`). The initializer is a short script of our own
  (`web/swagger-initializer.js`): a file because the page allows no inline
  script.
- **Settings**: spec by relative URL, operations listed and collapsed,
  deep links (`/docs#/connectors/setLimit`), the Schemas section
  collapsed, a filter box, no request to validator.swagger.io.
- **Read-only**: `supportedSubmitMethods: []`, so there is no "Try it
  out" on any operation, and a line at the bottom of the page says so. On
  GitHub Pages there is no gateway to call; on a gateway the key controls
  real charge boxes. The Authorize button was left in: its dialog is
  where Swagger UI shows the description of the key, and a key typed
  there is sent nowhere.
- **Content-Security-Policy** (a `<meta>` in the page, as before, so it
  also holds on Pages): `default-src 'none'; script-src 'self'; style-src
  'self'; connect-src 'self'; img-src 'self' data:; base-uri 'none';
  form-action 'none'`. Tighter than with Redoc: `style-src` was
  `'unsafe-inline'` and is now `'self'` (Swagger UI ships a stylesheet
  and sets styles through the DOM, which the policy does not restrict),
  and `worker-src blob:; child-src blob:` are gone (no worker). `data:`
  images are needed: the arrows and icons inside `swagger-ui.css`, and an
  empty `data:,` icon that keeps the browser from asking for
  `/favicon.ico`. The response headers are unchanged
  (`X-Content-Type-Options: nosniff`, `Cache-Control: no-cache`).
- **`openapi.yaml`** (commissioned by Jonas): under tag `docs`, the one
  script route is replaced by the three asset routes and the description
  of `/docs` names Swagger UI. Outside those routes, two phrases in the
  introduction that describe them follow ("its script" is "its assets";
  "HTML, YAML and a script" is "HTML, YAML, scripts and a stylesheet").
  Nothing else is touched.
- **Pages workflow**: copies the new files and also triggers on
  `web/swagger-initializer.js`. Still skipped unless the repository is
  public.
- **README**: an "API documentation" pointer near the top (`/docs` on a
  running gateway; `https://forsslund.github.io/ocpp-rest/` for `main`,
  live only once the repository is public).

Verified: 92 tests pass (one new: the page is read-only and names no
outside host). A gateway started locally with `--sim examples/sim.yaml`
and a key set answered 200 without the key on `/docs`, the three assets
and `/openapi.yaml`, 405 on `POST`, and 401 on `/chargers`, `/docs/` and
the old Redoc path. Headless Chrome (driven over the DevTools protocol,
every outside host unresolvable) rendered 36 operations in 11 tags, with
every operation and the Schemas section then opened, without a console
message or a policy violation, both from the gateway and from a plain
file server holding the site exactly as the workflow's "Assemble the
site" step lays it out, under `/ocpp-rest/`. The same run with `data:`
taken out of `img-src` reported violations, so the check does see them.

Open: as before, the Pages workflow has never run. With devtools open a
browser asks for `/docs/swagger-ui.css.map`, which is not served (401
with a key set, 404 without); nothing else follows from it. A deploy of
this change restarts the gateway, as every code change does.

## 2026-11-25 — the two timing-dependent e2e tests (issue #11)

Two e2e tests failed now and then, on CI twice in a row on 2026-11-24,
and a failed run on `main` skips the deploy. They have different causes,
and neither is a race in the gateway.

**`test_changed_limit_triggers_fresh_meter_values`: the test asked for
more than a whole-second timestamp can tell.** The simulated box stamps
MeterValues in whole seconds, as the real boxes do. `verify()` calls a
sample that is not later than the limit change one that predates it
(`pending`). The test used `meter_trigger_delay_s=0.5`, so the triggered
sample came about 0.6 s after the change and was stamped *before* it
whenever the change fell in the first 0.4 s of a second.

- Measured on unmodified `main`, the test alone: 11 of 30 runs failed. With
  the second fraction of the change logged, 12 more runs failed exactly
  when the `limit_sent` event was stamped below x.45 (6 of 12).
- With the change held to x.10 of the second: 5 of 5 failed. Held to x.70:
  5 of 5 passed.
- In the whole suite on the same machine: 0 of 40 runs failed, because the
  tests before it leave the change phase-locked to the clock: in six runs
  of `tests/test_e2e.py` the event was stamped between x.82 and x.01, the
  change itself just before the second turns. A
  slightly slower machine puts it just after, which is where CI and the
  earlier local runs were.
- Fix: the test uses 1.1 s. Any delay of a second or more puts the
  sample's whole second after the change; 0.1 s is margin. Production runs
  20 s, so this did not happen there.

**`test_rotate_auth_key_unused_keeps_the_old_key`: the simulated box hung
on a call the gateway could no longer answer.** The gateway closes the
connection 0.5 s after the rotation. If the box has a call unanswered at
that moment (MeterValues every 0.25 s, two connectors), the `ocpp`
library waits out `response_timeout` (10 s) on the closed socket before
`simbox` notices and reconnects; the test waits 5 s.

- Not reproduced as it stands: 0 of 30 alone, 0 of 240 with 24 running in
  parallel, 0 of 40 in the suite. Locally the last MeterValues is answered
  34 ms before the close.
- With MeterValues made slow in the gateway (0.3 s, so that one is always
  unanswered at the close): 10 of 10 failed, with the message CI gave. With
  the fix and the same delay: 0 of 10.
- That CI failed in exactly this way is inferred from the identical
  message, not seen: the CI output has no log.
- Fix: `SimBox.call` fails at once when the connection closes. A new test
  holds it (a server that closes with BootNotification unanswered).

After both: each test 40 runs alone and the suite 36 times (six at a
time), no failure. 93 tests.

**Found on the way, not changed** (gateway behaviour, for Jonas):

- The gateway has the same wait as the simulator had, and there it costs
  something. A box that drops with a gateway call unanswered and comes
  back: the dead call keeps the per-box call lock until `CALL_TIMEOUT`
  (60 s by default), and every call to the box on its new connection
  queues behind it. Measured with `call_timeout_s=8`: the box was back
  after 0.6 s, and the first call on the new connection was answered 7.4 s
  later. In operation: after such a reconnect, limits, the default
  profile at session start and RemoteStart can be up to a minute late.
  The fix would be to fail a pending call when its connection closes.
- A sample stamped in the same second as the limit change, or earlier,
  stays `pending` until the next sample. That is the cautious reading and
  costs one sample interval. It compares the box's clock with the
  gateway's, so a box whose clock is behind by more than
  `METER_TRIGGER_DELAY_S` would get nothing from the triggered sample
  (read from the code, not tested).
- `simbox` with a long `meter_interval` notices a closed connection only
  when the interval ends (30 s in the trigger tests). No test depends on
  it today.

## 2026-11-25 — Swagger UI 5.36.0; "Try it out" on a gateway, read-only on Pages

Two changes to the documentation page, both at Jonas's request.

**Swagger UI 5.36.0.** The vendored `swagger-ui-dist` goes from 5.34.1 to
5.36.0 (published 2026-11-23). The tarball's SHA-512 matches the integrity
value in the npm registry. Changed: `swagger-ui-bundle.js` and
`swagger-ui.css` in `web/vendor/`, and their SHA-256 in
`web/vendor/README.md` and `tests/test_docs.py`. The licence files are
identical to the previous ones. The version is two days old, younger than
`web/vendor/README.md` recommends.

**The page behaves by where it is shown.** Someone who clones the
repository and runs it at home should be able to use the page, so the
read-only setting of 2026-11-24 now applies only where there is no gateway:

- On a gateway (the page's address ends in `/docs`): "Try it out" on every
  method and the Authorize button. A small plugin in
  `web/swagger-initializer.js` replaces the spec's example server
  (`127.0.0.1:8080`) with the address the page came from, so requests go to
  that gateway, also on another port or behind a proxy prefix. The page's
  policy (`connect-src 'self'`) allows nothing else. The key is not stored
  (`persistAuthorization` is not set).
- Elsewhere (GitHub Pages): no "Try it out" and no Authorize button, and
  the note at the bottom of the page is shown. Swagger UI has no setting
  that hides Authorize; its maintainers point to a plugin that replaces the
  button component (swagger-ui issue 3314), which is what
  `NoAuthorizeButton` does. If a later Swagger UI renames that component
  the button comes back and nothing else breaks.
- `openapi.yaml` (commissioned by Jonas): the two descriptions under tag
  `docs` that said the page is read-only now say that "Try it out" calls
  the gateway that serves the page. Nothing else is touched.
- README "Rendered documentation" follows.

On production the page is reachable only on the server's local port, so
using "Try it out" there takes an ssh tunnel and the production key.
Jonas accepted that; there is no setting that switches it off.

Verified: 92 tests pass. Headless Chrome over the DevTools protocol,
against a gateway started with `--sim examples/sim.yaml` and a key: 36
operations, Authorize present, the server list holds only the gateway's
own address, `GET /chargers` through "Try it out" answered 401 without
the key and 200 after authorizing, nothing in localStorage or
sessionStorage, and no console message besides the expected 401. The same
page from a plain file server laid out as the Pages workflow does: 36
operations, no Authorize, no "Try it out", the note visible, no console
message.

Not verified: a real person clicking through the page in an ordinary
browser, and the page behind a reverse proxy prefix.

## 2026-11-25 — a call fails when its connection closes (PR, not merged)

The gateway defect noted in the entry above, fixed. A box that dropped with
a gateway call unanswered and came back had every call on its new
connection queued behind the dead one until `CALL_TIMEOUT` (60 s): limits,
the default profile at session start, RemoteStart, the capability read.

**Changed.** `Gateway.call` waits for the answer or for the connection to
be gone, whichever comes first. "Gone" is an `asyncio.Event` on the
`ChargePoint`, set in `unregister` (the socket closed) and in `_register`
when a newer connection supersedes it. The second matters: the old socket
of a superseded box is typically half-open, and closing it takes the
websocket close timeout (10 s) before `unregister` runs. The simulated
box's fix from yesterday (wait for the socket to close) would not cover
that; with only the `unregister` signal the superseded test below waits
8 s. The failed call is `409` with `<id>: connection closed or superseded
with <Action> unanswered`. 409 is what `openapi.yaml` already documents
for this (`NotConnected`: "or its connection went away during the call"),
and what a call that was still queued for the lock already got
("connection is gone").

**What the callers do with it** is what they already did with a timeout,
only at once; nothing new was added:

- REST commands (start, stop, unlock, raw `ocpp/{action}`): 409 instead of
  504 after the timeout, and the `command` event has
  `result: {error, status: 409}`.
- A limit (`apply_limit`, from PUT/DELETE limit, session start, a learned
  session, TTL expiry, the refresh, the divergence re-send): the issued row
  and the `limit_sent` event get `box_status: "error: ..."`, and
  `PUT limit` answers 200 with that `box_status`. Nothing believes the
  limit was delivered. It is re-sent on the new connection by the dead-man
  refresh, for which a profile whose last send was not Accepted is always
  due: at its next pass, `REFRESH_INTERVAL_S / 4` (150 s) apart. A new PUT
  of the same limit also re-sends it. With `SAFETY_NET=off` there is no
  refresh, and it waits for the next PUT; that is how a timed-out limit
  has always behaved and it is left so.
- Key rotation: the key stays pending, `auth_key {change: "pending",
  box_status: "error: ..."}`, the REST call is 409. The box may hold the
  key; admission and the settle loop sort it out as after a timeout.
- The capability read (after boot, after a reconnect without boot, before
  a first limit): an `error` event (`where: GetConfiguration`), as before.
  The read on the new connection no longer waits.
- TriggerMessage after a limit change: a `command` event with the error.

**Verified by running.** `tests/test_call_on_close.py`, four tests, each
with `call_timeout_s=8` and a 3 s bound: a call pending when the box drops
and reconnects; a call pending on a connection that is superseded while
still open (the old peer is a raw socket that neither reads nor answers
the close frame); a limit in flight when the box drops (recorded as
failed, the box does not have it, `refresh_profiles()` re-sends it on the
new connection, Accepted); a rotation in flight (409, key pending). On
`main` without the fix all four fail, at 8.0-8.1 s. With it: the four
alone 30 times and the whole suite 16 times (4 in sequence, 12 four at a
time), no failure. 97 tests.

**Not verified.** Nothing on hardware. The refresh *loop* picking the
failed limit up by itself was not run, only `refresh_profiles()` called
directly; that a new PUT of the same limit re-sends it is read from the
code. A send on a socket that is closed but not yet unregistered still
gives 502 (`ConnectionClosed`), as before; the window is the time between
the close and the end of the handler in progress.

**For Jonas.**

- `openapi.yaml` is not touched and the status code is the documented
  one, but the text of `rotateAuthKey` does not mention the case: the
  description says a failed call is "that `502`/`504` error; the key then
  stays pending", and its 409 says "Not connected, or a key is already
  pending". After this change 409 can also mean "the connection closed
  during the call, and the key stays pending". Proposed wording is in the
  pull request.
- What a consumer can notice: in this situation the answer is 409 at once
  where it was 504 after `CALL_TIMEOUT`, and `box_status` reads `error:
  ... connection closed or superseded ...` where it read `error: ... did
  not answer within 60 s`. LeanCPMS (`cpms/ocpi/roaming.py`) reads a 409
  on stop as "no transaction, already stopped" and reports ACCEPTED. It
  already did so for a box that is not connected; a stop whose connection
  closes mid-call now lands there too, where it was TIMEOUT.

## 2026-11-25 — `openapi.yaml`: a 409 from key rotation can leave a key pending

Follows the change above (a call fails when its connection closes).
Commissioned by Jonas: the description of `rotateAuthKey` and its `409`
now say that the connection closing during the call answers 409 and
leaves the new key pending, so a consumer does not read that 409 as
"nothing happened". Two sentences; no behaviour changed.

## 2026-11-25 — the refresh test and the rotation in the spec test (issue #11, PR, not merged)

Three CI runs on `swagger-ui-5.36.0`, before #13 and #14 were in that
branch, failed on tests #13 did not cover. Verdict per test, then what is
still open.

**`test_refresh_leaves_recent_profiles_alone`: two defects in the test,
and one small one in the gateway, which is fixed here.** All three can
still happen on `main` as it was (5399e4c); none was touched by #13 or #14.
Alone on this machine the test passed 30 of 30, so each cause was made to
show by holding the gateway's side of one `SetChargingProfile`:

- *`ValueError`, no `limit_sent` with reason "change"* (run 45575872157).
  The event was not late and not lost: the limit went out once, with
  another reason. A refresh check that comes while the session's first
  profile is on its way finds nothing issued and queues a forced re-send
  behind it. If the PUT stores its limit before that queued job runs, the
  job sends the PUT's 16 A with reason `refresh`, and the PUT's own send
  finds the box already has it: `200`, `applied: true`, "not re-sent". The
  box got the right limit, at once, one time. Reproduced with the first
  send held 0.3 s before and 0.2 s after the call: events `session_start
  6 A, refresh 16 A, refresh, ...` and the CI's `ValueError`.
- *A needless second send* (found on the way; the same queued job when the
  PUT is not in between, or is ahead of it). The queued refresh re-sent the
  profile that had just been sent, 0.05 s later: `[0.05, 0.81, 0.81]` in
  the test. This is the gateway defect: the refresh decided before it had
  the lock and did not look again. On a real box it is one extra
  `SetChargingProfile` (an Aura flaps ~6 s) right after a session start or
  a limit change, when the 150 s refresh check happens to fall while that
  send is in flight; with a send taking a second or two, in the order of
  one start in a hundred. **Fixed:** `apply_limit(only_if_due=True)` asks
  again under the lock, and a refresh whose profile is fresh by then sends
  nothing. New test `test_refresh_does_not_follow_a_send_in_flight` (the
  box holds its answer 0.3 s, `refresh_profiles()` is called meanwhile):
  two sends before the fix, one after.
- *`AssertionError: [0.626, 0.810, 0.809]`* (run 45575878925). The test
  measured the gap between `limit_sent` events. An event is stamped after
  the box's answer; the refresh goes by `sent_at`, taken before the call.
  The gap between events is the gap between sends plus the difference of
  two round trips, and the bound had 0.05 s to spare. Reproduced with the
  change's answer 0.15 s late: `[0.640, 0.805, 0.805]`. Why the change's
  round trip was 0.12 s longer on CI is not known (no log); the gateway
  reads the box's messages one at a time, so an answer waits behind a
  StatusNotification or MeterValues being handled.

The test now records `reason`, `amps` and `sent_at` of every send as the
gateway stores them, takes the change as the first send of 16 A whatever
its reason, waits for two refreshes instead of sleeping 2.6 s, and holds
the lower bound exactly (0.75 s: it is the gateway's own comparison). The
upper bound is unchanged.

**`test_real_responses_match_the_spec`, `timed out ... auth_key ...
active`: the simulated box, fixed in #13.** Reproduced with the box as it
was before #13 (`SimBox.call` put back) and the gateway holding the answer
to a StatusNotification when the box closes after the rotation: the CI's
message; with the box of `main`: passes. That CI hit exactly this is
still inferred from the message.

**Open: a gateway defect in the same place, not fixed.** With the gateway
0.1 s late in answering MeterValues, this test fails on `main` 15 times of
40, at the rotate call: `409 ... connection closed or superseded with
ChangeConfiguration unanswered`, although the box answered `Accepted`
before it closed. Two things, both seen in the log:

1. The gateway is handling a box message when the box answers and closes.
   Its reply to that message fails, the read loop ends, and the answer
   already received is never read. This was so before #14 too (then a
   `504` after `CALL_TIMEOUT`).
2. With the read loop kept alive (tried, not kept), the answer is read,
   and the call still fails: the connection is gone before the `ocpp`
   library has finished validating the answer in its thread, and since #14
   "gone" wins.

For a real box: Aura closes right after it answers the key rotation. If
the gateway is busy with one of its messages at that moment, `POST
auth/rotate` answers `409` and the key stays `pending` although the box
took it. It heals by itself (the box reconnects with the key and admission
makes it active), but the caller is told it failed. The same would hold
for `Reset`. Whether case 2 also happens with no message in between, for
a box that closes within a millisecond of its answer, is **not
determined**: the experiment for it hung and was stopped. A fix is two
small changes (keep reading after a failed reply; let an answer that was
read count), in the code #14 added, so it is left for a decision. Until
then the rotation tests can fail on a machine where one handler takes
more than the simulated box's 50 ms.

**Looked at for the same classes.** Changed:
`test_unchanged_limit_and_refresh_do_not_trigger` (the same 2.6 s sleep
for two refreshes; it waits for them now). Left:
`test_safety_net_fallback_when_not_refreshed` (window 1 s on a
whole-second `startSchedule`: a PUT in the last milliseconds of a second
leaves the first period too short to be seen; held to x.985-x.996 it
passed 4 of 4, so not shown and not changed);
`test_safety_net_refresh_keeps_the_window_open` (3.2 s sleep is the
point); `test_changed_limit_triggers_fresh_meter_values` (`delay >= 1.1`
compares two events in an order that makes it exact); the `timeout=`
waits around reconnect and unresponsiveness in `test_e2e.py`,
`test_sim.py` and `test_admission_window.py` were listed, not examined.

**Runs with the changes.** The three tests alone: 30 of 30. The suite: 13
runs clean (98 tests; 12 of them four at a time). Two more batches of four
ran while the machine's load average was 100-230 from something else: one
had 2-5 failures per run and the other was stopped at its time limit; the
failing tests were not recorded, so they say nothing either way.

## 2026-11-25 — an answer sent just before the box closes counts (issue #11, PR, not merged)

The gateway defect left open in the entry above, fixed. A box that answers
a call and closes at once (Aura after a key rotation, any box after
`Reset`) could have its answer discarded: the call was reported as `409 ...
connection closed or superseded with <Action> unanswered` although the box
had accepted it.

**The undetermined question, settled: yes.** The second cause also happens
with no box message in between, when the answer and the close are read
from the socket together. Measured on `main` with a hand-driven box that
answers `ChangeConfiguration` and closes, nothing else on the connection:
no pause between answer and close, 5 and 9 failures of 30 in two rounds
within one process, and every first call of an action in a process (the
library loads the schema then); with a pause of 0.2, 1, 3, 10 or 50 ms,
0 of 30 each, and 0 of 6 each as the first call of a fresh process. So on
an idle machine the window is well under a millisecond; how wide it gets
under load was not measured. The earlier experiment hung on its own
injected close, not on the gateway.

**Changed, two small things.**

1. *The read loop no longer ends on a reply that could not be sent*
   (`ChargePoint.route_message`). When the box closes while the gateway is
   handling one of its messages, the reply fails; the loop now goes on
   reading what the socket had already delivered, and ends when there is
   nothing left. Of that, only answers to the gateway's calls are used.
   Further messages *from* the box are written to the wire log and not
   handled, as before (they were never read then): the gateway cannot
   answer them, and a `StartTransaction` handled that way would open a
   transaction the box never hears the id of. The box re-sends what it
   needs answered.
2. *An answer that has been read wins over "gone"* (`Gateway.call`). The
   gateway gives each call its unique id; `route_message` notes the id of
   every answer as it is read. When "gone" comes first and the call's own
   answer is noted, the call waits for the library to finish checking it
   (a schema validation in a thread, no wait for the box) and returns it.
   There is no grace period: the rule is "is the answer here", not "might
   it still come", so a call with no answer fails as promptly as before.

`Reset` and every other call take the same path (`Gateway.call`); nothing
is specific to the rotation.

**Verified by running.** `tests/test_answer_then_close.py`: a hand-driven
box (a plain websocket client) takes one call, answers and closes in the
same instant, for the rotation, `Reset` and `GetConfiguration`, each with
the gateway in the middle of the box's Heartbeat ("busy") and with nothing
in between ("idle"). On `main` all six fail with the 409. With only change
1 all six still fail; with only change 2 the three "busy" ones fail; with
both, all pass. A seventh test holds the choice in change 1: a
`StartTransaction` behind the failed reply opens no session.
`test_real_responses_match_the_spec` with the gateway 0.1 s late in
answering MeterValues: 25 failures of 40 on `main` today (15 of 40 in the
entry above), 0 of 40 with the fix. `tests/test_call_on_close.py` is
unchanged and passes with its 3 s bounds; it and the new file alone, 30 of
30. The whole suite, 105 tests: 14 clean runs (2 in sequence, 12 four at a
time), load average below 1.1 throughout. Eight more runs also passed but
overlapped another experiment in the same working tree and are not
counted.

**What a consumer can notice.** In this situation `POST .../auth/rotate`,
`POST .../ocpp/Reset` and the other commands answer `200` with the box's
answer where they answered `409`; the `command` event carries the result
instead of `{error, status: 409}`, and `auth_key {change: "pending"}` has
`box_status: "Accepted"` instead of `error: ...`. A limit whose
`SetChargingProfile` was answered just before a close is recorded with the
box's status instead of `error: ...` (read from the code, not run).
`openapi.yaml` is not touched; its texts for these 409s still hold for a
call that really was unanswered.

**Seen on the way, not changed, the same on `main`.** A box that sends a
websocket close frame and then leaves the TCP connection open, with a call
unanswered: the call got `504` after `CALL_TIMEOUT` (30 s in the run) when
the gateway was idle, and `409` after 10 s (the websocket close timeout)
when it was handling one of the box's messages. Identical before and after
this change. The connection is not known to be gone until the socket
reports it; a new connection from the box supersedes it and fails the call
at once, as #14 made it.

**Not verified.** Nothing on hardware: that an Aura's answer and close
arrive this close together is from the lab notes and the simulated box,
not measured here. More than 16 messages buffered behind the failed reply
(where the websocket library pauses reading) was not tried.

**Issue #11.** This removes the last cause that was shown. Left from the
entry above, none of them seen to fail: `test_safety_net_fallback_when_not_refreshed`
(a PUT in the last milliseconds of a second), and the `timeout=` waits
around reconnect and unresponsiveness that were listed, not examined.

## 2026-12-06 — `connected` carries `auth_key_status` (PR, not merged)

Decided by Jonas today, who commissioned the change to `openapi.yaml`.

**Why.** The gateway writes an `auth_key` event when a key changes through
its API, and at the handshake that makes a pending key the key. A key
whose hash reaches the database any other way is in no event: on
production, a box whose key was put into the gateway's database by hand
when the box was moved here from another gateway instance. The same holds
for any key under an event log that is started anew. A consumer that keeps
the key's state from the events (LeanCPMS's read model) then says "no key"
for good while the gateway requires one. Only `superseded` carried the
status, and that comes only when a new connection replaces a live one.

**Changed.** `connected` has a second field, `auth_key_status` (`none`,
`pending`, `active`: the charger resource's vocabulary, `AuthKeyStatus` in
the contract), the box's key as the gateway holds it when the connection
is registered. `superseded` and `connected` of one registration now share
one read of the row, so they carry the same status.

**The order in the log.** Admission runs before registration, so the
handshake that activates a pending key writes `auth_key {change: active}`
first and `connected` with `active` after it. To keep that true in
general, the registration reads the status and writes its events under the
box's key lock, the lock every `auth_key` event is already written under
(admission, `PUT`, rotation, settling). Without it a `PUT {auth_key:
null}` could land between the read and the write: `cleared`, then
`connected` saying `active`, and a consumer that takes the last word would
be wrong until the next connection. The lock is held for one row read and
one or two inserts; nothing that holds it waits for a registration, so the
order is always registration lock, then key lock. One exception remains
and is in the contract: `pending` can show in `connected` before the
`auth_key {change: pending}` of the same rotation, because the pending
hash is stored before the box is asked and the event is written when it
has answered. A row deleted between admission and registration gives
`none`, as `superseded` already did.

**Compatibility.** A new field in `data`; the README has always told
consumers to tolerate fields they do not know. Events already in a log do
not have it (the contract says so), and nothing is back-filled: the log is
append-only. Deployed, the gateway restarts, every box reconnects, and
every box's first `connected` after that carries its status. The version
number is not raised (0.3.0): left to Jonas.

**Verified by running.** 107 tests (105 before): a key whose hash is put
into the store without an event gives `connected` with `active` and no
`auth_key` event, and `none` at the connection after `PUT {auth_key:
null}`; the Aura rotation gives `connected none`, `auth_key pending`,
`auth_key active`, `connected active` in that order; a box that comes back
on its old key while a new one is pending connects as `pending`; the
`connected` after a `superseded` has the next `seq` and the same status;
a registration that arrives while the key lock is held waits, and carries
the status after the change (this test fails without the lock). The
contract test holds the field to `openapi.yaml`.

**Not verified.** Nothing on hardware or on a deployed gateway. That
taking the key lock in the registration cannot deadlock is from reading
every place that takes it, not from a test.

**The consumer's side** is LeanCPMS's rule for `connected`
(forsslund/leancpms, the pull request of the same day). Either can be
deployed first: LeanCPMS ignores the field until it has the rule, and the
rule ignores a `connected` without the field.

## 2026-12-16 — A hung remote start is released (PR, not merged)

Asked for by Jonas after today's measurements.

**The fault, measured on one real Aura (fw 155).** A remote start on each of
the two connectors, the second within `ConnectionTimeOut` of the first, no
cable in: the connector started first stays in `Preparing` for good; the
second goes back to `Available` after exactly `ConnectionTimeOut`. 4 of 4
times with 40 s between the starts, in both connector orders. With 160 s
between them (timeout 150 s) it did not happen. Seen in the field
2026-12-14 with a timeout of 60 s: still `Preparing` about 26 h later, and
`TriggerMessage(StatusNotification)` still said so. The likely cause, a
guess: one timer shared by the connectors.

**What releases it, measured on the same box.** `ChangeAvailability`
`Inoperative` then `Operative` on that connector: `Preparing` →
`Unavailable` within about 1 s, then `Unavailable` → `Available` within
about 1 s of `Operative`. 2 of 2, once with 15 s between the calls and once
with about 1 s; both times the other connector was already `Available` and
no cable was in. A new remote start also releases it, after a full timeout,
but it restarts a timer (and could hang the other connector) and could start
a charge nobody pays for, so it is not used.

**Built.** The gateway keeps every remote start the box has not refused (the
start endpoint and the raw call) until a transaction starts or the connector
leaves `Preparing`. A sweep every `EXPIRY_CHECK_INTERVAL_S` releases a
connector still in `Preparing` `HUNG_START_MARGIN_S` (new, 30 s, 0 = never)
after `ConnectionTimeOut`, with the two calls 1 s apart. README, "What it
does on its own", has the rules. Those worth knowing the reason for:

- *The timeout is read again before acting.* The value read at boot goes
  stale when somebody changes the key with a raw `ChangeConfiguration`
  (60 → 150 on a real box today, no reboot). Acting on 60 would have
  cancelled starts that were good for another minute.
- *All starts on the box must have run out first,* since nobody knows what
  the release does to the shared timer, if that is what it is.
- *`Operative` is a debt in the database* (table `operative_owed`, migration
  0003), written before `Inoperative` is sent and removed when the box has
  accepted `Operative`. One rule then covers a gateway restart, a lost
  connection and an unanswered call: what is owed is sent when the box is
  there. The event log was the alternative; it is written after the call,
  so a stop in between would leave no trace of it.
- *One lock per box around every `ChangeAvailability`,* the gateway's pair
  and other callers' alike, so that an `Inoperative` somebody sends on
  purpose comes before or after the pair and is never undone by it.

**For consumers.** The connector shows `Unavailable` for a second or two
before it is `Available`; a consumer that calls that out of order will say
so for that long. Two `command` events with `caller: "ocpp-rest"`.
`openapi.yaml` is not touched: the schema allows them, but the text of
`CommandEvent` still says that the gateway's only call of its own is
`TriggerMessage(MeterValues)`. New wording is proposed in the pull request.

**The simulator** has the fault, `ConnectionTimeOut` and
`ChangeAvailability`. With `auto_plug` off it used to reject a remote start
without a cable; now it waits for one, as the real box does. Assumed, not
measured: that a cable in a hung connector starts the session, and that
`Inoperative` is kept across a reboot.

**Verified by running, simulator only.** 130 tests (107 before); the 23 new
ones in `tests/test_hung_start.py` also four times side by side. The tests
were checked against the code with parts of it taken out, and fail as they
should: the timeout not read again; the other start not waited for; the
debt not written; the debt not cancelled by somebody else's `Inoperative`;
that call made without the lock. The suite now takes about two minutes
instead of one: `ConnectionTimeOut` is in whole seconds.

**Not verified.** The gateway's code against hardware. Any other box, model
or firmware. A release while the other connector is charging or has a cable
in, and what the release does to the other connector's timer. A cable in a
hung connector. Whether an Aura keeps `Inoperative` across a reboot. In
memory only: a start pending when the gateway restarts is not followed up,
so each deploy can miss one; the connector then stays hung as before.
