"""真实 MySQL + HTTP 面试流程；仅替换外部模型评分。"""
import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import func, select, update

from app.api.routes import chat, interview, question
from app.api.routes.auth import get_current_user_dependency
from app.infrastructure.database.models import (
    Conversation, InterviewSession, InterviewTurn, Knowledge, PracticeRecord, Question, _utcnow,
)
from app.infrastructure.llm.evaluation import AnswerEvaluation
from app.models.schemas import UserResponse
from app.services import interview_service, practice_service, question_service
from tests.test_conversation_message_security import database  # noqa: F401

PATH = '/conversations/conv/interview'


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['deepen', 'simplify'])
async def test_follow_up_is_recoverable_and_never_double_counts(client, database, action):
    http, _, evaluator = client
    state = await start(http)
    turn_id = state['turns'][0]['id']
    main = {'turn_id': turn_id, 'answer': '主回答'}
    extra = {'turn_id': turn_id, 'answer': '补充回答', 'follow_up': True}
    assert (await http.post(PATH + '/answers', json=extra)).status_code == 409
    evaluator.return_value = AnswerEvaluation(
        score=67, feedback='复盘', key_points=['作用域'], reference_summary='要点',
        follow_up={'action': action, 'question': '举个例子？'},
    )
    await http.post(PATH + '/answers', json=main)
    current = (await http.get(PATH)).json()['data']['turns'][0]['evaluation']
    assert current['follow_up']['action'] == action
    assert not current['feedback'] and not current['reference_summary'] and not current['key_points']
    assert (await http.post(PATH + '/answers', json=main)).json()['data']['turns'][0]['evaluation'] == current
    evaluator.side_effect = RuntimeError('offline')
    assert (await http.post(PATH + '/answers', json=extra)).status_code == 503
    evaluator.side_effect = None
    response = await http.post(PATH + '/answers', json=extra)
    assert response.status_code == 200
    assert '举个例子' in evaluator.await_args.args[0]
    assert '主回答' in evaluator.await_args.args[0]
    assert response.json()['data']['turns'][0]['evaluation']['reference_summary'] == '要点'
    assert (await http.post(PATH + '/answers', json=extra)).json() == response.json()
    assert (await http.get(PATH)).json() == response.json()
    assert evaluator.await_count == 3
    assert (await practice_service.get_practice_stats('owner', 'kb')).total == 1
    assert (await http.post(PATH + '/next', json={'turn_id': turn_id})).status_code == 200
    assert (await http.post(PATH + '/answers', json={**extra, 'answer': '更改'})).status_code == 409


@pytest.mark.asyncio
async def test_skip_follow_up_reveals_review_and_closes_answer_window(client):
    http, _, evaluator = client
    state = await start(http)
    turn_id = state['turns'][0]['id']
    evaluator.return_value = AnswerEvaluation(
        score=45, feedback='已点评', key_points=['要点'], reference_summary='完整摘要',
        follow_up={'action': 'simplify', 'question': '换个例子？'},
    )
    await http.post(PATH + '/answers', json={'turn_id': turn_id, 'answer': '主回答'})
    result = await http.post(PATH + '/next', json={'turn_id': turn_id})
    review = result.json()['data']['turns'][0]['evaluation']
    assert review['feedback'] == '已点评' and review['reference_summary'] == '完整摘要'
    late = await http.post(PATH + '/answers', json={'turn_id': turn_id, 'answer': '迟到回答', 'follow_up': True})
    assert late.status_code == 409 and evaluator.await_count == 1


