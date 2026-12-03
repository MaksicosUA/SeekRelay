# Private SearXNG on a VPS

A self-hosted SearXNG removes the per-request cost for internal tools (scheduled
searches, personal agents). This guide targets a small Linux VPS (for example Hetzner
Cloud) with Docker.

## 1. Requirements

* Docker Engine with the Compose plugin (`docker compose version`).
* ~512 MB RAM free. No public port is needed.

## 2. Start the instance

```bash
cd deploy/searxng
cp .env.example .env
sed -i "s/change-me/$(openssl rand -hex 32)/" .env
chmod 600 .env
docker compose up -d
docker compose logs -f searxng      # Ctrl+C once it reports it is listening
```

The compose file:

* publishes the container's port 8080 on **127.0.0.1:8888 only**;
* mounts `./searxng` as `/etc/searxng` **read-only**, so `searxng/settings.yml` from this
  repository must be there and readable by everyone. An empty folder is not supported: the
  container cannot write its default settings there and restarts in a loop;
* runs the container without Linux capabilities (`cap_drop: ALL`) and with
  `no-new-privileges`;
* pins the image by version and digest (see [Maintenance](#7-maintenance) to update it);
* takes the secret from `SEARXNG_SECRET`.

If the files are not owned by the container's user (uid 977), the log shows
`chown: /etc/searxng: Read-only file system` at every start. That is expected and harmless.

`searxng/settings.yml` enables the JSON format (otherwise the API returns 403), turns
off the bot limiter (it would block scripts; safe because the port is private) and
lowers upstream timeouts.

## 3. Check it

```bash
curl -s "http://127.0.0.1:8888/search?q=searxng&format=json" | python3 -m json.tool | head -30
```

Expect a `results` array. A 403 means JSON is not enabled in the settings file that the
container actually loaded.

## 4. Point SeekRelay at it

On the same server:

```bash
export SEARXNG_BASE_URL=http://127.0.0.1:8888
seekrelay --providers searxng search "python asyncio taskgroup" -n 3
```

From your own computer, through an SSH tunnel (nothing exposed publicly):

```bash
ssh -N -L 8888:127.0.0.1:8888 user@your-server
# in another terminal
export SEARXNG_BASE_URL=http://127.0.0.1:8888
```

## 5. Choose engines

Some engines (notably Google) block metasearch traffic quickly. When that happens the
provider raises an error and the relay falls back; if every engine is blocked, it also
skips the instance for 3 minutes. To reduce it, pin several engines for web search:

```bash
export SEARXNG_ENGINES=brave,bing,duckduckgo,yahoo
```

In the [live check](LIVE_CHECK.md), a burst of 12 searches with this set all answered.
The default engines depend almost entirely on `brave` and `duckduckgo`: one burst stopped
answering after about 7 searches. `bing` and `yahoo` are disabled by default and only run
when pinned. News searches keep using the instance's news engines.

Which engines answer depends on the server's IP address, so check them from the server:

```bash
# Is the name known to this instance? (`enabled: false` is fine for a pinned engine.)
curl -s http://127.0.0.1:8888/config | jq '.engines[] | select(.name == "bing") | {name, enabled}'

# Which engines really answered?
seekrelay --providers searxng search "python asyncio taskgroup" --format json | grep -A3 source_engines
```

SearXNG ignores names it does not know without an error, and if none of the pinned names
is known it uses its default engines. The `source_engines` of the results show what
really ran.

## 6. Exposing it (only if you must)

If other machines need direct access, do not open port 8888. Put a reverse proxy
(Caddy, nginx) in front with HTTPS and authentication, enable `server.limiter: true`
(it needs a Valkey/Redis service; see the SearXNG docs), and pass the credentials via
`SEARXNG_AUTH_HEADER`.

## 7. Maintenance

The image is pinned, so `docker compose pull` changes nothing. To update, look up the
newest version and its digest, put both into `docker-compose.yml`, and check the API again:

```bash
docker pull docker.io/searxng/searxng:latest
docker image inspect docker.io/searxng/searxng:latest \
    --format '{{index .Config.Labels "org.opencontainers.image.version"}} {{index .RepoDigests 0}}'
# image: docker.io/searxng/searxng:<version>@sha256:<digest>
docker compose up -d
curl -s "http://127.0.0.1:8888/search?q=test&format=json" | head -c 300
docker compose logs --tail=100 searxng           # inspect upstream errors
```

Upstream engines change often; updating every few weeks keeps them working.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `AuthenticationError ... search.formats` | JSON not enabled, or the limiter blocked the client |
| Empty results + "unresponsive engines" | Upstream CAPTCHA/timeouts: change `SEARXNG_ENGINES`, wait, or update the image |
| `ProviderUnavailableError ... ConnectError` | Container down or tunnel closed: `docker compose ps`, re-open the tunnel |
| `unexpected redirect` | Wrong `SEARXNG_BASE_URL` (path or scheme), or a proxy redirecting to login |
| Container restarts on start-up | Missing `SEARXNG_SECRET`; check `docker compose logs` |
| Container restarts, log says `settings.yml" is not a valid file` | `searxng/settings.yml` is missing or unreadable. The folder is read-only, so the container cannot create one: restore the file from the repository, readable by everyone |
| Log says `wikipedia engine requires general.contact_url` | Wikipedia, Wikidata and OpenStreetMap stay off until `general.contact_url` is set in `settings.yml` (for example a `mailto:` address). Web search does not need them |
