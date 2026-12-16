/**
 * Nachman Productions – free order backend (Google Apps Script web app).
 * Holds orders in a Google Sheet, materials and results in Google Drive, sends emails,
 * and hands jobs to the render worker (GitHub Actions).
 *
 * Setup (once): run setup() from the editor, approve permissions, then Deploy > New deployment >
 * Web app, Execute as: Me, Who has access: Anyone. Copy the web-app URL.
 */

var COLS = ['id', 'created', 'name', 'email', 'phone', 'request', 'formats', 'quality', 'status', 'progress',
  'message', 'folderId', 'token', 'outputs', 'summary', 'paid', 'paidClaim', 'delivered', 'review', 'error', 'updated'];
var STATUS_HE = {
  uploading: 'מחכה לסיום העלאת החומרים', queued: 'בתור לעריכה', processing: 'בעריכה', ready: 'מוכן – מחכה לתשלום',
  delivered: 'נשלח ללקוח', failed: 'נכשל'
};
var MAX_TOTAL_BYTES = 12 * 1024 * 1024 * 1024; // 12 GB per order

function P() { return PropertiesService.getScriptProperties(); }
function prop(k, d) { var v = P().getProperty(k); return v === null ? d : v; }

// ------------------------------------------------------------------ one-time setup
function setup() {
  var props = P();
  if (!props.getProperty('SHEET_ID')) {
    var ss = SpreadsheetApp.create('נחמן הפקות – הזמנות עריכה');
    var sh = ss.getSheets()[0]; sh.setName('Orders');
    sh.getRange(1, 1, 1, COLS.length).setValues([COLS]).setFontWeight('bold');
    sh.setFrozenRows(1); sh.setRightToLeft(true);
    var t = ss.insertSheet('Testimonials');
    t.getRange(1, 1, 1, 7).setValues([['date', 'orderId', 'name', 'text', 'stars', 'approved', 'format']]).setFontWeight('bold');
    t.setFrozenRows(1); t.setRightToLeft(true);
    var s = ss.insertSheet('Settings');
    s.getRange(1, 1, 9, 2).setValues([
      ['key', 'value'],
      ['price', '20'],
      ['paypal_client_id', ''],
      ['bit_link', ''],
      ['paybox_link', ''],
      ['phone_for_payment', '058-448-8148'],
      ['owner_email', Session.getEffectiveUser().getEmail()],
      ['site_url', 'https://naftalinahar-maker.github.io/AI-tool-creator/'],
      ['counter_start', '0']
    ]);
    s.setRightToLeft(true);
    props.setProperty('SHEET_ID', ss.getId());
  }
  if (!props.getProperty('ROOT_ID')) {
    var root = DriveApp.createFolder('נחמן הפקות – הזמנות');
    var mus = root.createFolder('מוזיקה (שים כאן שירים לרקע)');
    props.setProperty('ROOT_ID', root.getId()); props.setProperty('MUSIC_ID', mus.getId());
  }
  if (!props.getProperty('WORKER_SECRET')) props.setProperty('WORKER_SECRET', Utilities.getUuid().replace(/-/g, '') + Utilities.getUuid().replace(/-/g, ''));
  if (!props.getProperty('OWNER_KEY')) props.setProperty('OWNER_KEY', Utilities.getUuid().replace(/-/g, ''));
  ScriptApp.getProjectTriggers().forEach(function (tr) { ScriptApp.deleteTrigger(tr); });
  ScriptApp.newTrigger('housekeeping').timeBased().everyMinutes(10).create();
  ScriptApp.newTrigger('cleanup').timeBased().everyDays(1).atHour(4).create();
  Logger.log('Sheet: https://docs.google.com/spreadsheets/d/' + props.getProperty('SHEET_ID'));
  Logger.log('WORKER_SECRET (put in GitHub secret): ' + props.getProperty('WORKER_SECRET'));
}

