# Deployment

TLS is terminated by a reverse proxy; ocpp-rest speaks plain `ws://` and
`http://` behind it. The boxes are configured with the endpoint **without**
the charge point id (`wss://ocpp.example.com/OCPP16`); they append it.

Apache (with `proxy_wstunnel` loaded):

```apache
<VirtualHost *:443>
    ServerName ocpp.example.com
    SSLEngine on
    SSLCertificateFile    /etc/letsencrypt/live/ocpp.example.com/fullchain.pem
    SSLCertificateKeyFile /etc/letsencrypt/live/ocpp.example.com/privkey.pem
    ProxyPreserveHost On
    ProxyPass        /OCPP16 ws://127.0.0.1:9000/OCPP16
    ProxyPassReverse /OCPP16 ws://127.0.0.1:9000/OCPP16
    ProxyTimeout 3600
    # REST only for your own network / VPN:
    <Location /api/>
        Require ip 192.0.2.0/24
        ProxyPass        http://127.0.0.1:8080/
        ProxyPassReverse http://127.0.0.1:8080/
    </Location>
</VirtualHost>
```

Caddy:

```
ocpp.example.com {
    handle /OCPP16* {
        reverse_proxy 127.0.0.1:9000
    }
    handle_path /api/* {
        @internal remote_ip 192.0.2.0/24
        reverse_proxy @internal 127.0.0.1:8080
    }
}
```

Set `OCPP_REST_API_KEY`, and give every claimed charge point a key once it
is connected over `wss://` (Basic Auth over TLS, OCPP security profile 2):
`POST /chargers/{id}/auth/rotate`, or `PUT {auth_key}` with the
`AuthorizationKey` configured in the box. A box without a key is admitted on
its id alone (profile 0) — fine while commissioning, not afterwards. Over
plain `ws://` the key would cross the network in the clear. A public
endpoint runs `open` by default; the two limits keep strangers to a bounded
list of unclaimed rows, and `OCPP_ADMISSION=closed` is there if you want
none at all. Once every real box is claimed, run `closed` and open an
admission window (`POST /admission/open`) while commissioning a new one.
`closed` refuses the unclaimed rows strangers created while the gateway ran
`open` (`reason: "unclaimed"`), but they still count against
`OCPP_MAX_UNCLAIMED` during a window and would be let in by one, so delete
the ones you do not recognise (`GET /chargers?claimed=false`, `DELETE`) when
you switch. Behind a proxy, set `TRUSTED_PROXIES` to its address: without
it, every box has the proxy's address, the per-address limit counts them as
one, and `superseded` cannot tell the old address from the new. Systemd or
pm2 (`ecosystem.config.js`) keeps it running; the process is stateless apart
from its SQLite file. Every restart costs the Auras ~3 minutes of reconnect
backoff, so deploy rarely.
