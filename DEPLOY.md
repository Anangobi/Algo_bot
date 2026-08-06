# Deploying Algo_bot to a Linux VPS

A start-to-finish runbook for putting this bot on a fresh Ubuntu server behind
Caddy with automatic HTTPS. Follow the sections in order the first time; after
that, jump straight to [9. Day 2 operations](#9-day-2-operations) or
[10. Troubleshooting](#10-troubleshooting).

**What you end up with**

```
  TradingView alert
        |  HTTPS (443)
        v
  +-------------------+        internal docker network "edge"
  |  caddy            |  ---->  webhook:8000   (uvicorn webhook_receiver:app)
  |  TLS + Let's      |                |
  |  Encrypt, 80/443  |                +--> Delta Exchange REST API
  +-------------------+
        ^
        |  the ONLY ports published to the host

  chartbot (python trading_bot.py)  -- optional, opt-in profile, no ports
```

Three services, defined in `docker-compose.yml`:

| Service    | Command                                              | Started by default |
| ---------- | ---------------------------------------------------- | ------------------ |
| `webhook`  | `uvicorn webhook_receiver:app --host 0.0.0.0 --port 8000` | yes           |
| `caddy`    | TLS termination, proxies to `webhook:8000`           | yes                |
| `chartbot` | `python trading_bot.py` (headless Chrome)            | **no** — profile `chartbot` |

`webhook` **never** publishes port 8000 to the host. Only `caddy` binds 80/443.

---

## Placeholders

Anywhere you see these, substitute your own value. They are not real.

| Placeholder            | Means                                       | Example of a real value            |
| ---------------------- | ------------------------------------------- | ---------------------------------- |
| `bot.example.com`      | the domain you point at this VPS            | `algo.mytrading.in`                |
| `203.0.113.10`         | the VPS public IPv4 address                 | `139.84.x.x`                       |
| `you@example.com`      | your email, for Let's Encrypt expiry notices| `me@gmail.com`                     |
| `deploy`               | the non-root Linux user you create          | `gobi`                             |
| `YOUR_WEBHOOK_SECRET`  | the long random string you generate in §4.2 | `9f2c...` (64 hex chars)           |

---

## Pre-flight checklist

Tick all of these before you run `docker compose up` for the first time:

- [ ] VPS created, with a **static** public IPv4 (§1.1)
- [ ] Non-root user with sudo + SSH key login working (§1.2)
- [ ] Password SSH login disabled (§1.3)
- [ ] `ufw` allows only 22, 80, 443 (§1.4)
- [ ] Clock synchronised via NTP (§1.5)
- [ ] Docker Engine + compose plugin installed (§2)
- [ ] **DNS A record already resolves to the VPS** (§3) — Caddy fails without it
- [ ] `.env` created, `chmod 600`, filled in (§4)
- [ ] **VPS egress IP whitelisted on the Delta API key** (§5) — nothing trades without it

---

## 1. VPS prerequisites

### 1.1 Sizing

| Deployment                   | RAM       | vCPU | Disk    |
| ---------------------------- | --------- | ---- | ------- |
| `webhook` + `caddy` only     | 1 GB      | 1    | 25 GB   |
| ...plus the `chartbot`       | 2 GB min, 4 GB comfortable | 2 | 25 GB |

Why:

- The webhook receiver is a small FastAPI process — roughly **150 MB** resident.
  Caddy adds ~30 MB.
- The chartbot drives a real headless Chromium. Budget **~1 GB** for it.
  `docker-compose.yml` sets `mem_limit: 1500m` and `shm_size: 1gb` on that
  service; `/dev/shm` is a tmpfs, so that gigabyte comes out of RAM when Chrome
  actually uses it.
- Disk is dominated by the image, not the code: Chromium and its fonts push the
  built image past 1 GB, and Docker keeps old image layers after a rebuild.
  25 GB is the comfortable floor.

Pick a provider and region **close to the exchange** (for Delta India, an
Indian or Singapore region) and confirm the IP is **static / permanently
assigned** — the whole point of §5 is that the IP must not change.

If you are on a 2 GB box and plan to run the chartbot, add swap so a Chrome
spike kills a page instead of the whole machine:

```bash
sudo fallocate -l 2G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
```

Use **Ubuntu 22.04 LTS or 24.04 LTS**. Everything below assumes one of those.

### 1.2 Create a non-root user

Log in as `root` the first time, then:

```bash
adduser deploy                    # prompts for a password; use a strong one
usermod -aG sudo deploy
rsync --archive --chown=deploy:deploy ~/.ssh /home/deploy
```

That last line copies root's `authorized_keys` to the new user, so the SSH key
you already used still works.

**Now open a second terminal** and confirm you can get in as `deploy` before
you touch anything else:

```bash
ssh deploy@203.0.113.10
sudo whoami          # must print: root
```

Keep the root session open until that succeeds. Everything from here runs as
`deploy`.

If you do not yet have a key on the box, push one from your own machine:

```bash
ssh-copy-id deploy@203.0.113.10
```

### 1.3 Harden SSH

Write the overrides into a drop-in file rather than editing the main config —
package upgrades leave drop-ins alone.

```bash
sudo tee /etc/ssh/sshd_config.d/99-hardening.conf >/dev/null <<'EOF'
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
ChallengeResponseAuthentication no
X11Forwarding no
MaxAuthTries 3
EOF

sudo sshd -t && sudo systemctl restart ssh
```

`sshd -t` validates the config. If it prints nothing, the config is good.

> **Do not close your current SSH session.** Open a *new* terminal and log in
> again. If the new login fails you still have the old session to undo the
> change (`sudo rm /etc/ssh/sshd_config.d/99-hardening.conf && sudo systemctl restart ssh`).

Optional but recommended — brute-force protection on port 22:

```bash
sudo apt-get update && sudo apt-get install -y fail2ban
sudo systemctl enable --now fail2ban
```

### 1.4 Firewall: 22, 80, 443 and nothing else

```bash
sudo apt-get install -y ufw

sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow 22/tcp        # SSH
sudo ufw allow 80/tcp        # ACME HTTP-01 challenge + HTTP->HTTPS redirect
sudo ufw allow 443/tcp       # HTTPS
sudo ufw allow 443/udp       # HTTP/3 (optional; drop this line if you prefer)
sudo ufw enable              # answer 'y'
sudo ufw status verbose
```

Expected output — note that **8000 is absent, and must stay absent**:

```
To                         Action      From
--                         ------      ----
22/tcp                     ALLOW IN    Anywhere
80/tcp                     ALLOW IN    Anywhere
443/tcp                    ALLOW IN    Anywhere
443/udp                    ALLOW IN    Anywhere
```

Never run `sudo ufw allow 8000`. Port 8000 is the unauthenticated-at-the-network-
level path straight into the order placement endpoint; it is reachable only from
inside the Docker network, and that is the design.

> **Important Docker/ufw caveat.** Ports that Docker *publishes* (`ports:` in
> compose) are opened with iptables rules that sit **in front of** ufw, so ufw
> cannot block them. Your protection against port 8000 being exposed is not ufw —
> it is the fact that the `webhook` service uses `expose:` and not `ports:`.
> Do not add a `ports:` mapping to it.

Also check your **cloud provider's** firewall / security group (Hetzner Cloud
Firewall, AWS Security Group, Oracle Cloud "Ingress Rules"). Many providers
block everything by default and Caddy will silently fail to get a certificate.
Open 22, 80 and 443 there too.

### 1.5 Clock synchronisation (prevents `expired_signature`)

Delta signs every request with a Unix timestamp and rejects requests whose clock
has drifted. Containers share the host clock, so fix it once on the host:

```bash
sudo timedatectl set-ntp true
timedatectl
```

You want to see:

```
           System clock synchronized: yes
                        NTP service: active
```

---

## 2. Install Docker Engine and the Compose plugin

Do **not** use `apt install docker.io docker-compose` — the distro packages are
old and ship the deprecated `docker-compose` v1 binary, which does not
understand the `profiles:` and `depends_on: condition:` syntax this project
uses. Install from Docker's own repository.

```bash
# 1. Remove any old/conflicting packages (harmless if none are installed)
for pkg in docker.io docker-doc docker-compose docker-compose-v2 podman-docker containerd runc; do
  sudo apt-get remove -y "$pkg"
done

# 2. Add Docker's official GPG key
sudo apt-get update
sudo apt-get install -y ca-certificates curl
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc

# 3. Add the repository for this Ubuntu release
echo \
  "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] \
  https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
  | sudo tee /etc/apt/sources.list.d/docker.list > /dev/null

# 4. Install
sudo apt-get update
sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
```

Let `deploy` use Docker without `sudo`:

```bash
sudo usermod -aG docker $USER
newgrp docker          # applies the new group to THIS shell; log out/in for future ones
```

> Membership of the `docker` group is equivalent to root on this machine. That
> is acceptable for a single-purpose trading box with one operator; do not add
> untrusted users to it.

Verify:

```bash
docker --version              # Docker version 27.x or newer
docker compose version        # Docker Compose version v2.x  (note: "compose", not "compose-")
docker run --rm hello-world
sudo systemctl is-enabled docker    # should print: enabled  (so it survives a reboot)
```

If `docker compose version` errors with "is not a docker command", the compose
*plugin* did not install — re-run step 4.

---

## 3. DNS — do this BEFORE the first start

Caddy asks Let's Encrypt for a certificate the moment it starts. Let's Encrypt
validates ownership by making an HTTP request to
`http://bot.example.com/.well-known/acme-challenge/...`. If the domain does not
already resolve to this VPS, and if TCP 80 is not reachable, that request lands
somewhere else (or nowhere) and issuance fails.

That is not merely a delay: **repeated failures burn a rate limit.** Let's
Encrypt allows only 5 failed validations per hostname per hour, after which you
are locked out for a while even once the DNS is fixed.

### 3.1 Create the record

At your DNS provider:

| Type | Name / Host          | Value          | TTL           |
| ---- | -------------------- | -------------- | ------------- |
| A    | `bot` (or `@` for an apex domain) | `203.0.113.10` | 300 (or the lowest offered) |

- Add an **AAAA** record only if the VPS actually has a working public IPv6
  address. A stale or wrong AAAA record makes Let's Encrypt fail even when the A
  record is perfect, because validation prefers IPv6.
- **Cloudflare users:** set the record to **DNS only** (grey cloud) for the
  first issuance. The orange-cloud proxy intercepts port 80 and the challenge
  never reaches Caddy.

### 3.2 Confirm it before continuing

From the VPS:

```bash
sudo apt-get install -y dnsutils
dig +short A bot.example.com          # must print 203.0.113.10
dig +short AAAA bot.example.com       # must be empty, or your real IPv6
```

And from your own laptop (different resolver, different network):

```bash
dig +short bot.example.com
```

Both must return the VPS IP. DNS propagation can take from 60 seconds to a few
hours depending on the TTL of any record you replaced. **Wait for it.** There is
nothing to gain from starting early.

---

## 4. Get the code onto the box and create `.env`

### 4.1 Clone

```bash
sudo apt-get install -y git
cd ~
git clone https://github.com/Anangobi/Algo_bot.git algobot
cd ~/algobot
```

For a private repository, either use a deploy key
(`ssh-keygen -t ed25519 -C "algobot-vps"`, then add `~/.ssh/id_ed25519.pub` to
the repo's Deploy Keys and clone the `git@github.com:` URL) or copy the folder
up from your machine with `rsync`/`scp` — **excluding `venv/`, `.git/` and
`.env`**.

Everything below assumes you are in `~/algobot` (the directory holding
`docker-compose.yml`).

### 4.2 Create `.env`

```bash
cp .env.example .env
chmod 600 .env
ls -l .env            # must show: -rw------- 1 deploy deploy
```

`.env` holds **live API credentials and the webhook secret in plaintext**.

- `chmod 600` means only `deploy` (and root) can read it. Do this before you
  paste any secret in.
- It is already listed in `.gitignore`. Confirm with
  `git check-ignore -v .env` — it must print a matching rule. **Never**
  `git add -f .env`.
- It is also in `.dockerignore`, so secrets are never baked into an image layer.
  Compose injects it at run time via `env_file:`.
- If a secret is ever committed or pasted into a chat/screenshot, treat it as
  burned: delete the API key on Delta and issue a new one.

Generate a strong webhook secret on the box:

```bash
openssl rand -hex 32
```

Then edit the file:

```bash
nano .env
```

### 4.3 Variable reference

These are the variables the deployment reads. Anything else in `.env.example`
is optional tuning.

| Variable                 | Required          | Default                                 | Notes |
| ------------------------ | ----------------- | --------------------------------------- | ----- |
| `DOMAIN`                 | **yes**           | —                                       | e.g. `bot.example.com`. Caddy refuses to start without it. |
| `ACME_EMAIL`             | **yes**           | —                                       | Let's Encrypt contact address. Expiry warnings go here. |
| `DELTA_API_BASE_URL`     | no                | `https://cdn-ind.testnet.deltaex.org`   | **Testnet by default.** See §9.7 to go live. |
| `DELTA_API_KEY`          | **yes**           | —                                       | Host-specific — a testnet key is invalid on the live host. |
| `DELTA_API_SECRET`       | **yes**           | —                                       | Shown once at key creation. |
| `WEBHOOK_SECRET`         | **yes** in prod   | empty                                   | `openssl rand -hex 32`. Without it the endpoint returns 503. |
| `ALLOW_INSECURE_WEBHOOK` | no                | `false`                                 | Only `true` permits an empty `WEBHOOK_SECRET`. **Never set this on a public VPS.** |
| `DEFAULT_POSITION_SIZE`  | no                | `1`                                     | Contracts per order when the alert omits `size`. |
| `DEFAULT_SYMBOL`         | no                | `BTCUSD`                                | Used when the alert omits `symbol`. |
| `PRODUCT_SYMBOL`         | no                | `BTCUSD`                                | Symbol the chartbot trades. |
| `TRADINGVIEW_URL`        | chartbot only     | `https://www.tradingview.com`           | The chart the chartbot watches. |
| `HEADLESS`               | no                | `true`                                  | Forced to `true` for the chartbot service; a VPS has no display. |
| `SIGNAL_CHECK_INTERVAL`  | no                | `5`                                     | Seconds between chartbot screenshots. Raising it slows disk growth. |
| `LOG_LEVEL`              | no                | `INFO`                                  | `DEBUG` when diagnosing. |
| `LOG_TO_FILE`            | no                | `false`                                 | Leave false — containers log to stdout and Docker rotates them. |
| `CHROME_BIN`             | no                | `/usr/bin/chromium` (set in the image)  | Do not override on the VPS. |
| `CHROMEDRIVER_PATH`      | no                | `/usr/bin/chromedriver` (set in the image) | Do not override on the VPS. |

A minimal working `.env` for a first testnet deploy:

```dotenv
DOMAIN=bot.example.com
ACME_EMAIL=you@example.com

DELTA_API_BASE_URL=https://cdn-ind.testnet.deltaex.org
DELTA_API_KEY=paste_your_testnet_key_here
DELTA_API_SECRET=paste_your_testnet_secret_here

WEBHOOK_SECRET=paste_the_openssl_rand_output_here
ALLOW_INSECURE_WEBHOOK=false

DEFAULT_SYMBOL=BTCUSD
DEFAULT_POSITION_SIZE=1

LOG_LEVEL=INFO
LOG_TO_FILE=false
```

Formatting rules for this file — compose is picky:

- `KEY=value`, **no spaces** around `=`.
- **No quotes** unless the value genuinely contains one.
- No trailing spaces (they end up inside the signed API request or the TLS
  hostname).
- `#` starts a comment only at the beginning of a line.

Sanity-check what compose actually parsed, without leaking secrets to the
terminal:

```bash
docker compose config | grep -E 'DOMAIN|ACME_EMAIL|DELTA_API_BASE_URL'
```

---

## 5. Whitelist the VPS IP on your Delta API key

**This is the step everyone forgets, and nothing trades until it is done.**

Delta API keys are IP-restricted: the key only works from addresses you have
explicitly listed. This is also the main reason to run on a VPS at all — a home
connection on mobile broadband (Jio and similar) gets a new address every time
the link resets, so the whitelist goes stale constantly and every order starts
failing with `ip_not_whitelisted_for_api_key`. A VPS has one address, forever.

### 5.1 Find the VPS's *egress* IP

The address the exchange sees is the address the VPS sends traffic *from*. On
most VPS providers this equals the public IPv4 you SSH into, but on NAT'd or
floating-IP setups it does not — so measure it, do not assume it.

Run this **on the VPS**:

```bash
curl -4 -s https://api.ipify.org; echo
```

Cross-check with a second, independent service:

```bash
curl -4 -s https://ifconfig.me; echo
dig +short -4 myip.opendns.com @resolver1.opendns.com
```

All three should agree. That number is what you whitelist.

> `hostname -I` shows the interfaces on the box, which on a NAT'd provider is a
> private address like `10.0.0.5`. It is **not** the egress IP. Do not use it.

Containers on the default bridge network egress through the host, so the
container sees the same address. Confirm it if you want to be certain (this is a
read-only request and places no orders):

```bash
docker compose run --rm webhook python -c "import urllib.request; print(urllib.request.urlopen('https://api.ipify.org', timeout=10).read().decode())"
```

### 5.2 Add it to the key

1. Log in to the **same Delta site the key belongs to**:
   - India **testnet**: <https://demo.delta.exchange/app>
   - India **live**: <https://india.delta.exchange/app>
2. Go to **Settings → API Keys**.
3. Edit the key you put in `.env` (or create one), and add the egress IP from
   §5.1 to its **IP whitelist**.
4. Make sure the key has **trading permission** enabled, not read-only.
5. Save. Changes usually take effect immediately.

The whitelist is **per key**. A live key issued later needs the VPS IP added
again — see §9.7.

### 5.3 Verify (read-only, places no orders)

The repo ships a diagnostic that only performs GET requests:

```bash
docker compose run --rm webhook python check_delta_auth.py
```

A good result looks like:

```
host   : https://cdn-ind.testnet.deltaex.org  (India testnet (paper trading))
key    : abc123...wxyz  (len 30)
secret : set, len 60
signing: delta_v2

public API reachable: <N> products listed

AUTH OK - credentials and IP are both accepted.
  net equity: ...
  USD: ...
```

If it fails, it names the exact problem and, for the whitelist case, prints the
IP Delta actually saw. Fix that before continuing — see §10.

---

## 6. First start

```bash
cd ~/algobot
docker compose up -d --build
```

The first build downloads Python, Chromium and chromedriver: expect **5–15
minutes** on a small VPS. Subsequent builds reuse cached layers and take
seconds unless `requirements.txt` changed.

Watch it come up:

```bash
docker compose ps
```

Wait until you see this — `webhook` must reach `(healthy)`, which takes up to
~45 seconds because of the health check's start period:

```
NAME               IMAGE                COMMAND                  STATUS
algobot-caddy      caddy:2-alpine       "caddy run --config …"   Up 1 minute
algobot-webhook    algobot-app:latest   "/usr/bin/tini -- uv…"   Up 1 minute (healthy)
```

### 6.1 Confirm the certificate was issued

```bash
docker compose logs -f caddy
```

You are looking for these lines (press `Ctrl-C` to stop following):

```
{"level":"info","logger":"tls.obtain","msg":"acquiring lock","identifier":"bot.example.com"}
{"level":"info","logger":"tls.issuance.acme","msg":"trying to solve challenge","identifier":"bot.example.com","challenge_type":"http-01"}
{"level":"info","logger":"tls.obtain","msg":"certificate obtained successfully","identifier":"bot.example.com"}
```

**`certificate obtained successfully` is the line that matters.** If you instead
see `could not get certificate from issuer`, stop and go to §10.6 — do not keep
restarting Caddy in a loop, because each attempt counts against the Let's
Encrypt failure rate limit.

### 6.2 Confirm the app started

```bash
docker compose logs webhook | tail -20
```

Expect uvicorn's:

```
INFO:     Started server process [1]
INFO:     Application startup complete.
INFO:     Uvicorn running on http://0.0.0.0:8000 (Press CTRL+C to quit)
```

The line `Delta API host: https://cdn-ind.testnet.deltaex.org` appears on the
**first alert**, not at startup — the exchange client is created lazily on the
first request for a symbol.

---

## 7. Verify end to end

### 7.1 HTTPS and the health endpoint

From your laptop (not the VPS — you want to test the public path):

```bash
curl -fsS https://bot.example.com/health
```

Expected, exactly:

```json
{"status":"ok"}
```

`/health` is deliberately unauthenticated: the Docker `HEALTHCHECK`, Caddy and
any uptime monitor all use it.

Check the HTTP→HTTPS redirect:

```bash
curl -sI http://bot.example.com/health | head -3
```

Expect a `3xx` with a `Location: https://bot.example.com/health` header.

Check that FastAPI's interactive docs are blocked at the edge (they would
publish your exact order schema to anyone who looks):

```bash
curl -s -o /dev/null -w '%{http_code}\n' https://bot.example.com/docs      # 404
```

### 7.2 Confirm port 8000 is NOT reachable

From your laptop:

```bash
curl --max-time 5 http://203.0.113.10:8000/health
```

You want a **connection refused or a timeout**. If this returns
`{"status":"ok"}`, someone has added a `ports:` mapping to the `webhook`
service — remove it and redeploy immediately.

On the VPS, confirm what is actually listening:

```bash
sudo ss -lntp | grep -E ':(80|443|8000)\s'
```

You should see 80 and 443 bound by `docker-proxy`, and **nothing on 8000**.

### 7.3 Prove authentication works — without placing an order

Two safe probes. Neither reaches the exchange's order endpoint.

**Wrong secret → 403:**

```bash
curl -s -o /dev/null -w '%{http_code}\n' \
  -X POST https://bot.example.com/webhook \
  -H 'Content-Type: application/json' \
  -d '{"signal":"PING","secret":"definitely-wrong"}'
```

Expect `403`.

**Correct secret, nonsense signal → 400:**

```bash
curl -sS -X POST https://bot.example.com/webhook \
  -H 'Content-Type: application/json' \
  -d '{"signal":"PING","symbol":"BTCUSD","secret":"YOUR_WEBHOOK_SECRET"}'
```

Expect:

```json
{"detail":"Unknown signal: PING"}
```

Getting `400` here proves the whole chain works: DNS → TLS → Caddy → uvicorn →
secret verification → routing. It also warms the product lookup, so check the
log for confirmation that the symbol resolved:

```bash
docker compose logs webhook | grep -i 'OrderManager\|Product'
```

You want `Initialized OrderManager for BTCUSD (ID: 84)`. If you instead see
`Product BTCUSDT not found`, your symbol is wrong — **`BTCUSDT` does not exist
on Delta India testnet; use `BTCUSD`.**

### 7.4 Optional: one real testnet order

Only do this while `DELTA_API_BASE_URL` points at the **testnet**. It places a
real order on the paper-trading account.

```bash
curl -sS -X POST https://bot.example.com/webhook \
  -H 'Content-Type: application/json' \
  -d '{"signal":"BUY","symbol":"BTCUSD","order_type":"MARKET","size":1,"secret":"YOUR_WEBHOOK_SECRET"}'
```

Then close it again:

```bash
curl -sS -X POST https://bot.example.com/webhook \
  -H 'Content-Type: application/json' \
  -d '{"signal":"EXIT","symbol":"BTCUSD","order_type":"MARKET","secret":"YOUR_WEBHOOK_SECRET"}'
```

Confirm both in the Delta testnet web UI (Orders / Positions) — not just in the
logs.

### 7.5 Configure the TradingView alert

**Why Caddy is mandatory:** TradingView only sends webhooks to ports **80 and
443**, and it will not accept an `http://IP:8000/...` URL. Terminating TLS on
443 with a real certificate is the only way TradingView can reach this bot.

In TradingView: open your alert → **Notifications** tab → tick **Webhook URL**:

```
https://bot.example.com/webhook
```

Then put the JSON in the alert's **Message** box (the "Settings" tab). Note
there is no field in TradingView's alert dialog for custom headers, which is why
the receiver also accepts the secret inside the body — use `"secret"`:

**Entry (long):**

```json
{
  "signal": "BUY",
  "symbol": "BTCUSD",
  "order_type": "MARKET",
  "size": 1,
  "secret": "YOUR_WEBHOOK_SECRET"
}
```

**Entry (short):** identical, with `"signal": "SELL"`.

**Exit:**

```json
{
  "signal": "EXIT",
  "symbol": "BTCUSD",
  "order_type": "MARKET",
  "secret": "YOUR_WEBHOOK_SECRET"
}
```

**Limit order using TradingView's price placeholder** (`{{close}}` is
substituted with a bare number — leave it unquoted):