@pytest_asyncio.fixture
async def client(database, monkeypatch):
    async with database() as session:
        session.add_all([
            Question(id='q1', knowledge_id='kb', question='React 是什么？', answer='UI 库',
                     category='React', difficulty='easy', keywords='["UI"]'),
            Question(id='q2', knowledge_id='kb', question='什么是闭包？', answer='捕获词法环境',
                     category='React', difficulty='medium', keywords='["词法环境"]'),
            Question(id='q3', knowledge_id='kb', question='Python 是什么？', answer='编程语言',
                     category='Python', difficulty='easy', keywords='[]'),
        ])
        await session.commit()
    evaluator = AsyncMock(return_value=AnswerEvaluation(
        score=85, feedback='解释基本正确', key_points=['补充实例'], reference_summary='参考要点',
    ))
    monkeypatch.setattr(practice_service, '_evaluate_answer_with_llm', evaluator)
    app = FastAPI()
    app.include_router(interview.router)
    app.include_router(chat.router)
    app.include_router(question.router)
    user = UserResponse(id='owner', name='Owner', email='o@test.com', created_at='2026-01-01')
    app.dependency_overrides[get_current_user_dependency] = lambda: user
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as http:
        yield http, user, evaluator


async def start(http, **data):
    response = await http.post(PATH, json={'question_count': 2, **data})
    assert response.status_code == 200, response.text
    return response.json()['data']


@pytest.mark.asyncio
async def test_full_interview_restores_progress_and_counts_practice(client, database):
    http, _, evaluator = client
    assert (await http.get(PATH)).json()['data'] is None
    state = await start(http)
    assert state['status'] == 'answering' and len(state['turns']) == 2
    assert 'reference_answer' not in str(state) and 'UI 库' not in str(state)
    repeated = await start(http, question_count=3)
    assert repeated['id'] == state['id'] and len(repeated['turns']) == 2
    for position in range(2):
        turn = state['turns'][position]
        response = await http.post(PATH + '/answers', json={
            'turn_id': turn['id'], 'answer': f'第 {position} 题回答',
        })
        assert response.status_code == 200, response.text
        state = response.json()['data']
        assert state['status'] == 'reviewing'
        assert state['turns'][position]['evaluation']['score'] == 85
        # 新请求只读取数据库即可恢复，不依赖内存聊天历史。
        assert (await http.get(PATH)).json()['data'] == state
        response = await http.post(PATH + '/next', json={'turn_id': turn['id']})
        assert response.status_code == 200
        state = response.json()['data']
    assert state['status'] == 'completed' and state['completed_at']
    assert state['summary'] == {'question_count': 2, 'average_score': 85.0,
                                'key_points': ['补充实例']}
    assert (await http.get(PATH)).json()['data'] == state
    stats = await practice_service.get_practice_stats('owner', 'kb')
    assert stats.total == 2 and stats.average_score == 85
    assert all(record.mode == 'mock' for record in stats.recent_records)
    assert evaluator.await_count == 2


@pytest.mark.asyncio
async def test_duplicate_answers_and_next_are_idempotent(client, database):
    http, _, evaluator = client
    state = await start(http)
    first = state['turns'][0]['id']
    responses = await asyncio.gather(*[
        http.post(PATH + '/answers', json={'turn_id': first, 'answer': '同一回答'})
        for _ in range(2)
    ])
    assert all(r.status_code in {200, 409} for r in responses)
    assert any(r.status_code == 200 for r in responses)
    assert evaluator.await_count == 1
    repeated = await http.post(PATH + '/answers', json={'turn_id': first, 'answer': '同一回答'})
    assert repeated.status_code == 200
    assert repeated.json() == next(r.json() for r in responses if r.status_code == 200)
    assert evaluator.await_count == 1
    responses = await asyncio.gather(*[
        http.post(PATH + '/next', json={'turn_id': first}) for _ in range(2)
    ])
    assert all(r.json()['data']['current_position'] == 1 for r in responses)
    async with database() as session:
        assert await session.scalar(select(func.count()).select_from(PracticeRecord)) == 1


