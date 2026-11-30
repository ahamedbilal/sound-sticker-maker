// WhatsApp sender for Sound Sticker Maker (Baileys, linked-device login).
// Local-only HTTP API on 127.0.0.1:$WA_PORT (default 5101), called by app.py.
//
//   GET  /status           → { state, me, qr (data URL), pairingCode }
//   POST /pair  {phone}    → { code }   (link with phone number instead of QR)
//   POST /logout
//   POST /send  {to?, webp, ogg?, seconds?, animated?}  → { id, to }
//
// Sound stickers aren't in Baileys' protobuf yet (rc14). WhatsApp sends them as
//   Message.134 (FutureProof) → .1 Message → .26 StickerMessage { …, 24: 0, 26: AudioMessage }
// so we patch proto.Message.encode to rewrite *only* the stickers we register.

import http from "node:http";
import fs from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import QRCode from "qrcode";
import pino from "pino";
import makeWASocket, {
  Browsers, DisconnectReason, fetchLatestBaileysVersion, generateWAMessageFromContent,
  jidNormalizedUser, prepareWAMessageMedia, proto, useMultiFileAuthState,
} from "baileys";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const AUTH_DIR = path.join(HERE, "auth");
const PORT = Number(process.env.WA_PORT || 5101);
const logger = pino({ level: process.env.WA_LOG || "warn" });

// ------------------------------------------------------------ sound-sticker encoder patch
const soundFor = new Map(); // base64(sticker fileSha256) → AudioMessage
const origEncode = proto.Message.encode;
proto.Message.encode = function encode(m, w) {
  const sm = m && m.stickerMessage;
  const audio = sm && sm.fileSha256 && soundFor.get(Buffer.from(sm.fileSha256).toString("base64"));
  if (!audio) return origEncode.call(this, m, w);

  const rest = Object.assign({}, m);   // encoder only reads own props
  delete rest.stickerMessage;
  const writer = origEncode.call(this, rest, w);

  const st = proto.Message.StickerMessage.encode(sm);
  st.uint32((24 << 3) | 0).int32(0);
  st.uint32((26 << 3) | 2).fork();
  proto.Message.AudioMessage.encode(audio, st).ldelim();
  const stickerBytes = st.finish();

  writer.uint32((134 << 3) | 2).fork();   // audioStickerMessage (FutureProofMessage)
  writer.uint32((1 << 3) | 2).fork();     //   .message
  writer.uint32((26 << 3) | 2).bytes(stickerBytes); // .stickerMessage (+ audio)
  writer.ldelim();
  writer.ldelim();
  return writer;
};

// ------------------------------------------------------------ connection
const st = { sock: null, state: "starting", qr: null, pairingCode: null, me: null, lastError: null };
let starting = false;

async function start() {
  if (starting) return;
  starting = true;
  try {
    const { state, saveCreds } = await useMultiFileAuthState(AUTH_DIR);
    const { version } = await fetchLatestBaileysVersion().catch(() => ({ version: undefined }));
    const sock = makeWASocket({
      auth: state, version, logger, browser: Browsers.ubuntu("Chrome"),
      markOnlineOnConnect: false, syncFullHistory: false, printQRInTerminal: false,
    });
    st.sock = sock;
    st.state = "connecting";
    sock.ev.on("creds.update", saveCreds);
    sock.ev.on("connection.update", async (u) => {
      if (u.qr) {
        st.state = "need_link";
        st.qr = await QRCode.toDataURL(u.qr, { margin: 1, width: 320 });
      }
      if (u.connection === "open") {
        Object.assign(st, { state: "connected", qr: null, pairingCode: null, lastError: null,
          me: { id: jidNormalizedUser(sock.user.id), name: sock.user.name || "" } });
        console.log(`WhatsApp linked as ${st.me.id}`);
      }
      if (u.connection === "close") {
        const code = u.lastDisconnect?.error?.output?.statusCode;
        st.lastError = u.lastDisconnect?.error?.message || null;
        st.sock = null;
        starting = false;
        if (code === DisconnectReason.loggedOut) {
          await fs.rm(AUTH_DIR, { recursive: true, force: true });
          Object.assign(st, { state: "need_link", me: null, qr: null, pairingCode: null });
        } else {
          st.state = "reconnecting";
        }
        setTimeout(start, code === DisconnectReason.loggedOut ? 500 : 2000);
      }
    });
  } catch (e) {
    st.lastError = String(e?.message || e);
    starting = false;
    setTimeout(start, 5000);
  }
}

