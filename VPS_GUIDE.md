# Production guide: hardened single VPS + Cloudflare + Nginx + Docker + GitHub Actions

> **Placeholders used throughout. Replace them with your own values:**
> `example.com` = your domain · `deploy` = your login/deploy user on the server ·
> `/opt/starter` = app directory · `ghcr.io/<owner>/<repo>` = your GitHub image ·
> `<VPS_IP>` = server IPv4 · `<SSH_PORT>` = 22 or your custom SSH port.

| Decision | Value |
|---|---|
| Domain | `example.com` (apex; `www` redirects to it) |
| DNS / CDN / WAF | Cloudflare (proxied, orange cloud) |
| Server | 1 VPS (any provider: Hetzner, DigitalOcean, Linode, ...), Ubuntu 24.04 LTS, **≥ 2 GB RAM** |
| Login / deploy user | `deploy` |
| App runtime | Docker, blue-green: 1 live container with 1 uvicorn worker (`app-blue` :8001 **or** `app-green` :8002); both run only during a deploy |
| Reverse proxy | Nginx on the host (TLS, blue-green switch, rate limiting, headers) |
| Database | **Neon** (managed Postgres), brand-new empty DB |
| Image registry | GitHub Container Registry `ghcr.io/<owner>/<repo>` (private) |
| CI/CD | `.github/workflows/deploy.yml`: test → build → smoke test → push → deploy |
| Deploy logic | `/opt/starter/deploy.sh` (from `deploy/deploy.sh` in the repo) |


---

## Table of contents