```json
{
  "signal": "BUY",
  "symbol": "BTCUSD",
  "order_type": "LIMIT",
  "price": {{close}},
  "size": 1,
  "secret": "YOUR_WEBHOOK_SECRET"
}
```

**From a Pine strategy**, `{{strategy.order.action}}` expands to lowercase
`buy`/`sell`; the receiver upper-cases the signal, so this works as-is:

```json
{
  "signal": "{{strategy.order.action}}",
  "symbol": "BTCUSD",
  "order_type": "MARKET",
  "secret": "YOUR_WEBHOOK_SECRET"
}
```

Accepted `signal` values: `BUY`, `SELL`, `EXIT`, `REV BUY`, `REV SELL`,
`REVBUY`, `REVSELL`. Field defaults: `symbol` → `DEFAULT_SYMBOL`, `order_type` →
`MARKET`, `size` → `DEFAULT_POSITION_SIZE`.

If your setup *can* send headers (a proxy, or a client other than TradingView),
`X-WEBHOOK-SECRET: YOUR_WEBHOOK_SECRET` is accepted as well and you can drop
`"secret"` from the body.

Save the alert, then trigger it (or wait for it) and watch:

```bash
docker compose logs -f webhook
```

### 7.6 What the response codes mean

TradingView records the HTTP status of each delivery in its alert log, so these
are your audit trail. **The receiver never returns 200 for something that did
not happen.**

