// pm2 configuration for the gateway alone (bare-metal alternative to systemd).
// storboxen runs it from leancpms/deploy/ecosystem.config.js instead.
//   cd ocpp-rest && uv sync
//   pm2 start ecosystem.config.js && pm2 save      (first time)
//   pm2 logs ocpp-rest
// pm2 restart does NOT re-read this file; after changing env:
//   pm2 delete ocpp-rest && pm2 start ecosystem.config.js && pm2 save
module.exports = {
  apps: [{
    name: "ocpp-rest",
    cwd: __dirname,
    script: __dirname + "/.venv/bin/python",
    args: "-m ocpp_rest",
    interpreter: "none",
    env: {
      DATABASE_PATH: __dirname + "/ocpp-rest.sqlite3",
      OCPP_HOST: "127.0.0.1",    // boxes connect through the reverse proxy's wss://
      OCPP_PORTS: "9000",
      REST_HOST: "127.0.0.1",    // reach it through the reverse proxy or ssh -L
      REST_PORT: "8080",
      // OCPP_REST_API_KEY: "change-me",
      PYTHONUNBUFFERED: "1",
    },
    autorestart: true,
    max_restarts: 20,
    restart_delay: 3000,
    kill_timeout: 5000,
    time: true,
  }],
};
