/* أدوات مشتركة لوحدة العملاء والموردين والمشاريع */
'use strict';

const PRJ = { meta: null };

async function prjMeta() {
  if (!PRJ.meta) PRJ.meta = await api('/api/projects/meta');
  return PRJ.meta;
}

function stLabel(kind, key) {
  const f = (PRJ.meta.statuses[kind] || []).find(s => s.key === key);
  return f ? f.label : key;
}
function stBadge(kind, key) {
  return `<span class="st st-${esc(key)}">${esc(stLabel(kind, key))}</span>`;
}
/* نسبة التقدم داخل مسار الحالات (الملغي/المرفوض = 0) */
function stProgress(kind, key) {
  const flow = PRJ.meta.statuses[kind].filter(s => !PRJ.meta.closed[kind].includes(s.key) || s.key === 'paid');
  const i = flow.findIndex(s => s.key === key);
  if (i < 0) return 0;
  return Math.round(((i + 1) / flow.length) * 100);
}
function money(n, cur) { return `${fmt(n)} <small style="color:var(--muted)">${esc(cur || PRJ.meta.base_currency)}</small>`; }

/* ---------- محرر الأصناف ---------- */
function deptOptions(sel) {
  return '<option value="">—</option>' + PRJ.meta.departments.map(d => `<option ${d === sel ? 'selected' : ''}>${esc(d)}</option>`).join('');
}

function addItemRow(boxId, it = {}) {
  const tb = $(`#${boxId} tbody`);
  const tr = document.createElement('tr');
  tr.dataset.id = it.id || '';
  tr.dataset.outsourced = it.outsourced ? 1 : 0;
  const lockPrice = $(`#${boxId}`).dataset.noprice === '1';
  tr.innerHTML = `
    <td style="width:130px"><select class="i-dep">${deptOptions(it.department)}</select></td>
    <td><input class="i-desc" type="text" placeholder="وصف الصنف" value="${esc(it.description || '')}">
        <input class="i-specs" type="text" placeholder="مواصفات (مقاس / خامة / ألوان ...)" style="margin-top:4px;font-size:12px" value="${esc(it.specs || '')}"></td>
    <td style="width:78px"><input class="i-unit" type="text" placeholder="الوحدة" value="${esc(it.unit || '')}"></td>
    <td class="num" style="width:96px"><input class="i-qty" type="number" step="any" min="0" value="${it.qty ?? 1}"></td>
    <td class="num" style="width:110px;${lockPrice ? 'display:none' : ''}"><input class="i-price" type="number" step="any" min="0" value="${it.unit_price ?? 0}"></td>
    <td class="rowtot" style="width:110px;${lockPrice ? 'display:none' : ''}">0.00</td>
    <td style="width:36px"><button type="button" class="line-del" title="حذف">✕</button></td>`;
  tb.appendChild(tr);
  tr.querySelector('.line-del').onclick = () => { tr.remove(); recalcItems(boxId); };
  tr.querySelectorAll('input').forEach(i => i.addEventListener('input', () => recalcItems(boxId)));
  recalcItems(boxId);
}

function buildItemsEditor(boxId, items, noPrice = false) {
  const box = $('#' + boxId);
  box.dataset.noprice = noPrice ? '1' : '0';
  box.innerHTML = `<table class="items-ed"><thead><tr>
      <th>القسم</th><th>الصنف / المواصفات</th><th>الوحدة</th><th>الكمية</th>
      ${noPrice ? '' : '<th>سعر الوحدة</th><th>الإجمالي</th>'}<th></th></tr></thead><tbody></tbody></table>
    <div style="padding:8px 4px"><button type="button" class="btn btn-dark btn-sm" id="${boxId}-add">➕ إضافة صنف</button>
    <span class="hint" id="${boxId}-sum" style="margin-right:14px"></span></div>`;
  $(`#${boxId}-add`).onclick = () => addItemRow(boxId);
  (items && items.length ? items : [{}]).forEach(it => addItemRow(boxId, it));
}

function readItems(boxId) {
  return $$(`#${boxId} tbody tr`).map(tr => ({
    id: tr.dataset.id ? Number(tr.dataset.id) : null,
    outsourced: Number(tr.dataset.outsourced || 0),
    department: tr.querySelector('.i-dep').value,
    description: tr.querySelector('.i-desc').value.trim(),
    specs: tr.querySelector('.i-specs').value.trim(),
    unit: tr.querySelector('.i-unit').value.trim(),
    qty: tr.querySelector('.i-qty').value,
    unit_price: tr.querySelector('.i-price').value || 0,
  })).filter(i => i.description);
}

function recalcItems(boxId) {
  let sum = 0;
  $$(`#${boxId} tbody tr`).forEach(tr => {
    const t = (parseFloat(tr.querySelector('.i-qty').value) || 0) * (parseFloat(tr.querySelector('.i-price').value) || 0);
    tr.querySelector('.rowtot').textContent = fmt(t);
    sum += t;
  });
  const s = $(`#${boxId}-sum`);
  if (s && $(`#${boxId}`).dataset.noprice !== '1') s.innerHTML = `إجمالي الأصناف: <b style="color:var(--gold)">${fmt(sum)}</b>`;
}

/* ---------- مودال إعدادات الأقسام والمستندات (للمدير) ---------- */
async function openPrjSettings() {
  const m = await prjMeta();
  $('#ps-deps').value = m.departments.join('\n');
  $('#ps-cur').value = m.base_currency;
  $('#ps-tax').value = m.default_tax_rate;
  $('#ps-addr').value = m.doc.company_address || '';
  $('#ps-phone').value = m.doc.company_phone || '';
  $('#ps-taxno').value = m.doc.company_tax_no || '';
  $('#ps-footer').value = m.doc.footer || '';
  openModal('prjSettingsModal');
}
async function savePrjSettings() {
  try {
    await api('/api/projects/settings', { method: 'POST', body: {
      departments: $('#ps-deps').value.split('\n').map(s => s.trim()).filter(Boolean),
      base_currency: $('#ps-cur').value, default_tax_rate: $('#ps-tax').value,
      company_address: $('#ps-addr').value, company_phone: $('#ps-phone').value,
      company_tax_no: $('#ps-taxno').value, footer: $('#ps-footer').value } });
    toast('تم حفظ الإعدادات'); PRJ.meta = null; closeModal('prjSettingsModal');
    setTimeout(() => location.reload(), 500);
  } catch (e) { toast(e.message, 'err'); }
}
