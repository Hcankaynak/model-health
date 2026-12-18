# Model Health

Tests every model behind an OpenAI-compatible gateway on a schedule and shows which
ones work, how fast they are, and which to use now.

One Python process does everything: a background collector, a JSON API, the web pages,
and a SQLite file for history. The pages are plain JavaScript and load nothing from
the internet.

## Run with the fake gateway

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
cp .env.example .env
.venv/bin/uvicorn scripts.mock_gateway:app --port 9100
```

In a second terminal, then open http://localhost:8080:

```bash
.venv/bin/uvicorn --factory app.main:create_app --port 8080
```

To start with a week of invented history, set `MH_DB_PATH=data/mock.db` in `.env` and run
`.venv/bin/python -m scripts.seed_history` before starting the app.

## Run with a real gateway

Set `MH_BASE_URL` (including `/v1`) and `MH_API_KEY` in `.env`, and use a different
`MH_DB_PATH` from the one used with the fake gateway. Restart the app.
[.env.example](.env.example) lists the main settings; [app/config.py](app/config.py) has all of them.

With Docker, no Python needed. Create `.env` first, then either:

- use the published image: `docker compose pull && docker compose up -d`
- or build it from the code: `docker compose up -d --build`

Each push to `main` that passes the tests publishes `ghcr.io/hcankaynak/model-health:latest`
for Intel/AMD and ARM computers.
Pushing a git tag on `main` publishes an image with the same tag, and leaves `latest` alone:
`git tag v1.0.0 && git push origin v1.0.0` gives `ghcr.io/hcankaynak/model-health:v1.0.0`.

Inside a container, `127.0.0.1` is the
container itself, so `MH_BASE_URL` must be an address reachable from there.

If the gateway's HTTPS certificate comes from an internal CA, the app refuses it
(`CERTIFICATE_VERIFY_FAILED` in the log). Put the CA certificate(s) in `data/ca.pem` and set
`MH_TLS_VERIFY=/srv/data/ca.pem`, or set `MH_TLS_VERIFY=false` to trust any certificate,
which lets anyone on the network between the app and the gateway read the API key.

Run only one copy (one worker): each one would run its own sweeps and use quota.
Anyone who can open the app can see the dashboard, so keep it on an internal network.
Use HTTPS in front of it if you open the admin page from another computer.

## Admin page

Set `MH_ADMIN_PASSWORD` in `.env` and restart, then open `/admin` to:

- **Sweep now.** Tests every selected model at once instead of waiting for the next
  scheduled sweep, and shows its progress. The schedule then counts from this sweep.
- **Set the gateway API key.** It is checked with the gateway first, then stored unencrypted
  in the SQLite file, which only your user account can read. It is used instead of `MH_API_KEY`.
- **Choose which models to sweep.** The others are hidden from both pages, but their past
  results are kept for `MH_RETENTION_DAYS` and return if you select them again. Models you have not changed follow the automatic rules.
- **Choose which model's intelligence score to use** when the name does not match by itself.
- **Download the latest scores.**
- **Set up Zulip notifications** (see below).
- **See visitor numbers** for today and the last 7, 30 and 365 days: distinct visitors and
  page views of the Models, History and Intelligence pages. Each browser gets a random id in
  a cookie; no IP address or other personal data is stored. Bots that say so in their user
  agent are not counted, and counts older than a year are deleted.

No other page links to it, but anyone who knows the address can reach the sign-in form,
so the password still matters.

## Zulip notifications

A Zulip bot can post to a channel when the health of a swept model changes (for example
healthy → failed), at most one message per sweep, and when the gateway stops or starts answering.
It uses Zulip's standard send-message API (`POST /api/v1/messages`), which Zulip 11 has.

1. In Zulip, open **Settings → Personal → Bots → Add a new bot**, choose **Incoming webhook**
   (it can only post messages), and copy its email and API key.
2. Make sure the channel exists and the bot may post to it. For a private channel, subscribe the bot.
3. Either set `MH_ZULIP_SITE`, `MH_ZULIP_EMAIL`, `MH_ZULIP_API_KEY` and `MH_ZULIP_CHANNEL`
   (optionally `MH_ZULIP_TOPIC`) in `.env` and restart, or fill them in under
   **Zulip notifications** on the admin page. Values saved there replace those in `.env`,
   are stored unencrypted in the SQLite file like the gateway key, and are never shown again;
   **Use .env settings** forgets them.
4. Press **Send test message**.

On the admin page you can also turn notifications off, or report only some models.
The Zulip settings are only on the admin page and its password-protected API.
A model's first result after the app starts is not compared with results from before the restart.
Zulip's HTTPS certificate is checked like the gateway's: by `MH_TLS_VERIFY`, unless
`MH_ZULIP_TLS_VERIFY` is set (same values: `true`, `false` or the path of a CA file).
If Zulip uses a self-signed or internal certificate, set one of them, or untick
**Check Zulip's HTTPS certificate** on the admin page.

## Intelligence scores

Scores are the [Epoch Capabilities Index](https://epoch.ai/eci) by Epoch AI, licensed
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). A copy from 13 December 2026 is in
[app/eci_scores.csv](app/eci_scores.csv), so the app works offline. Keep the credit on the
pages: the license requires it.

## API

| Endpoint | Returns |
|---|---|
| `GET /api/status` | Current state, settings and latest result for every model |
| `GET /api/history?hours=24` | Tokens/s per model for each sweep; `null` is a failure |
| `GET /api/scores` | The whole intelligence score list, as on the Intelligence page |
| `GET /api/pick/fastest` | Plain-text model id: highest tokens/s |
| `GET /api/pick/smartest` | Plain-text model id: highest intelligence score |
| `GET /api/pick/best` | Plain-text model id: smartest healthy model above 20 tokens/s; if there is none, the smartest working one |
| `/api/admin/…` | Used by the admin page; needs the admin password |
| `GET /healthz` | Whether the app is running |

The picks answer 503 when no model qualifies or the gateway is unreachable.
Interactive API docs are at `/docs` (that page alone needs internet access).

## Tests

```bash
.venv/bin/python -m pytest
```
