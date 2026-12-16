// The staff page: the requests waiting for approval, the audit log and the next visits. Events only
// say that something changed, and what is shown always comes from the server.

const $ = (id) => document.getElementById(id);
const [staff, status, requests, empty, log, visits] =
  ["staff", "status", "requests", "empty", "log", "visits"].map($);

const RETRY_MS = 2000;
const capitalize = (text) => text[0].toUpperCase() + text.slice(1);

// The server's times are local to the business and have no time zone, so they are shown as they are.
const format = (options) => {
  const formatter = new Intl.DateTimeFormat("en-US", options);
  return (time) => formatter.format(new Date(time));
};
const day = format({ weekday: "short", month: "short", day: "numeric" });
const hour = format({ hour: "numeric", minute: "2-digit" });
const moment = format({ month: "short", day: "numeric", hour: "numeric", minute: "2-digit", second: "2-digit" });

let latest = 0; // Only the answer to the last load is shown, whatever order they arrive in.

async function get(path) {
  const response = await fetch(path);
  if (!response.ok) throw new Error(`${path}: ${response.status}`);
  return response.json();
}

async function load() {
  const current = ++latest;
  const [pending, entries, agenda] = await Promise.all(["/api/approvals", "/api/log", "/api/visits"].map(get));
  if (current !== latest) return;
  staff.textContent = pending.staff;
  update(requests, pending.requests, card);
  empty.hidden = pending.requests.length > 0;
  update(log, entries, logRow);
  update(visits, agenda, visitRow);
}

function refresh() {
  load().catch(() => {
    status.textContent = "Could not load the latest data. Reload the page to try again.";
  });
}

// Makes the list show these items, which always come in the same order. What did not change is not
// touched, so a button keeps the focus and does not move under the cursor.
function update(list, items, create) {
  const keys = items.map((item) => JSON.stringify(item));
  for (const element of [...list.children]) {
    if (!keys.includes(element.dataset.key)) element.remove();
  }
  items.forEach((item, i) => {
    if (list.children[i]?.dataset.key === keys[i]) return;
    const element = create(item);
    element.dataset.key = keys[i];
    list.insertBefore(element, list.children[i] ?? null);
  });
}

// A copy of the template, with each text in the element of that class.
function fill(template, texts) {
  const element = $(template).content.cloneNode(true).firstElementChild;
  for (const [name, text] of Object.entries(texts)) element.querySelector(`.${name}`).textContent = text;
  return element;
}

function card({ id, rule, reason, customer, summary, tool, input }) {
  const article = fill("request", {
    rule,
    customer: customer.name ?? "New caller",
    phone: customer.phone,
    summary: `${capitalize(summary)}.`,
    reason,
    call: `${tool} ${JSON.stringify(input)}`,
  });
  article.dataset.id = id;
  article.querySelector(".approve").addEventListener("click", () => decide(article, "approve", summary));
  article.querySelector(".deny").addEventListener("click", () => decide(article, "reject", summary));
  return article;
}

function logRow({ ts, customer_name, customer_phone, tool, input, result, decision, rule, actor }) {
  const outcome = [result?.status !== decision && result?.status, result?.reason];
  const row = fill("log-row", {
    time: moment(ts),
    customer: customer_name ?? customer_phone,
    call: `${tool} ${JSON.stringify(input)}`,
    result: outcome.filter(Boolean).join(": "),
    decision: [decision, rule].filter(Boolean).join(" "),
    actor,
  });
  row.dataset.decision = decision;
  return row;
}

function visitRow({ service, start, end, kind, customer_name }) {
  return fill("visit-row", {
    day: day(start),
    time: `${hour(start)} – ${hour(end)}`,
    service: kind === "emergency" ? `${service} (emergency)` : service,
    customer: customer_name,
  });
}

async function decide(article, decision, summary) {
  const buttons = article.querySelectorAll("button");
  buttons.forEach((button) => (button.disabled = true));
  try {
    const response = await fetch(`/api/approvals/${article.dataset.id}/${decision}`, { method: "POST" });
    if (response.status === 409) {
      status.textContent = "Someone else already decided on that request.";
    } else if (!response.ok) {
      throw new Error(`${decision}: ${response.status}`);
    } else {
      const result = await response.json();
      if (decision === "reject") status.textContent = `Denied: ${summary}.`;
      else if (result.status === "failed") status.textContent = `Approved, but not done: ${summary}. ${result.reason}`;
      else status.textContent = `Approved and done: ${summary}.`;
    }
    refresh();
  } catch {
    status.textContent = "That did not work. Please try again.";
    buttons.forEach((button) => (button.disabled = false));
  }
}

function listen() {
  const socket = new WebSocket("/ws/events");
  socket.addEventListener("open", () => {
    status.textContent = "";
    refresh(); // Also after a lost connection, as events were missed.
  });
  socket.addEventListener("message", ({ data }) => {
    if (JSON.parse(data).type === "audit") refresh();
  });
  socket.addEventListener("close", () => {
    status.textContent = "The connection was lost. Trying again…";
    setTimeout(listen, RETRY_MS);
  });
}

listen();
