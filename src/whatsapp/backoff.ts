// How long to wait before reconnecting WhatsApp after n failed attempts in a row.
// On 1-12 WhatsApp refused both numbers (code 405) and the bot retried every ~9 seconds for 5 hours
// (about 2000 attempts each). A growing wait keeps the first retry fast (a normal network blip)
// and stops hammering WhatsApp during a long refusal.
const BASE_MS = 4_000;
const MAX_MS = 5 * 60_000;

export function reconnectDelayMs(failedInARow: number): number {
    const n = Math.max(0, Math.floor(failedInARow));
    return Math.min(MAX_MS, BASE_MS * 2 ** Math.min(n, 10));
}
