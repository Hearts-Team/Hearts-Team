// Executed only in a fresh Aside REPL. request arrives on stdin, never on argv.
const topics = {
  deadline: ["마감", "deadline"],
  meeting: ["회의", "meeting"],
  booking: ["예약"],
  delivery: ["배송"],
  schedule: ["일정"],
};

async function selected() {
  const accounts = await googleAccounts.list();
  const matches = accounts.filter(a => a.accountId === request.uid);
  return matches.length === 1 && matches[0].email.toLowerCase() === request.email;
}

async function inbox() {
  await googleAccounts.print();
  if (!await selected()) return null;
  const {results, hasMore} = await gmail.search(request.uid,
    "in:inbox newer_than:7d {subject:배송 subject:마감 subject:일정 subject:회의 subject:meeting subject:예약 subject:deadline}");
  if (!Array.isArray(results) || typeof hasMore !== "boolean") return null;
  const now = Date.now();
  const day = 86400000;
  let count = 0, latest = null, recentUnread = null;
  for (const {subject, timestamp, isUnread} of results) {
    const at = timestamp.getTime();
    if (!Number.isSafeInteger(at) || typeof subject !== "string" || typeof isUnread !== "boolean") return null;
    if (at > now || at < now - 7 * day) continue;
    const text = subject.toLowerCase();
    const kind = Object.keys(topics).find(k => topics[k].some(word => text.includes(word)));
    if (!kind) continue;
    count++;
    const entry = {at, kind, unread: isUnread};
    if (!latest || at > latest.at) latest = entry;
    if (isUnread && kind !== "schedule" && at >= now - day && (!recentUnread || at > recentUnread.at)) {
      recentUnread = entry;
    }
  }
  return {count, more: hasMore, example: recentUnread || latest};
}

// This function runs inside the Calendar page. No titles, IDs or account labels leave it.
function agendaPage({uid, email, topics}) {
  if (location.origin !== "https://calendar.google.com" ||
      location.pathname !== `/calendar/u/${uid}/r/agenda`) return null;
  const labels = [...document.querySelectorAll("[role=banner] a[role=button][aria-label]")]
    .map(a => a.getAttribute("aria-label")).filter(label => /^Google (Account|계정)[:\s]/i.test(label));
  if (labels.length !== 1) return null;
  // Google appends a localized hint after the address on its own line. The older
  // one-line label must end at the address. Neither name nor hint may contain '@'.
  const account = labels[0].match(/^[^@\r\n]*(\r?\n[^\S\r\n]*)?\(([^()@\s]+@[^()@\s]+)\)([^@]*)$/);
  if (!account || account[2].toLowerCase() !== email || (!account[1] && account[3].trim())) return null;

  const now = new Date();
  if (now.getTimezoneOffset() !== -540) return null;
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const end = today + 3 * 86400000;
  const groups = document.querySelectorAll("[role=main] [role=grid] [role=rowgroup][data-datekey]");
  const seen = new Set();
  let validAgenda = false, timed = null, allDay = null;
  for (const group of groups) {
    const key = Number(group.getAttribute("data-datekey"));
    if (!Number.isSafeInteger(key) || key < 0) return null;
    const year = 1970 + Math.floor(key / 512), month = (key % 512) >> 5, day = key % 32;
    const date = new Date(year, month - 1, day);
    if (date.getFullYear() !== year || date.getMonth() !== month - 1 || date.getDate() !== day) return null;
    if (date < today) continue;
    // Confirm the encoding against Calendar's independent visible day and month heading.
    const [number, caption] = group.innerText.trim().split("\n", 2);
    const words = caption?.toLowerCase().match(/[a-z]+/g) || [];
    const matches = part => ["short", "long"].some(style =>
      words.includes(date.toLocaleString("en-US", {[part]: style}).toLowerCase()));
    if (Number(number) !== day || !matches("month") || !matches("weekday")) return null;
    validAgenda = true;
    if (date >= end) break;
    const chips = group.querySelectorAll("[role=row] [data-eventid][data-eventchip]");
    if (!chips.length) return null;
    for (const chip of chips) {
      const id = chip.getAttribute("data-eventid");
      if (!id) return null;
      if (seen.has(id)) continue;
      const [time, title] = chip.innerText.trim().split("\n", 2);
      if (!title) return null;
      const all_day = /^all day$/i.test(time);
      let at = date.getTime();
      if (!all_day) {
        const match = time.match(/^(1[0-2]|[1-9])(?::([0-5]\d))?\s*(am|pm)$/i);
        if (!match) return null;
        const hour = Number(match[1]) % 12 + (match[3].toLowerCase() === "pm" ? 12 : 0);
        at += (hour * 60 + Number(match[2] || 0)) * 60000;
        if (at < now.getTime()) continue;
      }
      seen.add(id);
      const text = title.toLowerCase();
      const kind = Object.keys(topics).find(k => topics[k].some(word => text.includes(word))) || "schedule";
      const event = {at, kind, all_day};
      if (!all_day && (!timed || at < timed.at)) timed = event;
      if (all_day && (!allDay || (kind === "deadline" && allDay.kind !== "deadline"))) allDay = event;
    }
  }
  if (!validAgenda) return null;
  const imminent = timed && timed.at - now.getTime() <= 86400000;
  const example = !imminent && allDay?.kind === "deadline" ? allDay : timed || allDay;
  return {count: seen.size, example};
}

async function agenda() {
  const url = `https://calendar.google.com/calendar/u/${request.uid}/r/agenda`;
  const page = await openTab(url);
  if (await page.evaluate(() => location.origin + location.pathname) !== url) return null;
  const controls = await snapshot(page, {interactive: true});
  if (!JSON.stringify(controls).toLowerCase().includes(request.email)) return null;
  return page.evaluate(agendaPage, {uid: request.uid, email: request.email, topics});
}

let result = null;
try {
  if (await selected()) {
    const data = request.source === "Gmail" ? await inbox() : await agenda();
    if (await selected()) result = data;
  }
} catch {
  // Logged out, incompatible source or unavailable adapter. Never echo its exception.
}
console.log(request.marker + JSON.stringify(result));