| Code | Meaning                                                        | What to do |
| ---- | -------------------------------------------------------------- | ---------- |
| 200  | Order accepted by the exchange (or position closed)            | Nothing |
| 400  | Unknown `signal`, or an exit size of 0 / unparsable            | Fix the alert JSON |
| 403  | `secret` / `X-WEBHOOK-SECRET` did not match `WEBHOOK_SECRET`   | Fix the alert or `.env` |
| 409  | `flat` — nothing open to close; or `busy` — a duplicate exit is already running | Usually benign; check you are not double-firing alerts |
| 422  | Malformed JSON, or `signal` missing entirely                   | Fix the alert body |
| 500  | Unhandled error                                                | Read `docker compose logs webhook` |
| 502  | Exchange rejected the order, or the position query failed      | §10 — usually credentials, whitelist or symbol |
| 503  | `WEBHOOK_SECRET` is not configured; refusing to trade          | Set it in `.env`, then `docker compose up -d` |

---

## 8. The optional `chartbot` profile

The chartbot is the *other* way to get signals: instead of TradingView pushing
alerts to you, it opens the chart in a headless Chromium on the VPS,
screenshots it every few seconds, and detects signals from the image.

### 8.1 Why it is off by default

- **It costs ~1 GB of RAM.** A 1 GB VPS that runs fine with the webhook alone
  will start OOM-killing things with Chrome added.
