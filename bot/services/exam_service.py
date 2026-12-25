"""
Interactive Exam / Test Session service for private chats and groups.
Supports both sync in-memory usage (legacy/unit tests) and async DB-persisted sessions
for serverless Vercel reliability, plus option shuffling, streaks, and wrong-answer review.
"""

from dataclasses import dataclass, field
import hashlib
import random
import time
from typing import Any, Dict, List, Optional, Tuple


@dataclass
class ExamSession:
    user_id: int
    chat_id: int
    quizzes: List[Dict[str, Any]]
    current_index: int = 0
    correct_count: int = 0
    start_time: float = field(default_factory=time.time)
    lang: str = "ar"
    is_active: bool = True
    answers_history: List[bool] = field(default_factory=list)
    wrong_items: List[Dict[str, Any]] = field(default_factory=list)
    streak: int = 0
    best_streak: int = 0
    category: str = ""
    instant_explain: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "user_id": self.user_id,
            "chat_id": self.chat_id,
            "quizzes": self.quizzes,
            "current_index": self.current_index,
            "correct_count": self.correct_count,
            "start_time": self.start_time,
            "lang": self.lang,
            "is_active": self.is_active,
            "answers_history": self.answers_history,
            "wrong_items": self.wrong_items,
            "streak": self.streak,
            "best_streak": self.best_streak,
            "category": self.category,
            "instant_explain": self.instant_explain,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ExamSession":
        return cls(
            user_id=int(data.get("user_id", 0)),
            chat_id=int(data.get("chat_id", 0)),
            quizzes=list(data.get("quizzes") or []),
            current_index=int(data.get("current_index", 0)),
            correct_count=int(data.get("correct_count", 0)),
            start_time=float(data.get("start_time", time.time())),
            lang=str(data.get("lang", "ar")),
            is_active=bool(data.get("is_active", True)),
            answers_history=[bool(x) for x in (data.get("answers_history") or [])],
            wrong_items=list(data.get("wrong_items") or []),
            streak=int(data.get("streak", 0)),
            best_streak=int(data.get("best_streak", 0)),
            category=str(data.get("category", "")),
            instant_explain=bool(data.get("instant_explain", True)),
        )


def generate_progress_bar(answers: List[bool], total: int) -> str:
    """Generate a visual score progress indicator: e.g. 🟩🟥🟩⬜️⬜️."""
    bars = ["🟩" if ans else "🟥" for ans in answers]
    remaining = total - len(answers)
    if remaining > 0:
        bars.extend(["⬜️"] * remaining)
    return "".join(bars)


def shuffle_quiz_options(quiz: Dict[str, Any], seed: str = "") -> Dict[str, Any]:
    """Return a copy of quiz with shuffled option positions and updated correct_option."""
    opts = list(quiz.get("options") or [])
    if len(opts) < 2:
        return dict(quiz)
    correct_idx = int(quiz.get("correct_option", 0) or 0)
    if not (0 <= correct_idx < len(opts)):
        correct_idx = 0
    indexed = list(enumerate(opts))
    digest = hashlib.sha256(f"{seed}:{quiz.get('quiz_id', '')}".encode("utf-8")).digest()
    rnd = random.Random(int.from_bytes(digest[:8], "big"))
    rnd.shuffle(indexed)
    new_opts = [opt for _, opt in indexed]
    new_correct = next((i for i, (orig_idx, _) in enumerate(indexed) if orig_idx == correct_idx), 0)
    copied = dict(quiz)
    copied["options"] = new_opts
    copied["correct_option"] = new_correct
    return copied


def _build_summary(session: ExamSession) -> Dict[str, Any]:
    total = len(session.quizzes)
    correct = session.correct_count
    wrong = max(0, total - correct)
    score_pct = round((correct / total) * 100) if total > 0 else 0
    duration_secs = max(0, int(time.time() - session.start_time))

    if session.lang == "ar":
        if score_pct >= 90:
            feedback = "🌟 ممتاز جداً! أداء استثنائي وإتقان تام للمادة!"
        elif score_pct >= 75:
            feedback = "👏 رائع جداً! مستوى متقدم ولديك فهم قوي للموضوع."
        elif score_pct >= 50:
            feedback = "👍 جيد! اجتزت الاختبار بنجاح، وبعض المراجعة سترفع مستواك للأفضل."
        else:
            feedback = "💪 بداية جيدة! راجع الملخص وحاول مرة أخرى، التكرار سر الإتقان."
    else:
        if score_pct >= 90:
            feedback = "🌟 Outstanding! Exceptional performance and mastery!"
        elif score_pct >= 75:
            feedback = "👏 Great job! Advanced comprehension and strong retention."
        elif score_pct >= 50:
            feedback = "👍 Good! You passed, and reviewing key points will boost your score."
        else:
            feedback = "💪 Keep practicing! Review the material and try again."

    return {
        "total": total,
        "correct": correct,
        "wrong": wrong,
        "score": score_pct,
        "duration": duration_secs,
        "feedback": feedback,
        "lang": session.lang,
        "progress_bar": generate_progress_bar(session.answers_history, total),
        "best_streak": session.best_streak,
        "wrong_items": session.wrong_items,
    }


