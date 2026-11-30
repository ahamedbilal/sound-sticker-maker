# Sound Sticker Maker

Turn **YouTube / TikTok / Instagram links** or **your own videos** into WhatsApp **sound stickers**, one at a time or in bulk, and send them straight to your WhatsApp.

## Run

```bash
./run.sh            # this computer only → http://127.0.0.1:5000
./run.sh --phone    # also open it from your phone on the same Wi-Fi
```
`run.sh` starts both the web app (Python/Flask) and the WhatsApp sender (`wa/server.js`, Node + Baileys).

## Link WhatsApp (once)
The app links as a **WhatsApp linked device**, like WhatsApp Web.
- From a computer screen: scan the QR (WhatsApp → Linked devices → Link a device).
- From your phone: enter your number → **Get code** → WhatsApp → Linked devices → Link a device → *Link with phone number instead* → type the code.

The login is saved in `wa/auth/`. **Treat it like a password:** anyone with that folder can use your WhatsApp. Click **Unlink** in the app (or remove the device in WhatsApp) to revoke it.

## Features
- Trim (≤ 10 s), crop/fit, volume boost, preview with sound.
- **Pack name / author / emoji** embedded in the sticker (WhatsApp EXIF).
- **Send to WhatsApp**: to yourself ("Message yourself") or any number. Then tap the sticker → *Add to Favourites*.
- **Bulk**: paste many links (`URL [start] [length]` per line) and/or drop many videos, and they're auto-sent as each one finishes.
- Downloads: animated WebP, Opus/M4A/MP3 sound, square MP4, ZIP.

## How the sound is attached
Baileys (7.0.0-rc14) doesn't know sound stickers yet. `wa/server.js` patches its encoder so a registered sticker is sent as
`Message.audioStickerMessage(134) → message → stickerMessage{ …, audioMessage(26) }`, with the audio as Ogg/Opus (`audio/ogg; codecs=opus`).
This matches WhatsApp's current protobuf (checked against whatsmeow's proto). Other messages are untouched.

## Caveats
- Unofficial: Baileys isn't a Meta API, and WhatsApp can ban accounts that use unofficial clients, mostly for spam/bulk messaging. Keep sends modest (the app spaces them ~1.2 s apart).
- The recipient needs a WhatsApp version with sound stickers. Older apps show a silent sticker.
- WhatsApp updates can break the patch. Baileys is pinned to an exact version for that reason.