// ------------------------------------------------------------------ helpers
function sheet(name) { return SpreadsheetApp.openById(prop('SHEET_ID')).getSheetByName(name || 'Orders'); }
function settings() {
  var v = sheet('Settings').getDataRange().getValues(), o = {};
  for (var i = 1; i < v.length; i++) o[v[i][0]] = String(v[i][1]);
  return o;
}
function json(o) { return ContentService.createTextOutput(JSON.stringify(o)).setMimeType(ContentService.MimeType.JSON); }
function idx(c) { return COLS.indexOf(c); }
function findRow(id) {
  var sh = sheet(), v = sh.getDataRange().getValues();
  for (var i = 1; i < v.length; i++) if (String(v[i][0]) === String(id)) return { sh: sh, row: i + 1, v: v[i] };
  return null;
}
function rowObj(r) { var o = {}; COLS.forEach(function (c, i) { o[c] = r.v[i]; }); return o; }
function setF(r, fields) {
  fields.updated = new Date();
  Object.keys(fields).forEach(function (k) {
    var i = idx(k); if (i < 0) return;
    r.sh.getRange(r.row, i + 1).setValue(fields[k]); r.v[i] = fields[k];
  });
}
function auth(r, token) { if (!r || String(r.v[idx('token')]) !== String(token)) throw new Error('הזמנה לא נמצאה'); }
function clean(s, n) { return String(s || '').replace(/[<>]/g, '').slice(0, n || 500); }
function orderUrl(o) { return settings().site_url.replace(/\/?$/, '/') + 'order.html?id=' + o.id + '&t=' + o.token; }
function isTrue(v) { return v === true || String(v).toUpperCase() === 'TRUE' || v === 'כן'; }

// ------------------------------------------------------------------ web entry points
function doGet(e) {
  var p = e.parameter || {};
  try {
    if (p.action === 'public') return json(publicData());
    if (p.action === 'status') return json(status(p));
    if (p.action === 'owner_paid') return ownerPaid(p);
    if (p.action === 'owner_pkg') return ownerPkg(p);
    if (p.action === 'queue') { // tiny public check so the worker only starts when there is work
      var q = sheet().getDataRange().getValues().filter(function (x) { return x[idx('status')] === 'queued'; }).length;
      return json({ ok: true, queued: q });
    }
    return json({ ok: true, service: 'nachman-video' });
  } catch (err) { return json({ ok: false, error: String(err.message || err) }); }
}

function doPost(e) {
  var b = {};
  try { b = JSON.parse(e.postData.contents); } catch (x) { return json({ ok: false, error: 'bad json' }); }
  try {
    var a = b.action;
    if (a === 'create') return json(create(b));
    if (a === 'more_uploads') return json(moreUploads(b));
    if (a === 'submit') return json(submit(b));
    if (a === 'chunk') return json(chunk(b));
    if (a === 'status') return json(status(b));
    if (a === 'paid_claim') return json(paidClaim(b));
    if (a === 'paypal_verify') return json(paypalVerify(b));
    if (a === 'testimonial') return json(testimonial(b));
    if (a === 'pkg_buy') return json(pkgBuy(b));
    if (a === 'pkg_claim') return json(pkgClaim(b));
    if (a === 'pkg_check') return json(pkgCheck(b));
    if (a && a.indexOf('worker_') === 0) {
      if (b.secret !== prop('WORKER_SECRET')) return json({ ok: false, error: 'forbidden' });
      return json(worker(a, b));
    }
    return json({ ok: false, error: 'unknown action' });
  } catch (err) { return json({ ok: false, error: String(err.message || err) }); }
}

// ------------------------------------------------------------------ customer actions
function uploadSession(folderId, f, origin) {
  var meta = { name: clean(f.name, 120).replace(/[\/\\]/g, '_'), parents: [folderId] };
  var headers = {
    Authorization: 'Bearer ' + ScriptApp.getOAuthToken(),
    'X-Upload-Content-Type': f.type || 'application/octet-stream',
    'X-Upload-Content-Length': String(f.size)
  };
  if (origin) headers.Origin = origin;
  var res = UrlFetchApp.fetch('https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&supportsAllDrives=true', {
    method: 'post', contentType: 'application/json; charset=UTF-8', payload: JSON.stringify(meta),
    headers: headers, muteHttpExceptions: true
  });
  if (res.getResponseCode() !== 200) throw new Error('upload init failed: ' + res.getContentText().slice(0, 200));
  return res.getAllHeaders()['Location'] || res.getAllHeaders()['location'];
}

