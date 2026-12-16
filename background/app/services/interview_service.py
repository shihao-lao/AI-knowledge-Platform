"""持久化面试流程：固定选题、逐题作答、共享评分、总结与恢复。"""
import asyncio
import json
import uuid
from datetime import timedelta

from loguru import logger
from sqlalchemy import select, update

from app.infrastructure.database.models import (
    Conversation, InterviewSession, InterviewTurn, Knowledge, PracticeRecord, Question, _utcnow,
)
from app.infrastructure.database.session import get_session_context
from app.models.interview import InterviewAnswer, InterviewResult, InterviewStart, TurnResult
from app.services.practice_service import evaluate_response

GRADING_TIMEOUT_SECONDS = 180
GRADING_LEASE_SECONDS = GRADING_TIMEOUT_SECONDS + 30


class InterviewConflict(Exception):
    """进度已变化，客户端需要刷新当前场次。"""


async def _owned_conversation(session, conversation_id, user_id, *, lock=False):
    # 归属使用非锁定子查询，FOR UPDATE 只锁本对话，不锁共享知识库行。
    query = select(Conversation).where(
        Conversation.id == conversation_id,
        Conversation.knowledge_id.in_(select(Knowledge.id).where(Knowledge.user_id == user_id)),
    )
    if lock:
        query = query.with_for_update()
    conversation = await session.scalar(query)
    if conversation is None:
        raise LookupError('对话不存在')
    return conversation


async def _turns(session, interview_id):
    return list((await session.scalars(select(InterviewTurn).where(
        InterviewTurn.interview_id == interview_id,
    ).order_by(InterviewTurn.position))).all())


def _iso_datetime(value):
    return (value + timedelta(microseconds=500_000)).replace(microsecond=0).isoformat() if value else None


def _grading_active(turn):
    return bool(turn.grading_token and turn.grading_expires_at and turn.grading_expires_at > _utcnow())


def _visible_evaluation(interview, turn):
    evaluation = turn.evaluation
    follow = (evaluation or {}).get("follow_up")
    if (interview.status == "reviewing" and turn.position == interview.current_position
            and follow and not follow.get("answer")):
        # 追问还在等待作答。原始点评保留在数据库，刷新或重试也不会提前拿到参考要点。
        return {**evaluation, "feedback": "", "reference_summary": "", "key_points": []}
    return evaluation


def _result(interview, turns):
    return InterviewResult(
        id=interview.id, conversation_id=interview.conversation_id,
        status=interview.status, current_position=interview.current_position,
        turns=[TurnResult(
            id=t.id, position=t.position, question=t.question, category=t.category,
            difficulty=t.difficulty, user_answer=t.user_answer, evaluation=_visible_evaluation(interview, t),
            grading=_grading_active(t),
        ) for t in turns],
        summary=interview.summary, created_at=_iso_datetime(interview.created_at),
        completed_at=_iso_datetime(interview.completed_at),
    )


async def get_interview(conversation_id: str, user_id: str):
    async with get_session_context() as session:
        await _owned_conversation(session, conversation_id, user_id)
        interview = await session.scalar(select(InterviewSession).where(
            InterviewSession.conversation_id == conversation_id,
        ))
        return _result(interview, await _turns(session, interview.id)) if interview else None


async def start_interview(conversation_id: str, user_id: str, request: InterviewStart):
    async with get_session_context() as session:
        conversation = await _owned_conversation(session, conversation_id, user_id, lock=True)
        existing = await session.scalar(select(InterviewSession).where(
            InterviewSession.conversation_id == conversation_id,
        ))
        if existing:
            return _result(existing, await _turns(session, existing.id))
        query = select(Question).where(
            Question.knowledge_id == conversation.knowledge_id, Question.deleted_at.is_(None),
        )
        if request.category:
            query = query.where(Question.category == request.category)
        if request.difficulty:
            query = query.where(Question.difficulty == request.difficulty)
        questions = list((await session.scalars(query.order_by(
            Question.created_at, Question.id,
        ).limit(request.question_count))).all())
        if not questions:
            raise ValueError('没有符合条件的题目，请先导入题目或调整筛选条件')
        interview = InterviewSession(conversation_id=conversation_id)
        session.add(interview)
        await session.flush()
        for position, question in enumerate(questions):
            session.add(InterviewTurn(
                interview_id=interview.id, question_id=question.id, position=position,
                question=question.question, reference_answer=question.answer,
                keywords=json.loads(question.keywords or '[]'),
                category=question.category, difficulty=question.difficulty,
            ))
        await session.commit()
        return _result(interview, await _turns(session, interview.id))


async def _locked_interview(session, conversation_id, user_id):
    # 所有变更采用同样的锁顺序；跨进程重复请求也不会重复评分/跳题。
    await _owned_conversation(session, conversation_id, user_id, lock=True)
    interview = await session.scalar(select(InterviewSession).where(
        InterviewSession.conversation_id == conversation_id,
    ).with_for_update())
    if interview is None:
        raise LookupError('面试尚未开始')
    return interview, await _turns(session, interview.id)


