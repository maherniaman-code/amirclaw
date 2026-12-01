import makeWASocket, {
    DisconnectReason,
    fetchLatestWaWebVersion,
    useMultiFileAuthState,
    downloadMediaMessage,
    WASocket,
    proto,
} from '@whiskeysockets/baileys';
import { reconnectDelayMs } from './backoff.js';
import pino from 'pino';
import qrcodeTerminal from 'qrcode-terminal';
import QRCode from 'qrcode';
import fs from 'fs';
import path from 'path';
import sharp from 'sharp';
import { appendWhatsAppMessage, ensureExcelInitialized, flushWhatsAppMessages, EXCEL_PATH } from './excel.js';
import { config } from '../config.js';
import { mirrorWhatsAppMessage } from '../cloud/messages.js';
import { recordGroupActivity, alertOwner } from '../monitoring/alerts.js';
import { isHrMessage } from '../privacy.js';
import { makeVideoThumbnail } from './video_thumb.js';
import { VideoBackfill, backfillSummary, reportGroupsFromRules, acceptHistorySync, MAX_ATTEMPTS } from './video_backfill.js';
import { missingVideoThumbs, setThumbnail, newestMessageInGroup, getMeta, setMeta, countStoredMessages } from './store.js';

const WORKSPACE_DIR = path.resolve(process.cwd(), 'workspace');
const SESSION_DIR = path.join(WORKSPACE_DIR, 'whatsapp_session');
const MEDIA_DIR = path.join(WORKSPACE_DIR, 'whatsapp_media');

// Ensure directories exist
if (!fs.existsSync(SESSION_DIR)) fs.mkdirSync(SESSION_DIR, { recursive: true });
if (!fs.existsSync(MEDIA_DIR)) fs.mkdirSync(MEDIA_DIR, { recursive: true });

type WaStatus = 'disconnected' | 'connecting' | 'connected';

// One linked WhatsApp number. The main number records every group; a second number
// (WHATSAPP2_GROUPS in .env) records only the groups listed there.
interface WaAccount {
    name: string;
    sessionDir: string;
    sock: WASocket | null;
    status: WaStatus;
    statusSince: number;
    loggedOut: boolean;
    qr: Buffer | null;
    groupCache: Map<string, string>;
    allowedGroups: string[] | null;     // normalized names; null = every group
    ignoredGroups: Set<string>;
    watchedGroups: string[];            // group names found for allowedGroups (second number)
    failedReconnects: number;           // closes in a row since the last open; drives the reconnect wait
}

function newAccount(name: string, sessionDir: string, allowedGroups: string[] | null): WaAccount {
    if (!fs.existsSync(sessionDir)) fs.mkdirSync(sessionDir, { recursive: true });
    return {
        name, sessionDir, sock: null, status: 'disconnected', statusSince: Date.now(), loggedOut: false,
        qr: null, groupCache: new Map(), allowedGroups, ignoredGroups: new Set(), watchedGroups: [],
        failedReconnects: 0,
    };
}

export function normalizeGroupName(name: string): string {
    return name.toLowerCase().replace(/[^\p{L}\p{N}]+/gu, ' ').trim();
}

/** "Podium Parking Access 🚗" matches the configured "podium Parking Access". */
export function groupAllowed(groupName: string, allowed: string[] | null): boolean {
    if (!allowed) return true;
    const g = normalizeGroupName(groupName);
    return allowed.some((a) => a && g.includes(a));
}

const mainAccount = newAccount('main', SESSION_DIR, null);
const SECOND_GROUPS = (process.env.WHATSAPP2_GROUPS || '').split(',').map(normalizeGroupName).filter(Boolean);
const secondAccount: WaAccount | null = SECOND_GROUPS.length
    ? newAccount('second', path.join(WORKSPACE_DIR, 'whatsapp_session_2'), SECOND_GROUPS)
    : null;