- **It is not needed if you use TradingView alerts.** The webhook path is more
  reliable and far cheaper.
- **Running both at once means two independent sources of orders** hitting the
  same account, with no coordination between them. That is how you end up with
  a doubled position.
- Image-based signal detection needs tuning to your specific chart before it is
  trustworthy.

So `docker compose up -d` never starts it. You have to ask.

### 8.2 Enable it

Set the chart it should watch in `.env` first:

```dotenv
TRADINGVIEW_URL=https://www.tradingview.com/chart/YOUR_CHART_ID/
PRODUCT_SYMBOL=BTCUSD
SIGNAL_CHECK_INTERVAL=5
```

Then:

```bash
docker compose --profile chartbot up -d --build
docker compose --profile chartbot logs -f chartbot
```

The `--profile chartbot` flag is required on **every** command that should
include it — `up`, `logs`, `stop`, `down`, `ps`. Without it, compose acts as
though the service does not exist (so a plain `docker compose down` will leave
the chartbot container running).

Confirm from the logs that Chromium actually launched and that it opened the
chart URL you configured — if the log shows a different chart than the one in
`.env`, the URL is not being picked up from the environment and you need to
check `trading_bot.py`.

### 8.3 Stop it

```bash
docker compose --profile chartbot stop chartbot
docker compose --profile chartbot rm -f chartbot
```

