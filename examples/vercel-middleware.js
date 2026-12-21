// Vercel Routing Middleware that proxies /api and /auth to a backend behind a Cloudflare quick tunnel.
// cfq-tunnel keeps the tunnel's current address in Edge Config (item `api_origin`) and, when run with
// --standby, a second tunnel's address in `api_origin_standby`. This reads both, caches them for 30 s, and
// when the tunnel has gone: tries the standby at once, then looks the addresses up again.
//
// "Gone" is a 530 from Cloudflare or no answer at all. A tunnel that died seconds ago answers 502 instead,
// which is also what an app that is down looks like. So a 502 is retried on the standby too, but only for
// requests that are safe to send twice (GET, HEAD, OPTIONS): the first attempt may have reached the app.
//
// Project settings: EDGE_CONFIG (the Edge Config connection string) and, optionally, API_ORIGIN as a fallback.
// When cfq-tunnel runs with --protect, also TUNNEL_SECRET: the same value as its CFQ_ORIGIN_SECRET. It is sent
// to the backend in a header and never to the browser.
// Works with any framework Vercel hosts: save as middleware.js in the project root.

export const config = { matcher: ['/api/:path*', '/auth/:path*'] }

const KEY = 'api_origin'
const STANDBY_KEY = 'api_origin_standby'
const DROP = ['host', 'connection', 'content-length']
const REPEATABLE = ['GET', 'HEAD', 'OPTIONS']
const SECRET_HEADER = 'x-tunnel-secret'
const CACHE_MS = 30_000
const RECHECK_MS = 5_000 // at most one forced re-read per this long, however many requests fail
let cached = { origin: '', standby: '', at: 0 }

async function readItem(store, key) {
  const url = new URL(store)
  url.pathname = `${url.pathname.replace(/\/$/, '')}/item/${key}`
  const response = await fetch(url, { cache: 'no-store' })
  if (response.status === 404) return '' // no such item: cfq-tunnel runs without --standby
  if (!response.ok) throw new Error(`Edge Config answered ${response.status}`)
  const value = await response.json()
  return typeof value === 'string' ? value.replace(/\/$/, '') : ''
}

async function origins(fresh) {
  const age = Date.now() - cached.at
  if (cached.origin && age < (fresh ? RECHECK_MS : CACHE_MS)) return cached
  const store = process.env.EDGE_CONFIG
  if (store) {
    try {
      const [origin, standby] = await Promise.all([
        readItem(store, KEY),
        readItem(store, STANDBY_KEY).catch(() => ''),
      ])
      if (origin) cached = { origin, standby, at: Date.now() }
    } catch { /* keep the last known addresses */ }
  }
  if (cached.origin) return cached
  return { origin: (process.env.API_ORIGIN || '').replace(/\/$/, ''), standby: '', at: 0 }
}

/** @param {Request} request */
export default async function middleware(request) {
  const url = new URL(request.url)
  const headers = new Headers(request.headers)
  for (const name of DROP) headers.delete(name)
  headers.delete(SECRET_HEADER) // never a visitor's own
  if (process.env.TUNNEL_SECRET) headers.set(SECRET_HEADER, process.env.TUNNEL_SECRET)
  const body = ['GET', 'HEAD'].includes(request.method) ? undefined : await request.arrayBuffer()

  // The response, or null when there is no tunnel at that address any more (Cloudflare answers 530).
  const send = async (origin) => {
    let response
    try {
      response = await fetch(origin + url.pathname + url.search, { method: request.method, headers, body, redirect: 'manual' })
    } catch {
      return null
    }
    if (response.status === 530) return null
    // Cloudflare compresses responses and fetch has already decompressed this one: passing the original
    // Content-Encoding on makes browsers fail with ERR_CONTENT_DECODING_FAILED.
    const out = new Headers(response.headers)
    out.delete('content-encoding')
    out.delete('content-length')
    return new Response(response.body, { status: response.status, statusText: response.statusText, headers: out })
  }

  const known = await origins(false)
  if (!known.origin) return new Response('The backend address is not configured', { status: 503 })
  const tried = new Set()
  const attempt = async (origin) => {
    if (!origin || tried.has(origin)) return null
    tried.add(origin)
    return send(origin)
  }

  let response = await attempt(known.origin)
  const doubtful = response && response.status === 502 && REPEATABLE.includes(request.method) ? response : null
  if (response && !doubtful) return response

  // The standby is a second tunnel to the same backend that is already up.
  response = await attempt(known.standby)
  if (response && !(doubtful && response.status === 502)) {
    // Send later requests straight to it, until cfq-tunnel's own switch shows up in Edge Config.
    if (cached.origin === known.origin) cached = { origin: known.standby, standby: '', at: Date.now() }
    if (doubtful) doubtful.body?.cancel()
    return response
  }
  if (response) response.body?.cancel() // a second 502

  // The cached addresses may be up to 30 s old: a standby that has come up since isn't among them.
  const fresh = await origins(true)
  for (const origin of [fresh.origin, fresh.standby]) {
    response = await attempt(origin)
    if (response && !(doubtful && response.status === 502)) {
      if (doubtful) doubtful.body?.cancel()
      return response
    }
    if (response) response.body?.cancel()
  }
  // Every tunnel says 502, so it is the app that is down: pass its answer on.
  return doubtful || new Response('The backend is restarting. Try again in a moment.', { status: 503 })
}