// ------------------------------------------------------------ sending
const delay = (ms) => new Promise((r) => setTimeout(r, ms));
let queue = Promise.resolve();  // serialise sends; WhatsApp dislikes bursts

function toJid(to) {
  if (!to || to === "me") return st.me.id;
  if (to.includes("@")) return to;
  const digits = String(to).replace(/\D/g, "");
  if (digits.length < 8) throw new Error(`"${to}" doesn't look like a phone number (use country code, e.g. 94771234567)`);
  return `${digits}@s.whatsapp.net`;
}

async function sendSticker({ to, webp, ogg, seconds, animated = true }) {
  const sock = st.sock;
  if (!sock || st.state !== "connected") throw new Error("WhatsApp isn't linked yet");
  const jid = toJid(to);
  const upload = { upload: sock.waUploadToServer, logger };

  const [webpBuf, oggBuf] = await Promise.all([fs.readFile(webp), ogg ? fs.readFile(ogg) : null]);
  const { stickerMessage } = await prepareWAMessageMedia({ sticker: webpBuf }, upload);
  Object.assign(stickerMessage, { mimetype: "image/webp", width: 512, height: 512, isAnimated: !!animated });

  let key = null;
  if (oggBuf) {
    const { audioMessage } = await prepareWAMessageMedia(
      { audio: oggBuf, mimetype: "audio/ogg; codecs=opus", ptt: false, seconds: Math.max(1, Math.round(seconds || 5)) },
      upload);
    audioMessage.mimetype = "audio/ogg; codecs=opus";   // must include codecs or it won't play
    audioMessage.ptt = false;
    audioMessage.seconds = Math.max(1, Math.round(seconds || 5));
    key = Buffer.from(stickerMessage.fileSha256).toString("base64");
    soundFor.set(key, audioMessage);
  }
  try {
    const msg = generateWAMessageFromContent(jid, { stickerMessage }, { userJid: sock.user.id });
    await sock.relayMessage(jid, msg.message, { messageId: msg.key.id });
    return { id: msg.key.id, to: jid, sound: !!oggBuf };
  } finally {
    if (key) setTimeout(() => soundFor.delete(key), 30_000); // retries may re-encode shortly after
  }
}

// ------------------------------------------------------------ HTTP API
const json = (res, code, body) => {
  res.writeHead(code, { "Content-Type": "application/json" });
  res.end(JSON.stringify(body));
};
const readBody = (req) => new Promise((ok, bad) => {
  let s = "";
  req.on("data", (c) => { s += c; if (s.length > 1e6) req.destroy(); });
  req.on("end", () => { try { ok(s ? JSON.parse(s) : {}); } catch (e) { bad(e); } });
});

http.createServer(async (req, res) => {
  try {
    if (req.method === "GET" && req.url === "/status") {
      return json(res, 200, { state: st.state, me: st.me, qr: st.qr, pairingCode: st.pairingCode, error: st.lastError });
    }
    if (req.method !== "POST") return json(res, 404, { error: "not found" });
    const body = await readBody(req);

    if (req.url === "/pair") {
      if (st.state === "connected") return json(res, 400, { error: "Already linked" });
      if (!st.sock) return json(res, 503, { error: "Still starting, try again in a moment" });
      const phone = String(body.phone || "").replace(/\D/g, "");
      if (phone.length < 8) return json(res, 400, { error: "Enter your number with country code, e.g. 94771234567" });
      const code = await st.sock.requestPairingCode(phone);
      st.pairingCode = code;
      return json(res, 200, { code });
    }
    if (req.url === "/logout") {
      if (st.sock) await st.sock.logout().catch(() => {});
      await fs.rm(AUTH_DIR, { recursive: true, force: true });
      Object.assign(st, { state: "need_link", me: null });
      return json(res, 200, { ok: true });
    }
    if (req.url === "/send") {
      const job = queue.then(() => sendSticker(body));
      queue = job.then(() => delay(1200), () => delay(1200));
      return json(res, 200, await job);
    }
    json(res, 404, { error: "not found" });
  } catch (e) {
    json(res, 500, { error: String(e?.message || e) });
  }
}).listen(PORT, "127.0.0.1", () => console.log(`WhatsApp sender on http://127.0.0.1:${PORT}`));

start();
