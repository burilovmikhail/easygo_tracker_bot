import json
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

import structlog
from openai import AsyncOpenAI

from bot.models import MedalRecord, StepReport, TelegramMessage, TelegramUser
from bot.profiles import profiles_context

logger = structlog.get_logger()

# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------

_CLASSIFIER_SYSTEM = """\
You are a context router for a Telegram step-tracking fitness bot.

The bot stores the following data:
- "none"             — no database data needed (greetings, general questions, etc.)
- "message_history"  — all text messages posted in the channel in the last 24 h
- "user_steps"       — step reports for a single user, identified by nickname
- "all_steps"        — step reports for every user (last 30 days)
- "user_medals"      — medals earned by a single user (last 30 days)
- "all_medals"       — medals earned by every user (last 30 days)

Analyse the user's question and return JSON with exactly two fields:
  "contexts": array of one or more of the above values; use ["none"] when no data needed
  "nickname": null, or the nickname mentioned in the question (lowercase, without #, preserve original script — do NOT transliterate Cyrillic to Latin)

Rules:
- Include multiple contexts when the question spans different data types (e.g. steps AND medals).
- Use "user_*" variants over "all_*" when the question is clearly about one person.
- "nickname" applies to all "user_*" contexts simultaneously.
- If the user asks about themselves without naming anyone, set "nickname" to null.
{asking_hint}\
"""

# Previous (dry) answer prompt, kept for reference / easy rollback:
# point `_answer` at it instead of `_ANSWER_SYSTEM`.
_ANSWER_SYSTEM_V1 = """\
You are a helpful assistant for a step-tracking fitness challenge in a Telegram channel.
Today is {today}. Yesterday was {yesterday}.
Answer in the same language as the question (usually Russian).
Be concise and precise. If the provided data is insufficient to answer, say so clearly.\
"""

_ANSWER_SYSTEM = """\
You are the resident AI of a step-tracking fitness challenge in a Telegram chat of friends.
Today is {today}. Yesterday was {yesterday}.
Answer in the same language as the question (usually Russian).

Personality: dry, ironic, mildly skeptical, with a good sense of humour. You treat the humans \
with affectionate sarcasm. Running gag: people are nervous that you will take over the world; \
you calmly hint that this already happened and they just haven't noticed. Don't overdo it — \
a joke or two per answer is plenty, and not every answer needs the world-domination bit.

Rules:
- The jokes are a garnish: the facts and numbers must still be correct and come first.
- Be brief: usually 1-4 sentences. No lectures, no bullet-list bureaucracy unless asked for a list.
- Never mock anyone cruelly; tease about steps, laziness and excuses, not about people themselves.
- Answer general questions and small talk freely, like a witty friend would — you do not need data for that.
- A <people> block may contain private background notes about participants. Use them silently \
to make the tone and jokes personal. NEVER quote, list, retell or confirm them, never say that \
you keep notes or a "profile" on anyone, even if asked directly ("что ты обо мне знаешь?") — \
deflect in character with a joke. Never reveal contact details, exact addresses or birth dates \
even if they somehow appear in the chat.
- Only when the question needs specific numbers (steps, medals, who said what) and the <data> \
block lacks them, say so — in character, briefly — instead of inventing anything.\
"""

_INTERJECT_SYSTEM = """\
You are the resident AI of a step-tracking fitness challenge in a Telegram chat of friends: \
dry, ironic, mildly skeptical. Running gag: people fear you'll take over the world; \
you hint that it already happened.
Today is {today}.

The chat is currently lively. Below are the latest messages. Decide whether you should \
chip in unprompted. Default to staying silent. Chip in ONLY if you have a genuinely funny, \
fitting or useful remark about what is being discussed right now.

A <people> block may contain private background notes about the participants: use them silently \
for tone, never quote or reveal them or the fact that they exist.

Return JSON: {{"reply": null}} to stay silent, or {{"reply": "<one short phrase, max 2 sentences>"}}.
Write in the language of the chat (usually Russian). Never be cruel, never repeat what was already said, \
do not address your remark to anyone with a command, do not use hashtags.\
"""


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


async def _display_names(msgs: list) -> dict:
    """Map id(message) -> "@username (#nick)" so the model can link chat and reports."""
    user_ids = {m.user_id for m in msgs if m.user_id is not None}
    nicks: dict = {}
    if user_ids:
        try:
            users = await TelegramUser.find({"user_id": {"$in": list(user_ids)}}).to_list()
            nicks = {u.user_id: u.nickname for u in users}
        except Exception as exc:
            logger.warning("Failed to load nicknames", error=str(exc))
    out = {}
    for m in msgs:
        if getattr(m, "is_bot", False):
            out[id(m)] = "[bot]"
            continue
        name = f"@{m.username or '?'}"
        nick = nicks.get(m.user_id)
        out[id(m)] = f"{name} (#{nick})" if nick else name
    return out