@pytest.mark.asyncio
async def test_invalid_transitions_and_overwriting_grade_are_rejected(client):
    http, _, _ = client
    state = await start(http)
    first, second = [turn['id'] for turn in state['turns']]
    assert (await http.post(PATH + '/next', json={'turn_id': first})).status_code == 409
    assert (await http.post(PATH + '/answers', json={
        'turn_id': second, 'answer': '跳题',
    })).status_code == 409
    assert (await http.post(PATH + '/answers', json={
        'turn_id': first, 'answer': '   ',
    })).status_code == 422
    await http.post(PATH + '/answers', json={'turn_id': first, 'answer': '原回答'})
    assert (await http.post(PATH + '/answers', json={
        'turn_id': first, 'answer': '篡改回答',
    })).status_code == 409


@pytest.mark.asyncio
async def test_scoring_failure_preserves_progress_and_retry_uses_snapshot(client, database):
    http, _, evaluator = client
    state = await start(http)
    async with database() as session:
        question = await session.get(Question, 'q1')
        question.answer = '修改后的参考答案'
        await session.commit()
    payload = {'turn_id': state['turns'][0]['id'], 'answer': '用户回答'}
    evaluator.side_effect = RuntimeError('Model unavailable')
    assert (await http.post(PATH + '/answers', json=payload)).status_code == 503
    assert (await http.get(PATH)).json()['data'] == state
    assert (await practice_service.get_practice_stats('owner', 'kb')).total == 0
    evaluator.side_effect = None
    assert (await http.post(PATH + '/answers', json=payload)).status_code == 200
    assert evaluator.await_args.args == ('React 是什么？', 'UI 库', '用户回答', ['UI'], 'owner')


@pytest.mark.asyncio
async def test_all_interview_operations_are_owner_scoped(client, database):
    http, user, evaluator = client
    state = await start(http)
    user.id = 'other'
    assert (await http.get(PATH)).status_code == 404
    assert (await http.post(PATH, json={})).status_code == 404
    assert (await http.post(PATH + '/answers', json={
        'turn_id': state['turns'][0]['id'], 'answer': '越权回答',
    })).status_code == 404
    assert (await http.post(PATH + '/next', json={
        'turn_id': state['turns'][0]['id'],
    })).status_code == 404
    evaluator.assert_not_awaited()


@pytest.mark.asyncio
async def test_filters_and_empty_bank(client, database):
    http, _, _ = client
    assert (await http.post(PATH, json={'difficulty': 'hard'})).status_code == 400
    async with database() as session:
        assert await session.scalar(select(func.count()).select_from(InterviewSession)) == 0
    state = await start(http, question_count=20, category='Python', difficulty='easy')
    assert len(state['turns']) == 1
    assert state['turns'][0]['question'] == 'Python 是什么？'


@pytest.mark.asyncio
async def test_legacy_chat_mode_cannot_bypass_interview_records(client):
    http, _, evaluator = client
    response = await http.post('/chat', json={
        'conversation_id': 'conv', 'question': '开始面试', 'mode': 'interview',
    })
    assert response.status_code == 409
    evaluator.assert_not_awaited()


