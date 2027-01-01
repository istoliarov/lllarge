// <video> issues its own Range requests. Get the session header from the owning
// window for this request only, even after the browser has restarted this worker.
self.addEventListener("install", event => event.waitUntil(self.skipWaiting()));
self.addEventListener("activate", event => event.waitUntil(self.clients.claim()));
self.addEventListener("fetch", event => {
  const url = new URL(event.request.url);
  if (event.request.destination !== "video" || event.request.method !== "GET" ||
      url.origin !== self.location.origin || url.pathname !== "/api/gallery/stream") return;
  event.respondWith(stream(event));
});

async function stream(event) {
  const client = await self.clients.get(event.clientId);
  if (!client || new URL(client.url).origin !== self.location.origin) return Response.error();
  const channel = new MessageChannel();
  const token = await new Promise(resolve => {
    const timer = setTimeout(() => resolve(null), 3500);
    channel.port1.onmessage = e => {
      clearTimeout(timer);
      resolve(e.data);
    };
    client.postMessage("gallery-session", [channel.port2]);
  });
  channel.port1.close();
  if (!token) return Response.error();
  const headers = new Headers({"X-LLLarge-Token": token});
  const range = event.request.headers.get("Range");
  if (range) headers.set("Range", range);
  return fetch(event.request.url, {
    headers, signal: event.request.signal, cache: "no-store",
    mode: "same-origin", credentials: "omit", redirect: "error",
  });
}