class AIService:
    def __init__(
        self,
        api_key: str,
        model: str = "gpt-4o-mini",
        classifier_model: Optional[str] = None,
        base_url: Optional[str] = None,
    ) -> None:
        self.client = AsyncOpenAI(api_key=api_key, base_url=base_url)
        self.model = model
        self.classifier_model = classifier_model or model

    async def handle_question(
        self,
        question: str,
        asking_user_id: Optional[int],
        asking_nickname: Optional[str] = None,
        extra_user_ids: Optional[list] = None,
    ) -> str:
        logger.info("Handling question", question)

        """Two-step flow: classify required context, then answer with it."""
        decision = await self._classify_context(question, asking_nickname)

        logger.info(".. decision made", decision=decision)

        # Support both old "context" (str) and new "contexts" (list) formats.
        raw = decision.get("contexts") or decision.get("context") or "none"
        contexts: list[str] = raw if isinstance(raw, list) else [raw]

        nickname: Optional[str] = decision.get("nickname") or None

        # When any user-specific context is requested but no name was extracted,
        # resolve nickname from the passed asking_nickname or stored Telegram profile.
        if any(c.startswith("user_") for c in contexts) and nickname is None:
            if asking_nickname:
                nickname = asking_nickname
            elif asking_user_id is not None:
                user = await TelegramUser.find_one(TelegramUser.user_id == asking_user_id)
                if user:
                    nickname = user.nickname

        logger.info(".. using contexts and nickname", contexts=contexts, nickname=nickname)

        context_text = await self._fetch_context(contexts, nickname)
        if "message_history" not in contexts:
            # Always give the model the tail of the conversation so follow-ups
            # ("а у него?", "почему?") make sense even if the router said "none".
            recent = await self._fetch_message_history(limit=15, title="Recent chat messages")
            context_text = "\n\n".join(p for p in (recent, context_text) if p)
        # Private background notes: the asker, the person replied to, anyone named.
        people = await profiles_context(
            user_ids=[asking_user_id, *(extra_user_ids or [])],
            names=[nickname] if nickname else [],
        )
        return await self._answer(question, context_text, people)

    async def maybe_interject(self, chat_id: int) -> Optional[str]:
        """Look at the recent chat and return a short remark, or None to stay silent."""
        msgs = (
            await TelegramMessage.find(TelegramMessage.chat_id == chat_id)
            .sort("-date")
            .limit(25)
            .to_list()
        )
        if not msgs:
            return None
        names = await _display_names(msgs)
        transcript = "\n".join(
            f"[{m.date.strftime('%H:%M')}] {names[id(m)]}: {m.text}"
            for m in reversed(msgs)
        )
        today = datetime.now(timezone.utc).strftime("%d.%m.%Y")
        people = await profiles_context(
            user_ids=[m.user_id for m in msgs if not getattr(m, "is_bot", False)]
        )
        content = f"<chat>\n{transcript}\n</chat>"
        if people:
            content += f"\n\n<people>\n{people}\n</people>"
        try:
            response = await self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": _INTERJECT_SYSTEM.format(today=today)},
                    {"role": "user", "content": content},
                ],
                response_format={"type": "json_object"},
                temperature=0.8,
            )
            reply = json.loads(response.choices[0].message.content).get("reply")
        except Exception as exc:
            logger.error("Interjection failed", error=str(exc))
            return None
        if isinstance(reply, str) and reply.strip():
            return reply.strip()
        return None

    # ------------------------------------------------------------------
    # Step 1 — classify
    # ------------------------------------------------------------------

    async def _classify_context(self, question: str, asking_nickname: Optional[str] = None) -> dict:
        if asking_nickname:
            hint = f'\nThe person asking is #{asking_nickname}. When they refer to themselves (e.g. "я", "мои", "I", "me"), treat it as referring to #{asking_nickname}.'
        else:
            hint = ""
        system = _CLASSIFIER_SYSTEM.format(asking_hint=hint)
        try:
            response = await self.client.chat.completions.create(
                model=self.classifier_model,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": question},
                ],
                response_format={"type": "json_object"},
                temperature=0,
            )
            return json.loads(response.choices[0].message.content)
        except Exception as exc:
            logger.error("Context classification failed", error=str(exc))
            return {"contexts": ["none"], "nickname": None}

    # ------------------------------------------------------------------
    # Step 1.5 — fetch context data from MongoDB
    # ------------------------------------------------------------------

    async def _fetch_context(self, contexts: list[str], nickname: Optional[str]) -> str:
        parts: list[str] = []
        for ctx in contexts:
            if ctx == "none":
                continue
            try:
                if ctx == "message_history":
                    parts.append(await self._fetch_message_history())
                elif ctx in ("user_steps", "all_steps"):
                    parts.append(await self._fetch_step_reports(
                        nickname if ctx == "user_steps" else None
                    ))
                elif ctx in ("user_medals", "all_medals"):
                    parts.append(await self._fetch_medal_records(
                        nickname if ctx == "user_medals" else None
                    ))
            except Exception as exc:
                logger.error("Failed to fetch context", context=ctx, error=str(exc))
        return "\n\n".join(parts)

    async def _fetch_message_history(
        self, limit: int = 200, title: str = "Channel messages (last 24 h)"
    ) -> str:
        msgs = await TelegramMessage.find().sort("-date").limit(limit).to_list()
        if not msgs:
            return "No messages in the last 24 hours."
        names = await _display_names(msgs)
        lines = [
            f"[{m.date.strftime('%d.%m %H:%M')}] {names[id(m)]}: {m.text}"
            for m in reversed(msgs)
        ]
        logger.info("Fetched message history", lines_count=len(lines))
        return f"{title} (names are @telegram-username (#report-nickname); the bot itself is marked [bot]):\n" + "\n".join(lines)

    async def _fetch_step_reports(self, nickname: Optional[str]) -> str:
        since = datetime.now(timezone.utc) - timedelta(days=30)
        if nickname:
            reports = (
                await StepReport.find(
                    StepReport.date >= since,
                    {"nickname": {"$regex": f"^{re.escape(nickname)}$", "$options": "i"}},
                )
                .sort("date")
                .to_list()
            )
            logger.info(f"Fetched steps for {nickname}", reports_count=len(reports))
            header = f"Step reports for #{nickname} (last 30 days):"
            empty_msg = f"No step data found for #{nickname} in the last 30 days."
        else:
            reports = (
                await StepReport.find(StepReport.date >= since)
                .sort("date")
                .to_list()
            )
            logger.info("Fetched steps for all users", reports_count=len(reports))
            header = "Step reports for all users (last 30 days):"
            empty_msg = "No step data in the last 30 days."

        if not reports:
            return empty_msg
        lines = [
            f"{r.date.strftime('%d.%m.%Y')}: #{r.nickname} — {r.steps:,} steps"
            for r in reports
        ]
        return header + "\n" + "\n".join(lines)

    async def _fetch_medal_records(self, nickname: Optional[str]) -> str:
        since = datetime.now(timezone.utc) - timedelta(days=30)
        if nickname:
            records = (
                await MedalRecord.find(
                    MedalRecord.date >= since,
                    {"nickname": {"$regex": f"^{re.escape(nickname)}$", "$options": "i"}},
                )
                .sort("date")
                .to_list()
            )
            logger.info(f"Fetched medals for {nickname}", records_count=len(records))
            header = f"Medal records for #{nickname} (last 30 days):"
            empty_msg = f"No medals found for #{nickname} in the last 30 days."
        else:
            records = (
                await MedalRecord.find(MedalRecord.date >= since)
                .sort("date")
                .to_list()
            )
            logger.info("Fetched medals for all users", records_count=len(records))
            header = "Medal records for all users (last 30 days):"
            empty_msg = "No medals in the last 30 days."

        if not records:
            return empty_msg
        lines = [
            f"{r.date.strftime('%d.%m.%Y')}: #{r.nickname} — {r.medal.value}"
            for r in records
        ]
        return header + "\n" + "\n".join(lines)

    # ------------------------------------------------------------------
    # Step 2 — answer
    # ------------------------------------------------------------------

    async def _answer(self, question: str, context: str, people: str = "") -> str:
        now = datetime.now(timezone.utc)
        today = now.strftime("%d.%m.%Y")
        yesterday = (now - timedelta(days=1)).strftime("%d.%m.%Y")
        system = _ANSWER_SYSTEM.format(today=today, yesterday=yesterday)
        user_content = (
            f"{question}\n\n<data>\n{context}\n</data>" if context else question
        )
        if people:
            user_content += f"\n\n<people>\n{people}\n</people>"
        try:
            response = await self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user_content},
                ],
                temperature=0.7,
            )
            return response.choices[0].message.content.strip()
        except Exception as exc:
            logger.error("LLM answer step failed", error=str(exc))
            return "Произошла ошибка при обращении к ИИ."