0. [How it fits together](#0-how-it-fits-together)
1. [Accounts and 2FA](#1-accounts-and-2fa-do-this-first)
2. [Domain → Cloudflare](#2-domain--cloudflare)
3. [Create the VPS](#3-create-the-vps)
4. [SSH keys on your laptop](#4-ssh-keys-on-your-laptop)
5. [First login, user, SSH hardening](#5-first-login-user-ssh-hardening)
6. [Firewall: UFW + Cloudflare-only web access](#6-firewall-ufw--cloudflare-only-web-access)
7. [Fail2Ban](#7-fail2ban)
8. [Automatic security updates](#8-automatic-security-updates)
9. [Kernel hardening and swap](#9-kernel-hardening-and-swap)
10. [Install Docker (hardened)](#10-install-docker-hardened)
11. [Nginx + TLS (Origin CA + Authenticated Origin Pulls)](#11-nginx--tls-origin-ca--authenticated-origin-pulls)
12. [Neon database](#12-neon-database)
13. [App directory and secrets on the VPS](#13-app-directory-and-secrets-on-the-vps)
14. [GitHub: CI key, secrets, repo protection](#14-github-ci-key-secrets-repo-protection)
15. [First deploy and external services](#15-first-deploy-and-external-services)
16. [Monitoring](#16-monitoring)
17. [Backups and restore](#17-backups-and-restore)
18. [Day-2 operations cheat sheet](#18-day-2-operations-cheat-sheet)
19. [Troubleshooting](#19-troubleshooting)
20. [Security checklist and maintenance cadence](#20-security-checklist-and-maintenance-cadence)

---

## 0. How it fits together

```
 Visitor ──HTTPS──► Cloudflare edge  (DNS, CDN, WAF, DDoS, Bot Fight, HTTPS cert)
                        │
                        │ HTTPS, Full (strict) + Cloudflare client certificate (mTLS)
                        ▼
 ┌──────────────────── VPS (Ubuntu 24.04) ──────────────────────────────┐
 │ UFW: 80/443 only from Cloudflare IPs · SSH (rate-limited) · rest denied │
 │                                                                       │
 │ Nginx :443  ── checks Cloudflare client cert, real visitor IP,        │
 │   │            rate limits, security headers, blocks scanners         │
 │   ├──► 127.0.0.1:8001  app-blue   (Docker, read-only, non-root)       │
 │   └─ ─ 127.0.0.1:8002  app-green  (exists only during a deploy;       │
 │                                    the two swap roles each time)      │
 │                 │                                                     │
 └─────────────────┼─────────────────────────────────────────────────────┘
                   ▼  TLS
              Neon Postgres (managed)       Paddle, Resend, Google OAuth

 git push main ─► GitHub Actions: tests ─► build image ─► smoke test ─► push ghcr.io
                                   └─► SSH (forced command) ─► deploy.sh:
                                       pull ─► pg_dump backup ─► alembic upgrade ─►
                                       start idle colour (wait healthy) ─►
                                       switch Nginx ─► drain ─► remove old one
```

**Blue-green deploys:** one container serves all traffic. A deploy:
1. starts the other colour with the new image, next to the live one;
2. waits for its Docker healthcheck, while visitors still use the old one;
3. switches Nginx to it and asks the running Nginx to confirm the switch;
4. keeps the old container 15 more seconds for requests in progress, checks the
   new one again (if it fails, traffic goes straight back), then removes the old one.

If the new version never becomes healthy, it is removed and visitors notice nothing.

**The trade-off:** between deploys there is no second container. If the app
crashes, Docker restarts it, but the site returns 502 for the few seconds that
takes. A process that hangs without exiting is marked `unhealthy` but **not**
restarted by Docker, so set up the uptime monitor in §16.

**Memory:** one worker of this app uses about 100 MB idle (measured on a laptop;
check yours with `docker stats --no-stream`). Each container is capped at 512 MB,
so a deploy can briefly need up to twice that.

**Why the deploy user can't edit Nginx:** switching needs root, so it goes through
a small root-owned script, `starter-switch`. Sudo allows it with three fixed
arguments only (`blue`, `green`, `check`), so `deploy.sh` can't write Nginx config
or send traffic to another address (§11.5).

**Why not `docker-rollout`:** it scales a service up and down but doesn't switch
Nginx. It expects Traefik or nginx-proxy, which read the Docker socket (that is
root-equivalent access) from an internet-facing process. Listing both ports in
Nginx instead would send real requests to a container that is still booting.

---

## 1. Accounts and 2FA (do this first)

The best-hardened server is useless if someone logs into your registrar and
moves your DNS. Turn on **authenticator-app 2FA (not SMS)** and save the
recovery codes in a password manager for:

- GitHub (holds your code, CI secrets and the image registry)
- Cloudflare (DNS + TLS for the whole site)
- Your domain registrar. Also enable **registrar lock / transfer lock**
- Your VPS provider (server console, rescue mode)
- Neon (database)
- Google Cloud (OAuth client), Paddle, Resend

Use a unique, generated password for each.

---

## 2. Domain → Cloudflare

### 2.1 Point the registrar at Cloudflare
1. Cloudflare → **Add a domain** → `example.com` → **Free** plan.
2. Cloudflare shows two nameservers. At your registrar: domain → **Nameservers** →
   **Custom** → paste both → save.
3. Wait until Cloudflare shows the zone as **Active** (`dig NS example.com +short`
   returns the Cloudflare nameservers).
4. In Cloudflare → **DNS** → **Settings**: enable **DNSSEC**, then add the DS
   record it shows you at your registrar (protects against DNS spoofing).

### 2.2 DNS records (after you have `<VPS_IP>` from step 3)

| Type | Name | Content | Proxy |
|---|---|---|---|
| A | `example.com` (`@`) | `<VPS_IP>` | **Proxied** (orange) |
| A | `www` | `<VPS_IP>` | **Proxied** (orange) |
| AAAA | `@` and `www` | VPS IPv6 (optional) | **Proxied** |

Never create a **DNS-only (grey)** record pointing at the VPS (e.g. `ssh.example.com`):
it publishes your origin IP. SSH to the IP directly instead.

Email records (SPF, DKIM, DMARC) from Resend go here too, as DNS-only TXT/CNAME
records (they don't point at the VPS, so they're fine).

### 2.3 Cloudflare security settings

| Where | Setting |
|---|---|
| SSL/TLS → Overview | **Full (strict)** (set after Nginx has the origin cert in §11) |
| SSL/TLS → Edge Certificates | **Always Use HTTPS**: on · **Minimum TLS**: 1.2 · **TLS 1.3**: on · **Automatic HTTPS Rewrites**: on |
| SSL/TLS → Origin Server | **Authenticated Origin Pulls**: on (§11.4) |
| Security → Bots | **Bot Fight Mode**: on |
| Security → WAF → Managed rules | Free managed ruleset: on |
| Security → WAF → Rate limiting rules (free plan allows 1) | Path starts with `/auth` → 20 requests / 10 s per IP → Block for 10 s |
| Security → Settings | Security level **Medium**; Browser Integrity Check on |
| Network | WebSockets can stay on; **HTTP/3** on |
| Caching → Configuration | Leave default (Nginx sends `Cache-Control` for `/static/` only; app pages are `private, no-store`) |

> If you ever need to see the real visitor IPs at the origin: they're in Nginx's
> access log (`/var/log/nginx/starter.access.log`), already resolved from
> `CF-Connecting-IP`.

---

## 3. Create the VPS

1. Your provider → create a server → **Ubuntu 24.04 LTS**, region close to your users
   **and** to your Neon region (same continent at least: every DB query crosses that link).
2. Plan: **Shared CPU, 2 GB** minimum (two app containers during a deploy + Nginx + Docker).
3. **Root password:** a long generated one (stored in your password manager).
   You should never need it after today, except in the provider's rescue console.
4. **SSH Keys:** add your personal public key here (from §4.1) so even the first
   login is key-based.
5. Optional but recommended, **provider's cloud firewall** (a second firewall
   outside the VM, so it still holds even if UFW gets misconfigured):
   - Inbound default: **drop**
   - Allow TCP `<SSH_PORT>` from your home IP if it's static (otherwise from anywhere; UFW + Fail2Ban + keys protect it)
   - Allow TCP 80, 443 from anywhere (UFW narrows this to Cloudflare)
6. Create. Note the IPv4 (= `<VPS_IP>`) and IPv6. Now create the DNS records from §2.2.

---

## 4. SSH keys on your laptop

You'll use **two different keys**, each for one purpose:

| Key | Used by | Passphrase | Can do |
|---|---|---|---|
| `id_ed25519_starter` | you | **yes** | normal login (sudo needs your password) |
| `id_ed25519_starter_ci` | GitHub Actions | no (stored as an encrypted secret) | only `deploy <sha>` |

### 4.1 Personal key
```bash
ssh-keygen -t ed25519 -a 100 -f ~/.ssh/id_ed25519_starter -C "you-laptop-starter"
# choose a strong passphrase
```

### 4.2 CI key
```bash
ssh-keygen -t ed25519 -a 100 -f ~/.ssh/id_ed25519_starter_ci -N "" -C "github-actions-starter"
```

### 4.3 SSH config (so `ssh starter` just works)
Add to `~/.ssh/config` on your laptop:
```
Host starter
    HostName <VPS_IP>
    User deploy
    Port <SSH_PORT>
    IdentityFile ~/.ssh/id_ed25519_starter
    IdentitiesOnly yes
    AddKeysToAgent yes
    UseKeychain yes          # macOS: keep the passphrase in Keychain
```

---

## 5. First login, user, SSH hardening

### 5.1 Update the system
```bash
ssh -i ~/.ssh/id_ed25519_starter root@<VPS_IP>
apt update && apt full-upgrade -y
apt install -y ufw fail2ban python3-systemd unattended-upgrades needrestart curl ca-certificates gnupg
reboot        # if a new kernel was installed; then log back in as root
```

### 5.2 Hostname and timezone
```bash
hostnamectl set-hostname starter
timedatectl set-timezone UTC          # every log/cron/backup in one timezone
```

### 5.3 Create `deploy`
```bash
adduser deploy                          # set a strong password: sudo will ask for it
usermod -aG sudo deploy
install -d -m 700 -o deploy -g deploy /home/deploy/.ssh
cp /root/.ssh/authorized_keys /home/deploy/.ssh/authorized_keys
chown deploy:deploy /home/deploy/.ssh/authorized_keys
chmod 600 /home/deploy/.ssh/authorized_keys
```
Keep the sudo password requirement (don't add `NOPASSWD`). If your SSH key is
ever stolen, the attacker still can't become root.

**Test in a NEW terminal before going further** (keep the root session open):
```bash
ssh starter            # (with Port 22 in ~/.ssh/config for now)
sudo whoami            # → root
```

### 5.4 Harden sshd
Ubuntu reads `/etc/ssh/sshd_config.d/*.conf` **in alphabetical order and the
first value wins**. Ubuntu/cloud-init ships `50-cloud-init.conf`, which can
turn password login back **on**. Naming our file `00-…` makes it win.

```bash
sudo tee /etc/ssh/sshd_config.d/00-hardening.conf >/dev/null <<'EOF'
# --- Who and how ---
PermitRootLogin no
AllowUsers deploy
PubkeyAuthentication yes
AuthenticationMethods publickey
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitEmptyPasswords no

# --- Brute-force / resource limits ---
MaxAuthTries 3
LoginGraceTime 30
MaxSessions 4
MaxStartups 10:30:60

# --- Drop dead sessions (5 min x 2) ---
ClientAliveInterval 300
ClientAliveCountMax 2

# --- Features we never use ---
X11Forwarding no
AllowTcpForwarding no
AllowAgentForwarding no
PermitTunnel no
PermitUserEnvironment no

# --- Modern crypto only (post-quantum hybrid KEX first) ---
KexAlgorithms sntrup761x25519-sha512@openssh.com,curve25519-sha256,curve25519-sha256@libssh.org
Ciphers chacha20-poly1305@openssh.com,aes256-gcm@openssh.com,aes128-gcm@openssh.com
MACs hmac-sha2-512-etm@openssh.com,hmac-sha2-256-etm@openssh.com
HostKeyAlgorithms ssh-ed25519,rsa-sha2-512,rsa-sha2-256

LogLevel VERBOSE
EOF

sudo sshd -t && echo "config OK"        # syntax check, never skip
sudo systemctl restart ssh
```

**Optional: move SSH off port 22** (cuts log noise, not a real defense):
```bash
echo "Port 2222" | sudo tee /etc/ssh/sshd_config.d/01-port.conf
sudo ufw limit 2222/tcp comment 'ssh'    # allow the new port FIRST (after §6 is set up)
sudo sshd -t
# Ubuntu 24.04 uses socket activation: regenerate the socket from sshd_config
sudo systemctl daemon-reload
sudo systemctl restart ssh.socket ssh.service
```
Then update `Port` in `~/.ssh/config`, the provider's cloud firewall, and the
`VPS_PORT` GitHub secret.

**Test from a NEW terminal** before closing the old one: `ssh starter`.
Locked out? Use your provider's web console ; it works without SSH.

---

## 6. Firewall: UFW + Cloudflare-only web access

### 6.1 Base rules
```bash
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw limit <SSH_PORT>/tcp comment 'ssh'   # limit = max 6 connections / 30 s per IP
sudo ufw enable
sudo ufw status verbose
```

### 6.2 Allow 80/443 only from Cloudflare (and keep the list fresh)
The script `deploy/scripts/cloudflare-ips.sh` (in the repo) downloads
Cloudflare's IP ranges, validates them, updates UFW **and** Nginx's real-IP
list, and removes stale ranges. Copy it from your laptop:

```bash
# on your laptop, from the repo root
scp -P <SSH_PORT> deploy/scripts/cloudflare-ips.sh deploy@<VPS_IP>:/tmp/
```
```bash
# on the VPS
sudo install -m 750 -o root -g root /tmp/cloudflare-ips.sh /usr/local/sbin/cloudflare-ips.sh
# Nginx isn't installed yet, so run it after §11. A weekly timer for later:
sudo tee /etc/systemd/system/cloudflare-ips.service >/dev/null <<'EOF'
[Unit]
Description=Sync Cloudflare IP ranges into UFW and Nginx
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/cloudflare-ips.sh
EOF
sudo tee /etc/systemd/system/cloudflare-ips.timer >/dev/null <<'EOF'
[Unit]
Description=Weekly Cloudflare IP sync

[Timer]
OnCalendar=Sun 04:30
RandomizedDelaySec=1h
Persistent=true

[Install]
WantedBy=timers.target
EOF
sudo systemctl daemon-reload
```
(The timer is enabled in §11.6 once Nginx exists.)

**Never** run `ufw allow 80` / `ufw allow 443` (from anywhere): that would let
people bypass Cloudflare.

### 6.3 Docker and UFW
Docker writes its own iptables rules that **bypass UFW** for published ports.
That's why every port in `docker-compose.yml` is published as
`127.0.0.1:PORT:8000`: loopback-only ports are unreachable from outside no
matter what Docker does. **Never change them to a bare `PORT:8000`.**

This needs **Docker 28.0 or newer**. In older versions, other machines on the same
network segment could reach ports published on `127.0.0.1`
([Docker docs](https://docs.docker.com/engine/network/port-publishing/)).
§10 installs a current version; check with `docker version --format '{{.Server.Version}}'`.

---

## 7. Fail2Ban

Only SSH is protected here. Web abuse is handled by Cloudflare's WAF and
Nginx's rate limits (see §0 for why).

Don't copy `jail.conf`; put only your overrides in a small file:
```bash
sudo tee /etc/fail2ban/jail.d/starter.local >/dev/null <<'EOF'
[DEFAULT]
banaction = ufw
# Read the systemd journal (Ubuntu 24.04 may not have /var/log/auth.log)
backend   = systemd
bantime   = 1h
findtime  = 10m
maxretry  = 3
# Repeat offenders get longer bans (1h, 2h, 4h ... up to 1 week)
bantime.increment = true
bantime.maxtime   = 1w
# Add your home IP if it's static, so you can never ban yourself:
ignoreip  = 127.0.0.1/8 ::1

[sshd]
enabled = true
port    = <SSH_PORT>
mode    = aggressive
EOF
sudo systemctl enable --now fail2ban
sudo fail2ban-client status sshd
```

---

## 8. Automatic security updates

```bash
sudo dpkg-reconfigure -plow unattended-upgrades     # choose "Yes"
sudo tee /etc/apt/apt.conf.d/52starter-unattended >/dev/null <<'EOF'
// Also patch Docker's packages (from Docker's repo), not just Ubuntu's.
Unattended-Upgrade::Origins-Pattern {
        "origin=Docker,label=Docker CE";
};
// Remove packages that are no longer needed.
Unattended-Upgrade::Remove-Unused-Dependencies "true";
// Reboot for kernel updates at 04:00 UTC. Containers restart automatically
// (restart: unless-stopped). Expect about a minute of downtime once in a while.
Unattended-Upgrade::Automatic-Reboot "true";
Unattended-Upgrade::Automatic-Reboot-Time "04:00";
EOF
sudo unattended-upgrade --dry-run --debug 2>&1 | tail -5
```
`needrestart` (installed in §5.1) restarts services that use updated libraries.

---

## 9. Kernel hardening and swap

```bash
sudo tee /etc/sysctl.d/99-starter-hardening.conf >/dev/null <<'EOF'
# --- Network: anti-spoofing / redirects / floods ---
net.ipv4.conf.all.rp_filter = 1
net.ipv4.conf.default.rp_filter = 1
net.ipv4.conf.all.accept_redirects = 0
net.ipv4.conf.default.accept_redirects = 0
net.ipv6.conf.all.accept_redirects = 0
net.ipv6.conf.default.accept_redirects = 0
net.ipv4.conf.all.secure_redirects = 0
net.ipv4.conf.all.send_redirects = 0
net.ipv4.conf.default.send_redirects = 0
net.ipv4.conf.all.accept_source_route = 0
net.ipv6.conf.all.accept_source_route = 0
net.ipv4.tcp_syncookies = 1
net.ipv4.icmp_echo_ignore_broadcasts = 1
net.ipv4.icmp_ignore_bogus_error_responses = 1
net.ipv4.conf.all.log_martians = 1
# NOTE: do NOT set net.ipv4.ip_forward = 0; Docker needs forwarding.

# --- Kernel info leaks / local privilege-escalation surface ---
kernel.kptr_restrict = 2
kernel.dmesg_restrict = 1
kernel.unprivileged_bpf_disabled = 1
net.core.bpf_jit_harden = 2
kernel.yama.ptrace_scope = 1
fs.protected_hardlinks = 1
fs.protected_symlinks = 1
fs.protected_fifos = 2
fs.protected_regular = 2
fs.suid_dumpable = 0

# --- Memory behaviour with swap (see below) ---
vm.swappiness = 10
vm.vfs_cache_pressure = 50
EOF
sudo sysctl --system >/dev/null && echo applied
```

**Swap** (a safety net for traffic spikes and `docker pull`, not a substitute for RAM):

The script `deploy/scripts/setup-swap.sh` (in the repo) creates a 2 GB swap file. It
changes nothing if swap is already active, never overwrites an existing `/swapfile`,
keeps at least 5 GB of disk free, and undoes its own work if a step fails.

From your laptop:
```bash
scp -P <SSH_PORT> deploy/scripts/setup-swap.sh deploy@<VPS_IP>:/tmp/
```
On the server:
```bash
sudo install -m 750 -o root -g root /tmp/setup-swap.sh /usr/local/sbin/setup-swap.sh
sudo /usr/local/sbin/setup-swap.sh --check   # checks only, changes nothing
sudo /usr/local/sbin/setup-swap.sh           # 2 GB; append 1 for 1 GB on a small disk
free -h                                      # the Swap line should show the new size
```

To remove it later, at a quiet time (`swapoff` moves swapped data back into RAM, so
`available` in `free -h` must be larger than the swap `used`):
```bash
sudo swapoff /swapfile \
  && sudo sed -i.bak '\#^/swapfile[[:space:]]#d' /etc/fstab \
  && sudo rm /swapfile
```

If swap is *constantly* in use under normal load, resize the VPS.

---

## 10. Install Docker (hardened)

Install from Docker's official apt repository (auditable, patched by apt):
```bash
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
  | sudo tee /etc/apt/sources.list.d/docker.list >/dev/null
sudo apt update
sudo apt install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
```

Daemon defaults:
```bash
sudo tee /etc/docker/daemon.json >/dev/null <<'EOF'
{
  "log-driver": "json-file",
  "log-opts": { "max-size": "10m", "max-file": "5" },
  "live-restore": true,
  "no-new-privileges": true,
  "icc": false
}
EOF
sudo systemctl restart docker
```
- `live-restore`: containers keep running while unattended-upgrades restarts the Docker daemon.
- `no-new-privileges`: applies to every container, even ones started by hand.
- `icc: false`: containers on the default bridge can't talk to each other (ours don't need to).

Let `deploy` run Docker without sudo:
```bash
sudo usermod -aG docker deploy
# log out and back in, then:
docker run --rm hello-world
```
> Membership in the `docker` group is **root-equivalent**. That's acceptable
> because `deploy` is already a sudoer protected by a passphrase-protected key,
> and the CI key is locked to `deploy.sh` (§14.1).

---

## 11. Nginx + TLS (Origin CA + Authenticated Origin Pulls)

### 11.1 Install
```bash
sudo apt install -y nginx
sudo rm -f /etc/nginx/sites-enabled/default
```

### 11.2 Cloudflare Origin CA certificate
Cloudflare → `example.com` → **SSL/TLS → Origin Server → Create Certificate**:
- Key type: **ECDSA**
- Hostnames: `example.com`, `*.example.com`
- Validity: 15 years

Copy both blocks (the private key is shown **once**), then on the VPS:
```bash
sudo install -d -m 755 /etc/ssl/cloudflare
sudo nano /etc/ssl/cloudflare/origin.pem      # paste "Origin Certificate"
sudo nano /etc/ssl/cloudflare/origin.key      # paste "Private Key"
sudo chmod 644 /etc/ssl/cloudflare/origin.pem
sudo chmod 600 /etc/ssl/cloudflare/origin.key
sudo chown root:root /etc/ssl/cloudflare/*
```
Never commit these or paste them anywhere else. The key never leaves the server.

### 11.3 Cloudflare's client-certificate CA (for mTLS)
```bash
sudo curl -fsSL -o /etc/ssl/cloudflare/authenticated_origin_pull_ca.pem \
  https://developers.cloudflare.com/ssl/static/authenticated_origin_pull_ca.pem
sudo openssl x509 -in /etc/ssl/cloudflare/authenticated_origin_pull_ca.pem -noout -subject -enddate
```

### 11.4 Turn on Authenticated Origin Pulls in Cloudflare
Cloudflare → **SSL/TLS → Origin Server → Authenticated Origin Pulls → On**.
(Do this before §11.5; otherwise Nginx answers every request with
`400 No required SSL certificate was sent`.)

### 11.5 Install the site config from the repo
```bash
# on your laptop, from the repo root
scp -P <SSH_PORT> -r deploy/nginx deploy@<VPS_IP>:/tmp/nginx-starter
```
```bash
# on the VPS: put your real domain in place of the example.com placeholder
sed -i 's/example\.com/yourdomain.com/g' /tmp/nginx-starter/site.conf /tmp/nginx-starter/snippets/starter-tls.conf
grep -rn example.com /tmp/nginx-starter || echo "domain replaced"

sudo install -m 644 /tmp/nginx-starter/00-hardening.conf          /etc/nginx/conf.d/00-hardening.conf
sudo install -m 644 /tmp/nginx-starter/snippets/starter-*.conf    /etc/nginx/snippets/
sudo install -m 644 /tmp/nginx-starter/site.conf                  /etc/nginx/sites-available/starter
sudo ln -sf /etc/nginx/sites-available/starter /etc/nginx/sites-enabled/starter
rm -rf /tmp/nginx-starter
```

**The blue-green switch** (Nginx won't start without `starter-active.conf`):
```bash
# on your laptop, from the repo root
scp -P <SSH_PORT> deploy/scripts/starter-switch.sh deploy/sudoers-starter-switch deploy@<VPS_IP>:/tmp/
```
```bash
# on the VPS
sudo install -m 755 -o root -g root /tmp/starter-switch.sh /usr/local/sbin/starter-switch

# Which container is live. Start on blue; after this only starter-switch writes it.
[ -e /etc/nginx/starter-active.conf ] \
  || echo 'server 127.0.0.1:8001;' | sudo tee /etc/nginx/starter-active.conf

# Sudo rule: check the syntax BEFORE installing. A broken sudoers file locks you out of sudo.
sudo visudo -cf /tmp/sudoers-starter-switch \
  && sudo install -m 440 -o root -g root /tmp/sudoers-starter-switch /etc/sudoers.d/starter-switch
rm -f /tmp/starter-switch.sh /tmp/sudoers-starter-switch
```
`starter-switch` must stay owned by root and writable only by root: whoever can
edit it is root. That's why it lives in `/usr/local/sbin`, not `/opt/starter`.

### 11.6 Cloudflare IPs → UFW + Nginx, then start
```bash
sudo /usr/local/sbin/cloudflare-ips.sh        # writes conf.d/cloudflare-realip.conf + UFW rules
sudo systemctl enable --now cloudflare-ips.timer
sudo nginx -t && sudo systemctl reload nginx
sudo ufw status numbered | head -30            # SSH + many "cloudflare" rules
sudo -k; sudo -n /usr/local/sbin/starter-switch check   # → OK, without asking for a password
```
Then set Cloudflare **SSL/TLS → Full (strict)**.

Until the app is deployed (§15), `https://example.com` shows a **502** from
Nginx. That's expected.

### What the Nginx config does (summary)
- Unknown hostnames: connection closed (`444`) / TLS handshake rejected (no cert leaked to IP scanners).
- `www` → `https://example.com`, HTTP → HTTPS.
- **mTLS**: only Cloudflare (your zone) can connect.
- **Real IP** from `CF-Connecting-IP`, trusted only from Cloudflare ranges; forwarded to the app (rate limiting uses it).
- Rate limits: 20 req/s per IP generally (burst 40), **10/min on `/auth`**, 30 concurrent connections per IP.
- Request bodies up to 2 MB (`client_max_body_size`).
- Blocks dotfiles (`/.env`, `/.git`) and common scanner paths.
- Security headers: HSTS, CSP, X-Frame-Options, nosniff, Referrer-Policy, Permissions-Policy, COOP.
- Sends traffic to exactly one container, named in `/etc/nginx/starter-active.conf`.
- `127.0.0.1:8099` (loopback only) reports which container the running Nginx uses; the deploy relies on it.

> **How "zero" is zero downtime?** The new version is healthy before it gets traffic,
> and the old one finishes its requests. One tiny gap remains, as with any Nginx
> reload: a request sent on an idle connection at the exact moment Nginx closes it can
> fail. Cloudflare
> holds such connections. Nginx 1.27.4+ closes this gap with
> `keepalive_min_timeout 10s;` in `00-hardening.conf`. Ubuntu 24.04 ships 1.24,
> which doesn't know that directive and won't start with it, so it isn't in the repo config.

---

## 12. Neon database

### 12.1 Create it
1. Neon → **New project** → region nearest your VPS → Postgres 17 (or newest offered).
2. Database name e.g. `starter`; Neon creates an owner role (e.g. `starter_owner`).
3. **Connection string:** choose the **direct** connection (host *without*
   `-pooler`). The app uses asyncpg, whose prepared statements break behind
   PgBouncer's transaction pooling, which is what Neon's pooled endpoint uses.
4. Convert it for the app:
   ```
   Neon gives:  postgresql://starter_owner:PASS@ep-xxx.REGION.aws.neon.tech/starter?sslmode=require
   app.env:     postgresql+asyncpg://starter_owner:PASS@ep-xxx.REGION.aws.neon.tech/starter?sslmode=require
   ```
   (The app removes `sslmode` for asyncpg and enforces TLS itself for `neon.tech` hosts; Alembic uses it as-is.)

**Connection budget:** 1 container × 1 worker × (`DB_POOL_SIZE` 5 + `DB_MAX_OVERFLOW` 5) = 10 max, or 20 during a deploy while both colours run. Well within Neon's limit.

**Optional hardening:** Neon's **IP Allow** (paid plans) → allow only `<VPS_IP>`
and your home IP. Also check Neon's **point-in-time restore** window for your plan.

### 12.2 Create the schema
Nothing to do by hand: the first deploy runs `alembic upgrade head`, which
creates every table from `alembic/versions/0001_initial_schema.py`.

To check or migrate from your laptop instead (see `ALEMBIC_CHEATSHEET.md`):
```bash
# The space before `export` keeps it out of shell history (zsh: setopt HIST_IGNORE_SPACE)
 export DATABASE_URL='postgresql+asyncpg://starter_owner:PASS@ep-xxx.REGION.aws.neon.tech/starter?sslmode=require'
uv run alembic upgrade head
uv run alembic current        # expect: 0001_initial (head), or your newest revision
unset DATABASE_URL
```
From then on, every deploy runs `alembic upgrade head` automatically, after a backup.

> Write future migrations to be **backward compatible** (add columns as nullable,
> drop columns one release later). During a deploy the old container keeps
> serving against the new schema, and a rollback (`deploy.sh rollback`)
> doesn't revert migrations.

---

## 13. App directory and secrets on the VPS

### 13.1 Directory layout
```
/opt/starter/                 (owner deploy, mode 750)
├── docker-compose.yml        ← deploy/docker-compose.prod.yml from the repo
├── deploy.sh                 ← deploy/deploy.sh from the repo (mode 750)
├── app.env                   ← secrets (mode 600). Never in git.
├── release.env               ← IMAGE/TAG/PREVIOUS_TAG, written by deploy.sh
├── backups/                  ← pg_dump files (mode 700)
└── deploy.log
```
```bash
sudo install -d -m 750 -o deploy -g deploy /opt/starter
install -d -m 700 /opt/starter/backups
```
```bash
# on your laptop, from the repo root
scp -P <SSH_PORT> deploy/docker-compose.prod.yml deploy@<VPS_IP>:/opt/starter/docker-compose.yml
scp -P <SSH_PORT> deploy/deploy.sh               deploy@<VPS_IP>:/opt/starter/deploy.sh
```
```bash
# on the VPS
chmod 640 /opt/starter/docker-compose.yml
chmod 750 /opt/starter/deploy.sh
printf 'IMAGE=ghcr.io/<owner>/<repo>\nTAG=\nPREVIOUS_TAG=\n' > /opt/starter/release.env
chmod 600 /opt/starter/release.env
```
> When you change `deploy/docker-compose.prod.yml` or `deploy/deploy.sh` in the
> repo, re-run the two `scp` commands (for `starter-switch.sh`, §11.5). CI deliberately can't modify files on the
> server; its key can only run `deploy <sha>`.

**What survives a restart, deploy or reboot**

| Data | Where | Survives? |
|---|---|---|
| Database | Neon, plus dumps in `/opt/starter/backups/` | yes |
| Secrets | `/opt/starter/app.env` | yes |
| App error log (`/app/logs/app.log`) | `starter-logs-blue` / `-green` volumes | yes |
| `docker logs` output | with the container | restart and reboot: yes. Next deploy: **no** |
| `/tmp`, in-memory state | RAM | **no** |

Compose creates the volumes by itself. Never run `docker compose down -v` or
`docker volume prune -a` here. To save another directory (e.g. uploads), see "Keeping
your data" in `DOCKER_CHEATSHEET.md`.

> **Server set up before the log volumes existed?** Copy the new `docker-compose.yml`
> (first `scp` command above). Each colour starts using its volume at its next deploy.

### 13.2 `app.env`
Generate secrets (run once per secret; **SESSION_SECRET and JWT_SECRET must differ**):
```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"
```
```bash
nano /opt/starter/app.env && chmod 600 /opt/starter/app.env
```
```dotenv
# ---- Core ----
ENV=production
APP_NAME=YourApp
BASE_URL=https://example.com
SUPPORT_EMAIL=support@example.com
SUPPORT_FORWARD_TO=you@yourinbox.com
DATABASE_URL=postgresql+asyncpg://starter_owner:PASS@ep-xxx.REGION.aws.neon.tech/starter?sslmode=require
DB_POOL_SIZE=5
DB_MAX_OVERFLOW=5
SESSION_SECRET=<generated>
JWT_SECRET=<different generated>

# ---- Google OAuth (redirect URI: https://example.com/auth/callback) ----
GOOGLE_CLIENT_ID=
GOOGLE_CLIENT_SECRET=

# ---- Paddle (LIVE) ----
PADDLE_ENVIRONMENT=production
PADDLE_BASE_URL=https://api.paddle.com
PADDLE_API_KEY=
PADDLE_WEBHOOK_SECRET=
PADDLE_CLIENT_TOKEN=
PADDLE_PRICE_ID_MONTHLY=
PADDLE_PRICE_ID_YEARLY=
PLAN_NAME=Premium
PRICE_MONTHLY_LABEL=$19
PRICE_YEARLY_LABEL=$199

# ---- Email (Resend) ----
RESEND_API_KEY=
FROM_EMAIL=hello@example.com
FROM_NAME=YourApp
RESEND_WEBHOOK_SECRET=
```
The app **refuses to start** in production if `SESSION_SECRET`, `JWT_SECRET`,
`GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` or `PADDLE_WEBHOOK_SECRET` are left at
their placeholders, or if `BASE_URL` isn't `https://`. Every variable is
documented in `app/core/settings.py` and `.env.example`.

**Least-privilege credentials:**
- **Resend:** a *sending access* key restricted to `example.com`.
- **Paddle:** a live API key; webhook secret from the webhook destination.

---

## 14. GitHub: CI key, secrets, repo protection

### 14.1 Lock the CI key to the deploy script
On the VPS, append the CI **public** key with a forced command:
```bash
# on your laptop: print the public key
cat ~/.ssh/id_ed25519_starter_ci.pub
```
```bash
# on the VPS: one line, replace AAAA... with the key
echo 'command="/opt/starter/deploy.sh ci",restrict ssh-ed25519 AAAA...your-ci-key... github-actions-starter' >> ~/.ssh/authorized_keys
```
- `command=…`: whatever CI asks to run, sshd runs `deploy.sh ci` instead; the
  original request (`deploy <sha>`) arrives in `$SSH_ORIGINAL_COMMAND` and is
  validated (exactly `deploy` + a 40-char hex SHA).
- `restrict`: no shell/pty, no port/agent/X11 forwarding, no `~/.ssh/rc`.

Test from your laptop (should be refused):
```bash
ssh -i ~/.ssh/id_ed25519_starter_ci -p <SSH_PORT> deploy@<VPS_IP> 'whoami'
# → ERROR: CI key may only run 'deploy <sha>' (got: 'whoami')
```

### 14.2 Pin the server's host key
```bash
# from your laptop: copy this whole output into the VPS_KNOWN_HOSTS secret
ssh-keyscan -p <SSH_PORT> -t ed25519 <VPS_IP>
```
Compare its fingerprint with the server's own (run on the VPS):
`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`. They must match.

### 14.3 Secrets
Repo → **Settings → Environments → New environment → `production`**, then add
these as **environment secrets** (only the deploy job can read them):

| Secret | Value |
|---|---|
| `VPS_HOST` | `<VPS_IP>` |
| `VPS_PORT` | `<SSH_PORT>` |
| `VPS_USER` | `deploy` |
| `VPS_SSH_KEY` | full contents of `~/.ssh/id_ed25519_starter_ci` (including BEGIN/END lines) |
| `VPS_KNOWN_HOSTS` | output of §14.2 |

Then delete the private CI key from your laptop if you like (`rm ~/.ssh/id_ed25519_starter_ci`);
GitHub has it, and you can always generate a new one.

In the `production` environment you can also enable:
- **Deployment branches:** only `main`.
- **Required reviewers:** if you want to click "Approve" before each deploy.

No registry secrets are needed: CI pushes with its own `GITHUB_TOKEN`, and
passes a short-lived pull token to the server during each deploy.

### 14.4 Protect `main`
Repo → **Settings → Rules → Rulesets → New branch ruleset** for `main`:
- Require a pull request before merging (optional for a solo dev)
- **Require status checks to pass:** `Tests`
- Block force pushes, restrict deletions

Also: **Settings → Code security** → enable **Secret scanning** and **Push protection**,
and **Dependabot alerts** (`.github/dependabot.yml` in the repo opens weekly update PRs).

---

## 15. First deploy and external services

### 15.1 Before pushing, check:
- [ ] DNS proxied, Cloudflare **Full (strict)** + **Authenticated Origin Pulls** on
- [ ] Nginx running (`https://example.com` → 502 is fine at this point)
- [ ] `sudo -n /usr/local/sbin/starter-switch check` prints OK (§11.5)
- [ ] Neon database created and `DATABASE_URL` in `app.env` (the first deploy creates the tables)
- [ ] `/opt/starter/{docker-compose.yml,deploy.sh,app.env,release.env}` in place
- [ ] CI key in `authorized_keys` with the forced command, 5 secrets in the `production` environment
- [ ] Repository **variable** `PUBLIC_URL` = `https://example.com` (Settings → Secrets and variables → Actions → Variables)

### 15.2 Push
```bash
git push origin main
```
Watch **Actions → CI/CD**: `Tests` → `Build & push image` → `Deploy to VPS`.

### 15.3 Verify
```bash
curl -s https://example.com/health           # → OK
ssh starter '/opt/starter/deploy.sh status'   # LIVE=green after the first deploy (Nginx starts on blue)
```
Open the site and sign in with Google (you should get the welcome email). On `/account`, buy a plan in sandbox with test card `4242 4242 4242 4242`, then try switching interval, pausing, resuming, canceling and undoing. Send a test email to `SUPPORT_EMAIL` and check it's forwarded to `SUPPORT_FORWARD_TO`.

### 15.4 External services pointing at production
- **Google Cloud Console → OAuth client → Authorized redirect URIs:** `https://example.com/auth/callback`
  (and the OAuth consent screen in **Production** mode).
- **Paddle (live) → Notifications → destination:** `https://example.com/webhook/paddle`;
  copy its secret into `PADDLE_WEBHOOK_SECRET`. In **Checkout settings**, approve the domain `example.com`.
- **Paddle events:** `subscription.created`, `.activated`, `.trialing`, `.updated`,
  `.past_due`, `.paused`, `.resumed`, `.canceled` and `transaction.payment_failed`.
- **Resend:** verify `example.com` (SPF/DKIM/DMARC records in Cloudflare, DNS-only).
  Support inbox: enable inbound email, add a webhook for `email.received` →
  `https://example.com/webhook/resend`, and put its signing secret in `RESEND_WEBHOOK_SECRET`.
- **DMARC:** add `_dmarc` TXT `v=DMARC1; p=quarantine; rua=mailto:<you>` once mail works.

After editing `app.env`, apply it with a zero-downtime restart (§18).

### 15.5 GHCR package
After the first successful push, GitHub → your profile → **Packages → <repo> →
Package settings**: confirm visibility is **Private** and that the
`<owner>/<repo>` repository has access under **Manage Actions access**
(link it there once if it isn't; it's automatic when the image has an
`org.opencontainers.image.source` label, which you can set with `--build-arg REPO_URL=...`).

---

## 16. Monitoring

**Uptime (free, external, 5 minutes):** UptimeRobot / Better Stack →
HTTP(S) monitor on `https://example.com/health`, every 5 min, email/phone alerts.
(`/health` checks that the app answers, not the DB. A DB outage shows up as
errors in the logs/Sentry.)

**On the server:**
```bash
/opt/starter/deploy.sh status                          # live colour; one container, "(healthy)"
docker stats --no-stream                                # memory per container
docker logs -f --since 10m "$(docker ps -q --filter name=starter-app-)"
sudo tail -f /var/log/nginx/starter.error.log
```

**Error tracking (recommended next step):** add Sentry
(`uv add "sentry-sdk[fastapi]"`, init in `main.py` with `SENTRY_DSN` from
`app.env`, `send_default_pii=False`) and add `https://*.ingest.sentry.io` to
`connect-src` in the CSP in `app/core/security.py` if you use the browser SDK.

**Heavier option:** Prometheus + Grafana needs
~500–700 MB RAM; only on a 4 GB VPS, and only bound to 127.0.0.1 behind Nginx basic auth.

---

## 17. Backups and restore

**What exists automatically:**
- Neon's own point-in-time restore (window depends on your Neon plan).
- `deploy.sh` takes a `pg_dump` **before every deploy's migration** → `/opt/starter/backups/`.

**Add a nightly dump** (keeps the newest 30 dumps of all kinds):
```bash
crontab -e      # as deploy
```
```
15 3 * * * /opt/starter/deploy.sh backup >> /opt/starter/deploy.log 2>&1
```
These dumps live on the VPS, i.e. **outside Neon**, which is already an
offsite copy. For a third copy, sync `backups/` to separate object storage (e.g. a private Cloudflare R2 or S3 bucket)
with a write-only token (e.g. `rclone copy`), with lifecycle deletion after 30 days.

**Restore (test this quarterly; an untested backup is a guess):**
```bash
# Create a Neon branch or a scratch DB first. Never test restores on production.
docker run --rm -i -e PGURL='postgresql://USER:PASS@HOST/DB?sslmode=require' postgres:18-alpine \
  sh -c 'pg_restore --no-owner --no-privileges --clean --if-exists -d "$PGURL"' \
  < /opt/starter/backups/starter-YYYYMMDDTHHMMSSZ-label.dump
```
`pg_dump` comes from `postgres:18-alpine`; its major version must be ≥ Neon's.
If Neon moves to a newer major, bump `PG_CLIENT_IMAGE` in `deploy.sh`.

---

## 18. Day-2 operations cheat sheet

All as `deploy` in `/opt/starter` (`cd /opt/starter`).

| Task | Command |
|---|---|
| What's running | `./deploy.sh status` |
| Deploy log | `tail -50 deploy.log` |
| App logs | `docker logs -f --tail 100 starter-app-blue` (or `-green`; `status` shows which is live). A container's logs are deleted with it on the next deploy |
| Saved error log (survives deploys) | `docker exec starter-app-blue tail -n 50 /app/logs/app.log` (or `-green`) |
| Error log of the colour that isn't running | `docker run --rm -v starter-logs-green:/logs:ro postgres:18-alpine tail -n 50 /logs/app.log` (or `-blue`) |
| Roll back to previous release | `./deploy.sh rollback` (same blue-green swap, no downtime; DB migrations are *not* reverted) |
| Which container is live | `sudo starter-switch check` |
| Move traffic by hand (both containers running) | `sudo starter-switch blue` or `green` |
| Deploy a specific commit by hand | `docker login ghcr.io` (classic PAT, `read:packages` only), `./deploy.sh deploy <full-sha>`, `docker logout ghcr.io` |
| Zero-downtime restart (e.g. after editing `app.env`) | `SKIP_BACKUP=1 ./deploy.sh deploy "$(sed -n 's/^TAG=//p' release.env)"` |
| Manual backup | `./deploy.sh backup` |
| Run a one-off command in the app image | `docker compose --env-file release.env run --rm migrate alembic current` |
| Nginx reload | `sudo nginx -t && sudo systemctl reload nginx` |
| Firewall | `sudo ufw status numbered` · `sudo fail2ban-client status sshd` · `sudo fail2ban-client unban <ip>` |
| Disk | `df -h /` · `docker system df` · `sudo journalctl --vacuum-time=14d` |
| Re-run from GitHub | Actions → CI/CD → **Run workflow** (deploys current `main`) |

Rolling back **code** through git (preferred over leaving the server diverged):
`git revert <bad-sha> && git push`. CI deploys the revert.

### Moving an existing server from two containers (app-1/app-2) to blue-green

Once only, in this order, so the site stays up. Pick a quiet moment and pause pushes to `main`.
1. Copy the new `docker-compose.yml` and `deploy.sh` (the `scp` and `chmod` commands in
   §13.1; **skip** the `printf … release.env` line, or you lose the rollback info).
2. Do all of §11.5 (new Nginx files, `starter-switch`, sudo rule), then
   `sudo nginx -t && sudo systemctl reload nginx`. All traffic now goes to `app-1` on port 8001.
3. Check it: `sudo -n /usr/local/sbin/starter-switch check` → `127.0.0.1:8001`.
4. Free port 8002: `sleep 30; docker stop starter-app-2 && docker rm starter-app-2`
5. Deploy: push to `main`, or use the zero-downtime restart above. This starts `starter-app-green`.
6. When `./deploy.sh status` says `LIVE=green`, wait 30 seconds, then free port 8001:
   `docker stop starter-app-1 && docker rm starter-app-1`

Don't skip step 6: until port 8001 is free, the next deploy can't start blue.

---

## 19. Troubleshooting

**Deploy job: `Permission denied (publickey)`**: `VPS_SSH_KEY` incomplete (needs
BEGIN/END lines) or the `authorized_keys` line is malformed. On the VPS:
`sudo journalctl -u ssh -n 50`.

**Deploy job: `Host key verification failed`**: `VPS_KNOWN_HOSTS` is wrong or
the server was rebuilt. Redo §14.2.

**Deploy job: `CI key may only run…`**: the workflow's SSH command changed;
it must send exactly `deploy <sha>`.

**`Migrations failed. Old version is still serving`**: read the Alembic error
in the Actions log or `deploy.log`; the site is untouched. Fix the migration and push again.

**`… did not become healthy`**: the new container was removed and the old one kept
serving all along. The log tail is printed in the Actions output. Usually a missing
`app.env` variable or a production-secrets check.

**`starter-switch is not ready`**: nothing was changed. Run `sudo starter-switch check`
to see why. `sudo: a password is required` in the log means the rule in
`/etc/sudoers.d/starter-switch` is missing (§11.5).

**`Nginx is using … but starter-active.conf disagrees`**: a switch was cut off (e.g. a
reboot at that moment). See which container runs (`docker ps`), then run
`sudo starter-switch blue` or `green` to match it.

**`Traffic was not moved`**: the switch was undone and the old version is still
serving. Check `sudo nginx -t` and `sudo journalctl -u nginx -n 50`.

**`stopped answering after the switch. Moving traffic back`**: the new version passed its
healthcheck but failed under real traffic. The old one is serving again; read the log tail above that line.

**`port is already allocated`**: something else holds 8001 or 8002, often a leftover
`starter-app-1`/`-2` (see the migration steps in §18). `docker ps -a` shows it.

**Cloudflare 526 (invalid SSL certificate)**: origin cert missing/mismatched or
mode isn't Full (strict) with an Origin CA cert. Check `/etc/ssl/cloudflare/`.

**`400 No required SSL certificate was sent`**: Authenticated Origin Pulls is off in Cloudflare (§11.4).

**Cloudflare 521/522**: UFW doesn't allow Cloudflare (run
`sudo /usr/local/sbin/cloudflare-ips.sh`) or Nginx is down (`sudo systemctl status nginx`).

**502 from Nginx**: the live container is down. `./deploy.sh status`, then `docker logs starter-app-blue` (or `-green`).
Start it again with `docker start <name>`, or run `./deploy.sh rollback`.

**Every POST returns 403 "Security check failed"**: Nginx must send
`Host` and `X-Forwarded-Proto: https` (it does via `starter-proxy.conf`), and
uvicorn must run with `--proxy-headers` (it does in the Dockerfile). Check you
didn't bypass Nginx.

**Logged in but immediately logged out**: `BASE_URL` must be `https://example.com`
(secure cookies), and you must browse via `https://example.com`, not `www` or the IP.

**Browser console: "Refused to load … Content Security Policy"**: the CSP is set
by the app. Add that origin to the matching directive in `app/core/security.py`
and deploy. (Emergency switch: `CSP_ENABLED=false` in `app.env` + zero-downtime restart, §18.)


---

## 20. Security checklist and maintenance cadence

### Checklist
- [ ] 2FA (app-based) on GitHub, Cloudflare, registrar, VPS provider, Neon, Google, Paddle, Resend; registrar lock + DNSSEC
- [ ] SSH: keys only, root login off, `AllowUsers deploy`, modern ciphers, `00-hardening.conf` wins over cloud-init
- [ ] Personal key has a passphrase; CI key is separate and **forced-command + restrict**
- [ ] Server host key pinned in `VPS_KNOWN_HOSTS`
- [ ] UFW default-deny; SSH rate-limited; 80/443 **only from Cloudflare** (weekly sync timer enabled)
- [ ] Optional provider's cloud firewall as a second layer
- [ ] Fail2Ban on SSH with incremental bans
- [ ] Unattended security upgrades (incl. Docker) + auto-reboot window
- [ ] sysctl hardening applied; swap configured
- [ ] `starter-switch` and its sudoers file owned by root, not writable by others; no wildcards in the rule
- [ ] Docker: 28.0 or newer, official repo, `live-restore`, `no-new-privileges`, log rotation
- [ ] Containers: non-root, read-only rootfs, `cap_drop: ALL`, memory/pid limits, ports bound to 127.0.0.1
- [ ] Cloudflare: proxied records only, Full (strict), Authenticated Origin Pulls, min TLS 1.2, Bot Fight, WAF, `/auth` rate-limit rule
- [ ] Nginx: `server_tokens off`, unknown hosts rejected, rate limits, body limit, security headers, scanners blocked (CSP comes from the app)
- [ ] Secrets only in `/opt/starter/app.env` (600) and GitHub environment secrets; nothing in git (`.gitignore`, `.dockerignore`)
- [ ] Least-privilege Resend (sending access, one domain) and Paddle keys
- [ ] Neon: direct connection over TLS; IP Allow if your plan has it
- [ ] Backups: pre-deploy + nightly dumps; restore tested
- [ ] Uptime monitor on `/health`
- [ ] `main` protected; CI must pass before deploy; Dependabot + secret scanning on

### Cadence
- **Weekly:** glance at Actions runs, `deploy.log`, `docker ps` health, Nginx error log; merge Dependabot PRs that pass CI.
- **Monthly:** `sudo apt update && apt list --upgradable` (major upgrades aren't automatic); `sudo fail2ban-client status sshd`; `df -h`; confirm nightly backups exist and are non-zero.
- **Quarterly:** test a restore into a Neon branch; rotate the CI SSH key (§4.2 + §14.1 + secret); review Resend/Paddle key scopes; review who has access to the GitHub repo and Cloudflare.
- **Yearly / when staff or devices change:** rotate `SESSION_SECRET`/`JWT_SECRET` (logs everyone out), DB password (Neon → reset password → update `app.env` → zero-downtime restart), Paddle/Resend keys and the Google OAuth client secret.
- **After any sshd change:** `sudo sshd -t`, then test login from a new terminal **before** closing the current one.
