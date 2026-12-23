/**
 * SWAROOP SINGH BHATI — Auto Google Sheet Bridge for Vercel Telegram Bot
 *
 * SETUP (2 Minutes):
 * 1. Open https://script.google.com -> New project -> paste this entire file.
 * 2. Set SECRET_TOKEN below to a random secret password (same as SHEETS_WEBHOOK_SECRET on Vercel).
 * 3. Click Deploy -> New deployment -> Type: Web app
 *    - Execute as: Me
 *    - Who has access: Anyone
 * 4. Authorize permissions -> copy the Web App URL -> paste into GOOGLE_SHEET_WEBHOOK_URL on Vercel.
 *
 * On first call (or first Telegram quotation), this script automatically creates
 * "Swaroop Singh Bhati - Liquor Quotations" in your Google Drive with 2 tabs:
 *   - Orders_Summary
 *   - Order_Items
 */

const SECRET_TOKEN = 'CHANGE_THIS_TO_A_RANDOM_SECRET';
const SPREADSHEET_TITLE = 'Swaroop Singh Bhati - Liquor Quotations';

function doPost(e) {
  try {
    const body = JSON.parse((e && e.postData && e.postData.contents) || '{}');
    if (SECRET_TOKEN !== 'CHANGE_THIS_TO_A_RANDOM_SECRET' && body.secret !== SECRET_TOKEN) {
      return jsonOut_({ ok: false, error: 'Unauthorized secret' });
    }

    const ensured = ensureSpreadsheet_();
    const ss = ensured.ss;

    if (body.action === 'init') {
      return jsonOut_({
        ok: true,
        sheet_id: ss.getId(),
        sheet_url: ss.getUrl(),
        created_now: ensured.created_now
      });
    }

    if (body.action === 'append_order') {
      const order = body.order || {};
      const tz = Session.getScriptTimeZone() || 'Asia/Kolkata';
      const ts = Utilities.formatDate(new Date(), tz, 'dd-MMM-yyyy HH:mm:ss');

      const summarySheet = ss.getSheetByName('Orders_Summary');
      const itemsSheet = ss.getSheetByName('Order_Items');
      ensureSummaryCols_(summarySheet);

      appendSingleOrder_(summarySheet, itemsSheet, body.order || {}, ts);

      return jsonOut_({
        ok: true,
        sheet_id: ss.getId(),
        sheet_url: ss.getUrl(),
        created_now: ensured.created_now
      });
    }

    if (body.action === 'batch_append_orders') {
      const tz = Session.getScriptTimeZone() || 'Asia/Kolkata';
      const ts = Utilities.formatDate(new Date(), tz, 'dd-MMM-yyyy HH:mm:ss');
      const summarySheet = ss.getSheetByName('Orders_Summary');
      const itemsSheet = ss.getSheetByName('Order_Items');
      ensureSummaryCols_(summarySheet);

      const orders = body.orders || [];
      orders.forEach(ord => appendSingleOrder_(summarySheet, itemsSheet, ord || {}, ts));

      return jsonOut_({
        ok: true,
        count: orders.length,
        sheet_id: ss.getId(),
        sheet_url: ss.getUrl(),
        created_now: ensured.created_now
      });
    }

    if (body.action === 'find_order' || body.action === 'find_orders') {
      const q = String(body.query || '').toLowerCase().trim().replace(/\s+/g, ' ');
      if (!q) return jsonOut_({ ok: true, found: false, orders: [] });
      const wantTitle = String(body.doc_title || '').toUpperCase().trim();
      const limit = Math.max(1, Math.min(20, Number(body.limit || (body.action === 'find_orders' ? 8 : 1))));

      const summarySheet = ss.getSheetByName('Orders_Summary');
      const itemsSheet = ss.getSheetByName('Order_Items');
      const sumVals = summarySheet.getDataRange().getValues();
      const itemVals = itemsSheet.getDataRange().getValues();

      const qClean = q.replace(/[^a-z0-9\s]+/g, ' ').replace(/\s+/g, ' ').trim();
      const qTokens = qClean.split(' ').filter(t => t.length >= 2 && !['mr', 'mrs', 'ms', 'shri', 'dr', 'ltd', 'pvt', 'private', 'limited'].includes(t));

      const exactRows = [];
      const partialRows = [];
      for (let r = sumVals.length - 1; r >= 1; r--) {
        const row = sumVals[r];
        const rTitle = String(row[1] || 'QUOTATION').toUpperCase().trim();
        if (wantTitle && rTitle !== wantTitle) continue;
        const client = String(row[3] || '').toLowerCase().trim().replace(/\s+/g, ' ');
        const clientClean = client.replace(/[^a-z0-9\s]+/g, ' ').replace(/\s+/g, ' ').trim();
        const docNo = String(row[2] || '').toLowerCase().trim();
        if (q === client || q === docNo || (qClean && qClean === clientClean)) {
          exactRows.push(row);
        } else {
          const directSub = (q.length >= 3 && (client.includes(q) || q.includes(client) || (qClean && clientClean.includes(qClean))));
          const tokenHit = qTokens.length > 0 && qTokens.every(t => clientClean.includes(t));
          if (directSub || tokenHit) partialRows.push(row);
        }
      }

      const matchedRows = exactRows.concat(partialRows).slice(0, limit);
      if (matchedRows.length === 0) return jsonOut_({ ok: true, found: false, orders: [] });

      const results = matchedRows.map(matched => buildOrderObj_(matched, itemVals));
      return jsonOut_({
        ok: true,
        found: true,
        order: results[0],
        orders: results
      });
    }

    if (body.action === 'sync_pricelist') {
      const items = body.items || [];
      let plSheet = ss.getSheetByName('RSBCL_Pricelist');
      if (!plSheet) {
        plSheet = ss.insertSheet('RSBCL_Pricelist');
      } else {
        plSheet.clear();
      }
      const headers = ['Sr No', 'Type', 'Brand Name', 'Display Name', 'Company', 'Pack (ML)', 'Pack Label', 'MRP'];
      styleHeader_(plSheet, headers);
      if (items.length > 0) {
        const rows = items.map(it => [
          it.srn || '',
          it.type || '',
          it.brand_name || '',
          it.display_name || '',
          it.company_name || '',
          Number(it.pack_size || 0),
          it.pack_label || '',
          Number(it.mrp || 0)
        ]);
        plSheet.getRange(2, 1, rows.length, headers.length).setValues(rows);
        plSheet.getRange(2, 8, rows.length, 1).setNumberFormat('₹#,##0.00');
      }
      return jsonOut_({ ok: true, count: items.length, sheet_url: ss.getUrl() });
    }

    return jsonOut_({ ok: false, error: 'Unknown action' });
  } catch (err) {
    return jsonOut_({ ok: false, error: String(err) });
  }
}