// statusSince = when we last went from connected to not-connected (or back). Reconnect
// attempts flip disconnected <-> connecting every few seconds and must not reset it.
function setStatus(acc: WaAccount, next: WaStatus): void {
    if ((next === 'connected') !== (acc.status === 'connected')) acc.statusSince = Date.now();
    acc.status = next;
}
let activeBackfill: VideoBackfill | null = null;
let backfillScheduled = false;

function statusOf(acc: WaAccount) {
    return {
        status: acc.status,
        statusSince: acc.statusSince,
        loggedOut: acc.loggedOut,
        hasQr: !!acc.qr,
        excelPath: EXCEL_PATH,
    };
}

export function getWhatsAppStatus() {
    return statusOf(mainAccount);
}

export function getWhatsAppQrImage(): Buffer | null {
    return mainAccount.qr;
}

export function isSecondWhatsAppConfigured(): boolean {
    return !!secondAccount;
}

export function secondWhatsAppGroups(): string[] {
    return (process.env.WHATSAPP2_GROUPS || '').split(',').map((g) => g.trim()).filter(Boolean);
}

export function getSecondWhatsAppStatus() {
    return secondAccount ? { ...statusOf(secondAccount), watchedGroups: secondAccount.watchedGroups } : null;
}

/** Which configured groups the number is really in (names can differ slightly from the setting). */
async function checkWatchedGroups(acc: WaAccount): Promise<void> {
    if (!acc.sock || !acc.allowedGroups) return;
    const subjects = Object.values(await acc.sock.groupFetchAllParticipating()).map((g: any) => String(g.subject || ''));
    acc.watchedGroups = subjects.filter((subject) => groupAllowed(subject, acc.allowedGroups));
    const configured = secondWhatsAppGroups();
    const missing = configured.filter((name) => !subjects.some((subject) => groupAllowed(subject, [normalizeGroupName(name)])));
    console.log(`👀 [${acc.name}] recording groups: ${acc.watchedGroups.join(', ') || 'none'}${missing.length ? ` | not found: ${missing.join(', ')}` : ''}`);
    if (missing.length) {
        await alertOwner('whatsapp2-groups', `The second WhatsApp number is not in: ${missing.join(', ')}. `
            + `Add it to the group, or fix the name in WHATSAPP2_GROUPS. Its groups: ${subjects.join(', ') || 'none'}`);
    }
}

/**
 * The only message the bot ever sends on WhatsApp: a report the owner approved with a Telegram button.
 * Sent from the number that is in the group (second number first). Returns the group name it went to.
 */
export async function sendTextToGroup(groupName: string, text: string): Promise<string> {
    const wanted = [normalizeGroupName(groupName)];
    for (const acc of [secondAccount, mainAccount]) {
        if (!acc?.sock || acc.status !== 'connected') continue;
        const groups = Object.values(await acc.sock.groupFetchAllParticipating()) as any[];
        const group = groups.find((g) => groupAllowed(String(g.subject || ''), wanted));
        if (!group) continue;
        await acc.sock.sendMessage(group.id, { text });
        console.log(`📤 [${acc.name}] sent the approved report to ${group.subject}`);
        return String(group.subject);
    }
    throw new Error(`No connected WhatsApp number is in a group named "${groupName}"`);
}

export function getSecondWhatsAppQrImage(): Buffer | null {
    return secondAccount?.qr || null;
}

function unwrapMessage(msg: proto.IWebMessageInfo): any {
    if (!msg.message) return null;
    let m: any = msg.message;
    if (m.ephemeralMessage?.message) m = m.ephemeralMessage.message;
    if (m.viewOnceMessage?.message) m = m.viewOnceMessage.message;
    if (m.viewOnceMessageV2?.message) m = m.viewOnceMessageV2.message;
    if (m.documentWithCaptionMessage?.message) m = m.documentWithCaptionMessage.message;
    if (m.deviceSentMessage?.message) m = m.deviceSentMessage.message;
    if (m.botInvokeMessage?.message) m = m.botInvokeMessage.message;
    return m;
}