@pytest.mark.asyncio
async def test_deleted_questions_preserve_interview_and_stats(client, database, monkeypatch):
    http, _, evaluator = client
    monkeypatch.setattr(question_service.retrieval_service, 'sync_knowledge',
                        AsyncMock(return_value=True))
    state = await start(http)
    assert (await http.delete('/questions/q1')).status_code == 200
    assert (await http.get('/questions/q1')).status_code == 404
    assert set(await question_service.get_question_categories('kb', 'owner')) == {'Python', 'React'}
    assert 'q1' not in {
        q.id for q in await question_service.get_questions_by_knowledge('kb', 'owner')
    }
    assert 'q1' not in await question_service.retrieval_service._corpus('kb', 'owner')
    with pytest.raises(ValueError, match='题目不存在'):
        await practice_service.evaluate_answer('q1', 'owner', '新练习')
    for turn in state['turns']:
        response = await http.post(PATH + '/answers', json={
            'turn_id': turn['id'], 'answer': '原场次继续作答',
        })
        assert response.status_code == 200, response.text
        response = await http.post(PATH + '/next', json={'turn_id': turn['id']})
        assert response.status_code == 200, response.text
    assert response.json()['data']['status'] == 'completed'
    assert evaluator.await_count == 2
    assert (await http.delete('/questions/q2')).status_code == 200
    stats = await practice_service.get_practice_stats('owner', 'kb')
    assert stats.total == 2 and stats.average_score == 85
    assert (await http.get(PATH)).json()['data']['summary']['average_score'] == 85
    async with database() as session:
        session.add(Conversation(id='new', knowledge_id='kb'))
        await session.commit()
    response = await http.post('/conversations/new/interview', json={'question_count': 20})
    assert response.status_code == 200, response.text
    assert [t['question'] for t in response.json()['data']['turns']] == ['Python 是什么？']


@pytest.mark.asyncio
async def test_slow_grading_releases_locks_and_rejects_duplicate_work(client, database):
    http, _, evaluator = client
    state = await start(http)
    first = state['turns'][0]['id']
    async with database() as session:
        session.add(Conversation(id='parallel', knowledge_id='kb'))
        await session.commit()
    entered, release = asyncio.Event(), asyncio.Event()
    evaluation = evaluator.return_value

    async def delayed(*_args):
        entered.set()
        await release.wait()
        return evaluation

    evaluator.side_effect = delayed
    payload = {'turn_id': first, 'answer': '同一回答'}
    running = asyncio.create_task(http.post(PATH + '/answers', json=payload))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        pending = (await http.get(PATH)).json()['data']
        assert pending['turns'][0]['grading'] is True
        assert 'grading_token' not in str(pending)
        assert (await http.post(PATH + '/answers', json=payload)).status_code == 409
        assert evaluator.await_count == 1
        # 相同知识库的其他对话及知识库写入不等待外部模型。
        response = await asyncio.wait_for(http.post(
            '/conversations/parallel/interview', json={'question_count': 1},
        ), 3)
        assert response.status_code == 200, response.text
        async with database() as session:
            await asyncio.wait_for(session.execute(update(Knowledge).where(
                Knowledge.id == 'kb',
            ).values(name='仍可修改')), 3)
            await session.commit()
    finally:
        release.set()
        response = await running
    assert response.status_code == 200, response.text
    assert response.json()['data']['turns'][0]['grading'] is False


@pytest.mark.asyncio
async def test_expired_grading_claim_can_be_retried(client, database):
    http, _, evaluator = client
    state = await start(http)
    first = state['turns'][0]['id']
    async with database() as session:
        turn = await session.get(InterviewTurn, first)
        turn.grading_token = 'abandoned-process'
        turn.grading_expires_at = _utcnow() - timedelta(seconds=1)
        await session.commit()
    response = await http.post(PATH + '/answers', json={'turn_id': first, 'answer': '重试'})
    assert response.status_code == 200, response.text
    assert evaluator.await_count == 1
    assert (await practice_service.get_practice_stats('owner', 'kb')).total == 1


@pytest.mark.asyncio
async def test_grading_timeout_releases_claim_and_preserves_progress(client, monkeypatch):
    http, _, evaluator = client
    state = await start(http)
    payload = {'turn_id': state['turns'][0]['id'], 'answer': '用户回答'}
    monkeypatch.setattr(interview_service, 'GRADING_TIMEOUT_SECONDS', 0.01)

    async def hanging(*_args):
        await asyncio.Event().wait()

    evaluator.side_effect = hanging
    assert (await http.post(PATH + '/answers', json=payload)).status_code == 503
    assert (await http.get(PATH)).json()['data'] == state
    evaluator.side_effect = None
    assert (await http.post(PATH + '/answers', json=payload)).status_code == 200