function ensureSpreadsheet_() {
  const props = PropertiesService.getScriptProperties();
  const savedId = props.getProperty('SHEET_ID');
  if (savedId) {
    try {
      const existing = SpreadsheetApp.openById(savedId);
      return { ss: existing, created_now: false };
    } catch (e) {
      // Recreate if deleted from Drive
    }
  }

  const ss = SpreadsheetApp.create(SPREADSHEET_TITLE);
  props.setProperty('SHEET_ID', ss.getId());

  const summarySheet = ss.getSheets()[0];
  summarySheet.setName('Orders_Summary');
  const sumHeaders = [
    'Timestamp', 'Doc Type', 'Quotation / Invoice No', 'Billed To',
    'Event Name', 'Event Venue', 'Event Date', 'Products Ordered',
    'Total Qty', 'Gross Amount', 'Discount', 'Transportation',
    'Marketing Cost', 'Net Total', 'Created By', 'Ref Quotation No', 'Status'
  ];
  styleHeader_(summarySheet, sumHeaders);
  summarySheet.setColumnWidth(4, 210);
  summarySheet.setColumnWidth(8, 340);

  const itemsSheet = ss.insertSheet('Order_Items');
  const itemHeaders = [
    'Timestamp', 'Quotation / Invoice No', 'Billed To', 'Event Date',
    'Sr No', 'Product Name', 'Pack Size', 'Quantity', 'Rate (MRP)', 'Line Amount'
  ];
  styleHeader_(itemsSheet, itemHeaders);
  itemsSheet.setColumnWidth(6, 260);

  return { ss: ss, created_now: true };
}