function create(b) {
  var files = (b.files || []).slice(0, 60);
  if (!files.length) throw new Error('לא נבחרו קבצים');
  if (!/^\S+@\S+\.\S+$/.test(b.email || '')) throw new Error('כתובת מייל לא תקינה');
  var total = files.reduce(function (s, f) { return s + Number(f.size || 0); }, 0);
  if (total > MAX_TOTAL_BYTES) throw new Error('הקבצים גדולים מדי (עד 12GB להזמנה)');
  var id = Utilities.formatDate(new Date(), 'Asia/Jerusalem', 'yyMMdd') + '-' + Math.random().toString(36).slice(2, 7);
  var token = Utilities.getUuid().replace(/-/g, '');
  var pkg = b.pkg ? usePkg(b.pkg, id) : '';
  var folder = DriveApp.getFolderById(prop('ROOT_ID')).createFolder(id + ' ' + clean(b.name, 40));
  var formats = (b.formats || ['reels']).filter(function (f) { return /^(reels|story|tiktok|youtube|square|portrait)$/.test(f); });
  var uploads = files.map(function (f) { return { name: f.name, url: uploadSession(folder.getId(), f, b.origin) }; });
  sheet().appendRow([id, new Date(), clean(b.name, 80), clean(b.email, 120), clean(b.phone, 30), clean(b.request, 4000),
    (formats.length ? formats : ['reels']).join(','), b.quality === '4k' ? '4k' : 'hd', 'uploading', 0, STATUS_HE.uploading,
    folder.getId(), token, '', '', !!pkg, pkg ? 'חבילה ' + pkg : '', '', '', '', new Date()]);
  return { ok: true, id: id, token: token, uploads: uploads };
}

function moreUploads(b) { // fresh session URLs (e.g. after a page reload)
  var r = findRow(b.id); auth(r, b.token);
  return { ok: true, uploads: (b.files || []).map(function (f) { return { name: f.name, url: uploadSession(r.v[idx('folderId')], f, b.origin) }; }) };
}

function chunk(b) { // fallback upload path: pieces are stored as separate files and joined by the worker
  var r = findRow(b.id); auth(r, b.token);
  if (r.v[idx('status')] !== 'uploading') throw new Error('ההזמנה כבר נשלחה');
  var name = clean(b.name, 120).replace(/[\/\\]/g, '_') + '.__part' + ('0000' + Number(b.index)).slice(-5);
  var blob = Utilities.newBlob(Utilities.base64Decode(b.data), 'application/octet-stream', name);
  DriveApp.getFolderById(r.v[idx('folderId')]).createFile(blob);
  return { ok: true };
}

function submit(b) {
  var r = findRow(b.id); auth(r, b.token);
  var n = 0, it = DriveApp.getFolderById(r.v[idx('folderId')]).getFiles();
  while (it.hasNext()) { it.next(); n++; }
  if (!n) throw new Error('הקבצים עוד לא הגיעו');
  if (r.v[idx('status')] === 'uploading') setF(r, { status: 'queued', progress: 1, message: STATUS_HE.queued });
  dispatchWorker();
  var o = rowObj(r), s = settings();
  MailApp.sendEmail({ to: s.owner_email, subject: 'הזמנת עריכה חדשה ' + o.id + ' – ' + o.name,
    htmlBody: 'לקוח: ' + o.name + ' (' + o.email + ', ' + o.phone + ')<br>בקשה: ' + o.request + '<br>פורמטים: ' + o.formats + ' · ' + o.quality +
      '<br>' + n + ' קבצים. העריכה מתחילה אוטומטית.' });
  return { ok: true };
}

