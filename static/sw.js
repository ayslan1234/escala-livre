// Só a tela sem internet fica guardada; vagas e dados vêm sempre do servidor.
self.addEventListener('install',e=>e.waitUntil(caches.open('tl1').then(c=>c.add('/offline.html')).then(()=>self.skipWaiting())));
self.addEventListener('activate',e=>e.waitUntil(self.clients.claim()));
self.addEventListener('fetch',e=>{if(e.request.mode==='navigate')e.respondWith(fetch(e.request).catch(()=>caches.match('/offline.html')))});
// Avisos: o texto já vem pronto e cifrado do servidor.
self.addEventListener('push',e=>{let d={};try{d=e.data.json()}catch{}
  e.waitUntil(Promise.all([self.registration.showNotification(d.titulo||'Escala Livre',{body:d.corpo||'Há uma novidade para você.',icon:'/icone-192.png',badge:'/icone-192.png',lang:'pt-BR',tag:d.tag||'geral',renotify:true,data:{url:d.url||'/'}}),
    self.clients.matchAll({type:'window',includeUncontrolled:true}).then(l=>l.forEach(c=>c.postMessage({novo:1})))]))});
self.addEventListener('notificationclick',e=>{e.notification.close();const u=e.notification.data?.url||'/';
  e.waitUntil(self.clients.matchAll({type:'window',includeUncontrolled:true}).then(async l=>{const c=l.find(x=>new URL(x.url).pathname==='/');if(!c)return self.clients.openWindow(u);await c.focus().catch(()=>{});c.postMessage({abre:u})}))});
