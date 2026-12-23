/**
 * The King Street Desk — Zero-Server Gmail -> GitHub repository_dispatch Trigger (v7.9.17)
 *
 * Polls unread Gmail threads under LABEL_NAME every 5 minutes. Sends ONE
 * repository_dispatch ("ksd_breaking_news") PER unread email (up to
 * MAX_DISPATCHES_PER_RUN per poll) so every email carries its own cleaned body
 * (up to 12,000 chars) and no queued email is ever skipped. Marks each thread
 * read individually ONLY when its own dispatch returns HTTP 204.
 *
 * Privacy: Strips email signature blocks starting at "\n-- " / "\n--" AND strips
 * inline "<https://...>" link bloat & WisPolitics breadcrumb lines BEFORE sending.
 *
 * Token storage: Add GITHUB_TOKEN in Apps Script -> Project Settings -> Script Properties.
 * Never hardcode your token in this file.
 */
const GMAIL_LABEL = 'KSD/Breaking';
const GITHUB_OWNER = 'jszczerb';
const GITHUB_REPO = 'wi-budget-legislative-tracker';
const DISPATCH_EVENT = 'ksd_breaking_news';
const MAX_DISPATCHES_PER_RUN = 5;
const MAX_BODY_CHARS = 12000;

function cleanPlainBody_(raw) {
  if (!raw) return '';
  let text = String(raw).replace(/\r\n/g, '\n').replace(/\r/g, '\n');
  // Strip everything from standard RFC/Gmail signature delimiter ("-- " or "--") onward
  const sigMatch = text.match(/\n--[ \t]*(?:\n|$)/);
  if (sigMatch && typeof sigMatch.index === 'number') {
    text = text.slice(0, sigMatch.index);
  }
  // Strip inline <https://...> / <http://...> link bloat (e.g., WisPolitics pasted emails)
  text = text.replace(/<https?:\/\/[^\s>]+>/gi, '');
  // Normalize whitespace per line & drop WisPolitics/menu breadcrumb lines
  const lines = text
    .split('\n')
    .map(line => line.replace(/[ \t\f\v]+/g, ' ').trim())
    .filter(line => {
      if (!line) return true;
      if (/^home\s*[»>/]\s*press\s+releases?/i.test(line)) return false;
      if (/^press\s+releases?$/i.test(line)) return false;
      return true;
    });
  return lines.join('\n').replace(/\n{3,}/g, '\n\n').trim().slice(0, MAX_BODY_CHARS);
}