def _session_key(user_id: int, chat_id: int) -> str:
    return f"exam:{user_id}:{chat_id}"


# In-memory cache/storage (used by sync callers and fast warm-instance hits)
_active_exams: Dict[Tuple[int, int], ExamSession] = {}


def start_exam(user_id: int, chat_id: int, quizzes: List[Dict[str, Any]], lang: str = "ar") -> Optional[ExamSession]:
    """Start a new in-memory exam session for user in chat."""
    if not quizzes:
        return None
    session = ExamSession(
        user_id=user_id,
        chat_id=chat_id,
        quizzes=quizzes,
        current_index=0,
        correct_count=0,
        start_time=time.time(),
        lang=lang,
        is_active=True,
    )
    _active_exams[(user_id, chat_id)] = session
    return session


def get_exam(user_id: int, chat_id: int) -> Optional[ExamSession]:
    """Get currently active in-memory exam session."""
    session = _active_exams.get((user_id, chat_id))
    if session and session.is_active:
        return session
    return None


def finish_exam(user_id: int, chat_id: int) -> Optional[Dict[str, Any]]:
    """Finish an in-memory session and calculate final summary."""
    session = _active_exams.pop((user_id, chat_id), None)
    if not session:
        return None
    session.is_active = False
    return _build_summary(session)


async def start_exam_async(
    user_id: int,
    chat_id: int,
    quizzes: List[Dict[str, Any]],
    lang: str = "ar",
    *,
    category: str = "",
    instant_explain: bool = True,
    shuffle: bool = True,
    ttl_seconds: int = 3600,
) -> Optional[ExamSession]:
    """Start and persist a serverless-safe exam session in the database."""
    if not quizzes:
        return None
    seed_base = f"{user_id}:{chat_id}:{time.time()}"
    prepared = [shuffle_quiz_options(q, f"{seed_base}:{i}") if shuffle else dict(q) for i, q in enumerate(quizzes)]
    session = ExamSession(
        user_id=user_id,
        chat_id=chat_id,
        quizzes=prepared,
        current_index=0,
        correct_count=0,
        start_time=time.time(),
        lang=lang,
        is_active=True,
        category=category,
        instant_explain=instant_explain,
    )
    _active_exams[(user_id, chat_id)] = session
    from bot.database import save_session
    await save_session(_session_key(user_id, chat_id), "exam", user_id, chat_id, session.to_dict(), ttl_seconds=ttl_seconds)
    return session


async def get_exam_async(user_id: int, chat_id: int) -> Optional[ExamSession]:
    """Load active exam session from DB (surviving serverless cold starts)."""
    from bot.database import load_session
    data = await load_session(_session_key(user_id, chat_id))
    if data:
        session = ExamSession.from_dict(data)
        if session.is_active:
            _active_exams[(user_id, chat_id)] = session
            return session
    return get_exam(user_id, chat_id)


async def save_exam_async(session: ExamSession, ttl_seconds: int = 3600) -> None:
    """Persist updated exam session state."""
    _active_exams[(session.user_id, session.chat_id)] = session
    from bot.database import save_session
    await save_session(_session_key(session.user_id, session.chat_id), "exam", session.user_id, session.chat_id, session.to_dict(), ttl_seconds=ttl_seconds)


async def finish_exam_async(user_id: int, chat_id: int) -> Optional[Dict[str, Any]]:
    """Finish and delete persisted exam session, returning final summary."""
    session = await get_exam_async(user_id, chat_id)
    _active_exams.pop((user_id, chat_id), None)
    from bot.database import delete_session
    await delete_session(_session_key(user_id, chat_id))
    if not session:
        return None
    session.is_active = False
    return _build_summary(session)