function dispatchWorker() { // optional: start the GitHub worker right away instead of waiting for its schedule
  var tok = prop('GH_TOKEN', ''), repo = prop('GH_REPO', 'naftalinahar-maker/naftalinahar-maker.github.io');
  if (!tok) return;
  try {
    // workflow_dispatch needs only the "Actions: write" permission on a fine-grained token
    UrlFetchApp.fetch('https://api.github.com/repos/' + repo + '/actions/workflows/video-worker.yml/dispatches', {
      method: 'post', contentType: 'application/json', muteHttpExceptions: true,
      headers: { Authorization: 'Bearer ' + tok, Accept: 'application/vnd.github+json' },
      payload: JSON.stringify({ ref: 'main' })
    });
  } catch (e) { }
}

function driveUrl(id, kind) {
  if (!id) return '';
  if (kind === 'preview') return 'https://drive.google.com/file/d/' + id + '/preview';
  if (kind === 'thumb') return 'https://drive.google.com/thumbnail?id=' + id + '&sz=w1280';
  return 'https://drive.google.com/uc?export=download&id=' + id;
}

function status(b) {
  var r = findRow(b.id); auth(r, b.token);
  var o = rowObj(r), s = settings();
  maybeDeliver(r);
  o = rowObj(r);
  var outs = [];
  try { outs = JSON.parse(o.outputs || '[]'); } catch (e) { }
  var paid = isTrue(o.paid);
  return {
    ok: true, id: o.id, name: o.name, status: o.status, statusText: STATUS_HE[o.status] || o.status,
    progress: Number(o.progress || 0), message: o.message, summary: o.summary, paid: paid, claimed: !!o.paidClaim,
    reviewed: !!o.review, price: Number(s.price || 20),
    pay: { bit: s.bit_link, paybox: s.paybox_link, phone: s.phone_for_payment,
      paypal: prop('PAYPAL_SECRET', '') ? s.paypal_client_id : '' },
    outputs: outs.map(function (x) {
      return { format: x.format, duration: x.duration, width: x.width, height: x.height,
        preview: driveUrl(x.previewId, 'preview'), thumb: driveUrl(x.thumbId, 'thumb'),
        download: paid ? driveUrl(x.videoId) : '', thumbDownload: paid ? driveUrl(x.thumbId) : '' };
    })
  };
}

function paidClaim(b) {
  var r = findRow(b.id); auth(r, b.token);
  if (!r.v[idx('paidClaim')]) {
    setF(r, { paidClaim: clean(b.method, 20) + ' ' + Utilities.formatDate(new Date(), 'Asia/Jerusalem', 'dd/MM HH:mm') });
    var o = rowObj(r), s = settings();
    var link = ScriptApp.getService().getUrl() + '?action=owner_paid&id=' + o.id + '&k=' + prop('OWNER_KEY');
    MailApp.sendEmail({ to: s.owner_email, subject: '💰 ' + o.name + ' אומר ששילם ' + s.price + ' ₪ (' + clean(b.method, 20) + ')',
      htmlBody: 'הזמנה ' + o.id + ' – ' + o.name + ' (' + o.phone + ').<br>בדוק בביט/פייבוקס שהכסף הגיע, ואז לחץ:<br><br>' +
        '<a href="' + link + '" style="font-size:20px;background:#1f8a4c;color:#fff;padding:12px 22px;border-radius:10px;text-decoration:none">✅ התשלום הגיע – שלח לו את הסרט</a>' +
        '<br><br>(אפשר גם לסמן V בעמודה paid בגיליון)' });
  }
  return { ok: true };
}