export function extractQuotedMessageId(m: any): string {
    if (!m) return '';
    const ctx =
        m.extendedTextMessage?.contextInfo ||
        m.imageMessage?.contextInfo ||
        m.videoMessage?.contextInfo ||
        m.documentMessage?.contextInfo ||
        m.audioMessage?.contextInfo ||
        m.stickerMessage?.contextInfo ||
        m.locationMessage?.contextInfo ||
        m.contactMessage?.contextInfo ||
        m.buttonsResponseMessage?.contextInfo ||
        m.listResponseMessage?.contextInfo ||
        m.templateButtonReplyMessage?.contextInfo;
    return (ctx && ctx.stanzaId) ? String(ctx.stanzaId) : '';
}

async function getGroupNameWithTimeout(acc: WaAccount, jid: string): Promise<string> {
    const cached = acc.groupCache.get(jid);
    if (cached) return cached;
    if (!acc.sock) return 'مجموعة واتساب';

    try {
        const timeoutPromise = new Promise<null>((resolve) => setTimeout(() => resolve(null), 3000));
        const metaPromise = acc.sock.groupMetadata(jid);
        const meta = await Promise.race([metaPromise, timeoutPromise]);
        if (meta && (meta as any).subject) {
            const subject = (meta as any).subject;
            acc.groupCache.set(jid, subject);
            return subject;
        }
    } catch {
        // Group metadata failed or rate limited
    }
    return 'مجموعة واتساب';
}

