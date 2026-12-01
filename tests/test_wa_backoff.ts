import { reconnectDelayMs } from '../src/whatsapp/backoff.js';

function assert(cond: boolean, msg: string) {
    if (!cond) throw new Error(`Assertion failed: ${msg}`);
    console.log(`✓ ${msg}`);
}

console.log('[TEST: WhatsApp reconnect wait]');
assert(reconnectDelayMs(0) === 4_000, 'first retry stays fast (4s)');
assert(reconnectDelayMs(1) === 8_000 && reconnectDelayMs(2) === 16_000, 'the wait doubles');
assert(reconnectDelayMs(50) === 5 * 60_000, 'it never waits more than 5 minutes');
assert(reconnectDelayMs(-3) === 4_000 && reconnectDelayMs(1.7) === 8_000, 'odd counts are safe');
// 1-12: ~2000 tries in 5 hours. With the wait it is about a retry per 5 minutes
let total = 0, tries = 0;
for (let n = 0; total < 5 * 3600_000; n++) { total += reconnectDelayMs(n); tries++; }
assert(tries < 80, `5 hours of refusal now means ${tries} tries, not ~2000`);
console.log('All WhatsApp backoff tests passed.');