### 8.4 Screenshots grow without bound

The bot writes one PNG per check interval into the `algobot_chartbot_screenshots`
volume and never deletes them. At the default 5-second interval that is ~17 000
files a day. Prune on a schedule:

```bash
docker run --rm -v algobot_chartbot_screenshots:/s alpine \
  sh -c 'find /s -type f -mmin +120 -delete'
```

Add it to cron (`crontab -e`) to run hourly:

```
0 * * * * docker run --rm -v algobot_chartbot_screenshots:/s alpine sh -c 'find /s -type f -mmin +120 -delete'
```

Raising `SIGNAL_CHECK_INTERVAL` reduces the rate proportionally.

---

## 9. Day 2 operations

All commands run from `~/algobot`.

### 9.1 Logs

```bash
docker compose logs -f --tail=100 webhook      # the trading path
docker compose logs -f --tail=100 caddy        # TLS, certs, HTTP access log
docker compose logs --since 1h webhook         # last hour only
docker compose logs webhook | grep -i error
docker compose --profile chartbot logs -f chartbot
```

Docker rotates these at 10 MB × 5 files per container (50 MB ceiling), set in
`docker-compose.yml`. Caddy's access log has the webhook secret, `Authorization`
and `Cookie` headers stripped out before writing.

### 9.2 Status and restarts

