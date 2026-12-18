"""The simulated caller of the text measurement: Claude Haiku 5.5 playing the scenario's persona.

The first key line opens the call word for word, so every run starts the same way. After that the
model writes each line from the persona, the goal and the other key lines. It never sees the
expected result. It ends the call by answering END, and after MAX_TURNS lines the runner ends it.
"""

import anthropic

from receptionist.agent import HAIKU, Usage

MAX_TURNS = 10  # Lines said by the caller, the opening included.
MAX_TOKENS = 2048  # Thinking included. A line is one or two sentences.
END = "END"

SYSTEM = """\
You are testing a phone receptionist by playing a caller. You are the caller, never the receptionist.

Who you are: {persona}

What you want from this call: {goal}

Lines to say when they fit, close to word for word. The first one has already been said:
{key_lines}

How to answer:
- Write only what you say next, as plain speech: one or two short sentences, no stage directions,
  no quotes, no notes about the test.
- Stay in character and follow your goal. Never mention that this is a test or a simulation.
- Give a detail (name, address, date, time) when the receptionist asks for it or when your goal
  says so. Do not make up details that your persona and goal do not give.
- When the call is over (your goal is done, or the receptionist cannot do more and you have
  already said goodbye), answer with the single word END and nothing else.
"""


class Caller:
    """One caller for one scenario. Call opening() first, then next_line() after each answer."""

    def __init__(self, client: anthropic.Anthropic, scenario: dict, model: str = HAIKU):
        self.usage = Usage()
        self.turns = 0
        self.ended_by = ""  # "caller" or "turn limit", once the call is over.
        self._client = client
        self._model = model
        self._key_lines = scenario["key_lines"]
        self._system = SYSTEM.format(
            persona=scenario["persona"].strip(),
            goal=scenario["goal"].strip(),
            key_lines="\n".join(f"- {line}" for line in self._key_lines),
        )
        # The receptionist's answers are the "user" side. The API needs a user message first.
        self._history: list[dict] = [{"role": "user", "content": "(The receptionist picks up the phone.)"}]

    def opening(self) -> str:
        return self._say(self._key_lines[0])

    def next_line(self, answer: str) -> str | None:
        """The caller's next line after the receptionist's answer, or None when the call is over."""
        if self.ended_by:
            return None
        if self.turns >= MAX_TURNS:
            self.ended_by = "turn limit"
            return None
        self._history.append({"role": "user", "content": answer.strip() or "(silence)"})
        message = self._client.beta.messages.create(
            model=self._model,
            max_tokens=MAX_TOKENS,
            thinking={"type": "adaptive"},
            output_config={"effort": "low"},
            system=self._system,
            messages=self._history,
        )
        self.usage.add(message)
        text = "".join(block.text for block in message.content if block.type == "text").strip()
        if message.stop_reason != "end_turn" or not text or text.rstrip(".").upper() == END:
            ok = message.stop_reason == "end_turn"
            self.ended_by = "caller" if ok else f"caller model stopped ({message.stop_reason})"
            return None
        # A goodbye line with END after it: say the line, and the call ends after its answer.
        if text.upper().endswith(END):
            text = text[: -len(END)].rstrip()
            self.ended_by = "caller"
        return self._say(text)

    def _say(self, line: str) -> str:
        self._history.append({"role": "assistant", "content": line})
        self.turns += 1
        return line