function pickBestUrl_(rawText) {
  if (!rawText) return '';
  const allMatches = String(rawText).match(/https?:\/\/[^\s"'<>\)\]]+/gi) || [];
  const cleaned = allMatches
    .map(u => u.replace(/[.,;:!?\)]+$/, ''))
    .filter(u => !/\/subscriber\//i.test(u) && !/subscriber\/new/i.test(u) && !/unsubscribe/i.test(u));

  // 1) Official GovDelivery bulletin URLs always win
  const govDelivery = cleaned.find(u => /^https?:\/\/content\.govdelivery\.com\/accounts\/[^\s/]+\/bulletins\//i.test(u));
  if (govDelivery) return govDelivery;

  // 2) Recent .wi.gov / wisconsin.gov press release URLs (avoid obvious old MMDDYY slugs like 040919-)
  const wiPress = cleaned.find(u =>
    /(?:\.wi\.gov|wisconsin\.gov)/i.test(u) &&
    /press[-_]?release|newsroom|news|announcement/i.test(u) &&
    !/\/(?:0[1-9]|1[0-2])(?:0[1-9]|[12][0-9]|3[01])(?:1[0-9]|2[0-3])[-_]/i.test(u)
  );
  if (wiPress) return wiPress;

  // 3) Any other valid .wi.gov / wisconsin.gov / content.govdelivery.com link
  const anyGov = cleaned.find(u =>
    /(?:content\.govdelivery\.com|\.wi\.gov|wisconsin\.gov)/i.test(u)
  );
  return anyGov || '';
}

function checkBreakingEmails() {
  const token = PropertiesService.getScriptProperties().getProperty('GITHUB_TOKEN');
  if (!token) {
    throw new Error('Missing GITHUB_TOKEN in Script Properties.');
  }

  const query = `label:${GMAIL_LABEL} is:unread`;
  const threads = GmailApp.search(query, 0, MAX_DISPATCHES_PER_RUN);
  if (!threads.length) {
    Logger.log('No unread threads under ' + GMAIL_LABEL);
    return;
  }

  let sentCount = 0;
  threads.forEach((thread, idx) => {
    const msgs = thread.getMessages();
    const msg = msgs[msgs.length - 1];
    const plain = msg.getPlainBody() || '';
    const html = msg.getBody() || '';
    const cleanedBody = cleanPlainBody_(plain);
    const bestUrl = pickBestUrl_(plain + ' ' + html);
    const payload = {
      subject: msg.getSubject() || '(no subject)',
      sender: msg.getFrom() || '',
      date: msg.getDate().toISOString(),
      snippet: cleanedBody.replace(/\s+/g, ' ').trim().slice(0, 240),
      url: bestUrl,
      body: cleanedBody,
      count: 1
    };

    const ok = postDispatch_(token, payload);
    if (ok) {
      thread.markRead();
      sentCount += 1;
      Logger.log(`[${idx + 1}/${threads.length}] Dispatched "${payload.subject}" and marked thread read.`);
    } else {
      Logger.log(`[${idx + 1}/${threads.length}] Dispatch failed for "${payload.subject}"; leaving thread unread for retry.`);
    }
    if (idx < threads.length - 1) {
      Utilities.sleep(1000);
    }
  });

  Logger.log(`Completed poll: ${sentCount}/${threads.length} thread(s) dispatched.`);
}

function postDispatch_(token, clientPayload) {
  const endpoint = `https://api.github.com/repos/${GITHUB_OWNER}/${GITHUB_REPO}/dispatches`;
  const res = UrlFetchApp.fetch(endpoint, {
    method: 'post',
    contentType: 'application/json',
    muteHttpExceptions: true,
    headers: {
      Authorization: 'Bearer ' + token,
      Accept: 'application/vnd.github+json',
      'X-GitHub-Api-Version': '2022-11-28'
    },
    payload: JSON.stringify({
      event_type: DISPATCH_EVENT,
      client_payload: clientPayload
    })
  });
  const code = res.getResponseCode();
  Logger.log('GitHub dispatch HTTP ' + code + ' ' + (res.getContentText() || '').slice(0, 200));
  return code === 204;
}

function testDispatch() {
  const token = PropertiesService.getScriptProperties().getProperty('GITHUB_TOKEN');
  if (!token) throw new Error('Missing GITHUB_TOKEN in Script Properties.');
  const ok = postDispatch_(token, {
    subject: 'TEST PING from Apps Script (The King Street Desk)',
    sender: 'test@local',
    date: new Date().toISOString(),
    url: 'https://content.govdelivery.com/accounts/WIGOV/feed.rss',
    snippet: 'Verifying Gmail -> GitHub repository_dispatch webhook.',
    body: '',
    count: 1
  });
  Logger.log('testDispatch result: ' + (ok ? 'SUCCESS (HTTP 204)' : 'FAILED'));
}

function setupTrigger() {
  ScriptApp.getProjectTriggers().forEach(t => {
    if (t.getHandlerFunction() === 'checkBreakingEmails') {
      ScriptApp.deleteTrigger(t);
    }
  });
  ScriptApp.newTrigger('checkBreakingEmails')
    .timeBased()
    .everyMinutes(5)
    .create();
  Logger.log('Created 5-minute trigger for checkBreakingEmails().');
}
