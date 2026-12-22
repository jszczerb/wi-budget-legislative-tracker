/**
 * The King Street Desk — Zero-Server Gmail -> GitHub repository_dispatch Trigger
 *
 * Polls unread Gmail threads under LABEL_NAME every 5 minutes. When one or more
 * GovDelivery / wi.gov press-release emails arrive, sends ONE batched dispatch
 * event ("ksd_breaking_news") to GitHub Actions, then marks threads read ONLY
 * if GitHub returns HTTP 204 so transient failures retry cleanly.
 *
 * Token storage: Add GITHUB_TOKEN in Apps Script -> Project Settings -> Script Properties.
 * Never hardcode your token in this file.
 */
const GMAIL_LABEL = 'KSD/Breaking';
const GITHUB_OWNER = 'jszczerb';
const GITHUB_REPO = 'wi-budget-legislative-tracker';
const DISPATCH_EVENT = 'ksd_breaking_news';
const MAX_THREADS_PER_RUN = 15;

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
    const body = (msg.getPlainBody() || '') + ' ' + (msg.getBody() || '');
    const urlMatch = body.match(/https?:\/\/[^\s"'<>]*(?:govdelivery\.com|\.wi\.gov|wisconsin\.gov)[^\s"'<>]*/i);
    return {
      subject: msg.getSubject() || '(no subject)',
      sender: msg.getFrom() || '',
      date: msg.getDate().toISOString(),
      snippet: (msg.getPlainBody() || '').replace(/\s+/g, ' ').trim().slice(0, 240),
      url: urlMatch ? urlMatch[0] : ''
    };
  });

  // Batch into a single repository_dispatch per poll run so bursts do not spam Actions
  const primary = items[0];
  const payload = {
    subject: primary.subject,
    sender: primary.sender,
    date: primary.date,
    url: primary.url,
    snippet: primary.snippet,
    count: items.length,
    batch: items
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