// PayPal: the page captures the payment with PayPal's button, then we check it with PayPal's API.
function paypalVerify(b) {
  var r = findRow(b.id); auth(r, b.token);
  var s = settings(), cid = s.paypal_client_id, sec = prop('PAYPAL_SECRET', '');
  if (!cid || !sec) throw new Error('PayPal לא מוגדר');
  var api = prop('PAYPAL_API', 'https://api-m.paypal.com');
  var tk = JSON.parse(UrlFetchApp.fetch(api + '/v1/oauth2/token', {
    method: 'post', payload: 'grant_type=client_credentials',
    headers: { Authorization: 'Basic ' + Utilities.base64Encode(cid + ':' + sec) } }).getContentText()).access_token;
  var od = JSON.parse(UrlFetchApp.fetch(api + '/v2/checkout/orders/' + encodeURIComponent(String(b.orderID)), {
    headers: { Authorization: 'Bearer ' + tk }, muteHttpExceptions: true }).getContentText());
  var pu = (od.purchase_units || [])[0] || {};
  var cap = (((pu.payments || {}).captures) || [])[0] || {};
  var amt = cap.amount || pu.amount || {};
  var ok = od.status === 'COMPLETED' && cap.status === 'COMPLETED' && String(pu.custom_id) === String(r.v[0]) &&
    amt.currency_code === 'ILS' && Number(amt.value) >= Number(s.price || 20);
  if (!ok) throw new Error('התשלום לא אושר ב-PayPal');
  setF(r, { paid: true, paidClaim: 'PayPal ' + cap.id });
  maybeDeliver(r);
  return { ok: true };
}

function ownerPaid(p) {
  if (p.k !== prop('OWNER_KEY')) return HtmlService.createHtmlOutput('אין הרשאה');
  var r = findRow(p.id);
  if (!r) return HtmlService.createHtmlOutput('הזמנה לא נמצאה');
  setF(r, { paid: true });
  maybeDeliver(r);
  return HtmlService.createHtmlOutput('<div dir="rtl" style="font:22px sans-serif;padding:30px">✅ סומן כשולם. הסרט המלא נשלח ל' + r.v[idx('name')] + '.</div>');
}

function maybeDeliver(r) {
  var o = rowObj(r);
  if (!isTrue(o.paid) || o.delivered || o.status !== 'ready') return;
  var outs = JSON.parse(o.outputs || '[]'), s = settings();
  outs.forEach(function (x) {
    [x.videoId, x.thumbId].forEach(function (fid) {
      if (fid) DriveApp.getFileById(fid).setSharing(DriveApp.Access.ANYONE_WITH_LINK, DriveApp.Permission.VIEW);
    });
  });
  setF(r, { delivered: new Date(), status: 'delivered', message: STATUS_HE.delivered });
  var links = outs.map(function (x) {
    return '<li><b>' + x.format + '</b>: <a href="' + driveUrl(x.videoId) + '">הורדת הסרט</a> · <a href="' + driveUrl(x.thumbId) + '">תמונה ממוזערת</a></li>';
  }).join('');
  MailApp.sendEmail({ to: o.email, name: 'נחמן הפקות', subject: '🎬 הסרט שלך מוכן להורדה – נחמן הפקות',
    htmlBody: '<div dir="rtl" style="font-family:Arial;font-size:16px">שלום ' + o.name + ',<br>תודה על התשלום! הסרט המלא באיכות מלאה:<ul>' + links +
      '</ul>הקישורים פעילים 30 יום.<br><br>⭐ נהנית? נשמח מאוד להמלצה קצרה (לוקח 20 שניות):<br><a href="' + orderUrl(o) + '&review=1">כתיבת המלצה</a><br><br>נחמן הפקות</div>' });
}

function testimonial(b) {
  var r = findRow(b.id); auth(r, b.token);
  if (!isTrue(r.v[idx('paid')])) throw new Error('אפשר להמליץ אחרי קבלת הסרט');
  if (r.v[idx('review')]) throw new Error('כבר המלצת, תודה!');
  var text = clean(b.text, 600).trim();
  if (text.length < 5) throw new Error('ההמלצה קצרה מדי');
  var stars = Math.max(1, Math.min(5, Number(b.stars || 5)));
  sheet('Testimonials').appendRow([new Date(), r.v[0], clean(b.name || r.v[idx('name')], 60), text, stars, true, r.v[idx('formats')]]);
  setF(r, { review: stars + '★' });
  CacheService.getScriptCache().remove('public');
  return { ok: true };
}

