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
