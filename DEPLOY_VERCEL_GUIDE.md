# SWAROOP SINGH BHATI — Vercel Deployment Guide (24×7 Free Cloud Setup)

## Step 1: Upstash Redis Banayein (Free, 1 Minute)
1. [console.upstash.com](https://console.upstash.com) par free account banayein → **Create Database** → Region: **ap-south-1 (Mumbai)** select karein.
2. Database khol kar **`REST API`** section se ye dono values copy karein:
   - `UPSTASH_REDIS_REST_URL`
   - `UPSTASH_REDIS_REST_TOKEN`

## Step 2: Auto Google Sheet Bridge Deploy Karein (2 Minutes)
1. Owner ke Google account se [script.google.com](https://script.google.com) kholein → **New project**.
2. `google_apps_script/sheets_bridge.gs` ka pura code paste karein aur `SECRET_TOKEN` par apna ek random password set karein.
3. Top-right **`Deploy → New deployment`** click karein:
   - **Type:** `Web app`
   - **Execute as:** `Me`
   - **Who has access:** `Anyone`
4. Authorize karein aur jo **Web App URL** mile (`https://script.google.com/macros/s/.../exec`) usse copy kar lein.
   *(Jab pehla quotation banega ya aap `/sheet` chalayenge, ye script automatically aapke Google Drive mein **"Swaroop Singh Bhati - Liquor Quotations"** naam ki Sheet create kar degi!)*

## Step 3: GitHub + Vercel Deploy Karein (2 Minutes)
1. `liqupr_vercel` folder ko ek GitHub repo mein push karein (`git init`, `git add .`, `git commit`, `git push`).
2. [vercel.com](https://vercel.com) par **Add New → Project** → apna GitHub repo import karein → **Deploy** click karein.
3. Vercel Project **Settings → Environment Variables** mein ye variables add karein:
   - `TELEGRAM_BOT_TOKEN` = BotFather wala token
   - `TELEGRAM_WEBHOOK_SECRET` = koi bhi random secret (e.g. `ssb_secret_2026`)
   - `ALLOWED_USER_IDS` = `OWNER_ID,STAFF_ID` (get from `@userinfobot`)
   - `DEFAULT_DOC_TITLE` = `QUOTATION`
   - `UPSTASH_REDIS_REST_URL` = Step 1 se
   - `UPSTASH_REDIS_REST_TOKEN` = Step 1 se
   - `GOOGLE_SHEET_WEBHOOK_URL` = Step 2 se
   - `SHEETS_WEBHOOK_SECRET` = Step 2 wala `SECRET_TOKEN`
   - `CRON_SECRET` = koi bhi random string
4. Env variables save karne ke baad Vercel par ek baar **Redeploy** click karein.

## Step 4: Telegram Webhook Set Karein (10 Seconds)
Apne browser mein ye URL ek baar open karein (`<BOT_TOKEN>`, `<VERCEL_DOMAIN>`, `<WEBHOOK_SECRET>` replace karke):
```text
https://api.telegram.org/bot<BOT_TOKEN>/setWebhook?url=https://<VERCEL_DOMAIN>/api/webhook&secret_token=<WEBHOOK_SECRET>
```
Screen par `{"ok":true,"result":true,"description":"Webhook was set"}` dikhega!

**Done!** Ab laptop band karein — Owner aur Staff seedha phone par Telegram khol kar `/start`, `/new`, `/sheet`, `/exportexcel`, `/syncprices` 24×7 use kar sakte hain!
