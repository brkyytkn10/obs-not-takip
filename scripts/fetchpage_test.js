// obs-mobil fetchPageJs("Not Listesi", term) çıktısı; test için.
(function(label, reqId, term){
function post(o){window.ReactNativeWebView.postMessage(JSON.stringify(o));}
function done(o){ o.reqId = reqId; post(o); }
function txt(e){
  return (e.textContent || '').replace(/\u00a0/g, ' ')
    .replace(/[ \t\r]+/g, ' ').replace(/\s*\n\s*/g, '\n').trim();
}
function prevText(t){
  var el = t;
  for (var i = 0; i < 4 && el; i++) {
    var p = el.previousElementSibling;
    while (p && !txt(p)) p = p.previousElementSibling;
    if (p) return txt(p).slice(0, 200);
    el = el.parentElement;
  }
  return '';
}
function extract(d, url){
  Array.prototype.forEach.call(d.querySelectorAll('script,style'), function(e){ e.remove(); });
  Array.prototype.forEach.call(d.querySelectorAll('br'), function(e){ e.replaceWith('\n'); });
  var tables = Array.prototype.map.call(d.querySelectorAll('table'), function(t){
    return {
      id: t.id || '', cls: t.className || '', nested: !!t.querySelector('table'), prev: prevText(t),
      rows: Array.prototype.map.call(t.rows, function(r){
        return Array.prototype.map.call(r.cells, function(c){ return txt(c); });
      })
    };
  });
  var selects = Array.prototype.map.call(d.querySelectorAll('select'), function(s){
    return {id: s.id || s.name || '', value: s.value, options: Array.prototype.map.call(s.options, function(o){
      return {value: o.value, text: (o.text || '').trim(), selected: o.selected};
    })};
  });
  return {path: new URL(url).pathname, tables: tables, selects: selects};
}
function load(res){
  return res.text().then(function(html){
    var d = new DOMParser().parseFromString(html, 'text/html');
    var path = new URL(res.url).pathname;
    if (/eva_form/i.test(path)) throw {code: 'survey', message: path};
    if (d.getElementById('txtParamT01')) throw {code: 'nosession', message: path};
    return {doc: d, url: res.url};
  });
}
try {
  var href = null;
  Array.prototype.forEach.call(document.querySelectorAll('a.nav-link'), function(a){
    var p = a.querySelector('p');
    if (p && p.textContent.trim() === label) {
      var m = (a.getAttribute('onclick') || '').match(/'(\/oibs\/[^']+)'/);
      if (m) href = m[1];
    }
  });
  if (!href) {
    if (document.getElementById('txtParamT01')) return done({type: 'error', code: 'nosession'});
    return done({type: 'error', code: 'nomenu', message: label});
  }
  fetch(href, {credentials: 'include'}).then(load).then(function(pg){
    var sel = pg.doc.getElementById('cmbDonemler');
    if (!(term && sel && sel.value !== term)) return pg;
    var form = sel.form || pg.doc.forms[0];
    var fd = new FormData(form);
    var name = sel.name || 'cmbDonemler';
    fd.set(name, term);
    fd.set('__EVENTTARGET', name);
    fd.set('__EVENTARGUMENT', '');
    var action = new URL(form.getAttribute('action') || pg.url, pg.url).href;
    return fetch(action, {
      method: 'POST', credentials: 'include',
      headers: {'Content-Type': 'application/x-www-form-urlencoded'},
      body: new URLSearchParams(fd).toString()
    }).then(load);
  }).then(function(pg){
    done({type: 'page', data: extract(pg.doc, pg.url)});
  }).catch(function(e){
    if (e && e.code) done({type: 'error', code: e.code, message: e.message});
    else done({type: 'error', code: 'script', message: String(e)});
  });
} catch (e) { done({type: 'error', code: 'script', message: String(e)}); }
})("Not Listesi", 1, "__TERM__");
