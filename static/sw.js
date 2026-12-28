// Só a tela sem internet fica guardada; vagas e dados vêm sempre do servidor.
self.addEventListener('install',e=>e.waitUntil(caches.open('tl1').then(c=>c.add('/offline.html')).then(()=>self.skipWaiting())));
self.addEventListener('activate',e=>e.waitUntil(self.clients.claim()));
self.addEventListener('fetch',e=>{if(e.request.mode==='navigate')e.respondWith(fetch(e.request).catch(()=>caches.match('/offline.html')))});