```bash
docker compose ps                    # look for (healthy)
docker compose restart webhook       # restart one service
docker compose restart               # restart everything
docker stats --no-stream             # live CPU / RAM per container
```

### 9.3 After changing `.env`

`docker compose restart` does **not** re-read `env_file`. You must recreate:

```bash
docker compose up -d
```

Compose detects the changed environment and recreates the affected containers.
Verify the change took:

```bash
docker compose exec webhook printenv DELTA_API_BASE_URL
```

### 9.4 After changing code

```bash
cd ~/algobot
git pull
docker compose up -d --build
docker compose ps                    # wait for (healthy)
curl -fsS https://bot.example.com/health
```

If the chartbot is running, include its profile so it is rebuilt too:

```bash
docker compose --profile chartbot up -d --build
```

Run the test suite before deploying a change — every test must pass, and it
takes about two seconds:

```powershell
# Windows dev machine, from the project directory
& venv\Scripts\python.exe -m pytest -q
```

```bash
# or inside the container on the VPS
docker compose run --rm webhook python -m pytest -q
```

### 9.5 Backups

Two things are worth backing up:

**1. `.env`** — the credentials. Keep an *encrypted* copy off the box:

```bash
# on your laptop
scp deploy@203.0.113.10:~/algobot/.env ./algobot.env.backup
```

Store it in a password manager or encrypted volume. Never in the repo, never in
cloud storage unencrypted.

**2. The `caddy_data` volume** — the issued certificates and the ACME account
key. Losing it forces re-issuance, and Let's Encrypt allows only 5 duplicate
certificates per domain per week.

```bash
docker run --rm \
  -v algobot_caddy_data:/data:ro \
  -v "$PWD":/backup \
  alpine tar czf "/backup/caddy_data-$(date +%F).tar.gz" -C /data .
```

Confirm the volume names on your box with `docker volume ls` (the `algobot_`
prefix comes from `name: algobot` in the compose file).

Restore:

```bash
docker compose down
docker run --rm -v algobot_caddy_data:/data -v "$PWD":/backup \
  alpine sh -c 'cd /data && tar xzf /backup/caddy_data-2026-08-05.tar.gz'
docker compose up -d
```

> **Never run `docker compose down -v` on this stack** unless you mean to
> destroy the certificates.

### 9.6 Housekeeping

```bash
docker compose pull caddy && docker compose up -d caddy   # update Caddy
docker image prune -f                                     # reclaim old layers
docker system df                                          # what is using disk
df -h /                                                   # host disk
```

Optional, for OS security patches:

```bash
sudo apt-get install -y unattended-upgrades
sudo dpkg-reconfigure --priority=low unattended-upgrades
```

### 9.7 Emergency stop

To stop trading **immediately** without touching the exchange:

```bash
docker compose stop webhook
```

Caddy stays up and returns 502 to TradingView, which records the failure in its
alert log so you can see exactly which signals were missed. Restart with
`docker compose start webhook`.

To stop the chartbot as well:

```bash
docker compose --profile chartbot stop
```

> Stopping the bot does **not** close open positions. If you are carrying a
> position, close it in the Delta web UI.

### 9.8 Flipping from testnet to live

