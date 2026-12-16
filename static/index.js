// The customer's page: one WebSocket per conversation. See `chat` in app.py for the messages.

const $ = (id) => document.getElementById(id);
const [callerForm, caller, start, end] = ["caller-form", "caller", "start", "end"].map($);
const [transcript, messageForm, messageFields, message] =
  ["transcript", "message-form", "message-fields", "message"].map($);

let socket = null;
let answer = null; // The paragraph that the agent is writing.
let ending = false;

async function loadCallers() {
  const selected = caller.value;
  const response = await fetch("/api/callers");
  if (!response.ok) throw new Error(`/api/callers: ${response.status}`);
  const { customers, new_caller } = await response.json();
  caller.replaceChildren(...customers.map(({ name, phone }) => new Option(`${name} (${phone})`, phone)));
  if (new_caller) caller.add(new Option(`New caller (${new_caller})`, new_caller));
  // After a new caller's conversation, this selects the customer that they became.
  if (customers.some(({ phone }) => phone === selected)) caller.value = selected;
}

function add(kind, text = "") {
  const paragraph = document.createElement("p");
  paragraph.className = kind;
  paragraph.textContent = text;
  transcript.append(paragraph);
  transcript.scrollTop = transcript.scrollHeight;
  return paragraph;
}

function allowTyping(allowed) {
  messageFields.disabled = !allowed;
  if (allowed) message.focus();
}

function showOpen(open) {
  caller.disabled = open;
  start.hidden = open;
  end.hidden = !open;
  end.disabled = false;
}

function receive({ type, text }) {
  if (type === "text") {
    answer.textContent += text;
    transcript.scrollTop = transcript.scrollHeight;
    return;
  }
  if (type === "notice") {
    // What staff decided. If a message was sent meanwhile, the notice still came before it.
    const notice = add("agent", text);
    if (answer) answer.previousElementSibling.before(notice);
    return;
  }
  if (type === "error") add("note", "Something went wrong. Please send your message again.");
  if (type === "done") {
    if (!answer.textContent) answer.remove();
    answer = null;
    allowTyping(!ending);
  }
}

async function closed() {
  if (answer && !answer.textContent) answer.remove();
  answer = null;
  allowTyping(false);
  add("note", ending ? "The chat has ended." : "The connection was lost.");
  try {
    await loadCallers();
  } catch {
    // The server is gone. The list already on the page still works when it comes back.
  }
  showOpen(false);
}

callerForm.addEventListener("submit", (event) => {
  event.preventDefault();
  ending = false;
  transcript.replaceChildren();
  showOpen(true);
  socket = new WebSocket(`/ws/chat?${new URLSearchParams({ phone: caller.value })}`);
  socket.addEventListener("open", () => {
    add("note", `Chat started as ${caller.selectedOptions[0].text}.`);
    allowTyping(true);
  });
  socket.addEventListener("message", ({ data }) => receive(JSON.parse(data)));
  socket.addEventListener("close", closed);
});

messageForm.addEventListener("submit", (event) => {
  event.preventDefault();
  const text = message.value.trim();
  if (!text) return;
  add("customer", text);
  answer = add("agent");
  socket.send(JSON.stringify({ type: "text", text }));
  message.value = "";
  allowTyping(false);
});

end.addEventListener("click", () => {
  if (socket.readyState !== WebSocket.OPEN) {
    socket.close();
    return;
  }
  ending = true;
  end.disabled = true;
  allowTyping(false);
  add("note", "Ending the chat…"); // The server closes the connection after saving the summary.
  socket.send(JSON.stringify({ type: "end" }));
});

try {
  await loadCallers();
  start.disabled = false;
} catch {
  add("note", "Could not load the callers. Reload the page to try again.");
}