function publicData() {
  var c = CacheService.getScriptCache(), hit = c.get('public');
  if (hit) return JSON.parse(hit);
  var o = sheet().getDataRange().getValues(), paid = 0;
  for (var i = 1; i < o.length; i++) if (isTrue(o[i][idx('paid')]) && (o[i][idx('status')] === 'delivered' || o[i][idx('outputs')])) paid++;
  paid += Number(settings().counter_start || 0);
  var t = sheet('Testimonials').getDataRange().getValues(), list = [];
  for (var j = t.length - 1; j >= 1 && list.length < 30; j--) {
    if (isTrue(t[j][5])) list.push({ name: String(t[j][2]).split(' ')[0], text: t[j][3], stars: Number(t[j][4]),
      date: Utilities.formatDate(new Date(t[j][0]), 'Asia/Jerusalem', 'MM/yyyy') });
  }
  var res = { ok: true, videos: Math.floor(paid / 10) * 10, testimonials: list };
  c.put('public', JSON.stringify(res), 300);
  return res;
}

// ------------------------------------------------------------------ worker (GitHub Actions)
function worker(a, b) {
  if (a === 'worker_token') return { ok: true, token: ScriptApp.getOAuthToken() };
  if (a === 'worker_next') {
    var lock = LockService.getScriptLock(); lock.waitLock(20000);
    try {
      var sh = sheet(), v = sh.getDataRange().getValues();
      for (var i = 1; i < v.length; i++) {
        if (v[i][idx('status')] !== 'queued') continue;
        var r = { sh: sh, row: i + 1, v: v[i] }, o = rowObj(r);
        setF(r, { status: 'processing', progress: 2, message: 'העריכה התחילה' });
        var files = [], it = DriveApp.getFolderById(o.folderId).getFiles();
        while (it.hasNext()) { var f = it.next(); files.push({ id: f.getId(), name: f.getName(), size: f.getSize() }); }
        var music = [], mi = DriveApp.getFolderById(prop('MUSIC_ID')).getFiles();
        while (mi.hasNext()) { var m = mi.next(); if (/^audio\//.test(m.getMimeType()) || /\.(mp3|m4a|wav|ogg)$/i.test(m.getName())) music.push({ id: m.getId(), name: m.getName() }); }
        return { ok: true, token: ScriptApp.getOAuthToken(), job: {
          id: o.id, request: o.request, formats: String(o.formats).split(','), quality: o.quality,
          folderId: o.folderId, files: files, music_library: music.slice(0, 40), gemini_key: prop('GEMINI_API_KEY', '') } };
      }
      return { ok: true, job: null };
    } finally { lock.releaseLock(); }
  }
  var r2 = findRow(b.id);
  if (!r2) throw new Error('no such job');
  if (a === 'worker_progress') { setF(r2, { progress: Math.min(99, Number(b.progress || 0)), message: clean(b.message, 200) }); return { ok: true }; }
  if (a === 'worker_done') {
    (b.outputs || []).forEach(function (x) {
      [x.previewId, x.thumbId].forEach(function (fid) {
        if (fid) DriveApp.getFileById(fid).setSharing(DriveApp.Access.ANYONE_WITH_LINK, DriveApp.Permission.VIEW);
      });
    });
    setF(r2, { status: 'ready', progress: 100, message: STATUS_HE.ready, outputs: JSON.stringify(b.outputs || []), summary: clean(b.summary, 1000) });
    var o = rowObj(r2), s = settings();
    MailApp.sendEmail({ to: o.email, name: 'נחמן הפקות', subject: '🎬 הסרט שלך ערוך! צפו בתצוגה מקדימה',
      htmlBody: '<div dir="rtl" style="font-family:Arial;font-size:16px">שלום ' + o.name + ',<br>העריכה הסתיימה. ' + clean(b.summary, 600) +
        '<br><br><a href="' + orderUrl(o) + '" style="font-size:18px">לצפייה בתצוגה המקדימה ולתשלום (' + s.price + ' ₪)</a><br><br>נחמן הפקות</div>' });
    maybeDeliver(r2);
    return { ok: true };
  }
  if (a === 'worker_fail') {
    setF(r2, { status: 'failed', message: 'הייתה תקלה בעריכה – נחמן יחזור אליך', error: clean(b.error, 900) });
    var o2 = rowObj(r2), s2 = settings();
    MailApp.sendEmail({ to: s2.owner_email, subject: '⚠️ עריכה נכשלה ' + o2.id, body: o2.name + ' ' + o2.email + '\n' + b.error +
      '\n\nכדי לנסות שוב: שנה את status בגיליון ל-queued.' });
    return { ok: true };
  }
  throw new Error('unknown worker action');
}

// ------------------------------------------------------------------ triggers
function housekeeping() { // deliver orders marked paid in the sheet; requeue jobs stuck for 7 hours
  var sh = sheet(), v = sh.getDataRange().getValues(), now = Date.now();
  for (var i = 1; i < v.length; i++) {
    var r = { sh: sh, row: i + 1, v: v[i] };
    if (isTrue(v[i][idx('paid')]) && v[i][idx('status')] === 'ready' && !v[i][idx('delivered')]) maybeDeliver(r);
    if (v[i][idx('status')] === 'processing' && now - new Date(v[i][idx('updated')]).getTime() > 7 * 3600e3)
      setF(r, { status: 'queued', message: 'חוזר לתור' });
  }
  if (v.some(function (x) { return x[idx('status')] === 'queued'; })) dispatchWorker();
  CacheService.getScriptCache().remove('public');
}

function cleanup() { // free Drive space: trash order folders after 30 days
  var sh = sheet(), v = sh.getDataRange().getValues(), now = Date.now();
  for (var i = 1; i < v.length; i++) {
    var age = (now - new Date(v[i][idx('created')]).getTime()) / 864e5;
    if (age > 30 && v[i][idx('folderId')] && v[i][idx('status')] !== 'archived') {
      try { DriveApp.getFolderById(v[i][idx('folderId')]).setTrashed(true); } catch (e) { }
      sh.getRange(i + 1, idx('status') + 1).setValue('archived');
    }
  }
}

// ------------------------------------------------------------------ packages (10 / 20 videos with one code)
var PKG_COLS = ['code', 'created', 'name', 'email', 'phone', 'size', 'price', 'used', 'paid', 'paidClaim', 'token', 'orders'];
function pkgSheet() {
  var ss = SpreadsheetApp.openById(prop('SHEET_ID')), sh = ss.getSheetByName('Packages');
  if (!sh) {
    sh = ss.insertSheet('Packages');
    sh.getRange(1, 1, 1, PKG_COLS.length).setValues([PKG_COLS]).setFontWeight('bold');
    sh.setFrozenRows(1); sh.setRightToLeft(true);
  }
  return sh;
}
function pkgPrices() {
  var s = settings();
  return { '10': Number(s.pkg10_price || 180), '20': Number(s.pkg20_price || 350) };
}
function pkgFind(code) {
  code = String(code || '').trim().toUpperCase();
  if (!code) return null;
  var sh = pkgSheet(), v = sh.getDataRange().getValues();
  for (var i = 1; i < v.length; i++) if (String(v[i][0]) === code) return { sh: sh, row: i + 1, v: v[i] };
  return null;
}
function pkgSet(r, f) { Object.keys(f).forEach(function (k) { var c = PKG_COLS.indexOf(k); r.sh.getRange(r.row, c + 1).setValue(f[k]); r.v[c] = f[k]; }); }
function pkgLeft(r) { return Number(r.v[5]) - Number(r.v[7] || 0); }

function pkgBuy(b) {
  var size = String(b.size) === '20' ? '20' : '10', price = pkgPrices()[size];
  if (!/^\S+@\S+\.\S+$/.test(b.email || '')) throw new Error('כתובת מייל לא תקינה');
  var abc = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789', code = 'NP';
  for (var i = 0; i < 6; i++) code += abc.charAt(Math.floor(Math.random() * abc.length));
  var token = Utilities.getUuid().replace(/-/g, '');
  pkgSheet().appendRow([code, new Date(), clean(b.name, 80), clean(b.email, 120), clean(b.phone, 30), Number(size), price, 0, false, '', token, '']);
  var s = settings();
  return { ok: true, ref: code.slice(-4), token: token, price: price, size: Number(size),
    pay: { bit: s.bit_link, paybox: s.paybox_link, phone: s.phone_for_payment } };
}

function pkgClaim(b) { // customer says they paid; the owner gets a one-click link that activates the code
  var sh = pkgSheet(), v = sh.getDataRange().getValues(), r = null;
  for (var i = 1; i < v.length; i++) if (String(v[i][10]) === String(b.token || 'x')) r = { sh: sh, row: i + 1, v: v[i] };
  if (!r) throw new Error('החבילה לא נמצאה');
  if (!r.v[9]) {
    pkgSet(r, { paidClaim: clean(b.method, 20) + ' ' + Utilities.formatDate(new Date(), 'Asia/Jerusalem', 'dd/MM HH:mm') });
    var s = settings();
    var link = ScriptApp.getService().getUrl() + '?action=owner_pkg&code=' + r.v[0] + '&k=' + prop('OWNER_KEY');
    MailApp.sendEmail({ to: s.owner_email, subject: '💰 ' + r.v[2] + ' אומר ששילם ' + r.v[6] + ' ₪ על חבילת ' + r.v[5] + ' סרטונים',
      htmlBody: 'חבילה ' + r.v[0] + ' – ' + r.v[2] + ' (' + r.v[4] + ').<br>בדוק בביט/פייבוקס שהכסף הגיע, ואז לחץ:<br><br>' +
        '<a href="' + link + '" style="font-size:20px;background:#1f8a4c;color:#fff;padding:12px 22px;border-radius:10px;text-decoration:none">✅ התשלום הגיע – שלח לו את הקוד</a>' });
  }
  return { ok: true };
}

function ownerPkg(p) {
  if (p.k !== prop('OWNER_KEY')) return HtmlService.createHtmlOutput('אין הרשאה');
  var r = pkgFind(p.code);
  if (!r) return HtmlService.createHtmlOutput('חבילה לא נמצאה');
  if (!isTrue(r.v[8])) {
    pkgSet(r, { paid: true });
    var url = settings().site_url.replace(/\/?$/, '/') + 'order.html?pkg=' + r.v[0];
    MailApp.sendEmail({ to: r.v[3], name: 'נחמן הפקות', subject: '🎁 קוד החבילה שלך – ' + r.v[5] + ' סרטונים – נחמן הפקות',
      htmlBody: '<div dir="rtl" style="font-family:Arial;font-size:16px">שלום ' + r.v[2] + ',<br>תודה! החבילה שלך פעילה.<br><br>' +
        'הקוד שלך: <b style="font-size:24px;letter-spacing:2px">' + r.v[0] + '</b><br>הוא שווה ' + r.v[5] + ' סרטונים ערוכים.<br><br>' +
        'בכל הזמנה מקלידים את הקוד בדף ההזמנה, ולא צריך לשלם שוב:<br><a href="' + url + '">' + url + '</a><br><br>נחמן הפקות</div>' });
  }
  return HtmlService.createHtmlOutput('<div dir="rtl" style="font:22px sans-serif;padding:30px">✅ החבילה הופעלה. הקוד ' + r.v[0] + ' נשלח ל' + r.v[2] + '.</div>');
}

function pkgCheck(b) {
  var r = pkgFind(b.code);
  if (!r) throw new Error('הקוד לא נמצא');
  if (!isTrue(r.v[8])) throw new Error('הקוד עוד לא הופעל (מחכה לאישור התשלום)');
  return { ok: true, left: pkgLeft(r), size: Number(r.v[5]) };
}

function usePkg(code, orderId) {
  var lock = LockService.getScriptLock(); lock.waitLock(20000);
  try {
    var r = pkgFind(code);
    if (!r) throw new Error('קוד החבילה לא נמצא');
    if (!isTrue(r.v[8])) throw new Error('קוד החבילה עוד לא הופעל');
    if (pkgLeft(r) <= 0) throw new Error('נגמרו הסרטונים בחבילה הזו');
    pkgSet(r, { used: Number(r.v[7] || 0) + 1, orders: (r.v[11] ? r.v[11] + ',' : '') + orderId });
    return r.v[0];
  } finally { lock.releaseLock(); }
}