async function processGroupMessage(acc: WaAccount, msg: proto.IWebMessageInfo, downloadMedia: boolean = true): Promise<void> {
    try {
        const jid = msg.key.remoteJid;
        if (!jid) return;

        // Process only group messages (ends with @g.us)
        const isGroup = jid.endsWith('@g.us');
        if (!isGroup) return;

        const m = unwrapMessage(msg);
        if (!m) return;

        // Message timestamp (Safely convert number/Long and format with correct timezone)
        let tsSeconds = Math.floor(Date.now() / 1000);
        if (msg.messageTimestamp) {
            if (typeof msg.messageTimestamp === 'number') {
                tsSeconds = msg.messageTimestamp;
            } else if (typeof (msg.messageTimestamp as any).toNumber === 'function') {
                tsSeconds = (msg.messageTimestamp as any).toNumber();
            } else {
                const parsed = Number(msg.messageTimestamp);
                if (!isNaN(parsed) && parsed > 0) tsSeconds = parsed;
            }
        }

        const dateStr = new Date(tsSeconds * 1000).toLocaleString('en-US', {
            timeZone: config.timeZone,
            year: 'numeric',
            month: '2-digit',
            day: '2-digit',
            hour: '2-digit',
            minute: '2-digit',
            second: '2-digit',
            hour12: true,
        });

        // Fetch or cache group name (with safe 3s timeout)
        const groupName = await getGroupNameWithTimeout(acc, jid);
        // The second number records only its configured groups; nothing else is downloaded or stored
        if (!groupAllowed(groupName, acc.allowedGroups)) {
            if (!acc.ignoredGroups.has(groupName)) {
                acc.ignoredGroups.add(groupName);
                console.log(`🔕 [${acc.name}] ignoring group not in WHATSAPP2_GROUPS: ${groupName}`);
            }
            return;
        }
        const waSocket = acc.sock;

        // Sender identification
        let senderDisplay: string;
        if (msg.key.fromMe) {
            senderDisplay = 'Me (Bot Account)';
        } else {
            const senderId = msg.key.participant || msg.key.remoteJid || 'Unknown';
            const pushName = msg.pushName || '';
            senderDisplay = pushName ? `${pushName} (${senderId.split('@')[0]})` : senderId.split('@')[0];
        }

        const messageId = msg.key.id || `msg_${tsSeconds}_${jid.split('@')[0]}`;

        // Extract text content
        const textContent =
            m.conversation ||
            m.extendedTextMessage?.text ||
            m.imageMessage?.caption ||
            m.videoMessage?.caption ||
            m.documentMessage?.caption ||
            m.buttonsResponseMessage?.selectedDisplayText ||
            m.listResponseMessage?.title ||
            '';

        // Check for media
        let mediaType = 'Text';
        let mediaFileName: string | undefined;
        let mediaLocalPath: string | undefined;
        let thumbnailPath: string | undefined;

        if (m.imageMessage) {
            mediaType = 'Image';
            if (downloadMedia && waSocket) {
                try {
                    const ext = 'jpg';
                    const fileName = `img_${Date.now()}_${messageId.slice(0, 8)}.${ext}`;
                    const fullPath = path.join(MEDIA_DIR, fileName);

                    const timeoutDownload = new Promise<null>((resolve) => setTimeout(() => resolve(null), 10000));
                    const downloadPromise = downloadMediaMessage(
                        msg,
                        'buffer',
                        {},
                        {
                            logger: pino({ level: 'silent' }),
                            reuploadRequest: waSocket.updateMediaMessage,
                        }
                    );

                    const buffer: any = await Promise.race([downloadPromise, timeoutDownload]);

                    if (buffer && Buffer.isBuffer(buffer)) {
                        await fs.promises.writeFile(fullPath, buffer);
                        mediaFileName = fileName;
                        mediaLocalPath = fullPath;

                        // Create compressed thumbnail fitting inside 2.30" x 1.70" (221x163px)
                        const thumbName = `thumb_${fileName}`;
                        const thumbPath = path.join(MEDIA_DIR, thumbName);
                        try {
                            await sharp(buffer)
                                .resize({
                                    width: 221,
                                    height: 163,
                                    fit: 'inside',
                                    withoutEnlargement: true,
                                })
                                .jpeg({ quality: 75 })
                                .toFile(thumbPath);
                            thumbnailPath = thumbPath;
                        } catch {
                            thumbnailPath = fullPath;
                        }

                        console.log(`🖼️ Saved group photo and generated compressed thumbnail: ${fileName} from [${groupName}]`);
                    }
                } catch (mediaErr: any) {
                    console.warn(`Could not download image: ${mediaErr.message}`);
                }
            }
        } else if (m.documentMessage) {
            mediaType = 'Document';
            mediaFileName = m.documentMessage.fileName || 'document';
        } else if (m.videoMessage) {
            mediaType = 'Video';
            // A frame of the video (or WhatsApp's own preview) so reports and Excel show what was filmed
            if (downloadMedia && waSocket) {
                try {
                    const sock = waSocket;
                    const thumbPath = path.join(MEDIA_DIR, `thumb_vid_${Date.now()}_${messageId.slice(0, 8)}.jpg`);
                    thumbnailPath = await makeVideoThumbnail(m.videoMessage, async () => {
                        const timeout = new Promise<null>((resolve) => setTimeout(() => resolve(null), 30000));
                        const dl = downloadMediaMessage(msg, 'buffer', {}, {
                            logger: pino({ level: 'silent' }),
                            reuploadRequest: sock.updateMediaMessage,
                        });
                        const buf: any = await Promise.race([dl, timeout]);
                        return buf && Buffer.isBuffer(buf) ? buf : null;
                    }, thumbPath);
                    if (thumbnailPath) console.log(`🎬 Saved video thumbnail from [${groupName}]`);
                } catch (videoErr: any) {
                    console.warn(`Could not make video thumbnail: ${videoErr.message}`);
                }
            }
        } else if (m.audioMessage) {
            mediaType = 'Audio';
        } else if (m.stickerMessage) {
            mediaType = 'Sticker';
        } else if (m.locationMessage) {
            mediaType = 'Location';
        } else if (m.contactMessage) {
            mediaType = 'Contact';
        }

        // Messages recovered from history are not downloaded: keep the small preview WhatsApp
        // sends inside photo and video messages, so old reports still show a picture
        const preview = m.imageMessage?.jpegThumbnail || m.videoMessage?.jpegThumbnail;
        if (!thumbnailPath && !downloadMedia && preview && preview.length) {
            try {
                const previewPath = path.join(MEDIA_DIR, `thumb_hist_${messageId.slice(0, 12)}.jpg`);
                await sharp(Buffer.from(preview)).jpeg({ quality: 80 }).toFile(previewPath);
                thumbnailPath = previewPath;
            } catch {
                // a broken preview must never block storing the message
            }
        }

        const effectiveText = textContent || (mediaType !== 'Text' ? `(${mediaType})` : '');
        const quotedMessageId = config.enableQuotedMessageId ? extractQuotedMessageId(m) : undefined;

        if (effectiveText || mediaType !== 'Text') {
            console.log(`💬 Captured WhatsApp group message [${groupName}] from [${senderDisplay}]: ${effectiveText.slice(0, 50)}`);
            recordGroupActivity(groupName, tsSeconds * 1000);
            await appendWhatsAppMessage({
                messageId,
                timestamp: dateStr,
                timestampMs: tsSeconds * 1000,
                groupName,
                sender: senderDisplay,
                text: effectiveText,
                mediaType,
                mediaFileName,
                mediaLocalPath,
                thumbnailPath,
                quotedMessageId: quotedMessageId || undefined,
            });
            if (!isHrMessage(effectiveText)) mirrorWhatsAppMessage({
                messageId,
                groupJid: jid,
                groupName,
                sender: senderDisplay,
                senderId: msg.key.fromMe ? undefined : (msg.key.participant || undefined),
                text: effectiveText,
                mediaType,
                mediaFileName,
                quotedMessageId: quotedMessageId || undefined,
                rawTimestamp: dateStr,
                timestampMs: tsSeconds * 1000,
            });
        }
    } catch (err: any) {
        console.error('Error handling WhatsApp group message:', err.message);
    }
}

