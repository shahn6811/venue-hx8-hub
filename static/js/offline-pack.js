// Deliberately separate from the service worker. No document request is
// answered from storage. Only explicit, passphrase-protected copies live here.
const META = "hub-pack-v1", STORE = "venue-sealed-v1";
const enc = new TextEncoder();
const expires = 24 * 60 * 60 * 1000;
const entry = id => "/__local_copy__/" + id;
const snapshot = data => ({
  hub:data.app_meta.offline_scope, vehicle:data.active_vehicle_id,
  files:data.documents.filter(doc => doc.filename).map(doc => [doc.filename,doc.title]),
  contacts:data.emergency_card, spot:data.parking_note
});
async function signature(data) {
  const digest = await crypto.subtle.digest("SHA-256", enc.encode(JSON.stringify(snapshot(data))));
  return Array.from(new Uint8Array(digest)).join("-");
}
async function derive(pass, salt) {
  const base = await crypto.subtle.importKey("raw", enc.encode(pass), "PBKDF2", false, ["deriveKey"]);
  return crypto.subtle.deriveKey({name:"PBKDF2",hash:"SHA-256",salt,iterations:600000},
    base, {name:"AES-GCM",length:256}, false, ["encrypt","decrypt"]);
}
export function forgetPack() {
  localStorage.removeItem(META);
  return window.caches?.delete(STORE);
}
export function packInfo() {
  const meta = JSON.parse(localStorage.getItem(META) || "null");
  if (!meta) return null;
  if (Date.now() >= meta.until || localStorage.getItem("venue_privacy") === "1" ||
      localStorage.getItem("hub-logout-pending")) {
    forgetPack();
    return null;
  }
  return meta;
}
export async function checkPack(data) {
  const meta = packInfo();
  if (!meta) return;
  let current;
  try { current = await signature(data); }
  catch { current = null; }
  if (meta.signature !== current && packInfo()?.id === meta.id) await forgetPack();
}
export async function savePack(data, pass, latest) {
  if (!navigator.onLine || !data?.app_meta?.offline_scope || pass.length < 12) throw Error();
  const salt = crypto.getRandomValues(new Uint8Array(16));
  const key = await derive(pass,salt);
  const info = {id:crypto.randomUUID(), salt:[...salt], until:Date.now()+expires, signature:await signature(data)};
  const cache = await caches.open(STORE);
  const {files,contacts,spot} = snapshot(data);
  const write = async (n, bytes) => {
    const iv = crypto.getRandomValues(new Uint8Array(12));
    const additionalData = enc.encode(JSON.stringify([info,n]));
    const encrypted = await crypto.subtle.encrypt({name:"AES-GCM",iv,additionalData},key,bytes);
    await cache.put(entry(info.id + "-" + n),new Response(new Blob([iv,encrypted])));
  };
  try {
    for (const [i,[name]] of files.entries()) {
      const r = await fetch("/api/documents/file/"+encodeURIComponent(name),
        {cache:"no-store",redirect:"error",signal:AbortSignal.timeout(30000)});
      if (!r.ok) throw Error();
      await write(i,await r.arrayBuffer());
    }
    await write("index",enc.encode(JSON.stringify({files,contacts,spot})));
    if (localStorage.getItem("hub-logout-pending") || localStorage.getItem("venue_privacy")==="1" ||
        info.signature !== await signature(latest())) throw Error();
    localStorage.setItem(META,JSON.stringify(info));
    for (const req of await cache.keys()) if (!req.url.includes(info.id)) await cache.delete(req);
  } catch (e) {
    await forgetPack();
    throw e;
  }
}
export async function openPack(pass) {
  const info = packInfo();
  const key = await derive(pass,new Uint8Array(info.salt));
  const cache = await caches.open(STORE);
  async function read(n) {
    if (packInfo()?.id !== info.id) throw Error();
    const r = await cache.match(entry(info.id+"-"+n));
    const bytes = new Uint8Array(await r.arrayBuffer());
    return crypto.subtle.decrypt({name:"AES-GCM",iv:bytes.slice(0,12),
      additionalData:enc.encode(JSON.stringify([info,n]))},key,bytes.slice(12));
  }
  return {data:JSON.parse(new TextDecoder().decode(await read("index"))), read};
}
