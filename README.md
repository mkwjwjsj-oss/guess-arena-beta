# GUESS ARENA BETA

Private Telegram Mini App beta. The beta uses isolated `beta_` PostgreSQL tables and does not modify the old bot's tables.

## Render Web Service

- Build command: `pip install -r requirements.txt`
- Start command: `python app.py`

## Environment variables

- `BOT_TOKEN`: token for the new beta bot (keep secret)
- `DATABASE_URL`: internal PostgreSQL URL for the existing database
- `WEBAPP_URL`: public HTTPS URL of this Render Web Service
- `OWNER_TELEGRAM_ID`: your numeric Telegram user ID

### First launch to obtain your Telegram ID
1. Leave `OWNER_TELEGRAM_ID` empty or unset.
2. Deploy and open the new bot, then send `/start`.
3. The bot replies with your numeric Telegram ID.
4. Set `OWNER_TELEGRAM_ID` in Render and redeploy.
5. Set `WEBAPP_URL` to the service's `https://...onrender.com` URL and redeploy.

The app only accepts Telegram Web App init data signed by this bot and checks the owner ID on the server.
