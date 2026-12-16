// The staff page: the requests waiting for approval. Events only say that something changed, and the
// list always comes from the server.

const $ = (id) => document.getElementById(id);
const [staff, status, requests, empty, template] = ["staff", "status", "requests", "empty", "request"].map($);

const RETRY_MS = 2000;
const capitalize = (text) => text[0].toUpperCase() + text.slice(1);

let latest = 0; // Only the answer to the last load is shown, whatever order they arrive in.

async function load() {
  const current = ++latest;
  const response = await fetch("/api/approvals");
  if (!response.ok) throw new Error(`/api/approvals: ${response.status}`);
  const data = await response.json();
  if (current !== latest) return;
  staff.textContent = data.staff;
  // Cards already on the page stay as they are, so a button does not change under the cursor.
  const shown = new Map([...requests.children].map((card) => [card.dataset.id, card]));
  requests.replaceChildren(...data.requests.map((request) => shown.get(`${request.id}`) ?? card(request)));
  empty.hidden = data.requests.length > 0;
}

function refresh() {
  load().catch(() => {
    status.textContent = "Could not load the requests. Reload the page to try again.";
  });
}

function card({ id, rule, reason, customer, summary, tool, input }) {
  const article = template.content.cloneNode(true).firstElementChild;
  const show = (name, text) => (article.querySelector(`.${name}`).textContent = text);
  article.dataset.id = id;
  show("rule", rule);
  show("customer", customer.name ?? "New caller");
  show("phone", customer.phone);
  show("summary", `${capitalize(summary)}.`);
  show("reason", reason);
  show("call", `${tool} ${JSON.stringify(input)}`);
  article.querySelector(".approve").addEventListener("click", () => decide(article, "approve", summary));
  article.querySelector(".deny").addEventListener("click", () => decide(article, "reject", summary));
  return article;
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
    const { type, entry } = JSON.parse(data);
    if (type === "audit" && ["pending_approval", "approved", "rejected"].includes(entry.decision)) refresh();
  });
  socket.addEventListener("close", () => {
    status.textContent = "The connection was lost. Trying again…";
    setTimeout(listen, RETRY_MS);
  });
}

listen();