> ### ⚠️ REAL MONEY
> After this change every alert that reaches the webhook places a real order
> with real funds. There is no confirmation prompt, no dry-run and no undo. A
> misconfigured alert, a duplicated TradingView notification, or a strategy
> that fires more often than you expected will all trade the account. Do not do
> this until you have watched the bot behave correctly on testnet for at least
> several days of live market hours.

Checklist:

1. **Verify on testnet first.** Entries fill, exits close the position, and the
   response codes in TradingView's alert log are 200s. Confirm the position
   count in the Delta UI matches what you expect.
2. **Create live API keys** at <https://india.delta.exchange/app> → Settings →
   API Keys. Live and testnet accounts are entirely separate: the testnet key
   will not work on the live host and vice versa.
3. **Whitelist the VPS IP on the LIVE key.** It is a different key, so it has a
   different, empty whitelist. Re-run §5.1 to get the egress IP and add it.
   Skipping this is the single most common failure at this step.
4. **Confirm the live symbol.** Product symbols and product IDs are *not* the
   same across testnet and live. Check the symbol exists on the live account
   before you switch — the webhook returns 502 with
   `Product X not available on this exchange host` if it does not.
5. **Review position sizing.** `DEFAULT_POSITION_SIZE=1` on testnet meant play
   money. Decide deliberately what it should be with real money.
6. **Edit `.env`** — three lines:

   ```dotenv
   DELTA_API_BASE_URL=https://api.india.delta.exchange
   DELTA_API_KEY=your_LIVE_key
   DELTA_API_SECRET=your_LIVE_secret
   ```

7. **Recreate and verify:**

   ```bash
   docker compose up -d
   docker compose exec webhook printenv DELTA_API_BASE_URL   # must be the live host
   docker compose run --rm webhook python check_delta_auth.py
   ```

   `check_delta_auth.py` prints `India LIVE (real money)` and your real
   balances. It places no orders.
8. **Watch the first live trade end to end** — logs, TradingView's alert log,
   and the Delta UI — before you leave it unattended.

To go back to testnet, set `DELTA_API_BASE_URL` back to
`https://cdn-ind.testnet.deltaex.org`, restore the testnet key/secret, and
`docker compose up -d`. Keep both key pairs somewhere safe so switching is a
30-second edit.

---

## 10. Troubleshooting

### 10.1 Quick reference

| Symptom / error string | Cause | Fix |
| ---------------------- | ----- | --- |
| `invalid_api_key` | The key belongs to a **different Delta platform** than `DELTA_API_BASE_URL` points at (testnet key against the live host, or India key against the global host). | Set `DELTA_API_BASE_URL` to the site you created the key on, then `docker compose up -d`. See §10.2. |
| `ip_not_whitelisted_for_api_key` | The VPS's egress IP is not on the key's whitelist. | §5 — get the egress IP with `curl -4 -s https://api.ipify.org` and add it to the key. The error's `context.client_ip` shows the address Delta saw. |
| `expired_signature` | Host clock drift. Delta signs with a Unix timestamp in seconds and rejects stale ones. | `sudo timedatectl set-ntp true`, confirm `System clock synchronized: yes`, then `docker compose restart`. See §10.3. |
| `bad_schema` | Malformed order payload — most often a `LIMIT` order with no `price`, or a non-integer `size`. | §10.4. |
| `No open position ... nothing to close` (HTTP 409, `"reason":"flat"`) | An `EXIT` arrived when the exchange reports no open position. | §10.5 — usually a duplicate exit alert, or the entry never filled. |
| `WEBHOOK_SECRET is not configured` (HTTP 503) | `WEBHOOK_SECRET` is empty in `.env`. | Set it, `docker compose up -d`. Do **not** work around it with `ALLOW_INSECURE_WEBHOOK=true`. |
| `Invalid webhook secret` (HTTP 403) | The alert's `secret` / `X-WEBHOOK-SECRET` does not match. | Copy the value from `.env` exactly — no quotes, no trailing space. |
| `Product BTCUSDT not available on this exchange host` (HTTP 502) | Wrong symbol. **`BTCUSDT` does not exist on Delta India testnet.** | Use `BTCUSD`. Set `DEFAULT_SYMBOL=BTCUSD` and fix the alert JSON. |
| `could not get certificate from issuer` (caddy) | ACME challenge failed: DNS, firewall, or something else on port 80. | §10.6. |
| `DOMAIN must be set in .env` on `docker compose up` | `DOMAIN` or `ACME_EMAIL` missing from `.env`. | Add them. Compose refuses to start rather than issue a certificate for an empty hostname. |
| `bind: address already in use` on port 80/443 | nginx/apache is already running on the host. | `sudo systemctl disable --now nginx apache2`, then `docker compose up -d`. |
| `webhook` container stuck `(unhealthy)` or restarting | The app is crashing on startup. | `docker compose logs webhook` — read the traceback. |
| `chartbot` shows `(unhealthy)` but the logs look fine | Cosmetic. The chartbot runs the same image as the webhook, so it inherits the image's HTTP health check — and it has no HTTP listener for that check to hit. | Judge the chartbot by its logs, not by the health column. To silence it, add `healthcheck: {disable: true}` to the `chartbot` service in `docker-compose.yml`. |
| TradingView alert log shows a timeout, but the trade happened | TradingView gives a webhook only a few seconds before it gives up; the order still completed server-side. | Expected. Do **not** add retries — a retried POST can place the same order twice. |

### 10.2 `invalid_api_key`

Delta runs four separate platforms, each with its own accounts and keys:

| Host | Platform |
| ---- | -------- |
| `https://cdn-ind.testnet.deltaex.org` | India testnet (paper trading) — **the default** |
| `https://api.india.delta.exchange` | India **live** (real money) |
| `https://testnet-api.delta.exchange` | Global testnet |
| `https://api.delta.exchange` | Global **live** (real money) |

