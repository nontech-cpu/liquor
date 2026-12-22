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

      const items = order.items || [];
      const productsSummary = items
        .map((it, i) => `${i + 1}. ${it.display_name} (${it.pack_label}) x ${it.quantity} @ ₹${it.mrp}`)
        .join('\n');
      const totalQty = items.reduce((acc, it) => acc + Number(it.quantity || 0), 0);

      summarySheet.appendRow([
        ts,
        order.doc_title || 'QUOTATION',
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
        order.created_by || ''
      ]);

      const lastRow = summarySheet.getLastRow();
      summarySheet.getRange(lastRow, 10, 1, 5).setNumberFormat('₹#,##0.00');
      summarySheet.getRange(lastRow, 8).setWrap(true);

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

      return jsonOut_({
        ok: true,
        sheet_id: ss.getId(),
        sheet_url: ss.getUrl(),
        created_now: ensured.created_now
      });
    }

    if (body.action === 'find_order') {
      const q = String(body.query || '').toLowerCase().trim().replace(/\s+/g, ' ');
      if (!q) return jsonOut_({ ok: true, found: false });

      const summarySheet = ss.getSheetByName('Orders_Summary');
      const itemsSheet = ss.getSheetByName('Order_Items');
      const sumVals = summarySheet.getDataRange().getValues();
      const itemVals = itemsSheet.getDataRange().getValues();

      const qTokens = q.replace(/\./g, ' ').split(' ').filter(t => t.length >= 3 && !['mr', 'mrs', 'ms', 'shri'].includes(t));
      let matched = null;
      let partialMatch = null;
      for (let r = sumVals.length - 1; r >= 1; r--) {
        const row = sumVals[r];
        const client = String(row[3] || '').toLowerCase().trim().replace(/\s+/g, ' ');
        const docNo = String(row[2] || '').toLowerCase().trim();
        if (q === client || q === docNo) {
          matched = row;
          break;
        }
        if (!partialMatch) {
          const directSub = (q.length >= 3 && (client.includes(q) || q.includes(client)));
          const tokenHit = qTokens.length > 0 && qTokens.every(t => client.replace(/\./g, ' ').includes(t));
          if (directSub || tokenHit) partialMatch = row;
        }
      }
      matched = matched || partialMatch;
      if (!matched) return jsonOut_({ ok: true, found: false });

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

      return jsonOut_({
        ok: true,
        found: true,
        order: {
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
          items: items
        }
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
    'Marketing Cost', 'Net Total', 'Created By'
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
