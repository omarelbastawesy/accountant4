/* أدوات مشتركة */
'use strict';

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[c]));
}

function fmt(n) {
  return Number(n || 0).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

function fmtDate(iso) {
  if (!iso) return '';
  const [y, m, d] = String(iso).slice(0, 10).split('-');
  return d ? `${d}/${m}/${y}` : iso;
}

async function api(url, opts = {}) {
  const res = await fetch(url, {
    headers: { 'Content-Type': 'application/json' },
    ...opts,
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  const data = await res.json().catch(() => ({}));
  if (res.status === 401) { location.href = '/login'; throw new Error(data.error || 'انتهت الجلسة'); }
  if (!res.ok) throw new Error(data.error || 'حدث خطأ غير متوقع');
  return data;
}

function toast(msg, type = 'ok') {
  let box = $('#toasts');
  if (!box) { box = document.createElement('div'); box.id = 'toasts'; document.body.appendChild(box); }
  const t = document.createElement('div');
  t.className = `toast ${type}`;
  t.innerHTML = `<span class="ticon">${type === 'ok' ? '✔' : '✖'}</span><span>${esc(msg)}</span>`;
  box.appendChild(t);
  setTimeout(() => { t.style.opacity = '0'; t.style.transition = 'opacity .4s'; setTimeout(() => t.remove(), 400); }, 4200);
}

function openModal(id) { $('#' + id).classList.add('open'); }
function closeModal(id) { $('#' + id).classList.remove('open'); }

document.addEventListener('click', e => {
  const ov = e.target.closest('.modal-overlay');
  if (ov && e.target === ov) ov.classList.remove('open');
  if (e.target.closest('[data-close-modal]')) e.target.closest('.modal-overlay').classList.remove('open');
});

document.addEventListener('keydown', e => {
  if (e.key === 'Escape') $$('.modal-overlay.open').forEach(m => m.classList.remove('open'));
});

async function confirmDlg(msg) {
  return window.confirm(msg);
}


// تحويل حساب فرعي ⇄ مجمّع (مع رسالة تأكيد لو التحويل هينقل بيانات). يرجع false لو المستخدم ألغى.
async function convertAccount(id, to) {
  const call = async (confirm) => {
    const res = await fetch(`/api/accounts/${id}/convert`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ to, confirm }),
    });
    return { res, d: await res.json().catch(() => ({})) };
  };
  let { res, d } = await call(false);
  if (res.status === 409 && d.needs_confirm) {
    if (!await confirmDlg(d.message)) return false;
    ({ res, d } = await call(true));
  }
  if (!res.ok) throw new Error(d.error || 'حدث خطأ غير متوقع');
  return d;
}

/* تنبيه الأرصدة الافتتاحية غير الموزعة عند عرض تقرير لفرع واحد */
function unallocNote(un, region) {
  if (!region || !un || !un.accounts) return '';
  return `<div class="alert warn" style="font-size:12.5px;margin:12px 18px">⚠️ يوجد <b>${un.accounts}</b> حساب برصيد افتتاحي <b>غير موزع على الفروع</b> (صافي ${fmt(un.net)}) — لا يظهر في تقرير «${esc(region)}». وزّعه من <a href="/accounts" style="color:var(--gold)">دليل الحسابات</a>.</div>`;
}

