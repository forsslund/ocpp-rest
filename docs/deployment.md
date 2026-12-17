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

Before it faces the internet:

- Set `OCPP_REST_API_KEY`, and keep the REST API on your own network.
- Set `TRUSTED_PROXIES` to the proxy's address, so the gateway sees the
  boxes' real addresses.
- Give every claimed box a key over `wss://`:
  `POST /chargers/{id}/auth/rotate`.
- Run `OCPP_ADMISSION=closed` once the boxes are claimed, and delete unclaimed
  ones you do not recognise. Use an
  [admission window](admission.md#admission-window) for new boxes.

Keep it running with systemd or pm2 (`ecosystem.config.js`). A box can take
a few minutes to reconnect after a restart.
