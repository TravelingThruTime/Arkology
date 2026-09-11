/* Browser-bridge behavior and inline-script syntax. No browser or network required. */
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const root = path.resolve(__dirname, '..');
function storage(){const data = new Map(); return {getItem:k=>data.get(k)||null,setItem:(k,v)=>data.set(k,String(v)),removeItem:k=>data.delete(k)};}
const localStorage=storage(), sessionStorage=storage(), calls=[];
localStorage.setItem('ark_portal_session',JSON.stringify({resId:42,password:'old plaintext'}));
sessionStorage.setItem('ark_portal_session',JSON.stringify({resId:42,password:'old plaintext'}));
const context={localStorage,sessionStorage,URL,Headers,Request,location:{href:'https://localhost/',origin:'https://localhost'},
  document:{addEventListener:()=>{}}, fetch:(...args)=>{calls.push(args);return Promise.resolve({ok:true});}};
context.window=context;
vm.runInNewContext(fs.readFileSync(path.join(root,'static/ark-security.js'),'utf8'),context);
assert.equal(localStorage.getItem('ark_portal_session'),null);
assert.equal(sessionStorage.getItem('ark_portal_session'),null);
context.ArkSession.setItem('ark_portal_session',JSON.stringify({resId:42,password:'new plaintext',otherSecret:'omit me'}));
const saved=JSON.parse(localStorage.getItem('ark_portal_session'));
assert.equal(saved.password,'__ARK_SESSION__');assert.equal(saved.otherSecret,undefined);
context.fetch('/verify-password',{method:'POST'});
assert.equal(calls.at(-1)[1].headers.get('X-Ark-Request'),'1');
assert.equal(calls.at(-1)[1].credentials,'same-origin');
context.fetch('https://external.example/');assert.equal(calls.at(-1)[1].headers,undefined);
assert.equal(context.arkSafeWebUrl('javascript:invalid'),'#');
assert.equal(context.arkSafeWebUrl('https://example.com/'),'https://example.com/');
assert.equal(context.arkEscapeHtml('" & < > \''),'&quot; &amp; &lt; &gt; &#39;');
context.ArkSession.removeItem('ark_portal_session');
assert.equal(localStorage.getItem('ark_portal_session'),null);
assert.equal(calls.at(-1)[0],'/api/security/logout');
let scripts=0;
for (const file of fs.readdirSync(path.join(root,'templates')).filter(f=>f.endsWith('.html'))) {
  const html=fs.readFileSync(path.join(root,'templates',file),'utf8');
  assert.ok(file === 'tribes.html' ? html.includes('const KEY = \'ark_portal_session\'') : html.includes('/static/ark-security.js'),file+' must load session bridge');
  assert.ok(!/(?:localStorage|sessionStorage)\.(?:getItem|setItem|removeItem)\(\s*['"]ark_portal_session/.test(html),file+' bypasses storage bridge');
  for (const match of html.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script\s*>/gi)) {
    if (/\bsrc\s*=/.test(match[1]) || /type\s*=\s*['"]application\/(?:ld\+)?json/.test(match[1]) || !match[2].trim()) continue;
    try { new vm.Script(match[2],{filename:file}); scripts++; }
    catch(error) { throw new Error(file+': '+error.message); }
  }
}
console.log('PASS: bridge strips stored passwords, adds same-origin request headers, handles logout, encodes HTML attributes, and restricts URL schemes.');
console.log('PASS: '+scripts+' inline scripts parse; every template loads the session bridge.');
