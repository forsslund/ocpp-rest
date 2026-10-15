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