A key issued on one returns `invalid_api_key` on all the others. Diagnose:

```bash
docker compose exec webhook printenv DELTA_API_BASE_URL
docker compose run --rm webhook python check_delta_auth.py
```

The script names the host it is talking to and lists the alternatives.

### 10.3 `expired_signature`

Containers use the host clock, so fix it on the host:

```bash
timedatectl                       # want "System clock synchronized: yes"
sudo timedatectl set-ntp true
sudo systemctl restart systemd-timesyncd
docker compose restart
```

If NTP cannot reach the internet (a restrictive egress firewall), allow outbound
UDP 123.

### 10.4 `bad_schema`

Delta's wire format is lowercase and uses its own enum names —
`buy`/`sell` and `limit_order`/`market_order`. The API wrapper already
translates `BUY`/`SELL` and `LIMIT`/`MARKET` for you, so a `bad_schema` from a
webhook alert almost always means one of:

- `"order_type": "LIMIT"` with **no `price`** field. Either add
  `"price": {{close}}` or switch to `"order_type": "MARKET"`.
- A non-integer `size` (`"size": 0.5`). Sizes are whole contracts.
- A price that violates the product's tick size.

Reproduce with the exact alert body:

```bash
curl -sS -X POST https://bot.example.com/webhook \
  -H 'Content-Type: application/json' \
  -d '<paste the exact JSON from the TradingView alert here>'
```

then read `docker compose logs webhook | tail -30` for the full rejection body
Delta returned.

### 10.5 "nothing to close" / historical "No entry order to close"

Older versions of this bot tracked the entry only in memory, so a container
restart made every subsequent `EXIT` log `No entry order to close` and return
nothing — while the position stayed open on the exchange. That is fixed: exits
are now resolved against the **live exchange position**, so they work across
restarts.

What a 409 `"reason":"flat"` means today is literal: the exchange says there is
nothing open on that symbol. Common causes:

- A duplicate `EXIT` alert — the first one already closed it. Benign.
- The entry order never filled (a `LIMIT` order still resting). Check open
  orders in the Delta UI.
- The alert's `symbol` is not the symbol you actually have a position in.

A 409 `"reason":"busy"` means two exits arrived at the same instant and the
second was refused on purpose, so the position cannot be closed twice.

If the response is **502** with `"reason":"unknown"`, the position *query*
itself failed — the state is genuinely unknown. Check the position manually in
the Delta UI before firing anything else.

### 10.6 Caddy will not issue a certificate

Work through this in order:

1. **Does DNS resolve to this box?**

   ```bash
   dig +short A bot.example.com          # must equal the VPS public IP
   dig +short AAAA bot.example.com       # empty, or a working IPv6 on this box
   ```

   A stale `AAAA` record is a classic cause: validation prefers IPv6, fails, and
   the correct `A` record never gets used. Delete the AAAA record if the box has
   no working IPv6.

2. **Is port 80 reachable from the internet?** Test from your laptop, not the
   VPS:

   ```bash
   curl -sI http://bot.example.com/ | head -1
   ```

   Nothing at all means a firewall is dropping it. Check both `sudo ufw status`
   *and* your cloud provider's security group.

3. **Is Cloudflare proxying?** Set the record to DNS-only (grey cloud) and
   `docker compose restart caddy`.

4. **Is something else on port 80?**

   ```bash
   sudo ss -lntp | grep ':80 '
   ```

   Only `docker-proxy` should appear.

5. **Read the actual error:**

   ```bash
   docker compose logs caddy | grep -iE 'error|challenge|obtain'
   ```

   - `no such host` → DNS.
   - `timeout during connect` → firewall.
   - `urn:ietf:params:acme:error:rateLimited` / "too many failed authorizations"
     → you have hit the Let's Encrypt limit (5 failures per hostname per hour).
     **Stop restarting Caddy.** Fix the underlying problem, then use the staging
     CA to test.

6. **Test with the staging CA** while you fix things. In `Caddyfile`, uncomment:

   ```
   acme_ca https://acme-staging-v02.api.letsencrypt.org/directory
   ```

   then `docker compose restart caddy`. Staging has far looser limits but issues
   certificates your browser will not trust — the "not secure" warning is
   expected. Comment the line out again and `docker compose restart caddy` once
   everything resolves cleanly.

### 10.7 Alerts stop arriving with no errors anywhere

Check whether the optional TradingView source-IP allowlist in `Caddyfile` was
enabled. If it was and TradingView has since added a new sending address, alerts
are 403'd at the edge and the bot looks perfectly healthy while doing nothing:

```bash
docker compose logs caddy | grep '"status":403'
```

The allowlist is defence in depth only — `WEBHOOK_SECRET` is what actually
authenticates the caller.

### 10.8 Collecting everything at once

When you need to ask for help, this gathers the useful state without printing
any secrets:

```bash
cd ~/algobot
{
  echo '--- compose ps ---';        docker compose ps
  echo '--- disk ---';              df -h / ; docker system df
  echo '--- clock ---';             timedatectl | head -6
  echo '--- egress ip ---';         curl -4 -s https://api.ipify.org; echo
  echo '--- dns ---';               dig +short A "$(grep -E '^DOMAIN=' .env | cut -d= -f2)"
  echo '--- caddy (30) ---';        docker compose logs --tail=30 caddy
  echo '--- webhook (50) ---';      docker compose logs --tail=50 webhook
} > ~/algobot-diag.txt
```

Read `~/algobot-diag.txt` before sharing it, in case a log line contains
something you would rather not publish.
