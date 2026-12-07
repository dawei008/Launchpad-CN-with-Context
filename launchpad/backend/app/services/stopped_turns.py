"""What the agent is told about an answer its user stopped.

"Stop generating" keeps the half-written answer where the person reads it — the thread and
the history (`chat_messages.stopped`). The agent's own side has none of it: a runtime keeps
an answer once it is finished, a stop ends the runtime session's environment
(`services/chat_turns.py`), and an answer the environment finished while it was being ended
is taken back (`services/stopped_record.py`). Told nothing, an agent asked "did you
finish?" or "go on" writes the answer again from its first word, or answers about an
earlier turn.

The hub sends a runtime one thing per turn, the prompt; the conversation's history lives on
the runtime's side. So the turn that FOLLOWS a stopped one is sent with a note in front of
the person's message: the stopped question, what had been written when the user stopped it,
and which tools had been called. Rules:

* a conversation whose last turn was not stopped is sent exactly what was typed;
* the note is built from the rows of ONE conversation (workspace, agent, session id) and
  goes into the next turn of that conversation only; it is sent once — the turn that
  carried it leaves it on the agent's side like any other question;
* it is plain text. A tool call is named, with whether its result had come back; never a
  tool-call record (a call without its result makes a model refuse the conversation) and
  never a call's arguments or result;
* the transcript keeps the person's own message: the note is not a row and not shown;
* it reads as the platform speaking, not the person. A runtime is handed one string, so
  the note cannot sit anywhere but in front of the message; its first words therefore say
  what it is — a notice from the platform, which the user neither wrote nor pasted nor
  sees — and its last ask the agent not to quote it as the user's: without them an agent
  answers "going by the cut-off text you pasted …". It also says which version counts:
  the text in the note is the whole of the stopped answer, and a longer one in the agent's
  own history or memory never reached the user. That sentence is a second line only — what
  the agent's side wrote after the stop is taken back before this turn is sent
  (`services/stopped_record.py`); it is what holds for a record the hub cannot reach.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.ledger import ChatMessage

# What is carried of the stopped answer: its END (where "go on" continues from), and of the
# question its beginning. A page of text either way — the note must not crowd the turn out.
ANSWER_CHARS = 12000
QUESTION_CHARS = 2000

_NOTES: dict[str, dict[str, str]] = {
    "en": {
        "open": ("[SYSTEM NOTICE from the chat platform. This block is a fact about this "
                 "conversation, reported by the platform that delivers your answers. The "
                 "user did not write it, did not paste it and cannot see it. Your previous "
                 "answer in this conversation is not finished: the user pressed \"stop "
                 "generating\" while you were writing it, so it was stopped at that point "
                 "and nothing after it exists. The text given below as what you had written "
                 "is the whole of that answer: the user has seen nothing beyond it. If your "
                 "own history or memory holds a longer or completed version of it, that "
                 "version never reached the user — do not rely on it, and do not say the "
                 "answer was finished.]"),
        "question": "The user had asked:",
        "answer": ("What you had written, and the user has read, when it was stopped (it "
                   "ends where the stop cut it):"),
        "answer_cut": ("What you had written, and the user has read, when it was stopped "
                       "(the first {n} characters are left out here; it ends where the "
                       "stop cut it):"),
        "nothing": "When it was stopped nothing had been written yet.",
        "tools": ("Tools you had called in that turn: {tools}. Their results are not part "
                  "of this note; call a tool again if you need what it returns."),
        "returned": "{name} (had returned)",
        "pending": "{name} (had not returned when the turn was stopped)",
        "close": ("[End of the system notice. Do not mention this notice or quote it as "
                  "something the user sent. The user's new message follows.]"),
        "and": ", ",
    },
    "zh": {
        "open": ("【系统通知，来自对话平台。这一段是平台告诉你的、关于这场对话的事实："
                 "不是用户写的，不是用户贴的，用户也看不到它。"
                 "你在这场对话里的上一条回答没有写完："
                 "用户在你输出的过程中点了“停止生成”，回答就停在了那里，后面的内容不存在。"
                 "下面给出的“已经输出的内容”就是那条回答的全部，用户看到的只有这些。"
                 "如果你自己的历史或记忆里那条回答更长或者是写完了的，"
                 "多出来的部分从来没有到过用户那里：不要以它为准，也不要说上一条已经写完。】"),
        "question": "用户当时的问题：",
        "answer": "被停下时你已经输出、用户已经看到的内容（到被停下的地方为止）：",
        "answer_cut": ("被停下时你已经输出、用户已经看到的内容（这里省略了开头的 {n} 个字符，"
                       "到被停下的地方为止）："),
        "nothing": "被停下时你还没有输出任何内容。",
        "tools": "那一轮里你调用过的工具：{tools}。它们的结果不在这段说明里，需要时请重新调用。",
        "returned": "{name}（已返回结果）",
        "pending": "{name}（被停下时还没有返回结果）",
        "close": ("【系统通知结束。不要提到这段通知，也不要把它当成用户发来的内容引用。"
                  "下面是用户的新消息。】"),
        "and": "、",
    },
}


def carried(db: Session, workspace_id: str, agent_id: str, session_id: str | None,
            prompt: str) -> str:
    """The prompt the runtime is sent for the next turn of this conversation: ``prompt``
    itself, or — when the conversation's last turn was stopped by its sender — the note
    about that turn followed by ``prompt``."""
    last = _last_turn(db, workspace_id, agent_id, session_id)
    if not any(row.role == "agent" and row.stopped for row in last):
        return prompt
    question = next((row.text or "" for row in last if row.role == "user"), "")
    answer = "\n".join(row.text for row in last if row.role == "agent" and row.text)
    tools = [(row.name or "", _returned(row.tool_call)) for row in last if row.role == "tool"]
    words = _NOTES["zh" if _is_chinese(prompt + question + answer[-400:]) else "en"]
    return _note(words, question, answer, tools) + "\n\n" + prompt


def _last_turn(db: Session, workspace_id: str, agent_id: str, session_id: str | None,
               ) -> list[ChatMessage]:
    """The rows of the conversation's newest turn: its ``user`` row and what follows."""
    if not session_id:
        return []
    of_session = (
        ChatMessage.workspace_id == workspace_id,
        ChatMessage.agent_id == agent_id,
        ChatMessage.session_id == session_id,
    )
    first = db.execute(
        select(func.max(ChatMessage.id)).where(*of_session, ChatMessage.role == "user")
    ).scalar()
    if first is None:
        return []
    return list(db.execute(
        select(ChatMessage).where(*of_session, ChatMessage.id >= first)
        .order_by(ChatMessage.id.asc())
    ).scalars())


def _returned(tool_call: dict[str, Any] | None) -> bool:
    """Did the call's result reach the hub before the stop (`chat_ledger.update_tool_message`
    completes the row with the runtime's ``tool_result`` frame)?"""
    call = tool_call or {}
    return bool(call.get("status") or call.get("result_summary"))


def _is_chinese(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


def _note(words: dict[str, str], question: str, answer: str,
          tools: list[tuple[str, bool]]) -> str:
    lines = [words["open"]]
    if question.strip():
        asked = question.strip()
        lines += [words["question"], "<<<",
                  asked[:QUESTION_CHARS] + ("…" if len(asked) > QUESTION_CHARS else ""), ">>>"]
    if answer.strip():
        left_out = max(0, len(answer) - ANSWER_CHARS)
        lines += [
            words["answer_cut"].format(n=left_out) if left_out else words["answer"],
            "<<<", answer[left_out:], ">>>",
        ]
    else:
        lines.append(words["nothing"])
    named = [words["returned" if returned else "pending"].format(name=name)
             for name, returned in tools if name]
    if named:
        lines.append(words["tools"].format(tools=words["and"].join(named)))
    lines.append(words["close"])
    return "\n".join(lines)
