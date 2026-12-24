# Furfree shop server

One small Python program (standard library only, Python 3.8+, nothing to install). It serves the website and adds:

- **Cart checkout**: `/api/checkout` opens a Stripe Checkout page. Prices come from `server/catalog.json`, never from the browser.
- **Website chat**: visitors chat from the bubble at the bottom right; messages are stored in `DATA_DIR/furfree.db`.
- **Admin page**: `https://furfree.cygenixstack.com/admin`, with tabs for orders (with address and phone), sales and chats.
- **Telegram alerts**: a message to your phone for every new chat message and every new paid order.

If the server is not running, the site still works as before: the Cart and Chat buttons just don't show, and the "Buy now" buttons still go to Stripe.

## Setup on cygenix-sgp-01

### 1. Pull the code
```bash
cd ~/furfree-home && git pull
python3 --version   # needs 3.8 or newer
```

### 2. Stripe key (the owner does this, in the Stripe dashboard)
Stripe → Developers → API keys → **Create restricted key** → name it `furfree-server` →
**Checkout Sessions: Write**, everything else **None** → Create. Copy the `rk_live_...` key.

### 3. Settings file
```bash
sudo cp server/furfree.env.example /etc/furfree.env
sudo chmod 600 /etc/furfree.env
sudo nano /etc/furfree.env      # paste the Stripe key, choose ADMIN_PASSWORD
```

### 4. Run it as a service
```bash
sudo cp server/furfree.service /etc/systemd/system/furfree.service
sudo nano /etc/systemd/system/furfree.service   # set User= and WorkingDirectory=
sudo systemctl daemon-reload
sudo systemctl enable --now furfree
curl -s http://127.0.0.1:8787/api/health        # should print {"ok": true, "checkout": true}
journalctl -u furfree -n 20                      # logs
```

Then point the Cloudflare Tunnel for `furfree.cygenixstack.com` at `http://localhost:8787`
(it serves the whole site, so it can replace whatever serves the static files now).
If you would rather keep the current static server, route only these paths to port 8787: `/api/*` and `/admin`.

After that, purge these Furfree URLs in Cloudflare (not the whole zone): `/`, `/index.html`, `/policies.html`, `/style.css`, `/shop.js`.

### 5. Telegram alerts (optional, about 2 minutes)
1. In Telegram, open **@BotFather**, send `/newbot`, pick a name. It gives you a **token**.
2. Open your new bot and press **Start** (or send it "hi").
3. Put the token in `/etc/furfree.env` as `TELEGRAM_BOT_TOKEN=...`, then run:
   ```bash
   sudo bash -c 'set -a; . /etc/furfree.env; python3 -I server/app.py telegram-setup'
   ```
   It prints `TELEGRAM_CHAT_ID=...`. Put that line in `/etc/furfree.env`.
4. Run the same command again: you should get "✅ Furfree alerts are working." in Telegram.
5. `sudo systemctl restart furfree`

The server checks Stripe for new paid orders every 2 minutes. The first time it starts, it remembers the current time and only alerts on orders after that.

## Every update
```bash
cd ~/furfree-home && git pull && sudo systemctl restart furfree
```

## Prices and products
Prices for the cart live in `server/catalog.json` (in US cents: 1590 = US$15.90). When you change a price on the website,
change it there too, and restart the service. Product names match the Stripe product names, so sales from the cart
and from the "Buy now" links add up together in the admin Sales tab.

## Data and backup
Chats, admin logins and order status (CJ order number, tracking) are in `DATA_DIR/furfree.db` (`/var/lib/furfree` by default).
Back it up now and then: `sudo cp /var/lib/furfree/furfree.db ~/furfree-backup-$(date +%F).db`.
Orders themselves always stay in Stripe.
