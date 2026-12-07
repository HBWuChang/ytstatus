import { DurableObject } from 'cloudflare:workers';

const WEBHOOK_PATH = '/webhooks/app-store-connect';
const VERSION_STATE_EVENT = 'appStoreVersionAppVersionStateUpdated';
const APPLE_STATE = /^[A-Z][A-Z0-9_]*$/;

async function hasValidSignature(body, header, secret) {
  const digest = /^hmacsha256=([a-f0-9]{64})$/i.exec(header ?? '')?.[1];
  if (!digest) return false;

  const signature = Uint8Array.from(digest.match(/../g), (pair) => parseInt(pair, 16));
  const key = await crypto.subtle.importKey(
    'raw', new TextEncoder().encode(secret),
    { name: 'HMAC', hash: 'SHA-256' }, false, ['verify'],
  );
  return crypto.subtle.verify('HMAC', key, signature, body);
}

export default {
  async fetch(request, env) {
    if (new URL(request.url).pathname !== WEBHOOK_PATH) {
      return new Response('Not found', { status: 404 });
    }
    if (request.method !== 'POST') {
      return new Response('Method not allowed', { status: 405, headers: { Allow: 'POST' } });
    }
    if (!env.ASC_WEBHOOK_SECRET) {
      return new Response('Webhook secret is missing', { status: 503 });
    }

    const body = await request.arrayBuffer();
    if (!await hasValidSignature(body, request.headers.get('x-apple-signature'), env.ASC_WEBHOOK_SECRET)) {
      return new Response('Invalid signature', { status: 401 });
    }

    let event;
    try {
      event = JSON.parse(new TextDecoder().decode(body))?.data;
    } catch {
      return new Response('Invalid JSON', { status: 400 });
    }
    if (typeof event?.type !== 'string') {
      return new Response('Missing event type', { status: 400 });
    }
    if (event.type !== VERSION_STATE_EVENT) {
      // Apple sends a signed webhookPings event when the dashboard's Test button is used.
      return new Response(null, { status: 204 });
    }

    const { oldValue, newValue, timestamp } = event.attributes ?? {};
    const versionId = event.relationships?.instance?.data?.id;
    if (typeof event.id !== 'string' || !event.id ||
        typeof oldValue !== 'string' || !APPLE_STATE.test(oldValue) ||
        typeof newValue !== 'string' || !APPLE_STATE.test(newValue) ||
        typeof timestamp !== 'string' || !Number.isFinite(Date.parse(timestamp)) ||
        typeof versionId !== 'string' || !versionId) {
      return new Response('Invalid version state event', { status: 400 });
    }
    if (!env.EMAIL_FROM?.trim() || !env.EMAIL_TO?.trim()) {
      return new Response('Sender or recipient is missing', { status: 503 });
    }

    try {
      await env.DELIVERIES.getByName(event.id).deliver({
        eventId: event.id, versionId, oldValue, newValue, timestamp,
      });
      return new Response(null, { status: 204 });
    } catch (error) {
      console.error('App Store Connect email delivery failed', { eventId: event.id, code: error.code });
      return new Response('Email delivery failed', { status: 502 });
    }
  },
};

export class EventDelivery extends DurableObject {
  deliver(event) {
    // Concurrent deliveries of the same event share one attempt in this object.
    this.delivery ??= this.#sendOnce(event).finally(() => {
      this.delivery = undefined;
    });
    return this.delivery;
  }

  async #sendOnce({ eventId, versionId, oldValue, newValue, timestamp }) {
    if (await this.ctx.storage.get('sent')) return;

    const appName = this.env.APP_NAME;
    await this.env.EMAIL.send({
      from: this.env.EMAIL_FROM.trim(),
      to: this.env.EMAIL_TO.trim(),
      subject: `[App Review] ${appName} · ${oldValue} → ${newValue}`,
      text: [
        `App: ${appName}`,
        `Status: ${oldValue} → ${newValue}`,
        `Time (UTC): ${new Date(timestamp).toISOString()}`,
        `App Store version ID: ${versionId}`,
        `Event ID: ${eventId}`,
      ].join('\n'),
    });
    await this.ctx.storage.put('sent', true);
  }
}