function ensureSummaryCols_(summarySheet) {
  if (!summarySheet) return;
  const lastCol = summarySheet.getLastColumn();
  if (lastCol < 16) {
    summarySheet.getRange(1, 16).setValue('Ref Quotation No');
  }
  if (lastCol < 17) {
    summarySheet.getRange(1, 17).setValue('Status');
  }
}

function appendSingleOrder_(summarySheet, itemsSheet, order, ts) {
  const items = order.items || [];
  const productsSummary = items
    .map((it, i) => `${i + 1}. ${it.display_name} (${it.pack_label}) x ${it.quantity} @ ₹${it.mrp}`)
    .join('\n');
  const totalQty = items.reduce((acc, it) => acc + Number(it.quantity || 0), 0);
  const docTitle = String(order.doc_title || 'QUOTATION').toUpperCase();
  const srcQtn = String(order.source_qtn_no || '');
  const status = String(order.status || (docTitle === 'INVOICE' ? 'INVOICED' : 'QUOTED'));

  summarySheet.appendRow([
    ts,
    docTitle,
    order.doc_no || '',
    order.billed_to || '',
    order.event_name || '',
    order.event_venue || '',
    order.event_date || '',
    productsSummary,
    totalQty,
    Number(order.gross_amount || 0),
    Number(order.discount || 0),
    Number(order.transportation || 0),
    Number(order.marketing_cost || 0),
    Number(order.total_amount || 0),
    order.created_by || '',
    srcQtn,
    status
  ]);

  const lastRow = summarySheet.getLastRow();
  summarySheet.getRange(lastRow, 10, 1, 5).setNumberFormat('₹#,##0.00');
  summarySheet.getRange(lastRow, 8).setWrap(true);

  if (docTitle === 'INVOICE' && srcQtn) {
    const vals = summarySheet.getDataRange().getValues();
    for (let r = vals.length - 2; r >= 1; r--) {
      if (String(vals[r][2] || '') === srcQtn && String(vals[r][1] || '').toUpperCase() === 'QUOTATION') {
        summarySheet.getRange(r + 1, 17).setValue(`INVOICED (${order.doc_no || ''})`);
        break;
      }
    }
  }

  items.forEach((it, idx) => {
    const qty = Number(it.quantity || 0);
    const rate = Number(it.mrp || 0);
    itemsSheet.appendRow([
      ts,
      order.doc_no || '',
      order.billed_to || '',
      order.event_date || '',
      idx + 1,
      it.display_name || '',
      it.pack_label || '',
      qty,
      rate,
      qty * rate
    ]);
    const ir = itemsSheet.getLastRow();
    itemsSheet.getRange(ir, 9, 1, 2).setNumberFormat('₹#,##0.00');
  });
}

function buildOrderObj_(matched, itemVals) {
  const targetDoc = String(matched[2] || '');
  const items = [];
  for (let r = 1; r < itemVals.length; r++) {
    const ir = itemVals[r];
    if (String(ir[1] || '') === targetDoc) {
      const packLbl = String(ir[6] || '');
      const packDigits = parseInt(packLbl.replace(/\D/g, ''), 10) || 0;
      items.push({
        display_name: String(ir[5] || ''),
        pack_label: packLbl,
        pack_size: packDigits,
        quantity: Number(ir[7] || 1),
        mrp: Number(ir[8] || 0)
      });
    }
  }
  return {
    saved_at: String(matched[0] || ''),
    doc_title: String(matched[1] || 'QUOTATION'),
    doc_no: targetDoc,
    billed_to: String(matched[3] || ''),
    event_name: String(matched[4] || ''),
    event_venue: String(matched[5] || ''),
    event_date: String(matched[6] || ''),
    discount: Number(matched[10] || 0),
    discount_percent: 0,
    transportation: Number(matched[11] || 0),
    marketing_cost: Number(matched[12] || 0),
    source_qtn_no: String(matched[15] || ''),
    status: String(matched[16] || ''),
    items: items
  };
}

function styleHeader_(sheet, headers) {
  sheet.appendRow(headers);
  const rng = sheet.getRange(1, 1, 1, headers.length);
  rng.setBackground('#111111');
  rng.setFontColor('#FFFFFF');
  rng.setFontWeight('bold');
  rng.setHorizontalAlignment('center');
  sheet.setFrozenRows(1);
}

function jsonOut_(obj) {
  return ContentService
    .createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON);
}