async def answer_interview(conversation_id: str, user_id: str, request: InterviewAnswer):
    async with get_session_context() as session:
        interview, turns = await _locked_interview(session, conversation_id, user_id)
        turn = next((t for t in turns if t.id == request.turn_id), None)
        if turn is None:
            raise InterviewConflict('题目不属于本场面试')
        follow = (turn.evaluation or {}).get('follow_up')
        if request.follow_up and not follow:
            raise InterviewConflict('当前题目没有追问')
        previous = follow.get('answer') if request.follow_up else turn.user_answer
        if previous is not None:
            if previous != request.answer:
                raise InterviewConflict('此题已评分，不能覆盖原作答')
            return _result(interview, turns)
        expected_status = 'reviewing' if request.follow_up else 'answering'
        if interview.status != expected_status or turn.position != interview.current_position:
            raise InterviewConflict('请按当前面试进度作答')
        if turn.question_id is None:
            raise InterviewConflict('当前题目已被删除，请新建对话重新开始面试')
        if _grading_active(turn):
            raise InterviewConflict('此题正在评分，请稍后刷新或重试')
        token = str(uuid.uuid4())
        turn.grading_token = token
        turn.grading_expires_at = _utcnow() + timedelta(seconds=GRADING_LEASE_SECONDS)
        question = turn.question
        if request.follow_up:
            question = (
                f"原题：{turn.question}\n先前作答：{turn.user_answer}\n"
                f"仅针对本次追问点评补充回答：{follow['question']}"
            )
        snapshot = (question, turn.reference_answer, turn.keywords)
        # 短事务占位后释放全部连接和行锁，外部模型调用不占数据库事务。
        await session.commit()

    try:
        async with asyncio.timeout(GRADING_TIMEOUT_SECONDS):
            evaluation = await evaluate_response(*snapshot[:2], request.answer, snapshot[2], user_id)
        async with get_session_context() as session:
            interview, turns = await _locked_interview(session, conversation_id, user_id)
            turn = next(t for t in turns if t.id == request.turn_id)
            if turn.grading_token != token:
                raise InterviewConflict('评分请求已过期，请刷新当前进度')
            if request.follow_up:
                # 整体替换 JSON，确保 ORM 能检测到嵌套字段变更。追问不重复计分。
                turn.evaluation = {**turn.evaluation, 'follow_up': {
                    **follow, 'answer': request.answer, 'feedback': evaluation.feedback,
                }}
            else:
                record = PracticeRecord(
                    question_id=turn.question_id, user_id=user_id, mode='mock',
                    user_answer=request.answer, score=evaluation.score, feedback=evaluation.feedback,
                )
                session.add(record)
                await session.flush()
                turn.user_answer = request.answer
                turn.evaluation = {**evaluation.model_dump(exclude_none=True), 'record_id': record.id}
            turn.grading_token = None
            turn.grading_expires_at = None
            interview.status = 'reviewing'
            await session.commit()
            return _result(interview, turns)
    except (Exception, asyncio.CancelledError):
        # 失败/超时立即释放占位；进程崩溃后租约到期也可重试。
        try:
            await asyncio.shield(_release_grading(request.turn_id, token))
        except Exception as exc:
            logger.warning('释放评分占位失败，将在租约到期后恢复: {}', type(exc).__name__)
        raise


async def _release_grading(turn_id, token):
    async with get_session_context() as session:
        await session.execute(update(InterviewTurn).where(
            InterviewTurn.id == turn_id, InterviewTurn.grading_token == token,
        ).values(grading_token=None, grading_expires_at=None))
        await session.commit()


async def next_question(conversation_id: str, user_id: str, turn_id: str):
    async with get_session_context() as session:
        interview, turns = await _locked_interview(session, conversation_id, user_id)
        turn = next((t for t in turns if t.id == turn_id), None)
        if turn is None:
            raise InterviewConflict('题目不属于本场面试')
        if turn.position < interview.current_position or interview.status == 'completed':
            return _result(interview, turns)
        if turn.position != interview.current_position or turn.evaluation is None:
            raise InterviewConflict('请先完成当前题目的作答和评分')
        if _grading_active(turn):
            raise InterviewConflict('追问正在点评，请稍后继续')
        # 已过期的追问即使稍后返回也不能改写已翻页的题目。
        turn.grading_token = None
        turn.grading_expires_at = None
        if interview.current_position + 1 < len(turns):
            interview.current_position += 1
            interview.status = 'answering'
        else:
            interview.status = 'completed'
            interview.completed_at = _utcnow()
            interview.summary = {
                'question_count': len(turns),
                'average_score': round(sum(t.evaluation['score'] for t in turns) / len(turns), 2),
                'key_points': list(dict.fromkeys(
                    point for t in turns for point in t.evaluation['key_points']
                )),
            }
        await session.commit()
        return _result(interview, turns)
