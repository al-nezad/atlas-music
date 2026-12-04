// FROZEN (lead). Python <-> JS bridge (envelope per contracts/PROTOCOL.md).
const PROTOCOL = '1.0';
let reqCounter = 0;

export function envelope(type, name, payload, requestId = null) {
  return { protocol: PROTOCOL, type, name, request_id: requestId, timestamp: Date.now(), payload: payload === undefined ? {} : payload };
}

/**
 * transport: { send(envJson:string) -> Promise<string> } or null until ready.
 * Returns { send(name, payload) -> Promise<{ok,error,data}>, receive(msg) }.
 */
export function createBridge(store) {
  let transport = null;
  const pending = [];

  function receive(msg) {
    try {
      if (typeof msg === 'string') msg = JSON.parse(msg);
      if (!msg || msg.protocol !== PROTOCOL || msg.type !== 'event' || typeof msg.name !== 'string') return;
      store.apply(msg.name, msg.payload ?? null);
    } catch (e) { console.error('[bridge] bad event', e); }
  }

  async function send(name, payload = {}) {
    const env = envelope('command', name, payload, `req-${++reqCounter}`);
    if (!transport) {
      await new Promise((resolve) => pending.push(resolve));
    }
    try {
      const raw = await transport.send(JSON.stringify(env));
      const res = typeof raw === 'string' ? JSON.parse(raw) : raw;
      return res?.payload ?? { ok: false, error: 'INTERNAL_ERROR', data: null };
    } catch (e) {
      console.error('[bridge] command failed', name, e);
      return { ok: false, error: 'INTERNAL_ERROR', data: null };
    }
  }

  function setTransport(t) {
    transport = t;
    store.set('connected', !!t);
    while (pending.length) pending.shift()();
  }

  window.__APP__ = Object.freeze({ receive });
  return { send, receive, setTransport };
}