/** Old messages of the report groups and pictures of old videos (see video_backfill.ts). */
async function runVideoBackfill(): Promise<void> {
    const waSocket = mainAccount.sock;
    if (getMeta('history_backfill_done') === '1' || !waSocket) return;
    const attempt = Number(getMeta('history_backfill_attempts') || 0) + 1;
    if (attempt > MAX_ATTEMPTS) return;
    const sock = waSocket;
    const jids = new Map<string, string>();
    for (const g of Object.values(await sock.groupFetchAllParticipating())) jids.set((g as any).subject, (g as any).id);

    let groups: string[] = [];
    try {
        groups = reportGroupsFromRules(fs.readFileSync(path.resolve(process.cwd(), 'config', 'meydan_rules.yaml'), 'utf8'));
    } catch {
        // without the rules file only video pictures are recovered
    }
    const days = Number(process.env.HISTORY_BACKFILL_DAYS || 90);
    const untilTsMs = Date.now() - days * 24 * 3600 * 1000;
    const sinceLabel = new Date(untilTsMs).toLocaleDateString('en-GB', { timeZone: config.timeZone });

    activeBackfill = new VideoBackfill({
        missing: missingVideoThumbs,
        groupJid: (name) => jids.get(name),
        anchor: newestMessageInGroup,
        fetchHistory: (count, key, ts) => sock.fetchMessageHistory(count, key, ts),
        makeThumb: async (msg) => {
            const tmp = path.join(MEDIA_DIR, `backfill_${Date.now()}_${String(msg.key?.id).slice(0, 8)}.jpg`);
            const out = await makeVideoThumbnail(msg.message.videoMessage, async () => {
                const timeout = new Promise<null>((resolve) => setTimeout(() => resolve(null), 30000));
                const dl = downloadMediaMessage(msg, 'buffer', {}, { logger: pino({ level: 'silent' }), reuploadRequest: sock.updateMediaMessage });
                const buf: any = await Promise.race([dl.catch(() => null), timeout]);
                return buf && Buffer.isBuffer(buf) ? buf : null;
            }, tmp);
            if (!out) return null;
            const jpeg = fs.readFileSync(out);
            fs.rmSync(out, { force: true });
            return jpeg;
        },
        saveThumb: setThumbnail,
        notify: (text) => alertOwner('history_backfill', text, { force: true }),
        wait: (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
        log: (line) => console.log(`📥 ${line}`),
    }, { groups, untilTsMs });
    try {
        setMeta('history_backfill_attempts', String(attempt));
        const before = countStoredMessages();
        console.log(`📥 Recovering old messages of ${groups.length} report group(s) back to ${sinceLabel} and old video pictures (attempt ${attempt} of ${MAX_ATTEMPTS})...`);
        const result = await activeBackfill.run();
        await new Promise((resolve) => setTimeout(resolve, WAIT_FOR_LATE_HISTORY_MS)); // answers can arrive after the last request
        await flushWhatsAppMessages().catch(() => {});
        const added = countStoredMessages() - before;
        const final = { ...result, recovered: activeBackfill.recovered, left: missingVideoThumbs().length, added };
        // Done when every report group went back far enough (or WhatsApp has nothing older) and no video is missing
        if (!final.left && final.reached.length + final.stopped.length >= groups.length) setMeta('history_backfill_done', '1');
        console.log(`📥 Old messages added ${added}; video pictures recovered ${final.recovered}, still missing ${final.left}`);
        // Older messages change tickets and history: rebuild the report stores with the current rules
        if (added > 0) await reprocessReports();
        await alertOwner('history_backfill', backfillSummary(final, attempt, sinceLabel), { force: true });
    } finally {
        activeBackfill = null;
    }
}

async function reprocessReports(): Promise<void> {
    const { execFile } = await import('child_process');
    await new Promise<void>((resolve) => {
        execFile(config.pythonPath || 'python3', ['-m', 'reports_engine.reprocess', '--apply'],
            { cwd: process.cwd(), timeout: 15 * 60 * 1000, maxBuffer: 10 * 1024 * 1024 }, (err, stdout) => {
                if (err) console.warn('Reprocess after history recovery failed:', err.message);
                else console.log(`♻️ ${stdout.trim().split('\n')[0] || 'Reprocessed'}`);
                resolve();
            });
    });
}

const WAIT_FOR_LATE_HISTORY_MS = 30_000;

export async function startWhatsAppClient(): Promise<void> {
    return startAccount(mainAccount);
}

/** Links / reconnects the second number (only when WHATSAPP2_GROUPS is set). */
export async function startSecondWhatsAppClient(): Promise<void> {
    if (secondAccount) return startAccount(secondAccount);
}

async function startAccount(acc: WaAccount): Promise<void> {
    const isMain = acc === mainAccount;
    // Ensure Excel file exists right away
    await ensureExcelInitialized();

    if (acc.sock && acc.status === 'connected') {
        console.log(`WhatsApp client [${acc.name}] is already connected.`);
        return;
    }

    setStatus(acc, 'connecting');
    console.log(`🟢 Initializing WhatsApp Read-Only Client (Baileys) [${acc.name}]...`);

    // Clean up old socket if any
    try {
        if (acc.sock) {
            acc.sock.ev.removeAllListeners('connection.update');
            acc.sock.ev.removeAllListeners('messages.upsert');
            acc.sock.end(undefined);
            acc.sock = null;
        }
    } catch {}

    const { state, saveCreds } = await useMultiFileAuthState(acc.sessionDir);

    // WhatsApp answers 405 to a Baileys that announces an old Web version (December 2026: both numbers kept
    // disconnecting). Ask WhatsApp Web for its current version; if that fails keep Baileys' bundled one.
    let waVersion: [number, number, number] | undefined;
    try {
        const latest = await fetchLatestWaWebVersion({});
        if (Array.isArray(latest.version) && latest.version.length === 3) waVersion = latest.version as [number, number, number];
    } catch (err) {
        console.warn('⚠️ Could not fetch the current WhatsApp Web version, using the bundled one');
    }

    const waSocket = makeWASocket({
        ...(waVersion ? { version: waVersion } : {}),
        auth: state,
        printQRInTerminal: false,
        logger: pino({ level: 'silent' }), // Silent logs to prevent spam
        browser: [isMain ? 'amirClaw Reader' : 'amirClaw Reader 2', 'Desktop', '1.0.0'],
        syncFullHistory: false,
        // Without this Baileys drops the answers to our history requests (old messages / video pictures)
        shouldSyncHistoryMessage: (msg) => acceptHistorySync(msg as any),
        markOnlineOnConnect: false,
        keepAliveIntervalMs: 25_000,
        defaultQueryTimeoutMs: 60_000,
        connectTimeoutMs: 60_000,
        getMessage: async () => undefined,
    });
    acc.sock = waSocket;

    waSocket.ev.on('creds.update', saveCreds);

    // Connection state updates
    waSocket.ev.on('connection.update', async (update) => {
        const { connection, lastDisconnect, qr } = update;

        if (qr) {
            console.log(`\n📱 WhatsApp QR Code generated [${acc.name}]! Scan it with your phone:\n`);
            qrcodeTerminal.generate(qr, { small: true });

            // Generate image buffer for Telegram delivery
            try {
                acc.qr = await QRCode.toBuffer(qr, { width: 350 });
            } catch (err) {
                console.error('Error rendering QR image buffer:', err);
            }
        }

        if (connection === 'close') {
            setStatus(acc, 'disconnected');
            acc.qr = null;
            const statusCode = (lastDisconnect?.error as any)?.output?.statusCode;
            const shouldReconnect = statusCode !== DisconnectReason.loggedOut;
            acc.loggedOut = !shouldReconnect;
            const wait = reconnectDelayMs(acc.failedReconnects);
            acc.failedReconnects += 1;
            console.log(`❌ WhatsApp [${acc.name}] disconnected (code: ${statusCode}). Reconnecting: ${shouldReconnect}${shouldReconnect ? ` in ${Math.round(wait / 1000)}s (failed ${acc.failedReconnects} in a row)` : ''}`);

            if (shouldReconnect) {
                setTimeout(() => startAccount(acc), wait);
            } else if (!isMain) {
                // The main number has its own watchdog (startWhatsAppWatchdog)
                await alertOwner('whatsapp2-logged-out', 'The second WhatsApp number was logged out. Send /whatsapp2 to link it again.');
            }
        } else if (connection === 'open') {
            setStatus(acc, 'connected');
            acc.loggedOut = false;
            acc.qr = null;
            acc.failedReconnects = 0;
            console.log(`✅ WhatsApp [${acc.name}] connected successfully! Now listening to group messages in READ-ONLY mode.`);
            if (acc.allowedGroups) setTimeout(() => { checkWatchedGroups(acc).catch((e) => console.warn('Group check failed:', e?.message || e)); }, 5000);
            // Old-message recovery is off by default (WhatsApp did not answer on the server, 15-10);
            // HISTORY_BACKFILL=on in .env turns it back on
            if (isMain && !backfillScheduled && process.env.HISTORY_BACKFILL === 'on') {
                backfillScheduled = true;
                setTimeout(() => { runVideoBackfill().catch((e) => console.warn('Video backfill failed:', e?.message || e)); }, 60_000);
            }
        }
    });

    // History sync listener
    waSocket.ev.on('messaging-history.set', ({ messages }) => {
        if (!messages || messages.length === 0) return;
        console.log(`📥 History sync [${acc.name}]: ${messages.length} messages (processing in background)`);
        // Process history non-blocking so real-time messages are not delayed
        setImmediate(async () => {
            for (const msg of messages) {
                await processGroupMessage(acc, msg, false).catch(() => {});
            }
            await flushWhatsAppMessages().catch(() => {});
            if (isMain && activeBackfill) await activeBackfill.onHistory(messages).catch(() => {});
        });
    });

    // Message listener for real-time messages
    waSocket.ev.on('messages.upsert', async ({ messages, type }) => {
        console.log(`📨 Received ${messages.length} WhatsApp event(s) [${acc.name}] (type: ${type})`);
        for (const msg of messages) {
            await processGroupMessage(acc, msg, true);
        }
        // Immediately flush any captured messages to Excel
        await flushWhatsAppMessages();
    });
}
