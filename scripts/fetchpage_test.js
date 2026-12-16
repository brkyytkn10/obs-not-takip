// obs-mobil fetchPageJs("Not Listesi") çıktısı; test için.
(function(label, reqId, term){
function post(o){window.ReactNativeWebView.postMessage(JSON.stringify(o));}
function done(o){ o.reqId = reqId; post(o); }
function txt(e){
  return (e.innerText || e.textContent || '').replace(/\u00a0/g, ' ')
    .replace(/[ \t]+/g, ' ').replace(/\s*\n\s*/g, '\n').trim();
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
function extract(w){
  var d = w.document;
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
  return {path: w.location.pathname, tables: tables, selects: selects};
}
try {
  var ifr = document.getElementById('IFRAME1');
  if (!ifr) return done({type: 'error', code: 'nosession'});
  var href = null;
  Array.prototype.forEach.call(document.querySelectorAll('a.nav-link'), function(a){
    var p = a.querySelector('p');
    if (p && p.textContent.trim() === label) {
      var m = (a.getAttribute('onclick') || '').match(/'(\/oibs\/[^']+)'/);
      if (m) href = m[1];
    }
  });
  if (!href) return done({type: 'error', code: 'nomenu', message: label});
  var marker = 'obs' + reqId + '_' + Date.now();
  function mark(){ try { ifr.contentWindow.__obsMarker = marker; } catch (e) {} }
  function waitLoad(next){
    var t0 = Date.now();
    var iv = setInterval(function(){
      var w, path = '';
      try { w = ifr.contentWindow; path = w.location.pathname || ''; } catch (e) { return; }
      if (/eva_form/i.test(path)) { clearInterval(iv); return done({type: 'error', code: 'survey', message: path}); }
      var ok = w.__obsMarker !== marker && w.document.readyState === 'complete'
        && path.indexOf('start.aspx') < 0 && path !== 'blank' && path !== '';
      if (ok) { clearInterval(iv); setTimeout(function(){ next(w); }, 700); }
      else if (Date.now() - t0 > 40000) { clearInterval(iv); done({type: 'error', code: 'timeout', message: path}); }
    }, 300);
  }
  mark();
  ifr.src = href;
  waitLoad(function(w){
    var sel = w.document.getElementById('cmbDonemler');
    if (term && sel && sel.value !== term) {
      mark();
      sel.value = term;
      sel.dispatchEvent(new Event('change', {bubbles: true}));
      waitLoad(function(w2){ done({type: 'page', data: extract(w2)}); });
    } else {
      done({type: 'page', data: extract(w)});
    }
  });
} catch (e) { done({type: 'error', code: 'script', message: String(e)}); }
})("Not Listesi", 1, "");
