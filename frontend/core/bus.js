// FROZEN (lead). Tiny event bus.
export function createBus() {
  const map = new Map();
  return {
    on(name, fn) { if (!map.has(name)) map.set(name, new Set()); map.get(name).add(fn); return () => this.off(name, fn); },
    off(name, fn) { map.get(name)?.delete(fn); },
    emit(name, payload) {
      for (const fn of [...(map.get(name) || []), ...(map.get('*') || [])]) {
        try { fn(payload, name); } catch (e) { console.error('[bus]', name, e); }
      }
    },
  };
}
