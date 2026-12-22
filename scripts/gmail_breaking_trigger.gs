/**
 * The King Street Desk — Zero-Server Gmail -> GitHub repository_dispatch Trigger (v7.9.16)
 *
 * Polls unread Gmail threads under LABEL_NAME every 5 minutes. When one or more
 * GovDelivery / wi.gov / forwarded news emails arrive, sends ONE batched dispatch
 * event ("ksd_breaking_news") to GitHub Actions, then marks threads read ONLY
 * if GitHub returns HTTP 204 so transient failures retry cleanly.
 *
 * Privacy: Strips email signature blocks starting at "\n-- " / "\n--" BEFORE sending
 * to GitHub so personal signatures and phone numbers are never forwarded.
 *
 * Token storage: Add GITHUB_TOKEN in Apps Script -> Project Settings -> Script Properties.
 * Never hardcode your token in this file.
 */
const GMAIL_LABEL = 'KSD/Breaking';
const GITHUB_OWNER = 'jszczerb';
const GITHUB_REPO = 'wi-budget-legislative-tracker';
const DISPATCH_EVENT = 'ksd_breaking_news';
const MAX_THREADS_PER_RUN = 15;
const MAX_BODY_CHARS = 6000;

function cleanPlainBody_(raw) {
  if (!raw) return '';
  let text = String(raw).replace(/\r\n/g, '\n').replace(/\r/g, '\n');
  // Strip everything from standard RFC/Gmail signature delimiter ("-- " or "--") onward
  const sigMatch = text.match(/\n--[ \t]*(?:\n|$)/);
  if (sigMatch && typeof sigMatch.index === 'number') {
    text = text.slice(0, sigMatch.index);
  }
  // Normalize horizontal whitespace while preserving line breaks (so line 1 stays the headline)
  text = text
    .split('\n')
    .map(line => line.replace(/[ \t\f\v]+/g, ' ').trim())
    .join('\n')
    .replace(/\n{3,}/g, '\n\n')
    .trim();
  return text.slice(0, MAX_BODY_CHARS);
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

  // 2) Recent .wi.gov / wisconsin.gov press release URLs (avoid obvious old YYMMDD/MMDDYY slugs like 040919-)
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
  const threads = GmailApp.search(query, 0, MAX_THREADS_PER_RUN);
  if (!threads.length) {
    Logger.log('No unread threads under ' + GMAIL_LABEL);
    return;
  }

  const items = threads.map(thread => {
    const msgs = thread.getMessages();
    const msg = msgs[msgs.length - 1];
    const plain = msg.getPlainBody() || '';
    const html = msg.getBody() || '';
    const cleanedBody = cleanPlainBody_(plain);
    const bestUrl = pickBestUrl_(plain + ' ' + html);
    return {
      subject: msg.getSubject() || '(no subject)',
      sender: msg.getFrom() || '',
      date: msg.getDate().toISOString(),
      snippet: cleanedBody.replace(/\s+/g, ' ').trim().slice(0, 240),
      url: bestUrl,
      body: cleanedBody
    };
  });

  // Batch into a single repository_dispatch per poll run so bursts do not spam Actions.
  // Keep body on the primary item only (capped at 6000 chars) to stay well under GitHub's 64 KB limit.
  const primary = items[0];
  const payload = {
    subject: primary.subject,
    sender: primary.sender,
    date: primary.date,
    url: primary.url,
    snippet: primary.snippet,
    body: primary.body,
    count: items.length,
    batch: items.map(it => ({
      subject: it.subject,
      sender: it.sender,
      date: it.date,
      url: it.url,
      snippet: it.snippet
    }))
  };

  const ok = postDispatch_(token, payload);
  if (ok) {
    threads.forEach(t => t.markRead());
    Logger.log(`Dispatched ${items.length} breaking item(s) and marked threads read.`);
  } else {
    Logger.log('Dispatch did not return HTTP 204; leaving threads unread for retry.');
  }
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
