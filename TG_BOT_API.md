# Telegram Bot API über HTTPS

Für das Senden einer Textnachricht sind ein Bot-Token, ein erreichbarer Zielchat
und eine ausgehende HTTPS-Verbindung zu `api.telegram.org` erforderlich.

1. Bot bei [@BotFather](https://t.me/BotFather) mit `/newbot` erstellen und den
   Token sicher aufbewahren. Ein bestehender Bot kann ebenfalls verwendet werden.
2. Für einen privaten Zielchat dem Bot zuerst `/start` senden. Für eine Gruppe
   oder einen Kanal den Bot hinzufügen und ihm das Senden von Nachrichten erlauben.
3. Die numerische `chat_id` des Zielchats ermitteln. Für dieses Projekt hilft
   `tg-setup configure-bot` beim Einrichten und Prüfen des Bots; der Token und
   der allgemeine Zielchat stehen in `.env` als
   `TELEGRAM_NOTIFICATION_BOT_TOKEN` und `TELEGRAM_GENERAL_NOTIFICATION_CHAT`.
4. `sendMessage` per HTTPS aufrufen, z. B. mit PowerShell und bereits gesetzten
   Umgebungsvariablen:

   ```powershell
   $body = @{ chat_id = $env:TELEGRAM_GENERAL_NOTIFICATION_CHAT; text = 'Test' } | ConvertTo-Json
   Invoke-RestMethod -Method Post -Uri "https://api.telegram.org/bot$($env:TELEGRAM_NOTIFICATION_BOT_TOKEN)/sendMessage" -ContentType 'application/json' -Body $body
   ```

Die Antwort enthält `ok: true`, wenn die Anfrage erfolgreich war. Der Token
steht in der URL: ihn weder veröffentlichen noch in Logs oder geteilten
Kommandoausgaben ausgeben. Für reine ausgehende Nachrichten sind weder Webhook
noch eigener Telegram-Server, Telethon oder `api_id`/`api_hash` nötig.

Im Projekt übernimmt `tg_api` den HTTPS-Aufruf bereits; zum Testen genügt
`tg-notification send-test`. Der Voice-Forwarder nutzt zusätzlich Telethon für
den Zugriff als Benutzerkonto.

Referenz: [Telegram Bot API](https://core.telegram.org/bots/api#making-requests),
[sendMessage](https://core.telegram.org/bots/api#sendmessage).
